"""按 12-23 的跨秒样例回放。仅模拟时钟、券商快照和委托，禁止连接真实账户。"""
import datetime as dt
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.daemon import buy, buy_l, buy_m, close, qmt, quote_watch, sell, sell_pov
from src.utils.time_utils import BEIJING_TZ
from tests.daemon_testing import patch_daemon

L, A = "688137.SH", "301268.SZ"
TODAY = dt.date(2026, 12, 23)


def at(t):
    return dt.datetime.combine(TODAY, dt.time.fromisoformat(t), BEIJING_TZ)


def tick(when, price=10.0, **extra):
    return SimpleNamespace(raw={"time": round(when.timestamp() * 1000)} if when else {},
                           bid_prices=[price], ask_prices=[price + .01], last_price=price,
                           open_price=10., upper_limit=12., lower_limit=8., amount=5e7, **extra)


@pytest.fixture
def run():
    ctx = SimpleNamespace(now=at("09:42:23.916249"), broker=Mock(), pauses=[], sent=[])
    ctx.broker.query_account.return_value = SimpleNamespace(total_asset=100000., available_cash=50000.)
    ctx.broker.query_positions.return_value = []
    ctx.broker.query_orders.return_value = []

    def advance(seconds):
        assert not qmt._qmt_lock._is_owned()
        assert 0 < seconds <= 2
        ctx.pauses.append(seconds)
        ctx.now += dt.timedelta(seconds=seconds)

    def notify(_event, title, body, **kwargs):
        ctx.sent.append((title, body))
        return True

    with (patch_daemon("now_beijing", side_effect=lambda: ctx.now),
          patch_daemon("today_beijing", return_value=TODAY),
          patch_daemon("is_trade_day", return_value=True),
          patch_daemon("_qmt_get", return_value=ctx.broker),
          patch_daemon("logger", return_value=Mock()),
          patch_daemon("_notify", side_effect=notify),
          patch_daemon("_notify_once_per") as once,
          patch_daemon("_stale_close_quotes_by_day", ("", set())),
          patch_daemon("_state", {"day": ""}),
          patch_daemon("_targets", return_value=({A, L}, [])),
          patch_daemon("load_positions", return_value=[]),
          patch_daemon("load_json_config", return_value={"broker_adapter_enabled": True, "qmt_enabled": True}),
          patch_daemon("_assert_exit_live_allowed"),
          patch_daemon("_cancel_own_takeprofit_orders") as cancel,
          patch_daemon("_broker_position_quantities", return_value=(909, 909)) as quantities,
          patch_daemon("_safe_new_exit_order_quantity", side_effect=lambda _, **kw: kw["broker_can_use"]),
          patch_daemon("_place_exit_order_with_intent", return_value=(
              SimpleNamespace(accepted=True, order_id="mock", message="ok"), "mock")) as place,
          patch_daemon("_queue_watchdog_pending"),
          patch("src.live_order_gateway.LiveOrderGateway", autospec=True),
          patch("src.daemon.qmt.time.sleep", side_effect=advance)):
        ctx.cancel, ctx.place, ctx.quantities, ctx.once = cancel, place, quantities, once
        yield ctx


def batch(now):
    return {code: tick(now) for code in (*quote_watch.QUOTE_WATCH_CODES, A, L)}


def test_watch_only_rechecks_early_and_does_not_count_second_sample(run):
    first = batch(run.now)
    first[A], first[L] = tick(at("09:42:24")), tick(at("09:42:25"))
    run.broker.get_full_tick.side_effect = [first, {A: first[A], L: first[L]}]
    assert quote_watch.quote_watch_tick() == "ok"
    assert run.pauses == [pytest.approx(1.083751)]
    assert set(run.broker.get_full_tick.call_args.args[0]) == {A, L}
    assert quote_watch._state["good"] == 1
    assert run.sent == []


def test_watch_retry_cannot_clear_a_missing_or_stale_quote(run):
    def read(codes):
        if len(codes) == 1:
            return {}
        result = batch(run.now)
        result[L] = tick(run.now + dt.timedelta(seconds=1))
        result[A] = tick(run.now - dt.timedelta(seconds=180))
        return result
    run.broker.get_full_tick.side_effect = read
    assert quote_watch.quote_watch_tick() == "lagging"
    assert quote_watch.quote_watch_tick() == "alerted"
    assert "落后" in run.sent[0][1] and "无报价" in run.sent[0][1]
    assert len(run.pauses) == 2
    run.broker.get_full_tick.side_effect = lambda codes: batch(run.now)
    assert quote_watch.quote_watch_tick() == "ok"
    assert quote_watch.quote_watch_tick() == "recovered"


def test_watch_persistent_ahead_and_missing_then_stale_are_distinct(run):
    run.broker.get_full_tick.side_effect = lambda codes: {c: tick(run.now + dt.timedelta(seconds=1)) for c in codes}
    assert quote_watch.quote_watch_tick() == "unknown"
    assert quote_watch.quote_watch_tick() == "alerted"
    assert quote_watch.quote_watch_tick() == "unknown"
    assert len(run.sent) == 1 and "超前1.000秒" in run.sent[0][1]
    assert len(run.pauses) == 3
    for stamp, cause in [(None, "时间戳缺失"), (run.now - dt.timedelta(seconds=186), "落后")]:
        quote_watch.quote_watch_tick(run.now, batch(stamp), targets={A, L})
        assert cause in run.sent[-1][0]
    assert len(run.sent) == 3


@pytest.mark.parametrize("offset", [None, -300, -86400, 0, 2.001, 86400])
def test_no_retry_for_missing_old_current_or_large_skew(run, offset):
    stamp = None if offset is None else run.now + dt.timedelta(seconds=offset)
    read = Mock(return_value=({A: tick(stamp)},))
    quote = qmt._read_pov_snapshot(read, "09:45:10")[0][A]
    read.assert_called_once()
    assert run.pauses == []
    assert bool(qmt.buy_quote_block(quote, run.now)) == (offset != 0)


def test_no_retry_across_frozen_buy_slice_or_close_boundary(run):
    run.now = at("09:35:09")
    read = Mock(return_value=({A: tick(at("09:35:10"))},))
    quote = qmt._read_pov_snapshot(read, "09:35:10")[0][A]
    assert qmt.buy_quote_block(quote, run.now) is not None
    read.assert_called_once()
    for now, stamp in [("14:56:09", "14:56:10"), ("14:56:20", "14:56:21"),
                       ("14:57:39", "14:57:40"), ("14:59:59", "15:00:00")]:
        assert sell._close_quote_recheck(L, tick(at(stamp)), at(now)) is None
    assert not run.pauses


def test_slow_refetch_fails_closed_at_deadline(run):
    def read():
        if run.pauses:
            run.now = at("09:45:10")
        return {A: tick(at("09:42:25"))}, 10
    assert qmt._read_pov_snapshot(read, "09:45:10")[0] == {}


@pytest.mark.parametrize("leg", ["A", "C", "M", "L"])
def test_pov_still_ahead_never_orders_or_changes_volume_baseline(run, leg):
    code = L if leg == "L" else A
    run.broker.get_full_tick.side_effect = lambda codes: {code: tick(run.now + dt.timedelta(seconds=2))}
    item = dict(stage="pov", ts_code=code, name="测试", strategy_leg=leg, target_amount=20000.,
                target_actual_amount=20000., hard_cap_amount=22000., last_market_amount=1e7,
                prev_cum_amount=1e7, slice_no=1, open_price=10.)
    with (patch_daemon("_pov_log_slice"), patch_daemon("_has_pending_buy_for_code", return_value=False),
          patch_daemon("_blocked_c_aliases", return_value=set()), patch_daemon("_m_signal_for_today", return_value=None),
          patch_daemon("_pov_submit_buy_slice") as submit, patch_daemon("_l_note_slice")):
        if leg in ("A", "C"):
            buy._pov_execute_slice(item, {}, .10, .18, .02, "20261223", Mock())
        else:
            fn = buy_l._l_pov_round if leg == "L" else buy_m._m_pov_round
            fn({"items": [item]}, {}, {"live_trade": {}}, "20261223")
    assert run.pauses == [pytest.approx(1.999751)]  # QMT 的 time 精确到毫秒
    assert run.broker.get_full_tick.call_count == 2
    assert item["prev_cum_amount"] == item["last_market_amount"] == 1e7
    assert item["stale_skips"] == 1 and "超前" in run.once.call_args.args[2]
    run.broker.place_order.assert_not_called()
    submit.assert_not_called()


def primary():
    sell._abc_place_sell_order_direct_locked(L, "测试", 909, "test", "test", {}, {}, "L")


def test_primary_sell_rechecks_positions_and_only_uses_new_book(run):
    run.now = at("14:55:00")
    run.broker.get_full_tick.side_effect = [{L: tick(at("14:55:01"))}, {L: tick(at("14:55:01"), 9.7)}]
    run.quantities.side_effect = [(909, 909), (909, 303)]
    primary()
    assert run.pauses == [1]
    assert run.broker.query_orders.call_count == 2
    run.cancel.assert_called_once()
    run.place.assert_called_once()
    req = run.place.call_args.args[1]
    assert req.price == 9.7 and req.quantity == 303


@pytest.mark.parametrize("second", [None, "14:54:30", "14:55:02", "missing", "suspended", "error"])
def test_primary_sell_bad_refetch_cannot_use_initial_book(run, second):
    run.now = at("14:55:00")
    other = {"missing": {}, "suspended": {L: tick(at("14:55:01"), suspended=True)},
             "error": RuntimeError("no quote")}
    if second not in other:
        other[second] = {L: tick(at(second) if second else None)}
    run.broker.get_full_tick.side_effect = [{L: tick(at("14:55:01"))}, other[second]]
    if second == "error":
        with pytest.raises(RuntimeError, match="no quote"):
            primary()
    else:
        primary()
    assert run.broker.get_full_tick.call_count == 2
    run.place.assert_not_called()


def test_watchdog_rechecks_active_orders_and_aborts_if_frozen(run):
    run.now = at("14:56:00")
    row = {"ts_code": L, "shares": 909, "order_id": "test", "strategy_leg": "L"}
    run.broker.query_positions.side_effect = [[dict(stock_code=L, volume=909, can_use_volume=v)] for v in [909, 0]]
    run.broker.get_full_tick.return_value = {L: tick(at("14:56:01"))}
    assert close._watchdog_rescue_sell(row, Mock(), rescue_wave="145600") == []
    assert run.pauses == [1] and run.broker.query_orders.call_count == 2
    run.place.assert_not_called()


def test_sell_pov_rechecks_no_consumption_of_stale_turnover(run):
    run.now = at("14:45:00")
    run.broker.get_full_tick.side_effect = [{L: tick(at("14:45:01"))}, {L: tick(at("14:44:00"))}]
    plan = {"pos": {"ts_code": L, "shares": 909}, "prev_cum": 10000}
    with patch_daemon("_record_exit_pov_slice") as record:
        sell_pov._exit_pov_slice(plan, {}, .25, Mock())
    assert run.pauses == [1] and run.broker.query_orders.call_count == 2
    assert plan["prev_cum"] == 10000 and "没更新" in record.call_args.kwargs["note"]
    run.place.assert_not_called()


@pytest.mark.parametrize("price,cash,should_submit", [(10.01, 50000., True), (10.21, 50000., False), (10., 0., False)])
def test_ace_buys_only_with_new_quote_and_new_available_cash(run, price, cash, should_submit):
    item = dict(ts_code=A, name="测试", strategy_leg="A", target_actual_amount=20000.,
                min_acceptable_amount=19000., hard_cap_amount=22000., equity_snapshot=100000.,
                slice_no=1, prev_cum_amount=1e7, signal_date="20261222")
    run.broker.get_full_tick.side_effect = [{A: tick(at("09:42:25"), 9.90)}, {A: tick(at("09:42:25"), price)}]
    run.broker.query_account.side_effect = [SimpleNamespace(total_asset=100000., available_cash=v)
                                            for v in (50000., cash)]
    with (patch_daemon("_pov_log_slice"), patch_daemon("_has_pending_buy_for_code", return_value=False),
          patch_daemon("_confirmed_entry_actual_amount", return_value=0.),
          patch_daemon("_pov_submit_buy_slice", return_value=(True, None)) as submit):
        buy._pov_execute_slice(item, {}, .1, .18, .02, "20261223", Mock())
    assert run.broker.query_account.call_count == run.broker.query_positions.call_count == 2
    assert submit.call_count == int(should_submit)
    if should_submit:
        assert submit.call_args.args[8] == price
        assert submit.call_args.args[-1] == "09:45:10"


def test_auction_rescue_refetch_keeps_same_day_limit_and_capacity_protection(run):
    run.now = at("14:57:05")
    row = {"ts_code": L, "shares": 909, "order_id": "test", "strategy_leg": "L"}
    run.broker.query_positions.return_value = [dict(stock_code=L, volume=909, can_use_volume=909)]
    run.broker.get_full_tick.side_effect = [{L: tick(at("14:57:06"))}, {L: tick(at("14:57:06"))}]
    assert close._watchdog_rescue_sell(row, Mock(), rescue_wave="145705") == [("mock", 909)]
    assert run.broker.query_positions.call_count == run.broker.query_orders.call_count == 2
    run.place.assert_called_once()
    assert run.place.call_args.args[1].price == 8.


def test_recheck_excludes_lunch_and_does_not_count_one_round_twice(run):
    run.now = at("11:28:59.500")
    run.broker.get_full_tick.return_value = batch(at("11:29:00"))
    assert quote_watch.quote_watch_tick() == "unknown"
    assert not run.pauses
    assert run.broker.get_full_tick.call_count == 1


def test_time_moves_backwards_during_recheck(run):
    def rewind(_seconds):
        run.now -= dt.timedelta(seconds=1)
    read = Mock(return_value=({A: tick(at("09:42:24"))},))
    with patch("src.daemon.qmt.time.sleep", side_effect=rewind):
        assert qmt._read_pov_snapshot(read, "09:45:10")[0] == {}
    read.assert_called_once()
