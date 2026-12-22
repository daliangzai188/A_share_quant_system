"""收盘计划只等有效公告结果，不等待行情成功消息，也不能替代盘前终核。"""
from copy import deepcopy
from datetime import datetime
from unittest.mock import patch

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


def old_empty_plan(env):
    # 旧版只有已发内容，没有新版的 close_review。不能仅凭 last_pushed 猜测原计划。
    state = dict(last_pushed=ACTION_DAY + "-收盘", close_plan=dict(
        action_date=ACTION_DAY, sent_at="15:16", sections={
            "开仓计划": "📋 明日无新开仓计划",
            "ACE": "ACE不开新仓：有候选但未形成正式开仓计划。只读候选：A策略 301268.SZ 铭利达（本轮未通过开仓核验）。",
        }))
    plan_notice._save_notice_state(env.state, state)
    return state


def test_legacy_empty_plan_corrected_once_on_receipt(first):
    old_empty_plan(first)
    with patch_daemon("_latest_planned_orders_signal_date", return_value=SIGNAL_DAY):
        close_check._retry_close_notice(first.now)
        first.notify.assert_not_called()
        approve(first)
        close_check._retry_close_notice(first.now)
        close_check._retry_close_notice(first.now)
        reports.push_open_plan_notification("收盘", force=True)
    first.notify.assert_called_once()
    title, body = first.notify.call_args.args[1:3]
    assert "铭利达" in title and "计划更新" in title
    assert all(t in body for t in ("更正 15:16", A, "目标20%", "计划实际开仓", "公告终核"))
    assert plan_notice.read_open_plan_push(first.state)["close_review"]["checks"] == {"A|" + A: ""}


@pytest.mark.parametrize("case", ["missing", "stale", "other", "morning", "no_record", "blocked"])
def test_legacy_correction_requires_same_offer_and_no_newer_notice(first, case):
    state = old_empty_plan(first)
    approve(first)
    if case == "morning":
        state["last_pushed"] = ACTION_DAY + "-早盘"
    if case == "no_record":
        state.pop("close_plan")
    if case == "other":
        first.orders(dict(strategy="A", ts_code="300518.SZ", name="新迅达"))
    if case == "blocked":
        first.positions[0].update(strategy_leg="A")
    plan_notice._save_notice_state(first.state, state)
    signal = {"missing": "", "stale": ACTION_DAY}.get(case, SIGNAL_DAY)
    with patch_daemon("_latest_planned_orders_signal_date", return_value=signal):
        reports.retry_close_plan_notice(first.now)
    first.notify.assert_not_called()


def test_failed_correction_retains_old_notice_and_retries_once(first):
    old = old_empty_plan(first)
    approve(first)
    first.notify.side_effect = [False, True]
    with patch_daemon("_latest_planned_orders_signal_date", return_value=SIGNAL_DAY):
        reports.retry_close_plan_notice(first.now)
        assert plan_notice.read_open_plan_push(first.state) == old
        close_check._retry_close_notice(first.now)
        close_check._retry_close_notice(first.now)
    assert first.notify.call_count == 2 and "铭利达" in first.notify.call_args.args[1]
    assert "铭利达" in plan_notice.read_open_plan_push(first.state)["close_plan"]["sections"]["开仓计划"]


def test_legacy_rejection_is_explained_without_claiming_buy_approval(first):
    old_empty_plan(first)
    approve(first)
    first.proof["red"] = {A: ["已公告即将停牌"]}
    with patch_daemon("_latest_planned_orders_signal_date", return_value=SIGNAL_DAY):
        reports.retry_close_plan_notice(first.now)
        reports.retry_close_plan_notice(first.now)
    first.notify.assert_called_once()
    title, body = first.notify.call_args.args[1:3]
    assert "无新开仓" in title and "即将停牌" in body
    assert "更正 15:16" not in body and "已列入明日开仓计划" not in body
    first.sizing.assert_not_called()


def test_legacy_callback_does_not_overwrite_newer_result(first):
    old_empty_plan(first)
    approve(first)
    reports._log_decision_chain_summary(SIGNAL_DAY)
    reports.push_open_plan_notification("收盘")
    saved = plan_notice.read_open_plan_push(first.state)
    assert plan_notice.deliver_open_plan_notice(first.state, ACTION_DAY, "收盘", "旧预案", "", {},
                                                first.notify, expected_review={})
    assert plan_notice.read_open_plan_push(first.state) == saved
    first.notify.assert_called_once()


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


def initial_pair(env):
    env.proof["notice_issues"] = []
    env.artifacts("A", [dict(candidate_rank=1, ts_code=A, name="铭利达")])
    reports._log_close_pipeline_candidate_summary(SIGNAL_DAY)
    plan = reports._log_decision_chain_summary(SIGNAL_DAY)
    before = deepcopy(plan)
    reports.push_open_plan_notification("收盘")
    assert before == plan and not plan["final_buy"]
    assert env.notify.call_count == 2
    stats, order = [m.args for m in env.notify.call_args_list]
    assert stats[0] == "daily_summary" and order[0] == "buy_result"
    for msg in (stats, order):
        assert msg[1].endswith("（初选待审核）") and "铭利达" in msg[2]
        assert "本轮未通过" not in msg[2]
    assert "无新开仓" not in order[1] and "开仓计划" in order[1]
    assert "近岸蛋白" in order[2] and "不开新仓：有候选" not in order[2]
    assert "last_pushed" not in plan_notice.read_open_plan_push(env.state)
    env.sizing.assert_not_called()


@pytest.mark.parametrize("quotes_first", [True, False])
def test_two_rounds_require_matching_quotes_and_announcements(first, quotes_first):
    with patch_daemon("close_data_gate", return_value={"allowed": False}) as gate:
        initial_pair(first)
        reports._log_close_pipeline_candidate_summary(SIGNAL_DAY)
        reports.push_open_plan_notification("收盘")
        if quotes_first:
            gate.return_value["allowed"] = True
        else:
            approve(first)
        reports.retry_close_plan_notice(first.now)
        assert first.notify.call_count == 2
        gate.return_value["allowed"] = True
        approve(first)
        with patch_daemon("_last_final_plan", None):
            reports.retry_close_plan_notice(first.now)
        reports.retry_close_plan_notice(first.now)
        reports.push_open_plan_notification("收盘", force=True)
    assert first.notify.call_count == 4
    stats, plan = [m.args for m in first.notify.call_args_list[2:]]
    assert stats[0] == "daily_summary" and stats[2] == first.notify.call_args_list[0].args[2]
    assert stats[1].endswith("（已通过安全审核）") and plan[1].endswith("（已通过安全审核）")
    assert "铭利达" in plan[1] and "近岸蛋白" in plan[2] and "目标20%" in plan[2]
    assert candidate_risk.candidate_reason("A", A, SIGNAL_DAY, ACTION_DAY) == candidate_risk.PENDING


@pytest.mark.parametrize("case", ["red", "incomplete", "timeout"])
def test_incomplete_or_rejected_never_labelled_approved(first, case):
    initial_pair(first)
    approve(first)
    if case == "red":
        first.proof["red"] = {A: ["已公告即将停牌"]}
    else:
        if case == "timeout":
            first.proof["covered"] = {}
        first.proof["notice_issues"] = [A]
        reports.retry_close_plan_notice(first.now)
        assert first.notify.call_count == 2
        first.proof["notice_exhausted"] = True
    reports.retry_close_plan_notice(first.now)
    reports.retry_close_plan_notice(first.now)
    assert first.notify.call_count == 4
    for msg in first.notify.call_args_list[2:]:
        assert "已通过安全审核" not in msg.args[1]
    if case == "red":
        assert "即将停牌" in first.notify.call_args.args[2]
    else:
        assert "资料待核" in first.notify.call_args.args[1]
    if case != "incomplete":
        assert "计划实际开仓" not in first.notify.call_args.args[2]


@pytest.mark.parametrize("failed", [0, 1, 2, 3])
def test_each_message_only_retries_failed_slot(first, failed):
    sent = []
    def submit(event, title, body, **kwargs):
        if len(sent) == failed and not getattr(submit, "failed", False):
            submit.failed = True
            return False
        sent.append((event, title))
        return True
    first.notify.side_effect = submit
    first.proof["notice_issues"] = []
    reports._log_close_pipeline_candidate_summary(SIGNAL_DAY)
    reports._log_decision_chain_summary(SIGNAL_DAY)
    reports.push_open_plan_notification("收盘")
    reports.retry_close_plan_notice(first.now)
    approve(first)
    for _ in range(4):
        reports.retry_close_plan_notice(first.now)
    assert [e for e, t in sent] == ["daily_summary", "buy_result"] * 2
    assert len(set(sent)) == 4 and first.notify.call_count == 5


def test_lhb_must_be_resolved_for_the_same_buy_day(first):
    from src.strategy_l import L_VERSION
    first.positions.clear()  # L有开仓资格才需等待当日正式龙虎榜。
    with patch_daemon("load_json_config", return_value={"portfolio_framework": "ace_m_l"}), \
            patch_daemon("close_data_gate", return_value={"allowed": True}), \
            patch("src.rolling_signal_store.latest_signal_for_buy_date", return_value=None) as sig:
        assert not reports._close_sources_ready(SIGNAL_DAY, ACTION_DAY)
        sig.return_value = dict(status="NO_CANDIDATE", signal_date="20261115", planned_buy_date=ACTION_DAY,
                                l_version=L_VERSION)
        assert not reports._close_sources_ready(SIGNAL_DAY, ACTION_DAY)
        sig.return_value.update(signal_date=SIGNAL_DAY)
        assert reports._close_sources_ready(SIGNAL_DAY, ACTION_DAY)


def test_public_l_plan_waits_for_official_same_candidate_before_second_pair(first):
    from src.strategy_l import L_VERSION
    first.positions.clear()
    signal = dict(signal_date=SIGNAL_DAY, planned_buy_date=ACTION_DAY, l_version=L_VERSION,
                  status="SIGNAL_READY", ts_code=A, lhb_source="eastmoney")
    with patch_daemon("load_json_config", return_value={"portfolio_framework": "ace_m_l"}), \
            patch_daemon("close_data_gate", return_value={"allowed": True}), \
            patch("src.rolling_signal_store.latest_signal_for_buy_date", return_value=signal):
        initial_pair(first)
        approve(first)
        for code in (None, "000001.SZ", ""):
            first.proof["notice_l_result"] = code
            reports.retry_close_plan_notice(first.now)
            assert first.notify.call_count == 2
        first.proof["notice_l_result"] = A
        reports.retry_close_plan_notice(first.now)
        reports.retry_close_plan_notice(first.now)
        assert first.notify.call_count == 4
        assert first.notify.call_args.args[1].endswith("（已通过安全审核）")


def test_waiting_for_one_stock_never_denies_verified_other_stock(notice, monkeypatch):
    _notice_for_al(notice, leg="A")
    notice.signal = None
    buy = notice.plan["final_buy"]
    signal, action = notice.plan["signal_date"], notice.plan["action_date"]
    l_code = notice.l_signal["ts_code"]
    val = payload({buy["ts_code"]: ["A"]}, {}, signal, action)
    val.update(stage="CLOSE", checked=signal + "151600", notice_issues=[l_code], notice_exhausted=True)
    install(monkeypatch, val)
    notice.notify.return_value = True
    with patch_daemon("_last_final_plan", notice.plan), patch_daemon("_log_decision_chain_summary", return_value=notice.plan), \
            patch_daemon("_close_sources_ready", return_value=True):
        reports._log_close_pipeline_candidate_summary(signal)
        reports.push_open_plan_notification("收盘")
        assert notice.notify.call_count == 4
        assert "资料待核" in notice.notify.call_args.args[1]
        assert buy["ts_code"] in notice.notify.call_args.args[2] and l_code in notice.notify.call_args.args[2]
        assert candidate_risk.candidate_reason("A", buy["ts_code"], signal, action, preview=True) == ""
        assert candidate_risk.candidate_reason("L", l_code, signal, action, preview=True) == candidate_risk.PENDING
        val.update(covered={buy["ts_code"]: ["A"], l_code:["L"]}, notice_issues=[])
        reports.retry_close_plan_notice(notice.now)
        reports.retry_close_plan_notice(notice.now)
        assert notice.notify.call_count == 6 and notice.notify.call_args.args[1].endswith("（已通过安全审核）")
    notice.state.unlink()
