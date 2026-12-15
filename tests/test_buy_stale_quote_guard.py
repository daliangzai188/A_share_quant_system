"""买入的行情过时兜底（2026-12-11起，用户要求：行情落后时买入要有真正的兜底，不能只推送）。

12-07~12-10 QMT行情线路连续几天落后。卖出已在14:55行情过时时改走收盘集合竞价（12-09起），买入原来不看行情时间：
ACE/M/L开盘补仓、E延迟开仓、D接力和D盘中监控都直接按实时价挂单或判断。现在按实时价挂买单前先看行情时间，
连续竞价时段内超过30秒没更新就不按旧价挂单，等行情恢复再补（补仓仍到10:30收口，E仍到13:30截止）；
D盘中监控看本轮全市场最新的一只，也过时就本轮不判断买入。当天每个(路径, 股票)第一次推送，收口推送写跳过了几次。
"""
from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tests.daemon_testing import patch_daemon
from src import quote_freshness as qf
from src.market_rules import continuous_buy_ceiling
from src.daemon import buy, buy_l, buy_m, common, strategy_d
from scripts import monitor_strategy_d_intraday as d_monitor
from scripts.monitor_strategy_d_intraday import DOrderCapacity, StockState, StrategyDMonitor
from tests.d_monitor_testing import patch_d_monitor

BJ = ZoneInfo("Asia/Shanghai")
DAY = datetime.date(2026, 12, 11)
PAUSE_TITLE = "⏸️ 行情过时，暂停买入"


def at(h: int, m: int, s: int = 0) -> datetime.datetime:
    return datetime.datetime(2026, 12, 11, h, m, s, tzinfo=BJ)


def ms(h: int, m: int, s: int = 0) -> int:
    return int(at(h, m, s).timestamp() * 1000)


def quote(tick: int | None, **fields) -> SimpleNamespace:
    return SimpleNamespace(raw={"time": tick} if tick else {}, **fields)


@pytest.fixture(autouse=True)
def _fresh_push_state():
    common._ONCE_PER_STATE.clear()
    common._ONCE_PER_ATTEMPT.clear()
    yield
    common._ONCE_PER_STATE.clear()
    common._ONCE_PER_ATTEMPT.clear()


def _pauses(notify: Mock) -> list[str]:
    return [c.args[2] for c in notify.call_args_list if c.args[1] == PAUSE_TITLE]


# ---------- 判断函数 ----------

@pytest.mark.parametrize("now, tick, detail", [
    (at(10, 0), ms(9, 59, 15), "行情45秒没更新"),
    (at(10, 0), ms(9, 59, 30), None),
    (at(10, 0), ms(9, 59, 45), None),
    (at(9, 30, 10), ms(9, 25), "行情时间未落在所需的交易阶段"),
    (at(9, 30, 10), ms(9, 30, 5), None),
    (at(9, 30, 10), ms(14, 55) - 86_400_000, "行情不是当日"),
    (at(9, 30, 45), ms(9, 25), "行情时间未落在所需的交易阶段"),
    (at(13, 0, 20), ms(11, 30), "行情时间未落在所需的交易阶段"),
    (at(13, 1), ms(11, 30), "行情时间未落在所需的交易阶段"),
    (at(9, 26), ms(9, 25), "当前不在连续竞价时段"),
    (at(11, 45), ms(11, 30), "当前不在连续竞价时段"),
    (at(14, 58), ms(14, 57), "当前不在连续竞价时段"),
    (at(15, 30), ms(15, 0), "当前不在连续竞价时段"),
    (at(10, 0), None, "行情缺少有效时间戳"),
    (at(10, 0), ms(10, 1), "行情时间晚于当前时间"),
])
def test_buy_quote_block(now, tick, detail):
    block = qf.buy_quote_block(quote(tick), now)
    assert (block.detail if block is not None else None) == detail


def test_timetag_text_and_missing_raw():
    assert qf.quote_timestamp(SimpleNamespace(raw={"timetag": "20261211 09:59:00"})) == at(9, 59)
    assert qf.quote_timestamp(quote(ms(9, 59) // 1000)) == at(9, 59)
    assert qf.quote_timestamp(quote(float("inf"))) is None
    assert qf.buy_quote_block(SimpleNamespace(last_price=10.0), at(10, 0)) is not None
    assert qf.buy_quote_block(None, at(10, 0)) is not None
    assert qf.buy_quote_block(quote(ms(9, 59, 59)), at(10, 0).astimezone(datetime.timezone.utc)) is None


def test_market_uses_the_freshest_valid_quote():
    now = at(14, 10)
    assert qf.market_quote_block([quote(ms(14, 8)), quote(ms(14, 9)), quote(ms(14, 11))], now).age == 60.0
    # 有一只是新的就说明线路在走（另一只只是封板不动）
    assert qf.market_quote_block([quote(ms(14, 8)), quote(ms(14, 9, 58))], now) is None
    assert qf.market_quote_block([], now) is not None
    assert qf.market_quote_block([quote(None), quote(ms(14, 10, 1))], now) is not None
    assert qf.market_quote_block([quote(ms(11, 30))], at(13, 0, 10)) is not None


# ---------- ACE开盘补仓 ----------

ACE_ITEM = dict(ts_code="002173.SZ", name="创新医疗", strategy_leg="C", signal_date="20261210",
                target_actual_amount=19741.0, min_acceptable_amount=19143.0, hard_cap_amount=22209.0,
                equity_snapshot=98705.0, exit_n=3, filled_qty=0, cost_amt=0.0, slice_no=1, prev_cum_amount=3.0e7)


def _ace_slice(
    item: dict,
    tick: int | None,
    *,
    submit: Mock | None = None,
    now: datetime.datetime = at(10, 0),
    snapshot=None,
    actual=0.0,
    account=None,
) -> tuple[Mock, Mock, Mock]:
    adapter = Mock()
    adapter.query_account.return_value = account or SimpleNamespace(total_asset=98705.0, available_cash=79000.0)
    adapter.query_positions.return_value = []
    adapter.get_full_tick.return_value = {item["ts_code"]: snapshot or quote(
        tick, last_price=14.70, open_price=14.66, upper_limit=15.84, amount=5.0e7)}
    with patch_daemon("now_beijing", return_value=now), patch_daemon("today_beijing", return_value=DAY), \
         patch_daemon("_notify", return_value=True) as notify, \
         patch.object(buy, "_has_pending_buy_for_code", return_value=False), \
         patch.object(buy, "_qmt_get", return_value=adapter), \
         patch.object(buy, "_confirmed_entry_actual_amount", return_value=actual), \
         patch.object(buy, "_pov_submit_buy_slice", submit or Mock()), \
         patch.object(buy, "_pov_log_slice") as slice_log:
        buy._pov_execute_slice(item, {}, 0.10, 0.18, 0.02, "20261211", Mock(),
                               cash_buffer=1000.0, max_position_pct=0.85, lot_size=100)
    return adapter, notify, slice_log


@pytest.mark.parametrize("asks,bids,last,expected", [
    ([20.56], [20.54], 20.55, 20.56),  # 示意盘口，不能把开盘追价上限21.93当成当前有效限价
    ([0], [20.53], 20.55, 20.53),
    ([], [], 20.55, 20.55),
    ([21.51], [21.50], 21.50, 21.93),  # 原上限本来就有效，不改
    ([21.94], [21.92], 21.94, None),    # 超开盘价+2%不追
])
def test_ace_pov_falling_market_valid_limit(asks, bids, last, expected):
    item = dict(ACE_ITEM, ts_code="300977.SZ", name="深圳瑞捷", strategy_leg="A",
                target_actual_amount=147833.334, hard_cap_amount=152313.132, slice_no=0, sig_amt=1e8)
    tick = ms(9, 35, 8)
    snapshot = quote(tick, last_price=last, open_price=21.50, upper_limit=25.18, lower_limit=16.78,
                     ask_prices=asks, bid_prices=bids, amount=5e7)
    submit = Mock(return_value=(True, None))
    account = SimpleNamespace(total_asset=179191.92, available_cash=50180)
    _ace_slice(item, tick, now=at(9, 35, 10), submit=submit, snapshot=snapshot, actual=129000, account=account)
    if expected is None:
        submit.assert_not_called()
        return
    submit.assert_called_once()
    args = submit.call_args.args
    assert args[11] == expected
    assert 0 < args[7] * args[11] <= 18833.334
    assert args[7] % 100 == 0


@pytest.mark.parametrize("ask,lower,upper", [
    (16.78, 16.78, 25.18),  # 买一20.54高于卖一，异常帧
    (0.01, 0.0, 25.18), (20.56, 16.78, 0.0),
    (0.01, 16.78, 25.18), (25.19, 16.78, 25.18), (20.55, 21.94, 25.18),
    (20.55, 25.18, 16.78), (float("nan"), 16.78, 25.18), (-2.0, 16.78, 25.18),
    (20.55, float("nan"), 25.18), (20.55, 16.78, float("inf")),
])
def test_ace_pov_rejects_invalid_book(ask, lower, upper):
    item = dict(ACE_ITEM, ts_code="300977.SZ", strategy_leg="A")
    tick = ms(9, 35, 8)
    snapshot = quote(tick, last_price=20.55, open_price=21.50, upper_limit=upper, lower_limit=lower,
                     ask_prices=[ask], bid_prices=[20.54], amount=5e7)
    submit = Mock(return_value=(True, None))
    _ace_slice(item, tick, now=at(9, 35, 10), submit=submit, snapshot=snapshot)
    submit.assert_not_called()


@pytest.mark.parametrize("asset,cash,expected", [(160000, 50180, 300), (179191.92, 6200, 200)])
def test_ace_pov_after_repricing_preserves_live_asset_and_cash_caps(asset, cash, expected):
    item = dict(ACE_ITEM, ts_code="300977.SZ", strategy_leg="A", target_actual_amount=147833.334,
                hard_cap_amount=152313.132, slice_no=0, sig_amt=1e8)
    tick = ms(9, 35, 8)
    snapshot = quote(tick, last_price=20.55, open_price=21.50, upper_limit=25.18, lower_limit=16.78,
                     ask_prices=[20.56], bid_prices=[20.54], amount=5e7)
    submit = Mock(return_value=(True, None))
    account = SimpleNamespace(total_asset=asset, available_cash=cash)
    _ace_slice(item, tick, now=at(9, 35, 10), submit=submit, snapshot=snapshot, actual=129000, account=account)
    args = submit.call_args.args
    assert args[7] == expected and args[11] == 20.56
    assert args[7] * args[11] <= min(cash - 1000, asset * 0.85 - 129000, 18833.334)


def test_ace_pov_never_submits_with_suspended_or_inconsistent_open():
    tick = ms(9, 35, 8)
    for suspended, opening in ((True, 21.50), (False, 16.00), (False, float('nan'))):
        snapshot = quote(tick, last_price=20.55, open_price=opening, upper_limit=25.18, lower_limit=16.78,
                         ask_prices=[20.56], bid_prices=[20.54], amount=5e7, suspended=suspended)
        submit = Mock(return_value=(True, None))
        _ace_slice(dict(ACE_ITEM, ts_code="300977.SZ"), tick, now=at(9, 35, 10),
                   submit=submit, snapshot=snapshot)
        submit.assert_not_called()


def test_timestamp_conflict_logs_both_without_bypassing_stale_guard():
    from src.daemon import qmt
    item = dict(ACE_ITEM, slice_no=0)
    tick = ms(9, 25, 0)
    snapshot = quote(tick, last_price=21.5, open_price=21.5)
    snapshot.raw.update(timetag="20261211 09:30:09", private_data="DO_NOT_LOG")
    submit = Mock()
    with patch.object(qmt, "logger") as log:
        _, notify, _ = _ace_slice(item, tick, now=at(9, 30, 10), submit=submit, snapshot=snapshot)
    submit.assert_not_called()
    assert item["slice_no"] == 0 and len(_pauses(notify)) == 1
    rows = str(log.return_value.info.call_args_list)
    assert "20261211 09:25:00.000" in rows and "20261211 09:30:09.000" in rows
    assert "DO_NOT_LOG" not in rows and "timetag" not in _pauses(notify)[0]


def test_ace_first_slice_reports_actual_auction_time_and_keeps_first_budget():
    item = dict(ACE_ITEM, slice_no=0)
    submit = Mock()
    _adapter, notify, _log = _ace_slice(item, ms(9, 25, 2), now=at(9, 30, 10), submit=submit)
    submit.assert_not_called()
    assert item["slice_no"] == 0 and item["stale_worst"] == 308.0
    body = _pauses(notify)[0]
    assert "行情09:25:02，检查09:30:10，落后308.0秒" in body
    assert "按首片规则复查" in body


@pytest.mark.parametrize("code,base,expected", [
    ("300977.SZ", 20.75, 21.17), ("600001.SH", 20.85, 21.27),
    ("300977.SZ", 20.56, 20.97), ("002173.SZ", 2.0, 2.10),
    ("600001.SH", 2.0, 2.10), ("688001.SH", 2.0, 2.04),
    ("920222.BJ", 20.55, 21.57), ("300977.SZ", 0, 0),
    ("300977.SZ", float("nan"), 0),
])
def test_buy_ceiling_inside_exchange_limit(code, base, expected):
    assert continuous_buy_ceiling(code, base) == expected


def test_ace_pov_skips_stale_slice_and_catches_up_later():
    item = dict(ACE_ITEM)
    for _ in range(2):
        adapter, notify, slice_log = _ace_slice(item, ms(9, 59, 15))
        adapter.place_order.assert_not_called()
        notes = [c.args[0]["note"] for c in slice_log.call_args_list]
        assert notes == ["行情45秒没更新,不按旧价挂单,本片跳过"]
    # 不计片数、不动成交额基线：行情恢复后下一片按这段时间的真实成交额补回
    assert item["slice_no"] == 1 and item["prev_cum_amount"] == 3.0e7
    assert item["stale_skips"] == 2 and item["stale_worst"] == 45.0
    submit = Mock()
    _adapter, notify, _log = _ace_slice(item, ms(9, 59, 58), submit=submit)
    submit.assert_called_once()
    assert item["slice_no"] == 2 and item["prev_cum_amount"] == 5.0e7
    assert _pauses(notify) == []


def test_ace_pause_is_pushed_once_per_day_per_stock():
    item = dict(ACE_ITEM)
    pushes = []
    for _ in range(3):
        _adapter, notify, _log = _ace_slice(item, ms(9, 59, 15))
        pushes += _pauses(notify)
    assert len(pushes) == 1
    assert pushes[0].startswith("ACE开盘补仓 002173.SZ 创新医疗：QMT行情45秒没更新，不按旧价挂买单；"
                                "行情恢复后下一片按累计成交额补回，仍到10:30收口。")


@pytest.mark.parametrize("tick", [None, ms(14, 55) - 86_400_000])
def test_ace_first_slice_never_places_from_missing_or_yesterday_timestamp(tick):
    item = dict(ACE_ITEM, slice_no=0)
    submit = Mock()
    _ace_slice(item, tick, now=at(9, 30, 10), submit=submit)
    submit.assert_not_called()
    assert item["slice_no"] == 0 and item["prev_cum_amount"] == ACE_ITEM["prev_cum_amount"]
    assert item["stale_skips"] == 1


def test_ace_close_push_says_how_many_slices_were_skipped():
    item = {**ACE_ITEM, "stale_skips": 2, "stale_worst": 95.0}
    with patch.object(buy, "_today_local_entry_cost", return_value=0.0), \
         patch.object(buy, "_track_execution"), patch.object(buy, "_record_live_buy"), \
         patch.object(buy, "now_beijing", return_value=at(10, 30)), \
         patch.object(buy, "_notify", return_value=False) as notify:
        buy._pov_finalize_item(item, Mock(), "10:30收口")
    bodies = " ".join(c.args[2] for c in notify.call_args_list)
    assert "10:30收口；其中2次因行情过时（最长95秒没更新）没挂单" in bodies
    assert item["done_reason"] == "10:30收口"


# ---------- M ----------

def _m_round(item: dict, quotes: dict, now: datetime.datetime = at(9, 40), **patches) -> tuple[Mock, Mock]:
    adapter = Mock()
    adapter.get_full_tick.side_effect = lambda codes: {c: quotes[c] for c in codes if c in quotes}
    with patch_daemon("now_beijing", return_value=now), patch_daemon("today_beijing", return_value=DAY), \
         patch_daemon("_notify", return_value=True) as notify, \
         patch.object(buy_m, "_qmt_get", return_value=adapter), \
         patch.object(buy_m, "_m_signal_for_today", return_value=None):
        with patch.multiple(buy_m, **patches) if patches else patch.object(buy_m, "M_STALE_RESUME", buy_m.M_STALE_RESUME):
            buy_m._m_pov_round({"items": [item]}, {}, {"live_trade": {}}, "20261211")
    return adapter, notify


def test_m_pov_skips_stale_quote():
    item = {"stage": "pov", "ts_code": "301288.SZ", "name": "清研环境", "target_amount": 1.0e5,
            "auction_cost": 0.0, "cost_amt": 0.0, "last_market_amount": 1.0e7, "open_price": 20.0}
    adapter, notify = _m_round(item, {"301288.SZ": quote(ms(9, 39), last_price=20.1, open_price=20.0,
                                                          upper_limit=24.0, amount=2.0e7)})
    adapter.place_order.assert_not_called()
    assert item["last_market_amount"] == 1.0e7 and item["stale_skips"] == 1
    assert len(_pauses(notify)) == 1 and "M开盘补仓 301288.SZ 清研环境" in _pauses(notify)[0]


def _m_select_patches(quotes: dict) -> dict:
    account = SimpleNamespace(total_asset=1.0e6, available_cash=5.0e5)
    extras = {"on": False, "kwargs": {}, "codes": set(), "l_unfilled": 0.0}
    return dict(
        _m_sizing_snapshot=Mock(return_value=(account, [], quotes, extras)),
        _m_ace_context=Mock(return_value={"active": False, "codes": set(), "ace_value": 0.0, "reserve": 0.0, "frozen": 0.0}),
        m_budget=Mock(return_value={"amount": 1.0e5}),
        st_open_forbidden=Mock(return_value=False),
        _m_register_plan=Mock(),
        _m_exit_date=Mock(return_value="20261214"),
    )


def test_m_does_not_judge_open_limit_up_with_stale_quotes():
    item = {"stage": "select", "signal": {"signal_date": "20261210",
                                          "candidates": [{"ts_code": "300001.SZ"}, {"ts_code": "300002.SZ"}]}}
    stale = {"300001.SZ": quote(ms(9, 39)), "300002.SZ": quote(ms(9, 39, 10))}
    _m_round(item, stale, **_m_select_patches(stale))
    assert item["stage"] == "select" and not item.get("done") and item["stale_skips"] == 1


def test_m_does_not_use_another_candidate_to_certify_first_open():
    item = {"stage": "select", "signal": {"signal_date": "20261210",
                                          "candidates": [{"ts_code": "300001.SZ", "rank": 1},
                                                         {"ts_code": "300002.SZ", "rank": 2}]}}
    quotes = {"300001.SZ": quote(ms(9, 39), last_price=20, open_price=20, upper_limit=24),
              "300002.SZ": quote(ms(9, 39, 58), last_price=21, open_price=21, upper_limit=24)}
    submit = Mock()
    with patch.object(buy_m, "_m_submit_buy", submit):
        _m_round(item, quotes, **_m_select_patches(quotes))
        assert item["stage"] == "select" and not item.get("done") and "open_price" not in item
        quotes["300001.SZ"] = quote(ms(9, 39, 58), last_price=20.10, open_price=19.50,
                                    upper_limit=24, amount=3.0e7)
        _m_round(item, quotes, **_m_select_patches(quotes))
    assert item["stage"] == "pov" and item["ts_code"] == "300001.SZ"
    assert item["open_price"] == 19.50
    submit.assert_not_called()


def test_m_rechecks_open_when_resuming_previously_saved_pov_item():
    item = {"stage": "pov", "ts_code": "300001.SZ", "name": "模拟", "open_price": 20.0,
            "target_amount": 1.0e5, "last_market_amount": 1.0e7}
    quotes = {"300001.SZ": quote(ms(9, 39, 58), last_price=20.10, open_price=19.50,
                                upper_limit=24, amount=3.0e7)}
    submit = Mock()
    with patch.object(buy_m, "_m_submit_buy", submit):
        _m_round(item, quotes)
    assert item["open_price"] == 19.50
    submit.assert_not_called()


def test_m_close_push_says_how_many_slices_were_skipped():
    item = {"ts_code": "301288.SZ", "name": "清研环境", "filled_qty": 0, "cost_amt": 0.0, "auction_cost": 0.0,
            "stale_skips": 3, "stale_worst": 120.0}
    with patch.object(buy_m, "_notify") as notify:
        buy_m._m_pov_finalize({"items": [item]}, "10:30收口")
    assert notify.call_args.args[2] == "M今日未成交：10:30收口；其中3次因行情过时（最长120秒没更新）没挂单。"


# ---------- L ----------

def _l_round(item: dict, quotes: dict, now: datetime.datetime = at(9, 45), **patches) -> tuple[Mock, Mock]:
    adapter = Mock()
    adapter.query_account.return_value = SimpleNamespace(total_asset=1.0e6, available_cash=5.0e5)
    adapter.query_positions.return_value = []
    adapter.get_full_tick.side_effect = lambda codes: {c: quotes[c] for c in codes if c in quotes}
    with patch_daemon("now_beijing", return_value=now), patch_daemon("today_beijing", return_value=DAY), \
         patch_daemon("_notify", return_value=True) as notify, \
         patch.object(buy_l, "_qmt_get", return_value=adapter), \
         patch.multiple(buy_l, **patches) if patches else patch.object(buy_l, "L_STALE_RESUME", buy_l.L_STALE_RESUME):
        buy_l._l_pov_round({"items": [item]}, {}, {"live_trade": {}}, "20261211")
    return adapter, notify


def test_l_pov_skips_stale_quote_and_close_summary_lists_it():
    item = {"stage": "pov", "ts_code": "688203.SH", "name": "海正生材", "target_amount": 1.0e5, "auction_cost": 0.0,
            "cost_amt": 0.0, "last_market_amount": 1.0e7, "open_price": 10.0, "open_checked": True}
    adapter, notify = _l_round(item, {"688203.SH": quote(ms(9, 44), last_price=10.1, open_price=10.0,
                                                          upper_limit=12.0, amount=2.0e7)})
    adapter.place_order.assert_not_called()
    assert item["last_market_amount"] == 1.0e7
    assert [x["result"] for x in item["slices"]] == ["stale_quote"]
    assert len(_pauses(notify)) == 1 and "L开盘补仓 688203.SH 海正生材" in _pauses(notify)[0]
    text = buy_l._l_fill_summary(item, "10:30收口")
    assert "09:45行情过时（超过30秒没更新），不按旧价挂单" in text


def test_l_does_not_judge_open_limit_up_with_stale_quote():
    item = {"stage": "select", "signal": {"ts_code": "688203.SH", "name": "海正生材", "signal_date": "20261210"}}
    check = Mock(return_value=(None, "开盘涨停"))
    _l_round(item, {"688203.SH": quote(ms(9, 44))},
             loss_streak_multiplier_for=Mock(return_value=1.0), _l_context=Mock(return_value={"avoid": set()}),
             _l_budget=Mock(return_value={"amount": 1.0e5}), _l_check=check)
    check.assert_not_called()
    assert item["stage"] == "select" and not item.get("done")


@pytest.mark.parametrize("run_round", [_m_round, _l_round])
def test_first_opening_pov_does_not_trade_from_the_0925_auction_tick(run_round):
    item = {"stage": "pov", "ts_code": "300001.SZ", "name": "模拟", "target_amount": 100_000.0,
            "auction_filled_qty": 400, "auction_open_price": 10.0, "auction_cost": 4000.0,
            "last_market_amount": 50_000.0}
    quotes = {"300001.SZ": quote(ms(9, 25), last_price=10.0, open_price=10.0, upper_limit=12.0, amount=2.0e7)}
    adapter, _ = run_round(item, quotes, now=at(9, 30, 10))
    adapter.place_order.assert_not_called()
    assert item["last_market_amount"] == 50_000.0
    assert item["stale_skips"] == 1 and not item.get("done")


@pytest.mark.parametrize("tick, expected_done", [
    (None, False),
    (ms(14, 55) - 86_400_000, False),
    (ms(9, 24, 59), False),
    (ms(9, 25), True),
])
def test_l_checks_only_confirmed_auction_open_at_0926(tick, expected_done):
    item = {"ts_code": "688203.SH", "name": "海正生材"}
    market_quote = quote(tick, last_price=12.0, open_price=12.0, upper_limit=12.0)
    adapter = Mock()
    adapter.get_full_tick.return_value = {"688203.SH": market_quote}
    with patch_daemon("now_beijing", return_value=at(9, 26)), patch.object(buy_l, "_qmt_get", return_value=adapter):
        buy_l._l_check_auction_open(item, {})
    assert bool(item.get("done")) is expected_done
    assert bool(item.get("open_checked")) is expected_done


# ---------- E延迟开仓 ----------

def test_e_delayed_loop_waits_for_fresh_quotes_instead_of_giving_up():
    decisions = pd.DataFrame([{"action": "ALLOW_E_BUY", "ts_code": "600000.SH", "name": "浦发银行",
                               "quantity": 1000, "signal_date": "20261210", "strategy_leg": "E"}])
    adapter = Mock()
    adapter.get_full_tick.return_value = {"600000.SH": quote(ms(9, 59))}
    loop_times = iter([at(10, 0), at(13, 31)])
    price_ok, resolved = Mock(return_value=False), Mock()
    with patch_daemon("now_beijing", return_value=at(10, 0)), patch_daemon("today_beijing", return_value=DAY), \
         patch_daemon("_notify", return_value=True) as notify, \
         patch.object(buy, "now_beijing", side_effect=lambda: next(loop_times)), \
         patch.object(buy.time, "sleep"), \
         patch.object(buy, "_qmt_get", return_value=adapter), \
         patch.object(buy, "load_json_config", return_value={"broker_adapter_enabled": True, "qmt_enabled": True}), \
         patch.object(buy, "_get_e_buy_ts_codes", return_value=["600000.SH"]), \
         patch.object(buy, "has_position_bought_today", return_value=False), \
         patch.object(buy, "market_is_open", return_value=True), \
         patch.object(buy, "_e_open_price_ok", price_ok), \
         patch.object(buy, "_mark_e_retry_resolved", resolved):
        buy._e_delayed_buy_loop(None, decisions)
    # 行情过时那一轮不查价格（查价格不通过会当成涨幅超限、当天放弃E），等到13:30截止才结束
    price_ok.assert_not_called()
    resolved.assert_called_once()
    assert "13:30" in resolved.call_args.args[0]
    assert len(_pauses(notify)) == 1 and "E延迟开仓 600000.SH 浦发银行" in _pauses(notify)[0]


def test_e_fresh_quotes_returns_the_snapshot_that_was_checked():
    adapter = Mock()
    with patch_daemon("now_beijing", return_value=at(10, 0)), patch_daemon("today_beijing", return_value=DAY), \
         patch_daemon("_notify", return_value=True), patch.object(buy, "_qmt_get", return_value=adapter):
        fresh = {"600000.SH": quote(ms(9, 59, 50), last_price=10.15, open_price=10.0)}
        adapter.get_full_tick.return_value = fresh
        assert buy._e_fresh_quotes(["600000.SH"], {}, {}) is fresh
        assert buy._e_open_price_ok("600000.SH", fresh["600000.SH"]) is True
        adapter.get_full_tick.return_value = {"600000.SH": quote(ms(9, 59))}
        assert buy._e_fresh_quotes(["600000.SH"], {}, {}) is None
        adapter.get_full_tick.side_effect = RuntimeError("行情未返回")
        assert buy._e_fresh_quotes(["600000.SH"], {}, {}) is None


def test_e_fresh_but_unusable_open_is_not_a_terminal_chase_rejection():
    assert buy._e_open_price_ok("600000.SH", quote(ms(9, 59, 50), last_price=10.15)) is None
    assert buy._e_open_price_ok("600000.SH", quote(ms(9, 59, 50), last_price=10.5, open_price=10.0)) is False


@pytest.mark.parametrize("last, expected_price", [(10.15, 10.20), (10.25, None)])
def test_e_delayed_submit_checks_the_new_snapshot_and_caps_the_limit(last, expected_price):
    from src.portfolio_ace_m import GATE_FULL

    adapter = Mock()
    adapter.query_account.return_value = SimpleNamespace(total_asset=100_000, available_cash=100_000)
    adapter.query_positions.return_value = []
    adapter.get_full_tick.return_value = {
        "600000.SH": quote(ms(9, 59, 58), last_price=last, open_price=10.0,
                           ask_prices=[10.31, 10.32, 10.33, 10.34, 10.35])
    }
    adapter.place_order.return_value = SimpleNamespace(accepted=False, message="模拟停止")
    with patch_daemon("now_beijing", return_value=at(10, 0)), patch_daemon("today_beijing", return_value=DAY), \
         patch("src.live_order_gateway.LiveOrderGateway", autospec=True), \
         patch.object(buy, "_qmt_get", return_value=adapter), \
         patch.object(buy, "st_open_forbidden", return_value=False), \
         patch.object(buy, "_ace_gate_mode_for", return_value=GATE_FULL), \
         patch.object(buy, "loss_streak_multiplier_for", return_value=1.0):
        buy._e_place_order_direct("600000.SH", "浦发银行", 1000, "20261210", "E", 1, {"live_trade": {}}, {}, "")
    if expected_price is None:
        adapter.place_order.assert_not_called()
    else:
        adapter.place_order.assert_called_once()
        request = adapter.place_order.call_args.args[0]
        assert request.price == expected_price
        assert request.submit_deadline == "13:30:00"


@pytest.mark.parametrize("tick, expected_source, expected_cap", [
    (ms(14, 55) - 86_400_000, "fallback", 5_000),
    (None, "fallback", 5_000),
    (ms(9, 23), "fallback", 5_000),
    (ms(9, 24), "auction", 15_000),
])
def test_e_auction_sizes_only_from_current_indicative_data(tick, expected_source, expected_cap):
    market_quote = quote(tick, amount=150_000, volume=1_500, last_price=10.0, upper_limit=11.0)
    adapter = Mock()
    adapter.get_full_tick.return_value = {"600000.SH": market_quote}
    row = {"ts_code": "600000.SH", "name": "浦发银行", "round_lot_shares": 2000,
           "reference_price": 10.0, "live_hard_cap_amount": 22_000,
           "signal_date": "20261210", "planned_exit_date": "20261214"}
    capacity = []
    with patch_daemon("now_beijing", return_value=at(9, 24, 10)), \
         patch.object(buy, "_qmt_get", return_value=adapter), \
         patch.object(buy, "_premarket_buy_price", return_value=(11.0, "涨停价")) as order_price, \
         patch.object(buy, "_track_execution"), \
         patch.object(buy, "st_open_forbidden", return_value=False), \
         patch.object(buy, "_e_auction_submit") as submit:
        buy._e_auction_buy_one({}, "20261211", False, False, None, row, 5_000,
                               capacity, Mock(), [], 0.10, [], [])
    assert capacity[0]["source"] == expected_source and capacity[0]["cap"] == expected_cap
    assert order_price.call_args.args[0] is (market_quote if expected_source == "auction" else None)
    submit.assert_called_once()


# ---------- D接力 ----------

@pytest.mark.parametrize("d_tick, next_tick", [(ms(9, 59, 58), ms(9, 59)), (ms(9, 59), ms(9, 59, 58))])
def test_d_relay_skips_pair_slice_when_either_side_is_stale(d_tick, next_tick):
    state = {"status": "ACTIVE", "account_fingerprint": "fp",
             "d": {"ts_code": "300050.SZ", "name": "世纪鼎利", "remaining_shares": 1000},
             "candidate": {"ts_code": "300741.SZ", "name": "华宝股份"}}
    adapter = Mock()
    adapter.get_full_tick.return_value = {"300050.SZ": quote(d_tick, last_price=5.3),
                                          "300741.SZ": quote(next_tick, last_price=20.3)}
    budget = Mock()
    with patch_daemon("now_beijing", return_value=at(10, 0)), patch_daemon("today_beijing", return_value=DAY), \
         patch_daemon("_notify", return_value=True), \
         patch.object(strategy_d, "_exit_account_fingerprint", return_value="fp"), \
         patch.object(strategy_d, "_d_relay_reconcile_pending_sell", return_value=True), \
         patch.object(strategy_d, "_d_relay_reconcile_pending_buy", return_value=True), \
         patch.object(strategy_d, "_d_relay_pair_save_state"), \
         patch.object(strategy_d, "load_json_config", return_value={"live_trade": {}}), \
         patch.object(strategy_d, "_qmt_get", return_value=adapter), \
         patch.object(strategy_d, "_d_relay_flow_budget", budget), \
         patch.object(strategy_d, "_d_relay_pair_log") as pair_log:
        strategy_d._d_relay_execute_pair_slice(state, {})
    budget.assert_not_called()
    adapter.place_order.assert_not_called()
    assert pair_log.call_args.kwargs == {"event": "本片跳过", "note": "行情60秒没更新，不按旧价接力"}
    assert state["stale_skips"] == 1


def test_d_relay_checks_the_quote_used_after_selling():
    state = {"candidate": {"ts_code": "300741.SZ", "name": "华宝股份"}}
    with patch_daemon("now_beijing", return_value=at(10, 0)), patch_daemon("today_beijing", return_value=DAY), \
         patch_daemon("_notify", return_value=True), \
         patch.object(strategy_d, "_d_relay_pair_log") as log, \
         patch.object(strategy_d, "calculate_relay_buy_quantity") as sizing:
        result = strategy_d._d_relay_submit_buy(
            state, {}, account=Mock(), quote=quote(ms(9, 59), last_price=20, open_price=20, upper_limit=24),
            flow_budget=10_000, chase_cap=.02, cash_buffer=1000, lot_size=100,
        )
    assert not result
    sizing.assert_not_called()
    assert log.call_args.kwargs == {"event": "买入等待", "note": "行情60秒没更新"}


# ---------- D盘中监控 ----------

def _bare_monitor() -> StrategyDMonitor:
    mon = StrategyDMonitor.__new__(StrategyDMonitor)
    mon.logger = Mock()
    mon.order_placed = False
    mon.live_order = True
    mon.quote_block = None
    mon._quote_session_active = True
    mon._order_quotes = {}
    mon._quote_stale_notified = False
    return mon


def test_d_monitor_does_not_fire_while_market_quotes_are_stale():
    mon = _bare_monitor()
    mon.quote_block = qf.QuoteBlock("全市场最新的行情也60秒没更新", 60.0)
    with patch.object(StrategyDMonitor, "_entry_alignment_allows_new_buy") as alignment, \
         patch.object(StrategyDMonitor, "_entry_gate_allows_buy") as gate:
        mon._check_and_fire()
    alignment.assert_not_called()
    gate.assert_not_called()


def test_d_monitor_tracks_line_lag_and_pushes_once():
    mon = _bare_monitor()
    with patch.object(d_monitor, "now_beijing", return_value=at(14, 10)), patch.object(d_monitor, "notify") as notify:
        mon._update_quote_freshness([quote(ms(14, 9)), quote(ms(14, 8))])
        assert mon.quote_block.age == 60.0
        mon._update_quote_freshness([quote(ms(14, 9))])
        mon._update_quote_freshness([quote(ms(14, 9, 58)), quote(ms(14, 8))])
        assert mon.quote_block is None
        mon._update_quote_freshness([quote(ms(14, 9))])
    assert notify.call_count == 1
    assert notify.call_args.args[1] == "⏸️ 行情过时，D暂停开仓判断"
    warnings = [c.args[0] for c in mon.logger.warning.call_args_list]
    assert sum("已恢复" in w for w in warnings) == 1


def test_d_monitor_pauses_at_lunch_without_a_line_failure_notification():
    mon = _bare_monitor()
    with patch.object(d_monitor, "now_beijing", return_value=at(12, 0)), patch.object(d_monitor, "notify") as notify, \
         patch.object(StrategyDMonitor, "_entry_alignment_allows_new_buy") as alignment:
        mon._update_quote_freshness([quote(ms(11, 30))])
        mon._check_and_fire()
    alignment.assert_not_called()
    notify.assert_not_called()


@pytest.mark.parametrize("tick", [None, ms(14, 8), ms(14, 10, 1)])
def test_d_checks_the_selected_stocks_quote_even_with_a_healthy_market(tick):
    mon = _bare_monitor()
    mon.broker = Mock()
    mon.session_orders = []
    mon.order_placed = True
    mon.order_locked_ts_code = "300001.SZ"
    st = StockState(ts_code="300001.SZ", upper_limit=10.0, last_price=10.0, buy_signaled=True)
    mon._order_quotes = {st.ts_code: quote(tick), "300002.SZ": quote(ms(14, 9, 59))}
    mon._resolve_order_capacity = Mock(return_value=DOrderCapacity(100_000.0, 100_000.0, 82_500.0, 8_200, 82_000.0))
    mon._refresh_fill_gate = Mock(return_value=(True, "通过"))
    record = {}
    with patch_d_monitor("now_beijing", return_value=at(14, 10)), \
         patch_d_monitor("check_strategy_position_occupied", return_value=(False, "")), \
         patch.object(StrategyDMonitor, "_entry_alignment_allows_new_buy", return_value=True):
        mon._update_quote_freshness(mon._order_quotes.values())
        assert mon.quote_block is None
        assert not mon._place_d_order(st, record)
    mon.broker.place_order.assert_not_called()
    assert record["order_status"] == "SKIPPED_UNVERIFIED_QUOTE"
    assert not st.buy_signaled and not mon.order_placed
