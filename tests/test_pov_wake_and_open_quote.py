"""开盘补仓线程早醒和开盘第一片行情重查（2026-12-18起，用户要求实盘补仓对齐回测）。

12-18 实盘两处偏离：
1. ACE 09:35、09:40两片报“已过最晚提交时间，本单未发出”。线程用time.sleep睡到整点，醒来时墙钟还差几毫秒，
   按这一刻算出的本片截止（open_buy_pov_submit_deadline）就是本片开始时间，约1秒后送单时已过期。
   现在睡到点后再按墙钟复核（_sleep_until_slice），ACE/L/M三个补仓线程都改。
2. 09:30:10第一片时QMT里个股行情还停在09:25竞价快照（12-15、12-18两天开盘补仓的4只票都是），原来直接
   等到09:35那一片；12-18 L在09:35前价格就涨过开盘价+2%，缺口没补上。现在09:31前每2秒只重查这些票，
   拿到连续竞价行情（仍要求30秒内）就照常挂单；到09:31仍是竞价快照才推送“行情过时”、计跳过、等下一片。
3. 开盘第一片阶梯挂单（同日，用户同意）：开盘价09:25就定了，第一片不等行情，09:30:00起按开盘价+2% → 开盘价 →
   开盘价−2%从高到低各试一次，券商明确拒单才试下一档；各档都被拒或没发出，再走第2条的行情重查。
   之后的片仍是09:35:10、09:40:10……，第一片09:30:00之后不能再在09:30:10多补一片。
"""
from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from tests.daemon_testing import patch_daemon
from src import quote_freshness as qf
from src.market_rules import (
    continuous_buy_ceiling, next_open_buy_pov_slice, open_buy_pov_submit_deadline, open_ladder_prices,
)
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
        # 不开open_retry时（默认值；现在生产调用都开了）照旧：推送、计跳过
        plain = qmt.buy_quote_stale_skip("ACE开盘补仓", "300518.SZ", "新迅达", snapshot, "下一分钟重查", {})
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
    clock = EarlyClock(at(9, 29, 50))
    calls = []

    def execute(it, *args, **kwargs):
        calls.append((it["ts_code"], clock.now, open_buy_pov_submit_deadline(clock.now)))
        if clock.now >= at(9, 40, 10):
            it.update(done=True, finalized=True)

    _run_ace_worker(clock, [{"ts_code": "301210.SZ"}], execute)
    slots = [at(9, 30), at(9, 35, 10), at(9, 40, 10)]  # 第一片09:30:00之后是09:35:10，不在09:30:10多补一片
    assert [c[2] for c in calls] == ["09:35:10", "09:40:10", "09:45:10"]
    for (_code, when, _deadline), slot in zip(calls, slots):
        assert slot <= when < slot + datetime.timedelta(seconds=1)


def test_ace_worker_rechecks_only_stocks_still_on_the_auction_snapshot():
    clock = EarlyClock(at(9, 29, 50))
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
        ("301210.SZ", t(9, 30)), ("688651.SH", t(9, 30)),
        ("301210.SZ", t(9, 30, 2)),        # 只重跑还在竞价快照的那只
        ("301210.SZ", t(9, 30, 4)),        # 拿到连续竞价行情，照常执行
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
    clock = EarlyClock(at(9, 29, 50))
    item = {"stage": "pov", "ts_code": "688651.SH", "target_amount": 112_000.0, "auction_cost": 93_232.0,
            "cost_amt": 0.0}
    calls = []

    def round_fn(state, *args):
        it = state["items"][0]
        calls.append((clock.now, open_buy_pov_submit_deadline(clock.now)))
        if len(calls) <= 2:
            it["open_quote_pending"] = True   # 09:30:00、09:30:02 行情还是09:25竞价快照
        if clock.now >= at(9, 40, 10):
            it.update(done=True, done_reason="测试结束")

    _run_leg_worker(module, prefix, clock, item, round_fn)
    whens = [nearest_second(c[0]) for c in calls]
    t = datetime.time
    assert whens == [t(9, 30), t(9, 30, 2), t(9, 30, 4), t(9, 35, 10), t(9, 40, 10)]
    assert [c[1] for c in calls] == ["09:35:10", "09:35:10", "09:35:10", "09:40:10", "09:45:10"]
    for (when, _deadline), slot in zip(calls[3:], (at(9, 35, 10), at(9, 40, 10))):
        assert slot <= when < slot + datetime.timedelta(seconds=1)
    assert "open_quote_pending" not in item


# ---------- 开盘第一片阶梯挂单（2026-12-18起，用户同意） ----------

@pytest.mark.parametrize("open_px, upper, lower, expected", [
    (10.00, 11.00, 9.00, [10.20, 10.00, 9.80]),
    (10.00, 10.15, 9.00, [10.14, 10.00, 9.80]),   # 不超过涨停价−0.01
    (11.00, 11.00, 9.00, []),                      # 开盘就涨停：不追
    (10.00, 11.00, 9.85, [10.20, 10.00]),         # 不低于跌停价
    (0.25, 0.28, 0.22, [0.26, 0.25]),             # 低价股取整后相同的档只挂一次
    (10.00, 0.0, 0.0, [10.20, 10.00, 9.80]),      # 拿不到涨跌停价时不封顶
    (0.0, 11.00, 9.00, []),
    (float("nan"), 11.00, 9.00, []),
])
def test_open_ladder_prices(open_px, upper, lower, expected):
    assert open_ladder_prices(open_px, 0.02, upper, lower) == expected


@pytest.mark.parametrize("now, tick, expected", [
    (at(9, 30), ms(9, 25, 2), True),
    (at(9, 30, 59), ms(9, 25), True),
    (at(9, 30, 5), ms(9, 30, 3), True),      # 行情已经更新也可以（开盘价同样已定）
    (at(9, 29, 59), ms(9, 25), False),       # 还没开盘
    (at(9, 31), ms(9, 25), False),           # 09:31起回到原来的片
    (at(9, 30), ms(9, 24, 59), False),       # 不是竞价结果，开盘价没定
    (at(9, 30), ms(14, 55) - 86_400_000, False),
    (at(9, 30), None, False),
])
def test_open_ladder_ready(now, tick, expected):
    quote = SimpleNamespace(raw={"time": tick} if tick else {})
    assert qf.open_ladder_ready(quote, now) is expected
    assert qf.open_ladder_ready(None, now) is False


@pytest.mark.parametrize("now, expected", [
    (at(9, 30), at(9, 35, 10)), (at(9, 30, 9, 999_000), at(9, 35, 10)), (at(9, 30, 10), at(9, 35, 10)),
    (at(9, 35, 9, 999_000), at(9, 35, 10)), (at(9, 35, 10), at(9, 40, 10)), (at(10, 28), at(10, 30)),
])
def test_next_open_buy_pov_slice(now, expected):
    assert next_open_buy_pov_slice(now) == expected
    assert open_buy_pov_submit_deadline(now) == expected.strftime("%H:%M:%S")


def test_run_open_ladder_tries_each_price_once_and_stops_at_the_first_definite_result():
    for results, expected, tried in [
        (["placed"], "placed", [10.20]),
        (["rejected", "placed"], "placed", [10.20, 10.00]),
        (["rejected", "rejected", "placed"], "placed", [10.20, 10.00, 9.80]),
        (["rejected", "rejected", "rejected"], "all_rejected", [10.20, 10.00, 9.80]),
        (["stop"], "stop", [10.20]),
        (["rejected", "stop"], "stop", [10.20, 10.00]),
    ]:
        calls = []

        def try_price(price, step):
            calls.append((price, step))
            return results[step - 1]

        assert common._run_open_ladder([10.20, 10.00, 9.80], try_price) == expected
        assert calls == [(p, i) for i, p in enumerate(tried, 1)]
    assert common._run_open_ladder([], lambda *a: "placed") == "all_rejected"


@pytest.mark.parametrize("accepted, message, filled, status, expected", [
    (False, "BROKER_REJECTED/价格错误", 0, None, "rejected"),
    (False, "BROKER_REJECTED/有效申报价格范围", 0, None, "rejected"),
    (False, "NOT_SUBMITTED: 已过最晚提交时间，本单未发出", 0, None, "stop"),
    (False, "ACTIVE_BUY_INTENT_EXISTS:A:300001.SZ:SUBMITTED", 0, None, "stop"),
    (False, "QMT_REJECTED", 0, None, "stop"),
    (True, "", 0, 57, "rejected"),     # 券商受理后交易所废单、零成交
    (True, "", 0, 54, "placed"),       # 挂着没成交、已撤
    (True, "", 300, 56, "placed"),
])
def test_ladder_outcome(accepted, message, filled, status, expected):
    assert common._ladder_outcome(accepted, message, filled, status) == expected


class CageBroker:
    """按交易所价格笼子模拟：买价超过卖一价的102%（主板、创业板也可以是卖一价+0.1元）就拒单；
    挂价不低于卖一价立刻按卖一价成交，低于卖一价就挂着（这里当作没成交、到时撤单）。"""

    def __init__(self, ask: float, stop_on: set[int] | None = None):
        self.ask, self.stop_on, self.calls = ask, stop_on or set(), []

    def outcome(self, code: str, price: float, qty: int, step: int) -> tuple[str, int]:
        self.calls.append((price, qty, step))
        if step in self.stop_on:
            return "stop", 0
        if price > continuous_buy_ceiling(code, self.ask) + 1e-9:
            return "rejected", 0
        return "placed", (qty if price >= self.ask - 1e-9 else 0)


ACE_LADDER_ITEM = dict(ts_code="300001.SZ", name="模拟", strategy_leg="A", signal_date="20261217",
                       target_actual_amount=20_000.0, min_acceptable_amount=19_000.0, hard_cap_amount=22_500.0,
                       equity_snapshot=100_000.0, exit_n=2, filled_qty=0, cost_amt=0.0, slice_no=0,
                       prev_cum_amount=0.0, sig_amt=1.0e8)


def _auction_quote(tick=None, **fields):
    base = dict(last_price=10.0, open_price=10.0, upper_limit=11.0, lower_limit=9.0, amount=3.0e6)
    base.update(fields)
    return SimpleNamespace(raw={"time": ms(9, 25, 2) if tick is None else tick}, **base)


def _ace_ladder(item: dict, broker: CageBroker, now: datetime.datetime = at(9, 30), quote=None):
    adapter = Mock()
    adapter.query_account.return_value = SimpleNamespace(total_asset=100_000.0, available_cash=90_000.0)
    adapter.query_positions.return_value = []
    adapter.get_full_tick.return_value = {item["ts_code"]: quote or _auction_quote()}
    submits = []

    def submit(it, *args, **kwargs):
        qty, price = args[6], args[10]
        submits.append(dict(price=price, qty=qty, key=kwargs.get("source_key"), step=kwargs.get("ladder_step"),
                            deadline=args[16]))
        if kwargs.get("ladder_step"):
            result, filled = broker.outcome(it["ts_code"], price, qty, kwargs["ladder_step"])
            it["_ladder_result"] = result
            if filled:
                it["filled_qty"] = it.get("filled_qty", 0) + filled
        return False, None

    with patch_daemon("now_beijing", return_value=now), patch_daemon("today_beijing", return_value=DAY), \
         patch_daemon("_notify", return_value=True) as notify, \
         patch.object(buy, "_has_pending_buy_for_code", return_value=False), \
         patch.object(buy, "_qmt_get", return_value=adapter), \
         patch.object(buy, "_confirmed_entry_actual_amount", return_value=0.0), \
         patch.object(buy, "_pov_submit_buy_slice", side_effect=submit), \
         patch.object(buy, "_pov_log_slice"):
        buy._pov_execute_slice(item, {}, 0.10, 0.18, 0.02, "20261218", Mock(),
                               cash_buffer=1000.0, max_position_pct=0.85, lot_size=100)
    return submits, notify


@pytest.mark.parametrize("ask, prices", [
    (10.10, [10.20]),                       # 现价在开盘价~+2%：第1档立刻成交
    (10.50, [10.20]),                       # 现价高于+2%：第1档挂着等回落（受理，不往下试）
    (9.90, [10.20, 10.00]),                 # 跌了0~2%：第1档被拒，第2档开盘价成交
    (9.70, [10.20, 10.00, 9.80]),           # 跌了2~4%：第3档成交
])
def test_ace_first_slice_ladder_places_without_waiting_for_quotes(ask, prices):
    item = dict(ACE_LADDER_ITEM)
    broker = CageBroker(ask)
    submits, notify = _ace_ladder(item, broker)
    assert [x["price"] for x in submits] == prices
    assert [x["key"] for x in submits] == [f"BUY_POV|20261218|300001.SZ|1|LADDER{i}" for i in range(1, len(prices) + 1)]
    assert all(x["deadline"] == "09:35:10" for x in submits)
    # 股数按这一档价格算，花的钱不超过缺口
    assert all(x["qty"] * x["price"] <= 20_000.0 and x["qty"] % 100 == 0 and x["qty"] > 0 for x in submits)
    assert submits[0]["qty"] == 1900 and (len(submits) < 2 or submits[1]["qty"] == 2000)
    assert item["slice_no"] == 1 and item["open_ladder_done"] is True and "open_quote_pending" not in item
    assert _pauses_of(notify) == []


def _pauses_of(notify: Mock) -> list:
    return [c for c in notify.call_args_list if "行情过时" in str(c.args[1:2])]


def test_ace_ladder_all_rejected_falls_back_to_quote_recheck_without_retrying_the_ladder():
    item = dict(ACE_LADDER_ITEM)
    submits, _ = _ace_ladder(item, CageBroker(9.50))       # 开盘就跌超过约4%：三档都超出价格笼子
    assert [x["price"] for x in submits] == [10.20, 10.00, 9.80]
    assert item["slice_no"] == 0 and item["open_ladder_done"] is True and item["open_quote_pending"] is True
    # 2秒后重跑：阶梯不再试，行情还是竞价快照就继续等，不按旧价挂单
    submits, notify = _ace_ladder(item, CageBroker(9.50), now=at(9, 30, 2))
    assert submits == [] and item["open_quote_pending"] is True and _pauses_of(notify) == []
    # 拿到连续竞价行情就按现价挂（原来的第一片）
    fresh = _auction_quote(ms(9, 30, 3), last_price=9.50, ask_prices=[9.51], bid_prices=[9.50])
    submits, _ = _ace_ladder(item, CageBroker(9.51), now=at(9, 30, 4), quote=fresh)
    assert [(x["price"], x["step"]) for x in submits] == [(9.51, None)]
    assert submits[0]["key"] is None and item["slice_no"] == 1


def test_ace_ladder_stops_on_anything_but_a_definite_broker_rejection():
    item = dict(ACE_LADDER_ITEM)
    submits, _ = _ace_ladder(item, CageBroker(9.90, stop_on={1}))   # 第1档没发出（不是券商拒单）
    assert [x["price"] for x in submits] == [10.20]                   # 不再往下挂
    assert item["slice_no"] == 0 and item["open_quote_pending"] is True


@pytest.mark.parametrize("now, item_patch, tick", [
    (at(9, 31), {}, None),                              # 过了09:31
    (at(9, 30), {"slice_no": 1}, None),                 # 不是第一片
    (at(9, 30), {"open_ladder_done": True}, None),      # 今天已经试过
    (at(9, 30), {}, ms(9, 24, 59)),                     # 开盘价没定
])
def test_ace_ladder_only_for_the_first_slice_in_the_first_minute(now, item_patch, tick):
    item = dict(ACE_LADDER_ITEM, **item_patch)
    submits, _ = _ace_ladder(item, CageBroker(10.10), now=now,
                             quote=_auction_quote(ms(9, 25, 2) if tick is None else tick))
    assert all(not x["step"] for x in submits)


def _ace_submit_result(place_result, fill=None):
    adapter = Mock()
    adapter.place_order.return_value = place_result
    item = dict(ACE_LADDER_ITEM, remain_amt=20_000.0)
    with patch.object(buy, "_qmt_get", return_value=adapter), \
         patch.object(buy, "_confirm_fill", return_value=fill), patch.object(buy, "_try_cancel_order"), \
         patch.object(buy, "_pov_log_slice"):
        from src.broker_adapter import OrderRequest
        buy._pov_submit_buy_slice(item, {}, "20261218", Mock(), 100, 0.0, OrderRequest, 1900, 10.0, "300001.SZ",
                                  "模拟", 10.20, 20_000.0, 0, 1.8e6, 10.0, 20_000.0, "09:35:10",
                                  source_key="BUY_POV|20261218|300001.SZ|1|LADDER1", ladder_step=1)
    return item, adapter.place_order.call_args.args[0]


@pytest.mark.parametrize("place, fill, expected", [
    (SimpleNamespace(accepted=False, message="BROKER_REJECTED/价格错误", order_id=""), None, "rejected"),
    (SimpleNamespace(accepted=False, message="NOT_SUBMITTED: 已过最晚提交时间，本单未发出", order_id=""), None, "stop"),
    (SimpleNamespace(accepted=True, message="", order_id="9"),
     SimpleNamespace(filled_qty=0, avg_price=0.0, is_terminal=True, status_code=57, raw={}), "rejected"),
    (SimpleNamespace(accepted=True, message="", order_id="9"),
     SimpleNamespace(filled_qty=1900, avg_price=10.05, is_terminal=True, status_code=56, raw={}), "placed"),
])
def test_ace_submit_reports_the_ladder_result_and_uses_the_ladder_key(place, fill, expected):
    item, request = _ace_submit_result(place, fill)
    assert item["_ladder_result"] == expected
    assert request.source_key == "BUY_POV|20261218|300001.SZ|1|LADDER1" and request.price == 10.20


# ---------- L / M 阶梯挂单 ----------

def _leg_item(code: str) -> dict:
    return {"stage": "pov", "ts_code": code, "name": "模拟", "target_amount": 112_000.0, "auction_filled_qty": 3027,
            "auction_open_price": 30.80, "auction_cost": 93_231.6, "cost_amt": 0.0, "signal_date": "20261217",
            "exit_date": "20261221"}


def _leg_round(module, prefix: str, item: dict, broker: CageBroker, now=at(9, 30), quote=None):
    adapter = Mock()
    adapter.query_account.return_value = SimpleNamespace(total_asset=186_700.0, available_cash=60_000.0)
    adapter.query_positions.return_value = []
    q = quote or _auction_quote(last_price=30.80, open_price=30.80, upper_limit=36.96, lower_limit=24.64, amount=4.0e7)
    adapter.get_full_tick.side_effect = lambda codes: {c: q for c in codes}
    submits, holds = [], []

    def submit(broker_cfg, *, ts_code, qty, price, source_key, **kwargs):
        step = int(source_key.rsplit("LADDER", 1)[1]) if "LADDER" in source_key else 0
        result, filled = broker.outcome(ts_code, price, qty, step or 9)
        submits.append(dict(price=price, qty=qty, key=source_key, deadline=kwargs["submit_deadline"]))
        if result == "rejected":
            return False, "", "BROKER_REJECTED/价格错误"
        if result == "stop":
            return False, "", "NOT_SUBMITTED: 测试"
        fills[len(submits)] = filled
        return True, str(len(submits)), ""

    fills = {}

    def confirm(broker_cfg, order_id, qty, tag, **kwargs):
        holds.append(kwargs.get("timeout_sec"))
        got = fills[int(order_id)]
        return SimpleNamespace(filled_qty=got, avg_price=broker.ask, is_terminal=bool(got), status_code=56 if got else 50)

    with patch_daemon("now_beijing", return_value=now), patch_daemon("today_beijing", return_value=DAY), \
         patch_daemon("_notify", return_value=True), \
         patch.object(module, "_qmt_get", return_value=adapter), \
         patch.object(module, f"_{prefix}_submit_buy", side_effect=submit), \
         patch.object(module, "_confirm_fill", side_effect=confirm), patch.object(module, "_try_cancel_order"), \
         patch("time.sleep"):
        getattr(module, f"_{prefix}_pov_round")({"items": [item]}, {}, {"live_trade": {}}, "20261218")
    item["_holds"] = holds
    return submits


@pytest.mark.parametrize("module, prefix, code, key", [
    (buy_l, "l", "688651.SH", "L_POV"), (buy_m, "m", "301210.SZ", "M_POV"),
])
def test_leg_first_slice_ladder_steps_down_only_after_broker_rejection(module, prefix, code, key):
    item = _leg_item(code)
    submits = _leg_round(module, prefix, item, CageBroker(30.50))       # 开盘30.80，现价跌到30.50
    assert [x["price"] for x in submits] == [31.42, 30.80]               # +2%被拒，开盘价那档成交
    assert [x["key"] for x in submits] == [f"{key}|20261218|{code}|1|LADDER1", f"{key}|20261218|{code}|1|LADDER2"]
    assert all(x["deadline"] == "09:35:10" for x in submits)
    assert item["slice_no"] == 1 and item["open_ladder_done"] is True and "open_quote_pending" not in item
    assert item["filled_qty"] == submits[1]["qty"] and item["cost_amt"] == pytest.approx(submits[1]["qty"] * 30.50)
    assert all(x["qty"] * x["price"] <= 112_000.0 - 93_231.6 for x in submits)
    # 受理的那一档一直挂到下一片前15秒（09:34:55）再撤：09:30:00起挂295秒，不是原来一片的60秒
    assert item.pop("_holds") == [295.0]
    if prefix == "l":
        assert [x["result"] for x in item["slices"]] == ["ladder_rejected", "filled"]
        text = buy_l._l_fill_summary(dict(item, target_amount=200_000.0), "10:30收口")
        assert "开盘阶梯挂单这一档被券商拒单" in text and "09:30:00开盘第一片阶梯挂单" in text


@pytest.mark.parametrize("module, prefix, code", [(buy_l, "l", "688651.SH"), (buy_m, "m", "301210.SZ")])
def test_leg_ladder_all_rejected_then_waits_for_fresh_quotes(module, prefix, code):
    item = _leg_item(code)
    submits = _leg_round(module, prefix, item, CageBroker(29.00))       # 跌超过约4%：三档都被拒
    assert [x["price"] for x in submits] == [31.42, 30.80, 30.18]
    assert item["slice_no"] == 0 and item["open_ladder_done"] is True and item["open_quote_pending"] is True
    # 成交额基线还原：回到原来的第一片时仍按开盘以来的累计成交额算这一片
    assert "last_market_amount" not in item
    item.pop("open_quote_pending")
    submits = _leg_round(module, prefix, item, CageBroker(29.00), now=at(9, 30, 2))
    assert submits == [] and item["open_quote_pending"] is True       # 行情还是竞价快照：继续等，不按旧价挂


@pytest.mark.parametrize("module, prefix, code", [(buy_l, "l", "688651.SH"), (buy_m, "m", "301210.SZ")])
def test_leg_ladder_missed_restores_an_existing_flow_baseline(module, prefix, code):
    item = dict(_leg_item(code), last_market_amount=1.0e6)
    _leg_round(module, prefix, item, CageBroker(29.00))
    assert item["last_market_amount"] == 1.0e6 and item["open_quote_pending"] is True


@pytest.mark.parametrize("module, prefix, code", [(buy_l, "l", "688651.SH"), (buy_m, "m", "301210.SZ")])
def test_leg_ladder_uses_the_confirmed_auction_open_when_own_auction_order_did_not_fill(module, prefix, code):
    item = dict(_leg_item(code), auction_filled_qty=0, auction_cost=0.0)
    item.pop("auction_open_price")                                    # 竞价没成交：用09:25竞价结果里的开盘价30.80
    submits = _leg_round(module, prefix, item, CageBroker(30.50))
    assert [x["price"] for x in submits] == [31.42, 30.80] and item["open_ladder_done"] is True


@pytest.mark.parametrize("module, prefix, code", [(buy_l, "l", "688651.SH"), (buy_m, "m", "301210.SZ")])
def test_leg_ladder_never_uses_an_unconfirmed_open(module, prefix, code):
    item = dict(_leg_item(code), auction_filled_qty=0, auction_cost=0.0)
    item.pop("auction_open_price")
    stale = _auction_quote(ms(9, 24, 59), last_price=30.80, open_price=30.80, upper_limit=36.96, lower_limit=24.64)
    submits = _leg_round(module, prefix, item, CageBroker(30.50), quote=stale)
    assert submits == [] and not item.get("open_ladder_done")


@pytest.mark.parametrize("now, deadline, default, expected", [
    (at(9, 30), "09:35:10", 90, 295.0),
    (at(9, 30, 40), "09:35:10", 60, 255.0),
    (at(9, 34, 0), "09:35:10", 90, 90.0),       # 不短于原来一片的时长
    (at(9, 30), "", 90, 90.0),
    (at(9, 30), "bad", 60, 60.0),
])
def test_ladder_hold_seconds(now, deadline, default, expected):
    with patch_daemon("now_beijing", return_value=now):
        assert common._ladder_hold_seconds(deadline, default) == expected


@pytest.mark.parametrize("ladder_step, expected", [(1, 295.0), (0, 90)])
def test_ace_ladder_order_is_held_until_shortly_before_the_next_slice(ladder_step, expected):
    from src.broker_adapter import OrderRequest
    adapter = Mock()
    adapter.place_order.return_value = SimpleNamespace(accepted=True, message="", order_id="9")
    confirm = Mock(return_value=SimpleNamespace(filled_qty=1900, avg_price=10.05, is_terminal=True, status_code=56, raw={}))
    with patch_daemon("now_beijing", return_value=at(9, 30)), patch.object(buy, "_qmt_get", return_value=adapter), \
         patch.object(buy, "_confirm_fill", confirm), patch.object(buy, "_try_cancel_order"), \
         patch.object(buy, "_pov_log_slice"):
        buy._pov_submit_buy_slice(dict(ACE_LADDER_ITEM, remain_amt=20_000.0), {}, "20261218", Mock(), 100, 0.0,
                                  OrderRequest, 1900, 10.0, "300001.SZ", "模拟", 10.20, 20_000.0, 0, 1.8e6, 10.0,
                                  20_000.0, "09:35:10", source_key="BUY_POV|20261218|300001.SZ|1|LADDER1",
                                  ladder_step=ladder_step)
    assert confirm.call_args_list[0].kwargs["timeout_sec"] == expected
