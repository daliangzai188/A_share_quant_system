"""只核验仍有开仓可能的候选。只读、离线，所有状态及渠道均在测试中替换。"""
import json
from unittest.mock import Mock, patch

import pytest

from qmt_native_phase0 import qn_candidate_gate as gate, qn_candidate_review as review, qn_c_risk_task
from src import candidate_risk
from src.c_risk import VERSION
from src.daemon import reports, plan_notice
from tests.daemon_testing import patch_daemon
from tests.test_candidate_exclusions import install, payload
from tests.test_candidate_review import S, B, clock, msignal, STOCK, CODE
from tests.test_open_plan_notification import notice, _notice_for_al

OTHER = "300469.SZ"


def pos(leg, code="600000.SH", status="open", day=S):
    return dict(strategy_leg=leg, ts_code=code, status=status, buy_date=day, shares=200,
                name="已有持仓", planned_exit_date=B, buy_price=8)


def init(root):
    (root / "config").mkdir()
    (root / "config/config.json").write_text('{"portfolio_framework":"ace_m_l"}')
    path = root / "reports/qmt_native" / ("XtClient_FormulaOutput_" + S + ".log")
    path.parent.mkdir(parents=True)
    path.write_text(f"┃ 信号日：{S}；操作日：{B}\n┃ ① A主策略：成立｜候选 {STOCK} 清水源\n"
                    "┃ ② C强势龙头：不触发（未生成正式计划）｜候选 600001.SH 只读候选\n")
    lfile = root / review.L_FILE
    lfile.parent.mkdir(parents=True)
    lfile.write_text(json.dumps(dict(signals=[dict(strategy_leg="L", status="SIGNAL_READY", signal_date=S,
                                                  planned_buy_date=B, ts_code=OTHER, name="信息发展")])))
    return dict([(review.M_FILE, json.dumps([msignal()]).encode()),
                 (qn_c_risk_task.REQUEST, json.dumps(dict(version=VERSION, signal_date=S,
                  planned_buy_date=B, code="600001.SH")).encode())])


@pytest.mark.parametrize("leg,expected", [
    ("L", {STOCK: ["A", "M"], CODE: ["M递补2"]}),
    ("M", {STOCK: ["A"], OTHER: ["L"]}),
    ("A", {OTHER: ["L"]}), ("C", {OTHER: ["L"]}), ("E", {OTHER: ["L"]}),
])
def test_held_skipped_before_fetch_and_reopened_on_verified_close(tmp_path, leg, expected):
    data = init(tmp_path)
    data[gate.POSITIONS] = json.dumps([pos(leg, status="sell_pending"), pos(leg)]).encode()
    read = Mock(return_value=("2025-11-06 15:16:00", data))
    cache = {}
    def picks():
        selected, missing = review.roster(tmp_path, tmp_path, S, B, clock(), cache, read)
        assert not missing
        return {code: item["legs"] for code, item in selected.items()}
    assert picks() == expected
    assert bool(qn_c_risk_task.request_from_snapshot(tmp_path, read, S, B, clock())) == (leg in ("M", "L"))
    data[gate.POSITIONS] = json.dumps([pos(leg, status="closed")]).encode()
    assert picks() == {STOCK: ["A", "M"], CODE: ["M递补2"], OTHER: ["L"]}
    assert qn_c_risk_task.request_from_snapshot(tmp_path, read, S, B, clock())


@pytest.mark.parametrize("when,rows", [
    ("2025-11-06 14:59:00", [pos("A")]), ("2025-11-06 19:00:00", [pos("L")]),
    ("2025-11-06 17:00:00", [pos("L", day=B)]), ("2025-11-06 17:00:00", [pos("A", day="20251332")]),
    ("2025-11-06 17:00:00", [pos("L"), {}]), ("2025-11-06 17:00:00", None)
])
def test_ambiguous_holdings_never_skip_checks(tmp_path, when, rows):
    data = init(tmp_path)
    data[gate.POSITIONS] = json.dumps(rows).encode() if rows is not None else b'{'
    read = Mock(return_value=(when, data))
    selected, missing = review.roster(tmp_path, tmp_path, S, B, clock(), {}, read)
    assert gate.held_at_close(when, data, S, clock()) == {}
    if when[11:16] in ("14:59", "19:00"):
        # M信号本身也来自同一快照，过早或未来的快照不能采信。
        assert set(selected) == {STOCK, OTHER} and missing == ["M"]
    else:
        assert set(selected) == {STOCK, CODE, OTHER} and not missing
    assert qn_c_risk_task.request_from_snapshot(tmp_path, read, S, B, clock())


def test_position_read_failure_independent_of_signal(tmp_path):
    data = init(tmp_path)
    def read(folder, paths):
        if gate.POSITIONS in paths:
            raise ValueError("broken position chunk")
        return clock().isoformat(), data
    selected, missing = review.roster(tmp_path, tmp_path, S, B, clock(), {}, read)
    assert set(selected) == {STOCK, CODE, OTHER} and not missing
    assert qn_c_risk_task.request_from_snapshot(tmp_path, read, S, B, clock())


def test_same_stock_held_by_another_leg_is_not_a_new_l_trade(tmp_path):
    data = init(tmp_path)
    data[gate.POSITIONS] = json.dumps([pos("M", OTHER)]).encode()
    read = Mock(return_value=(clock().isoformat(), data))
    selected, _ = review.roster(tmp_path, tmp_path, S, B, clock(), {}, read)
    assert set(selected) == {STOCK}


def test_l_held_only_one_round_and_no_permission(notice, monkeypatch):
    _notice_for_al(notice)
    notice.plan.update(final_buy=None)
    notice.positions = [pos("L", day="20261117")]
    notice.signal = None
    notice.notify.return_value = True
    s, b = "20261117", "20261118"
    with patch_daemon("_last_final_plan", notice.plan), patch_daemon("_log_decision_chain_summary", return_value=notice.plan), \
            patch_daemon("close_data_gate", return_value={"allowed": True}), \
            patch("src.rolling_signal_store.signal_by_signal_date", return_value=notice.l_signal), \
            patch.object(candidate_risk, "candidate_reason", side_effect=AssertionError("不能核查已占仓的L")) as read:
        reports._log_close_pipeline_candidate_summary(s)
        reports.push_open_plan_notification("收盘")
        reports.retry_close_plan_notice(notice.now)
        reports.push_open_plan_notification("收盘", force=True)
        read.assert_not_called()
        assert notice.notify.call_count == 2
        stats, plan = [m.args for m in notice.notify.call_args_list]
        assert "不开新L" in stats[2] and "不开新L" in plan[2]
        assert "审核" not in stats[1] + plan[1]
        state = plan_notice.read_open_plan_push(notice.state)
        assert state["initial_plan"] == b and state["initial_l_held"]
        assert not state["close_review"]["checks"] and not state.get("reviewed_summary")
    notice.state.unlink()


@pytest.mark.parametrize("held_l", [True, False])
def test_a_does_not_wait_for_blocked_l_but_waits_for_available_l(notice, monkeypatch, held_l):
    _notice_for_al(notice)
    notice.signal = None
    code = notice.plan["final_buy"]["ts_code"]
    if held_l:
        notice.positions = [pos("L", day="20261117")]
    notice.l_signal = None
    notice.notify.return_value = True
    s, b = "20261117", "20261118"
    proof = payload({code:["A"]}, {}, s, b)
    proof.update(stage="CLOSE", checked=s+"151600", notice_issues=[])
    install(monkeypatch, proof)
    with patch_daemon("_last_final_plan", notice.plan), patch_daemon("_log_decision_chain_summary", return_value=notice.plan), \
            patch_daemon("close_data_gate", return_value={"allowed": True}):
        reports._log_close_pipeline_candidate_summary(s)
        reports.push_open_plan_notification("收盘")
        reports.retry_close_plan_notice(notice.now)
        assert notice.notify.call_count == (4 if held_l else 2)
        if held_l:
            assert "④ L" not in notice.notify.call_args_list[2].args[2]
            assert "已通过安全审核" in notice.notify.call_args.args[1]
            assert "已有持仓" in notice.notify.call_args.args[2]
    notice.state.unlink()


def test_l_only_late_candidate_initial_not_no_plan_and_verified_once(notice, monkeypatch):
    _notice_for_al(notice)
    notice.signal = None
    notice.plan.update(final_buy=None)
    l = dict(notice.l_signal, lhb_source="eastmoney")
    notice.l_signal = None
    notice.notify.return_value = True
    s, b = "20261117", "20261118"
    proof = payload({}, {}, s, b)
    proof.update(stage="CLOSE", checked=s+"151600", notice_issues=[])
    install(monkeypatch, proof)
    with patch_daemon("_last_final_plan", notice.plan), patch_daemon("_log_decision_chain_summary", return_value=notice.plan), \
            patch_daemon("close_data_gate", return_value={"allowed": True}), \
            patch("src.rolling_signal_store.signal_by_signal_date", side_effect=lambda *_: notice.l_signal):
        reports._log_close_pipeline_candidate_summary(s)
        reports.push_open_plan_notification("收盘")
        assert notice.notify.call_count == 2
        assert "无新开仓" not in notice.notify.call_args.args[1]
        assert "待龙虎榜" in notice.notify.call_args.args[1]
        notice.l_signal = l
        reports.retry_close_plan_notice(notice.now)
        assert notice.notify.call_count == 2
        proof.update(notice_l_result=l["ts_code"])
        reports.retry_close_plan_notice(notice.now)
        assert notice.notify.call_count == 2
        proof.update(covered={l["ts_code"]:["L"]})
        reports.retry_close_plan_notice(notice.now)
        reports.retry_close_plan_notice(notice.now)
        assert notice.notify.call_count == 4
        for message in notice.notify.call_args_list[2:]:
            assert message.args[1].endswith("（已通过安全审核）")
            assert "信息发展" in message.args[2]
    notice.state.unlink()
