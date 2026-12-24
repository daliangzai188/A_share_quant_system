"""开仓通知回归：状态可见，比例与当笔执行金额一致，不拿旧模板冒充实际仓位。"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.daemon import buy, reports
from src.strategy_m import M_VERSION
from src.utils.time_utils import BEIJING_TZ
from tests.daemon_testing import patch_daemon


BUY = {"strategy": "A", "ts_code": "001393.SZ", "name": "维通利", "shares": 300}


def sizing(target=20000, minimum=19393.94, hard=22500, equity=100000):
    return {"shares": 300, "order_price": 47.45, "target_amount": target,
            "min_acceptable_amount": minimum, "hard_cap_amount": hard,
            "available_cash": equity, "total_asset": equity, "risk_flags": ""}


@pytest.mark.parametrize("live, expected", [
    (sizing(82500, 80000, 85000), ("目标82.5%", "8.00万/80%", "8.50万/85%")),
    (sizing(), ("目标20%", "1.94万/19.39%", "2.25万/22.5%")),
    (sizing(17000, 16484.85, 17000), ("目标17%", "1.65万/16.48%", "1.70万/17%")),
    (sizing(5000, 5000, 5000), ("目标5%", "0.50万/5%")),
])
def test_plan_uses_effective_amounts_in_full_reduced_and_constrained_accounts(live, expected):
    before = deepcopy(live)
    message = reports._format_live_plan_line(BUY, live)
    for text in expected:
        assert text in message
    assert "09:24" not in message  # E 的09:24竞价定量已随 E 于2026-12-18删除
    assert live == before
    assert "09:20预估竞价限价47.45元，种子单300股" in message
    assert "按涨停价" not in message


@pytest.mark.parametrize("leg,signal_amount,pov_enabled,seed_qty,price", [
    ("A", 100_000_000, True, 900, 11.66),   # 按预算把限价抬至11.66，向下取整到分
    ("C", 3_000_000, True, 300, 12.00),     # 竞价量受信号日成交额限制
    ("A", 0, True, 0, None),                # 仅竞价无容量，仍有POV计划
    ("C", 3_000_000, False, 900, 11.66),
])
def test_preview_shares_and_frozen_cash_follow_auction_order(
        monkeypatch, leg, signal_amount, pov_enabled, seed_qty, price):
    import pandas as pd
    from src.open_plan_notification import ace_notice_executable

    buy_plan = dict(BUY, strategy=leg, ts_code="300001.SZ", price=10.0)
    account = SimpleNamespace(available_cash=15_000, total_asset=15_000)
    sized = pd.DataFrame([dict(round_lot_shares=1000, live_cash_cap=14000,
                               live_target_amount=10000, live_min_acceptable_amount=9500,
                               live_hard_cap_amount=10500)])
    monkeypatch.setattr(reports, "load_json_config", lambda *_: {"live_trade": {"pov_enabled": pov_enabled}})
    monkeypatch.setattr(reports, "_qmt_get", lambda *_: object())
    monkeypatch.setattr(reports, "_qmt_query_account_positions", lambda *_a, **_kw: (account, []))
    monkeypatch.setattr(reports, "_broker_has_preexisting_strategy_position", lambda *_: False)
    monkeypatch.setattr(reports, "_strategy_only_market_value", lambda *_a, **_kw: 0)
    monkeypatch.setattr(reports, "_non_ace_market_value", lambda *_: 0)
    monkeypatch.setattr(reports, "_ace_gate_mode_for", lambda *_: "FULL")
    monkeypatch.setattr(reports, "resize_buy_orders_for_live_account", lambda **_kw: sized)
    monkeypatch.setattr(reports, "_signal_day_amount", lambda *_: signal_amount)
    live = reports._live_plan_sizing_uncached(buy_plan, "20261116", "20261113")
    assert live["shares"] == 900 and live["auction_shares"] == seed_qty
    plan = {"final_buy": buy_plan, "live_sizing": live}
    assert ace_notice_executable(plan, "FULL")
    message = reports._format_live_plan_line(buy_plan, live)
    if seed_qty:
        assert f"预估竞价限价{price:.2f}元，种子单{seed_qty}股" in message
        assert f"最坏冻结{seed_qty * price / 10000:.2f}万" in message
    else:
        assert "预估竞价可挂0股" in message and "POV" in message and "最坏冻结" not in message
    monkeypatch.setattr(reports, "load_positions", lambda: [])
    monkeypatch.setattr(reports, "load_pending_buys", lambda: [])
    monkeypatch.setattr(reports, "_pov_load_state", lambda: {})
    assert f"预估竞价种子单{seed_qty}股" in reports._open_plan_execution_detail(plan)


def test_missing_liquidity_when_blocked_is_not_a_cash_shortfall():
    live = dict(sizing(), shares=0, risk_flags="LIQUIDITY_CAP_DATA_MISSING")
    message = reports._format_live_plan_line(BUY, live)
    assert "信号日成交额缺失" in message and "资金不足" not in message
    assert "POV" not in message


@pytest.mark.parametrize("mode, phase, rule", [
    ("REDUCED", "方案甲停手期", "ACE规则目标20%"),
    ("FULL", "方案甲正常期", "ACE规则目标70%"),
    ("BLOCKED", "方案甲判定无效", "ACE禁止新开仓"),
])
def test_morning_notification_puts_gate_state_first(mode, phase, rule, tmp_path):
    plan = {"action_date": "20261116", "final_buy": BUY, "live_sizing": sizing()}
    if mode == "BLOCKED":
        plan["equity_curve_stop_reason"] = "判定文件过期"
    with patch.object(reports, "_last_final_plan", plan), \
         patch.object(reports, "_PLAN_PUSH_STATE", tmp_path / "push.json"), \
         patch.object(reports, "_ace_gate_mode_for", return_value=mode), \
         patch.object(reports, "_m_plan_line", return_value=("M：无候选。", "")), \
         patch.object(reports, "_notify", return_value=False) as notify:
        reports.push_open_plan_notification("早盘")
    event, title, body = notify.call_args.args
    assert event == "buy_result"
    assert phase in title
    assert body.startswith("【" + phase)
    assert rule in body
    assert "D不启动" not in body and "D也不启动" not in body
    if mode == "REDUCED":
        assert "82.5%" not in body and "/85%" not in body
    if mode == "BLOCKED":
        assert "判定文件过期" in body and "计划实际开仓" not in body
    assert not (tmp_path / "push.json").exists()


@pytest.mark.parametrize("equity", [100000, None, 0, float("nan")])
def test_pov_progress_uses_persisted_snapshot_not_new_preview(equity):
    item = {"ts_code": "001393.SZ", "auction_planned_qty": 200,
            "target_actual_amount": 20000, "hard_cap_amount": 22500,
            "equity_snapshot": equity}
    plan = {"final_buy": BUY, "live_sizing": sizing(82500, 80000, 85000)}
    with patch.object(reports, "load_positions", return_value=[]), \
         patch.object(reports, "load_pending_buys", return_value=[]), \
         patch.object(reports, "_pov_load_state", return_value={"items": [item]}):
        message = reports._open_plan_execution_detail(plan)
    assert "实盘竞价种子计划200股" in message
    assert "82.5%" not in message and "/85%" not in message
    if equity == 100000:
        assert "目标2.00万/20%" in message and "硬顶2.25万/22.5%" in message
    else:
        assert "目标2.00万/比例待核" in message


@pytest.mark.parametrize("mode, old_mode", [("BLOCKED", "REDUCED"), ("FULL", "REDUCED"), ("REDUCED", "FULL")])
def test_changed_gate_never_presents_cached_sizing_as_executable(mode, old_mode, tmp_path):
    plan = {"action_date": "20261116", "final_buy": BUY,
            "live_sizing": {**sizing(), "ace_gate_mode": old_mode}}
    with patch.object(reports, "_last_final_plan", plan), \
         patch.object(reports, "_PLAN_PUSH_STATE", tmp_path / "push.json"), \
         patch.object(reports, "_ace_gate_mode_for", return_value=mode), \
         patch.object(reports, "_m_plan_line", return_value=("", "")), \
         patch.object(reports, "plan_notice", return_value=("", "")), \
         patch.object(reports, "_notify", return_value=False) as notify:
        # 只测方案甲模式变化；收盘数据核对设为没打开（两者叠加见 test_close_data_check.py）
        reports.push_open_plan_notification("早盘")
    body = notify.call_args.args[2]
    assert "计划实际开仓" not in body
    assert "预挂" not in body
    assert "2.00万" not in body
    assert "ACE禁止新开仓" in body if mode == "BLOCKED" else "原定仓预估已失效" in body


def test_m_plan_reserves_ace_holdings_even_without_a_new_ace_candidate():
    from datetime import datetime

    signal = {"m_version": M_VERSION, "status": "SIGNAL_READY",
              "candidates": [{"ts_code": "300001.SZ", "name": "测试M", "rank": 1}]}
    with patch("src.rolling_signal_store.latest_signal_for_buy_date", return_value=signal), \
         patch.object(reports, "load_positions", return_value=[]), \
         patch.object(reports, "load_json_config", return_value={}), \
         patch.object(reports, "_ace_gate_mode_for", return_value="REDUCED"), \
         patch.object(reports, "now_beijing", return_value=datetime(2026, 11, 16, 8, 50)), \
         patch.object(reports, "has_open_local_position", side_effect=lambda family, day="": family == "ACE"):
        message, _ = reports._m_plan_line("20261116", ace_active=False)
    assert "规则仓位上限为总资产17.5%" in message and "仅用闲置资金" in message
    assert "82.5%" not in message


def test_reduced_pov_shortfall_alert_uses_its_own_acceptance_line():
    item = {"ts_code": "001393.SZ", "name": "维通利", "strategy_leg": "A",
            "filled_qty": 0, "cost_amt": 0, "confirmed_actual_amount": 18000,
            "target_actual_amount": 20000, "min_acceptable_amount": 19393.94,
            "hard_cap_amount": 22500, "equity_snapshot": 100000}
    with patch.object(buy, "_today_local_entry_cost", return_value=18000), \
         patch.object(buy, "_track_execution"), \
         patch.object(buy, "_notify", return_value=False) as notify:
        buy._pov_finalize_item(item, Mock(), "开盘价+2%保护，不追买")
    alerts = [call.args for call in notify.call_args_list if "低于" in call.args[1]]
    assert len(alerts) == 1
    assert "1.94万/19.39%" in alerts[0][2]
    assert "18%" in alerts[0][2] and "80%" not in alerts[0][2]
    assert item["confirmed_actual_amount"] == 18000 and item["finalized"]


# 2026-11-24（用户要求）：创新医疗停手期C开仓，竞价1200股@14.66、POV补100股@14.68，累计19.31%，
# 距目标20%只差681元、不到一手（委托价上限14.95×100），按规则正常完成。原来按⚠️紧急推“实际开仓低于
# 本次验收下限”，像出了问题；改为✅成功提示、不带警报。时间写本次实际收口和最终收口10:30
# （原来固定写“10:30收口”，实际09:31就结束了）。真正少仓仍是⚠️警报。
TODAY = dict(ts_code="002173.SZ", name="创新医疗", strategy_leg="C", signal_date="20261123",
             target_actual_amount=19741.0, min_acceptable_amount=19143.0, hard_cap_amount=22209.0,
             equity_snapshot=98705.0, exit_n=3)


def _finalize(item, auction_cost, hhmm="09:31"):
    from datetime import datetime
    hour, minute = map(int, hhmm.split(":"))
    with patch.object(buy, "_today_local_entry_cost", return_value=auction_cost), \
         patch.object(buy, "_track_execution"), patch.object(buy, "_record_live_buy"), \
         patch.object(buy, "now_beijing", return_value=datetime(2026, 11, 24, hour, minute)), \
         patch.object(buy, "_notify", return_value=False) as notify:
        buy._pov_finalize_item(item, Mock(), str(item.get("done_reason", "完成")))
    return [(call.args[1], call.args[2], call.kwargs.get("level", "active"))
            for call in notify.call_args_list if "实际开仓" in call.args[1]]


@pytest.mark.parametrize("status,terminal,note", [
    (57, True, "零成交，BROKER_REJECTED/价格笼子"),
    (54, True, "零成交，已撤"),
    (-1, False, "未确认成交，委托状态待核"),
])
def test_pov_zero_is_never_a_trade_at_last_price(status, terminal, note):
    from src.broker_adapter import OrderRequest
    item = {**TODAY, "filled_qty": 0, "cost_amt": 0.0, "remain_amt": 2149.0}
    adapter, log = Mock(), Mock()
    adapter.place_order.return_value = SimpleNamespace(accepted=True, order_id="9001", message="")
    fill = SimpleNamespace(filled_qty=0, avg_price=0.0, is_terminal=terminal, status_code=status,
                           raw={"m_strCancelInfo": "触发价格笼子，客户123456789"})
    with patch.object(buy, "_qmt_get", return_value=adapter), patch.object(buy, "_confirm_fill", return_value=fill), \
         patch.object(buy, "_try_cancel_order"), patch.object(buy, "_pov_log_slice") as trace:
        buy._pov_submit_buy_slice(item, {}, "20261124", log, 100, 17592.0, OrderRequest, 100, 14.70,
                                  "002173.SZ", "创新医疗", 14.95, 19741.0, 1, 5000.0, 14.66, 2149.0)
    assert trace.call_args.args[0]["fill_price"] == 0.0
    assert trace.call_args.args[0]["note"] == note
    assert "123456789" not in str(log.info.call_args)
    assert not item["filled_qty"] and not item["cost_amt"]
    adapter.place_order.assert_called_once()


def test_pov_stopped_one_lot_short_of_target_is_a_success_notice():
    from src.broker_adapter import OrderRequest
    item = {**TODAY, "filled_qty": 0, "cost_amt": 0.0}
    adapter = Mock()
    adapter.place_order.return_value = SimpleNamespace(accepted=True, order_id="9001", message="")
    with patch.object(buy, "_qmt_get", return_value=adapter), \
         patch.object(buy, "_confirm_fill",
                      return_value=SimpleNamespace(filled_qty=100, avg_price=14.68, is_terminal=True)), \
         patch.object(buy, "_pov_log_slice"):
        buy._pov_submit_buy_slice(item, {}, "20261124", Mock(), 100, 17592.0, OrderRequest, 100, 14.70,
                                  "002173.SZ", "创新医疗", 14.95, 19741.0, 1, 5000.0, 14.66, 2149.0)
    assert item["done"] and "不足一手" in item["done_reason"]
    assert item["target_gap_one_lot_amount"] == 1495.0
    assert item["confirmed_actual_amount"] == pytest.approx(19060.0)
    alerts = _finalize(item, auction_cost=17592.0)
    assert len(alerts) == 1
    title, body, level = alerts[0]
    assert title == "✅ 实际开仓正常（距目标不足一手）" and level == "active"
    assert body == ("002173.SZ 创新医疗 本次实际收口09:31（最终收口10:30），累计实际开仓1.91万"
                    "（占开仓快照总资产19.31%）；距本次目标1.97万/20%不足一手，按规则补到目标为止、"
                    "不超过目标，开仓正常完成。整手取整后略低于验收下限1.91万/19.39%，不需要处理。")


def test_auction_already_within_one_lot_first_slice_stops_with_a_success_notice():
    item = {**TODAY, "filled_qty": 0, "cost_amt": 0.0, "slice_no": 1, "prev_cum_amount": 0.0}
    now = datetime(2026, 11, 24, 9, 30, 10, tzinfo=BEIJING_TZ)
    adapter = Mock()
    adapter.query_account.return_value = SimpleNamespace(total_asset=98705.0, available_cash=79000.0)
    adapter.query_positions.return_value = []
    adapter.get_full_tick.return_value = {"002173.SZ": SimpleNamespace(
        last_price=14.70, open_price=14.66, upper_limit=15.84, amount=5.0e7,
        raw={"time": int(now.timestamp() * 1000)})}
    with patch.object(buy, "_has_pending_buy_for_code", return_value=False), \
         patch_daemon("now_beijing", return_value=now), \
         patch.object(buy, "_qmt_get", return_value=adapter), \
         patch.object(buy, "_confirmed_entry_actual_amount", return_value=19060.0), \
         patch.object(buy, "_pov_log_slice"):
        buy._pov_execute_slice(item, {}, 0.10, 0.18, 0.02, "20261124", Mock(),
                               cash_buffer=1000.0, max_position_pct=0.85, lot_size=100)
    adapter.place_order.assert_not_called()
    assert item["done"] and item["target_gap_one_lot_amount"] == 1495.0
    [(title, body, level)] = _finalize(item, auction_cost=19060.0, hhmm="09:30")
    assert title == "✅ 实际开仓正常（距目标不足一手）" and level == "active"
    assert "本次实际收口09:30（最终收口10:30）" in body


@pytest.mark.parametrize("extra, auction_cost, reason", [
    ({}, 18000.0, "开盘价+2%保护，不追买"),
    # 记过“不足一手”，但收口时核对出的累计实际比目标少了一手以上：仍是真少仓，照常警报
    ({"target_gap_one_lot_amount": 1495.0}, 17592.0, "距本次目标不足一手"),
])
def test_real_shortfall_still_alarms_with_actual_and_final_close_time(extra, auction_cost, reason):
    item = {**TODAY, "filled_qty": 0, "cost_amt": 0.0, "done_reason": reason, **extra}
    [(title, body, level)] = _finalize(item, auction_cost=auction_cost, hhmm="10:30")
    assert title == "⚠️ 实际开仓低于本次验收下限" and level == "timeSensitive"
    assert "本次实际收口10:30（最终收口10:30）" in body and reason in body
