"""开盘补仓线程早醒和开盘第一片行情重查（2026-12-18起，用户要求实盘补仓对齐回测）。

12-18 实盘两处偏离：
1. ACE 09:35、09:40两片报“已过最晚提交时间，本单未发出”。线程用time.sleep睡到整点，醒来时墙钟还差几毫秒，
   按这一刻算出的本片截止（open_buy_pov_submit_deadline）就是本片开始时间，约1秒后送单时已过期。
   现在睡到点后再按墙钟复核（_sleep_until_slice），ACE/L/M三个补仓线程都改。
2. 09:30:10第一片时QMT里个股行情还停在09:25竞价快照（12-15、12-18两天开盘补仓的4只票都是），原来直接
   等到09:35那一片；12-18 L在09:35前价格就涨过开盘价+2%，缺口没补上。现在09:31前每2秒只重查这些票，
   拿到连续竞价行情（仍要求30秒内）就照常挂单；到09:31仍是竞价快照才推送“行情过时”、计跳过、等下一片。
"""
from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from tests.daemon_testing import patch_daemon
from src import quote_freshness as qf
from src.market_rules import open_buy_pov_submit_deadline
from src.daemon import buy, buy_l, buy_m, common

BJ = ZoneInfo("Asia/Shanghai")
DAY = datetime.date(2026, 12, 18)


def at(h: int, m: int, s: int = 0, us: int = 0) -> datetime.datetime:
    return datetime.datetime(2026, 12, 18, h, m, s, us, tzinfo=BJ)


def ms(h: int, m: int, s: int = 0) -> int:
    return int(at(h, m, s).timestamp() * 1000)


def nearest_second(when: datetime.datetime) -> datetime.time:
    return (when + datetime.timedelta(milliseconds=500)).replace(microsecond=0).time()


class EarlyClock:
    """假时钟：time.sleep(x)让时间前进x秒；超过1秒的长睡比要求早5毫秒醒（模拟Windows墙钟跳变）。"""

    def __init__(self, start: datetime.datetime, early: float = 0.005):
        self.now = start
        self.early = early

    def __call__(self) -> datetime.datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        step = seconds - self.early if seconds > 1 else seconds
        self.now += datetime.timedelta(seconds=max(step, 0.0))


# ---------- 开盘行情还停在竞价快照的判断 ----------

@pytest.mark.parametrize("now, tick, expected", [
    (at(9, 30, 10), ms(9, 25, 2), True),
    (at(9, 30, 59), ms(9, 25), True),
    (at(9, 31), ms(9, 25), False),               # 09:31起按原来的行情过时处理
    (at(9, 29, 59), ms(9, 25), False),           # 还没开盘
    (at(9, 30, 10), ms(9, 24, 59), False),       # 不是竞价结果
    (at(9, 30, 10), ms(9, 30, 5), False),        # 已经是连续竞价行情
    (at(9, 30, 10), ms(14, 55) - 86_400_000, False),
    (at(9, 30, 10), None, False),
    (at(10, 0), ms(9, 25), False),
])
def test_opening_auction_quote_pending(now, tick, expected):
    quote = SimpleNamespace(raw={"time": tick} if tick else {})
    assert qf.opening_auction_quote_pending(quote, now) is expected


def test_stale_skip_open_retry_is_opt_in_and_never_bypasses_the_freshness_rule():
    from src.daemon import qmt
    snapshot = SimpleNamespace(raw={"time": ms(9, 25, 2)})
    item: dict = {}
    with patch_daemon("now_beijing", return_value=at(9, 30, 10)), \
         patch_daemon("today_beijing", return_value=DAY), patch_daemon("_notify", return_value=True) as notify:
        # 不开open_retry的路径（E延迟开仓）照旧：推送、计跳过
        plain = qmt.buy_quote_stale_skip("E延迟开仓", "301210.SZ", "金杨精密", snapshot, "下一分钟重查", {})
        assert plain is not None and not plain.retry_soon and notify.call_count == 1
        notify.reset_mock()
        block = qmt.buy_quote_stale_skip("L开盘补仓", "688651.SH", "盛邦安全", snapshot, "下一片接着补", item,
                                         open_retry=True)
    assert block is not None and block.retry_soon
    notify.assert_not_called()
    assert "stale_skips" not in item and item["open_quote_wait_logged"] is True


# ---------- 早醒复核 ----------

def test_sleep_until_slice_never_returns_before_the_slice_time():
    clock = EarlyClock(at(9, 30, 11))
    target = at(9, 35, 10)
    with patch_daemon("now_beijing", clock), patch("time.sleep", clock.sleep):
        common._sleep_until_slice(target)
    assert target <= clock.now < target + datetime.timedelta(seconds=1)
    assert open_buy_pov_submit_deadline(clock.now) == "09:40:10"
    # 不复核、早醒5毫秒时算出的截止就是本片开始时间——12-18 09:35、09:40两片没发出去的原因
    assert open_buy_pov_submit_deadline(target - datetime.timedelta(milliseconds=5)) == "09:35:10"


def test_sleep_until_slice_keeps_the_minimum_sleep_when_already_late():
    clock = EarlyClock(at(9, 35, 11))
    with patch_daemon("now_beijing", clock), patch("time.sleep", clock.sleep):
        common._sleep_until_slice(at(9, 35, 10), minimum=1.0)
    assert clock.now == at(9, 35, 12)


# ---------- ACE补仓线程 ----------

def _run_ace_worker(clock: EarlyClock, items: list[dict], execute) -> None:
    state = {"items": items}
    adapter = Mock()
    adapter.query_positions.return_value = []
    with patch_daemon("now_beijing", clock), patch_daemon("today_beijing", return_value=DAY), \
         patch("time.sleep", clock.sleep), \
         patch("src.live_order_gateway.LiveOrderGateway", autospec=True), \
         patch.object(buy, "load_json_config", return_value={"broker": {}, "live_trade": {}}), \
         patch.object(buy, "_qmt_get", return_value=adapter), \
         patch.object(buy, "_broker_has_preexisting_strategy_position", return_value=False), \
         patch.object(buy, "_pov_load_state", return_value=state), \
         patch.object(buy, "_pov_save_state"), \
         patch.object(buy, "_pov_finalize_item"), \
         patch.object(buy, "_pov_execute_slice", side_effect=execute):
        buy._pov_worker()


def test_ace_worker_slices_after_early_wake_get_the_next_boundary_as_deadline():
    clock = EarlyClock(at(9, 30, 9))
    calls = []

    def execute(it, *args, **kwargs):
        calls.append((it["ts_code"], clock.now, open_buy_pov_submit_deadline(clock.now)))
        if clock.now >= at(9, 40, 10):
            it.update(done=True, finalized=True)

    _run_ace_worker(clock, [{"ts_code": "301210.SZ"}], execute)
    slots = [at(9, 30, 10), at(9, 35, 10), at(9, 40, 10)]
    assert [c[2] for c in calls] == ["09:35:10", "09:40:10", "09:45:10"]
    for (_code, when, _deadline), slot in zip(calls, slots):
        assert slot <= when < slot + datetime.timedelta(seconds=1)


def test_ace_worker_rechecks_only_stocks_still_on_the_auction_snapshot():
    clock = EarlyClock(at(9, 30, 9))
    calls = []
    pending_left = {"301210.SZ": 2}

    def execute(it, *args, **kwargs):
        code = it["ts_code"]
        calls.append((code, nearest_second(clock.now)))
        if clock.now >= at(9, 35):
            assert clock.now >= at(9, 35, 10)  # 5分钟一片不早于整点
        if pending_left.get(code, 0) > 0 and clock.now < at(9, 31):
            pending_left[code] -= 1
            it["open_quote_pending"] = True
        if clock.now >= at(9, 35, 10):
            it.update(done=True, finalized=True)

    _run_ace_worker(clock, [{"ts_code": "301210.SZ"}, {"ts_code": "688651.SH"}], execute)
    t = datetime.time
    assert calls == [
        ("301210.SZ", t(9, 30, 10)), ("688651.SH", t(9, 30, 10)),
        ("301210.SZ", t(9, 30, 12)),       # 只重跑还在竞价快照的那只
        ("301210.SZ", t(9, 30, 14)),       # 拿到连续竞价行情，照常执行
        ("301210.SZ", t(9, 35, 10)), ("688651.SH", t(9, 35, 10)),
    ]


def test_ace_worker_open_retries_are_bounded_even_if_the_clock_stops():
    """判断里有09:31截止；万一时钟不走，重查次数也有上限，不会卡死补仓线程。"""
    frozen = at(9, 30, 10)
    calls = []

    def execute(it, *args, **kwargs):
        calls.append(1)
        if len(calls) > qf.OPEN_QUOTE_MAX_RETRIES:
            it.update(done=True, finalized=True)
        else:
            it["open_quote_pending"] = True

    clock = EarlyClock(frozen, early=0.0)
    advance = clock.sleep
    clock.sleep = lambda seconds: advance(seconds) if seconds > qf.OPEN_QUOTE_RETRY_SECONDS else None
    _run_ace_worker(clock, [{"ts_code": "301210.SZ"}], execute)
    assert len(calls) == qf.OPEN_QUOTE_MAX_RETRIES + 1


# ---------- L / M 补仓线程 ----------

def _run_leg_worker(module, prefix: str, clock: EarlyClock, item: dict, round_fn) -> None:
    state = {"date": "20261218", "items": [item]}
    with patch_daemon("now_beijing", clock), patch_daemon("today_beijing", return_value=DAY), \
         patch("time.sleep", clock.sleep), \
         patch.object(module, "load_json_config", return_value={"broker": {}, "live_trade": {}}), \
         patch.object(module, f"_{prefix}_load_state", return_value=state), \
         patch.object(module, f"_{prefix}_save_state"), \
         patch.object(module, f"_{prefix}_pov_finalize"), \
         patch.object(module, f"_{prefix}_pov_round", side_effect=round_fn):
        getattr(module, f"_{prefix}_pov_worker")()


@pytest.mark.parametrize("module, prefix", [(buy_l, "l"), (buy_m, "m")])
def test_leg_worker_open_recheck_then_slices_after_early_wake(module, prefix):
    clock = EarlyClock(at(9, 30, 9))
    item = {"stage": "pov", "ts_code": "688651.SH", "target_amount": 112_000.0, "auction_cost": 93_232.0,
            "cost_amt": 0.0}
    calls = []

    def round_fn(state, *args):
        it = state["items"][0]
        calls.append((clock.now, open_buy_pov_submit_deadline(clock.now)))
        if len(calls) <= 2:
            it["open_quote_pending"] = True   # 09:30:10、09:30:12 行情还是09:25竞价快照
        if clock.now >= at(9, 40, 10):
            it.update(done=True, done_reason="测试结束")

    _run_leg_worker(module, prefix, clock, item, round_fn)
    whens = [nearest_second(c[0]) for c in calls]
    t = datetime.time
    assert whens == [t(9, 30, 10), t(9, 30, 12), t(9, 30, 14), t(9, 35, 10), t(9, 40, 10)]
    assert [c[1] for c in calls] == ["09:35:10", "09:35:10", "09:35:10", "09:40:10", "09:45:10"]
    for (when, _deadline), slot in zip(calls[3:], (at(9, 35, 10), at(9, 40, 10))):
        assert slot <= when < slot + datetime.timedelta(seconds=1)
    assert "open_quote_pending" not in item
