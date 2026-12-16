"""风险条件与正式计划、只读通知、终端预算一致，任何测试均不访问券商或发送消息。"""
from __future__ import annotations

import json
from datetime import date
from unittest.mock import Mock

import pandas as pd
import pytest

from src import c_risk
from src.daemon import reports
from tests.test_open_plan_notification import _notice_for_al, notice


@pytest.fixture
def with_c(notice, tmp_path, monkeypatch):
    _notice_for_al(notice, leg="C")
    notice.config["c_risk_enabled"] = True
    sig, act = notice.plan["signal_date"], notice.plan["action_date"]
    monkeypatch.setattr(c_risk, "_bj_stamp", lambda: act + "085000")
    code = notice.plan["final_buy"]["ts_code"]
    row = dict(strategy_leg="C", side="BUY", ts_code=code, name="旋极信息", round_lot_shares=100,
               reference_price=10., signal_date=sig, planned_order_date=act)
    c_risk.save_request(tmp_path, row, sig, notice.config)
    orders = tmp_path / "reports/paper_trade/ab_filtered_daily_ops" / f"test_{sig}_planned_orders.csv"
    orders.parent.mkdir(parents=True)
    pd.DataFrame([row]).to_csv(orders, index=False)
    ref = tmp_path / c_risk.REFERENCE_PATH
    ref.parent.mkdir(parents=True)

    def issue(level, **changes):
        data = dict(c_risk.request_for(row, act), stage="PREOPEN", observed=act+"083300", decision=level, reason="离线核对")
        data.update(changes)
        ref.write_text(json.dumps(dict(signal_date=sig, c_risk=data)), encoding="utf-8")

    notice.issue = issue
    notice.log = Mock()
    notice.row = row
    for key, value in {
        "logger": Mock(return_value=notice.log), "next_n_trade_days": lambda *_: date(2026, 11, 18),
        "today_beijing": lambda: notice.now.date(), "_equity_curve_stop_block_reason": lambda *_: "",
        "_ordinary_open_plan_expired": lambda *_: False, "_new_buy_execution_gate": lambda: (True, ""),
        "_load_e_signal_for_signal_date": lambda *_: None, "_LIVE_SIZING_CACHE": {}, "_last_final_plan": None,
    }.items():
        monkeypatch.setattr(reports, key, value)
    return notice


@pytest.mark.parametrize("level, expected", [(None, "风险待核验"), ("BLOCK", "风险排除"), ("OTHER", "风险待核验")])
def test_unavailable_or_blocked_only_reports_candidate(with_c, level, expected):
    env = with_c
    if level:
        env.issue(level)
    plan = reports._log_decision_chain_summary("20261117")
    assert plan["final_buy"] is None and plan["live_sizing"] is None
    assert expected in str(env.log.info.call_args) and "E不递补" in str(env.log.info.call_args)
    reports._log_final_decision_summary("20261117", "20261118", pd.DataFrame([env.row]))
    assert expected in str(env.log.info.call_args) and "准备下单时间" not in str(env.log.info.call_args)
    title, body, _ = reports._render_open_plan_notice(plan, "收盘")
    assert "旋极信息" not in title and "旋极信息" in body and expected in body
    assert "计划实际开仓" not in body and "名义计划" not in body
    assert "L 信息发展" in title and "M 清研环境" in title
    env.broker.assert_not_called()


def test_risk_rechecked_on_render_filters_identical_l_and_first_m_only(with_c):
    env = with_c
    env.issue("BLOCK")
    env.l_signal.update(ts_code="300324.SZ", name="旋极信息")
    env.signal["candidates"].insert(0, {"ts_code": "300324", "rank": 0, "name": "旋极信息"})
    title, body, _ = reports._render_open_plan_notice(env.plan, "早盘")
    assert "C 旋极信息" not in title and "L 旋极信息" not in title
    assert "M 清研环境" in title and "同票，不开L、不递补" in body
    assert "旋极信息" not in body.split("M计划：", 1)[1]
    assert len(env.signal["candidates"]) == 2 and env.plan["final_buy"]["strategy"] == "C"
    env.signal["candidates"].pop()
    title, body, _ = reports._render_open_plan_notice(env.plan, "早盘")
    assert "无新开仓计划" in title and "同票，不开新M" in body
    env.broker.assert_not_called()


def test_limit_shows_real_cap_without_reassigning_cash_to_l(with_c):
    env = with_c
    env.issue("LIMIT")
    env.plan["live_sizing"].update(c_risk="LIMIT", shares=800, target_amount=18000,
                                  min_acceptable_amount=18000 * .80 / .825, hard_cap_amount=18000)
    title, body, _ = reports._render_open_plan_notice(env.plan, "早盘")
    assert "预计2只" in title and "C 旋极信息" in title
    assert "上限10%" in body and "计划实际开仓1.80万（目标10%" in body and "82.5%" not in body
    assert "预估开仓约3.06万" in body and "离线核对" in body
    env.plan["live_sizing"] = None
    _, body, _ = reports._render_open_plan_notice(env.plan, "早盘")
    assert "名义计划" not in body and "股数待重新定仓" in body
    env.broker.assert_not_called()


def test_stale_sizing_cannot_be_reused_after_risk_change(with_c, monkeypatch):
    env = with_c
    sizing = Mock(side_effect=[{"shares": 5000}, {"shares": 500, "c_risk": "LIMIT"}])
    monkeypatch.setattr(reports, "_live_plan_sizing_uncached", sizing)
    args = (env.plan["final_buy"], "20261118", "20261117")
    env.issue("NORMAL")
    assert reports._live_plan_sizing(*args)["shares"] == 5000
    env.issue("LIMIT")
    assert reports._live_plan_sizing(*args)["shares"] == 500
    assert "10%" in reports._c_close_candidate_status("20261117", "300324.SZ 旋极信息")
    _, body, _ = reports._render_open_plan_notice(env.plan, "早盘")
    assert "14.85万" not in body and "名义计划" not in body and "上限10%" in body
    env.issue("NORMAL", planned_buy_date="20261119")
    assert reports._live_plan_sizing(*args) is None
    assert sizing.call_count == 2
    env.broker.assert_not_called()
