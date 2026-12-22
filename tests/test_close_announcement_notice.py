"""收盘计划只等有效公告结果，不等待行情成功消息，也不能替代盘前终核。"""
from copy import deepcopy
from datetime import datetime

import pytest

from src import candidate_risk
from src.daemon import close_check, plan_notice, reports
from tests.daemon_testing import patch_daemon
from tests.test_candidate_exclusions import install, payload
from tests.test_open_plan_notification import _notice_for_al, notice
from tests.test_plan_notification_reasons import ACTION_DAY, SIGNAL_DAY, notices


A = "301268.SZ"
L = "688137.SH"


@pytest.fixture
def first(notices, monkeypatch):
    env = notices
    env.state = reports._PLAN_PUSH_STATE
    env.notify.return_value = True
    env.now = datetime(2026, 11, 16, 15, 16, 44)
    env.positions = [dict(strategy_leg="L", ts_code=L, name="近岸蛋白", status="open",
                          shares=909, buy_price=127.29, planned_exit_date=ACTION_DAY)]
    env.orders(dict(strategy="A", ts_code=A, name="铭利达"))
    env.proof = payload({}, {}, SIGNAL_DAY, ACTION_DAY)
    env.proof.update(stage="CLOSE", checked=SIGNAL_DAY + "150039")
    install(monkeypatch, env.proof)
    monkeypatch.setattr(candidate_risk, "_stamp", lambda: env.now.strftime("%Y%m%d%H%M%S"))
    with patch_daemon("now_beijing", lambda: env.now), patch_daemon("_pipeline_running", return_value=False), \
            patch_daemon("l_plan_line", return_value=("L：持有近岸蛋白909股。", "", {})):
        yield env
    env.state.unlink(missing_ok=True)


def start(env):
    plan = reports._log_decision_chain_summary(SIGNAL_DAY)
    assert plan["pending_candidate"]["ts_code"] == A and plan["final_buy"] is None
    before = deepcopy(plan)
    reports.push_open_plan_notification("收盘")
    assert plan == before
    env.notify.assert_not_called()
    env.sizing.assert_not_called()
    state = plan_notice.read_open_plan_push(env.state)
    assert state["close_review"]["waiting"] and "last_pushed" not in state


def approve(env):
    env.now = env.now.replace(hour=15, minute=18, second=44)
    env.proof.update(checked=SIGNAL_DAY + "151844", covered={A: ["A"]})


def test_first_valid_receipt_without_waiting_for_quotes_or_30_minutes(first):
    env = first
    start(env)
    reports.push_open_plan_notification("收盘")
    close_check._retry_close_notice(env.now)
    env.notify.assert_not_called()
    approve(env)
    with patch_daemon("_last_final_plan", None), patch_daemon("settings_from_config", return_value={"enabled": True}), \
            patch_daemon("_expected_signal_date", return_value=env.now.date()), \
            patch_daemon("_push_stale_note"), patch_daemon("_push_stale_followup"), \
            patch_daemon("_check_close_data", return_value="pending"), \
            patch_daemon("plan_notice", return_value=("【收盘数据】核对通过才开仓（ACE、M）。", "")):
        assert close_check.close_data_check_tick(env.now) == "pending"
    env.notify.assert_called_once()
    title, body = env.notify.call_args.args[1:3]
    assert "铭利达" in title and "无新开仓" not in title
    assert all(x in body for x in (A, "目标20%", "公告终核", "近岸蛋白909股", "核对通过才开仓"))
    assert "未通过" not in body and env.sizing.call_count == 1
    # 首轮只允许展示预案。下单所需的 PREOPEN 凭据仍未到。
    assert candidate_risk.candidate_reason("A", A, SIGNAL_DAY, ACTION_DAY) == candidate_risk.PENDING
    env.now = env.now.replace(hour=17, minute=52)
    env.proof["checked"] = SIGNAL_DAY + "154050"
    close_check._retry_close_notice(env.now)
    env.notify.assert_called_once()
    env.sizing.assert_called_once()
    assert reports.push_recovered_close_plan(SIGNAL_DAY, ACTION_DAY, "batch1", "行情已补齐")
    assert reports.push_recovered_close_plan(SIGNAL_DAY, ACTION_DAY, "batch2", "换批核对一致")
    reports.push_open_plan_notification("收盘", force=True)
    env.notify.assert_called_once()


@pytest.mark.parametrize("invalid", ["code", "date", "action", "leg", "future", "stage", "absent"])
def test_unusable_receipt_is_neither_rejection_nor_permission(first, invalid):
    start(first)
    approve(first)
    first.proof.update({
        "code": dict(covered={"300999.SZ": ["A"]}), "date": dict(signal="20261115"),
        "action": dict(buy="20261118"), "leg": dict(covered={A: ["C"]}),
        "future": dict(checked=SIGNAL_DAY + "160000"), "stage": dict(stage="NIGHT"),
        "absent": dict(covered={}),
    }[invalid])
    reports.retry_close_plan_notice(first.now)
    first.notify.assert_not_called()
    first.sizing.assert_not_called()


def test_rejection_explains_the_specific_cause_then_only_changes(first):
    start(first)
    approve(first)
    first.proof["red"] = {A: ["已公告即将停牌", "可能被实施退市风险警示"]}
    reports.retry_close_plan_notice(first.now)
    first.notify.assert_called_once()
    title, body = first.notify.call_args.args[1:3]
    assert "无新开仓" in title and A in body and "铭利达" in body
    assert "公告核验未通过" in body and "即将停牌" in body and "退市风险警示" in body
    assert "计划实际开仓" not in body and "本轮未通过开仓核验" not in body
    first.sizing.assert_not_called()
    reports.retry_close_plan_notice(first.now)
    first.notify.assert_called_once()
    first.proof["red"] = {}
    reports.retry_close_plan_notice(first.now)
    assert first.notify.call_count == 2 and "计划更新" in first.notify.call_args.args[1]
    assert "计划实际开仓" in first.notify.call_args.args[2]
    first.proof["red"] = {A: ["公司被立案"]}
    reports.retry_close_plan_notice(first.now)
    reports.retry_close_plan_notice(first.now)
    assert first.notify.call_count == 3 and "公司被立案" in first.notify.call_args.args[2]


def test_missing_artifact_changed_day_and_failed_send_retried(first):
    start(first)
    approve(first)
    with patch_daemon("_log_decision_chain_summary", side_effect=[None, dict(action_date="20261121"),
                                                                 dict(signal_date=SIGNAL_DAY, action_date=ACTION_DAY)]):
        for _ in range(3):
            reports.retry_close_plan_notice(first.now)
    first.notify.assert_not_called()
    first.notify.side_effect = [False, True]
    reports.retry_close_plan_notice(first.now)
    assert "last_pushed" not in plan_notice.read_open_plan_push(first.state)
    reports.retry_close_plan_notice(first.now)
    reports.retry_close_plan_notice(first.now)
    assert first.notify.call_count == 2


def test_morning_notice_supersedes_pending_close_and_stale_callback(first):
    start(first)
    prior = plan_notice.read_open_plan_push(first.state)["close_review"]
    approve(first)
    first.now = datetime(2026, 11, 17, 8, 50)
    reports.push_open_plan_notification("早盘")
    reports.retry_close_plan_notice(first.now)
    assert plan_notice.deliver_open_plan_notice(first.state, ACTION_DAY, "收盘", "旧预案", "", {},
                                                first.notify, expected_review=prior)
    first.notify.assert_called_once()
    assert "今日" in first.notify.call_args.args[1]


def test_wont_wait_for_unrelated_candidate_or_blocked_holding(first):
    first.positions[0].update(strategy_leg="A")
    title, body = first.publish()
    assert "无新开仓" in title and "仍有未平仓旧仓" in body
    assert not plan_notice.read_open_plan_push(first.state)["close_review"]["checks"]


def test_fresh_plan_on_change_even_when_same_action_date(first):
    approve(first)
    first.publish()
    first.orders(dict(strategy="A", ts_code="300518.SZ", name="新迅达"))
    reports._log_decision_chain_summary(SIGNAL_DAY)
    reports.push_open_plan_notification("收盘")
    first.notify.assert_called_once()
    first.proof["covered"]["300518.SZ"] = ["A"]
    reports.retry_close_plan_notice(first.now)
    assert "新迅达" in first.notify.call_args.args[1] and first.notify.call_count == 2
    updated = dict(reports._last_final_plan["live_sizing"], auction_shares=200)
    with patch_daemon("_live_plan_sizing", return_value=updated):
        assert reports.push_recovered_close_plan(SIGNAL_DAY, ACTION_DAY, "new", "复核后")
        assert reports.push_recovered_close_plan(SIGNAL_DAY, ACTION_DAY, "same", "相同计划")
    assert "200股" in first.notify.call_args.args[2] and first.notify.call_count == 3


@pytest.mark.parametrize("leg", ["C", "M", "L"])
def test_eligible_other_legs_wait_and_show_actual_reason(notice, monkeypatch, leg):
    _notice_for_al(notice, leg="C" if leg == "C" else "A")
    if leg != "L":
        notice.l_signal = None
    if leg != "M":
        notice.signal = None
    if leg != "C":
        notice.plan.update(final_buy=None)
    candidate = {"M": (notice.signal or {}).get("candidates", [None])[0],
                 "C": notice.plan["final_buy"], "L": notice.l_signal}[leg]
    code = candidate["ts_code"]
    val = payload({}, {}, "20261117", "20261118")
    val.update(stage="CLOSE", checked="20261117151600")
    install(monkeypatch, val)
    notice.notify.return_value = True
    with patch_daemon("_last_final_plan", notice.plan), patch_daemon("_c_candidate_status", return_value=("NORMAL", "")), \
            patch_daemon("_log_decision_chain_summary", return_value=notice.plan):
        reports.push_open_plan_notification("收盘")
        notice.notify.assert_not_called()
        val["red"] = {code: ["确认即将停牌"]}
        reports.retry_close_plan_notice(notice.now)
        notice.notify.assert_called_once()
        assert code in notice.notify.call_args.args[2] and "确认即将停牌" in notice.notify.call_args.args[2]
    notice.broker.assert_not_called()
    notice.state.unlink()


@pytest.mark.parametrize("excluded_first", [False, True])
def test_m_backup_only_matters_if_first_is_excluded(notice, monkeypatch, excluded_first):
    notice.plan.update(final_buy=None)
    first_code = notice.signal["candidates"][0]["ts_code"]
    backup = "300518.SZ"
    notice.signal["candidates"].append(dict(ts_code=backup, name="新迅达", rank=2))
    val = payload({first_code: ["M"]}, {first_code: ["将被实施风险警示"]} if excluded_first else {},
                  "20261117", "20261118")
    val.update(stage="CLOSE", checked="20261117151600")
    install(monkeypatch, val)
    notice.notify.return_value = True
    with patch_daemon("_last_final_plan", notice.plan), patch_daemon("_log_decision_chain_summary", return_value=notice.plan):
        reports.push_open_plan_notification("收盘")
        if excluded_first:
            notice.notify.assert_not_called()
        else:
            notice.notify.assert_called_once()
        val["covered"][backup] = ["M"]
        reports.retry_close_plan_notice(notice.now)
        notice.notify.assert_called_once()
        if excluded_first:
            assert "将被实施风险警示" in notice.notify.call_args.args[2]
            assert "新迅达" in notice.notify.call_args.args[1]
    notice.state.unlink()


def test_c_dedicated_check_and_general_check_are_both_needed(notice, monkeypatch):
    notice.signal = None
    buy = notice.plan["final_buy"]
    buy.update(strategy="C", ts_code="300518.SZ", name="新迅达")
    pending = dict(notice.plan, final_buy=None, c_blocked_code=buy["ts_code"], broadcast_candidates={"C": buy})
    val = payload({}, {}, "20261117", "20261118")
    val.update(stage="CLOSE", checked="20261117151600")
    install(monkeypatch, val)
    notice.notify.return_value = True
    level = "UNKNOWN"
    def status(candidate, *_):
        return (level, "专项核验") if candidate else ("", "")

    with patch_daemon("_last_final_plan", pending), patch_daemon("_log_decision_chain_summary", return_value=notice.plan), \
            patch_daemon("_c_candidate_status", status):
        reports.push_open_plan_notification("收盘")
        reports.retry_close_plan_notice(notice.now)
        notice.notify.assert_not_called()
        level = "NORMAL"
        reports.retry_close_plan_notice(notice.now)
        notice.notify.assert_not_called()
        val["covered"] = {buy["ts_code"]: ["C"]}
        reports.retry_close_plan_notice(notice.now)
        notice.notify.assert_called_once()
        assert "新迅达" in notice.notify.call_args.args[1]
    notice.state.unlink()


def test_same_result_is_quiet_even_if_a_new_data_batch_has_a_new_stamp(first):
    approve(first)
    first.publish()
    first.now = first.now.replace(hour=17, minute=52)
    first.proof["checked"] = SIGNAL_DAY + "175100"
    with patch_daemon("plan_notice", return_value=("行情核对一致", "")):
        reports.push_open_plan_notification("收盘", force=True)
        reports.push_open_plan_notification("收盘")
    assert first.notify.call_count == 1


def test_receipt_arrives_during_render(first):
    cached = reports._log_decision_chain_summary(SIGNAL_DAY)
    approve(first)
    assert not reports._send_close_plan(cached)
    first.notify.assert_not_called()
    reports.retry_close_plan_notice(first.now)
    first.notify.assert_called_once()
    assert "铭利达" in first.notify.call_args.args[1]
