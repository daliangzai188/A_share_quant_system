"""C候选快照 → 取证 → 已发布行情 → 正式核验。仅使用临时目录和伪注册表。"""
from __future__ import annotations

import base64
import hashlib
import json
import zlib
from unittest.mock import Mock

import pandas as pd
import pytest

from qmt_native_phase0 import qn_c_risk_task as task, qn_state_sink
from scripts import build_close_reference as builder
from src import c_risk, c_risk_history
from src.close_data_check import decode_feed, reference_digest, write_status
from src.daemon import close_check
from tests.test_close_data_check import S, A, bj, reference

CONFIG = {"c_risk_enabled": True}
ORDER = dict(strategy_leg="C", signal_date=S, planned_order_date=A, ts_code="600325.SH")
REQ = c_risk.request_for(ORDER, A)


def _snapshot(root):
    folder = root / "live"
    folder.mkdir()
    def save(prefix, data):
        packed = base64.b64encode(zlib.compress(data))
        name = hashlib.sha256(packed if prefix == "M_" else data).hexdigest()[:32]
        (folder / (prefix + name)).write_bytes(packed)
        return name
    data = json.dumps(REQ).encode()
    body = save("B_", data)
    manifest = dict(saved_at=S, files={task.REQUEST: [body, 0, len(data), 1]})
    mid = save("M_", json.dumps(manifest).encode())
    builder.write_json(folder / "pointer.json", {"Pointer": mid})
    return folder


def _market(root):
    folder = root / "reports/close_reference"
    market = reference()
    meta = dict(signal_date=S, digest=reference_digest(market))
    builder.write_json(folder / ("close_reference_%s.json" % S), market)
    builder.write_json(folder / ("published_%s.json" % S), meta)
    return folder


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(c_risk, "_bj_stamp", lambda: A + "092000")


def _collect(root, decision, req=REQ, when=None):
    when = when or bj(A, "0833")
    flags = dict.fromkeys("unresolved warning reorganization adverse financial clean_years former_st long_halt unknown announced_halt".split(), 0)
    flags.update(former_st=int(decision=="LIMIT"), unresolved=int(decision=="BLOCK"), unknown=int(decision=="UNKNOWN"))
    evidence = dict(code=req["code"], signal_date=S, decision=decision, reason="模拟核验",
                    facts=dict(flags=flags, verified_date_limit=req["signal_date"], fresh_events=[],
                               observed_at=when.isoformat(), notice_through=req["planned_buy_date"]))
    task.collect(root, req, lambda *args: evidence, now=lambda: when)


@pytest.mark.parametrize("decision", ("NORMAL", "LIMIT", "BLOCK", "UNKNOWN"))
def test_full_candidate_feed_round_trip(tmp_path, decision):
    c_risk.save_request(tmp_path, ORDER, S, CONFIG)
    folder = _snapshot(tmp_path)
    req = task.request_from_snapshot(folder, qn_state_sink.read_committed_snapshot, S, A)
    assert req == REQ
    _collect(tmp_path, decision, req)
    writer = Mock()
    assert not task.attach(tmp_path, req, writer, "early")
    writer.assert_not_called()
    market = _market(tmp_path)
    assert c_risk.c_risk_detail(ORDER, A, CONFIG, tmp_path)[0] == "UNKNOWN"
    assert task.attach(tmp_path, req, writer, "late") == (decision != "UNKNOWN")
    if decision != "UNKNOWN":
        payload, error = decode_feed(writer.call_args.args[0])
        assert not error and payload["daily"] == reference()["daily"]
        assert payload["generated_at"] == reference()["generated_at"]
        assert close_check._data_signature(payload) == close_check._data_signature(reference())
        builder.write_json(tmp_path / c_risk.REFERENCE_PATH, payload)
        meta = builder.read_json(market / ("published_%s.json" % S))
        assert builder.verified_receipt(meta, S, market) == payload["c_risk"]
        task.archive_path(tmp_path, req).unlink()
        assert builder.verified_receipt(meta, S, market) is None
    assert c_risk.c_risk_detail(ORDER, A, CONFIG, tmp_path)[0] == decision
    assert c_risk.c_risk_detail(pd.DataFrame([ORDER, ORDER]), A, CONFIG, tmp_path)[0] == "UNKNOWN"
    c_risk.save_request(tmp_path, {}, S, CONFIG)
    assert c_risk.c_risk_detail(ORDER, A, CONFIG, tmp_path)[0] == "UNKNOWN"


def test_snapshot_corrupt_or_not_next_trading_day(tmp_path):
    folder = _snapshot(tmp_path)
    read = qn_state_sink.read_committed_snapshot
    with pytest.raises(ValueError):
        task.request_from_snapshot(folder, read, S, "20261211")
    assert not task.request_from_snapshot(folder, read, "20261208", S)
    next(folder.glob("B_*")).write_bytes(base64.b64encode(zlib.compress(b"bad")))
    with pytest.raises(ValueError):
        task.request_from_snapshot(folder, read, S, A)


def test_cannot_rewrite_market_or_upgrade_limit_to_normal(tmp_path):
    folder = _market(tmp_path)
    _collect(tmp_path, "LIMIT")
    file = task.archive_path(tmp_path, REQ)
    evidence = task.read_object(file)
    builder.write_json(file, dict(evidence, decision="NORMAL"))
    writer = Mock()
    with pytest.raises(ValueError):
        task.attach(tmp_path, REQ, writer, "now")
    builder.write_json(file, evidence)
    builder.write_json(folder / ("published_%s.json" % S), dict(signal_date=S, digest="bad"))
    with pytest.raises(ValueError):
        task.attach(tmp_path, REQ, writer, "now")
    writer.assert_not_called()


def test_collector_single_process_deadline_and_retry(tmp_path):
    _snapshot(tmp_path)
    builder.write_json(tmp_path / "config/config.json", CONFIG)
    proc = Mock()
    proc.poll.return_value = None
    launch = Mock(return_value=proc)
    push = Mock(return_value=True)
    runner = {}
    def tick(t):
        task.tick(tmp_path, tmp_path, runner, S, A, qn_state_sink.read_committed_snapshot, push,
                  popen=launch, clock=lambda:bj(S, "1700").timestamp()+t)
    tick(1000)
    tick(1010)
    launch.assert_called_once()
    assert "collect" in launch.call_args.args[0]
    tick(1121)
    proc.kill.assert_called_once()
    proc.returncode = 1
    proc.poll.return_value = 1
    tick(1130)
    push.assert_called_once()
    tick(1450)
    launch.assert_called_once()
    tick(1610)
    assert launch.call_count == 2
    _collect(tmp_path, "LIMIT", when=bj(S, "1727"))
    _market(tmp_path)
    runner["ref_proc"] = Mock()
    tick(1630)
    assert launch.call_count == 2
    runner["ref_proc"] = None
    tick(1700)
    assert launch.call_count == 3 and "attach" in launch.call_args.args[0]


def test_notice_confirmation_retries_only_after_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(close_check, "PROJECT_ROOT", tmp_path)
    reports = close_check.reports
    c_risk.save_request(tmp_path, ORDER, S, CONFIG)
    writer = Mock()
    _collect(tmp_path, "BLOCK", when=bj(S, "1700"))
    _market(tmp_path)
    assert task.attach(tmp_path, REQ, writer, "late")
    builder.write_json(tmp_path / c_risk.REFERENCE_PATH, decode_feed(writer.call_args.args[0])[0])
    write_status(tmp_path, S, dict(action_date=A, status="confirmed"))
    monkeypatch.setattr(reports, "_PLAN_PUSH_STATE", tmp_path / "plan.json")
    monkeypatch.setattr(reports, "_log_decision_chain_summary", lambda day: dict(action_date=A))
    monkeypatch.setattr(reports, "_render_open_plan_notice", lambda *args: ("公告已核", "不买", {"ACE": "排除"}))
    sent = Mock(side_effect=[False, True])
    monkeypatch.setattr(close_check, "_notify", sent)
    for _ in range(3):
        close_check._c_review_notice(CONFIG, S, bj(S, "1800"))
    assert sent.call_count == 2


def test_frozen_c_history_contains_only_observable_facts(tmp_path):
    result = c_risk_history.replay_risks(CONFIG, tmp_path)
    assert len(result) == 251
    five = [v for (d, _), v in result.items() if "20210801" <= d <= "20260731"]
    assert (len(five), five.count("BLOCK"), five.count("LIMIT"), five.count("UNKNOWN")) == (194, 11, 16, 1)
    assert result["20240701", "600076.SH"] == "LIMIT"
    # 前一晚已入索引的处罚决定书在盘前终核时只能待核，回放与实盘 C2 同样不买。
    assert result["20241205", "002629.SZ"] == "UNKNOWN"
    assert c_risk_history.archived_risks(tmp_path) == {}


@pytest.mark.parametrize("stage, decision, expected", [
    ("2130", "NORMAL", "UNKNOWN"), ("2130", "LIMIT", "UNKNOWN"), ("2130", "BLOCK", "BLOCK"),
    ("0833", "NORMAL", "NORMAL"), ("0833", "LIMIT", "LIMIT"), ("0833", "UNKNOWN", "UNKNOWN")])
def test_reconciliation_only_trusts_preopen_permission(tmp_path, stage, decision, expected):
    """对账回放与实盘同一口径：晚间以前的正常或限仓不能放行，排除即时生效。"""
    _collect(tmp_path, decision, when=bj(S if stage > "1500" else A, stage))
    assert c_risk_history.archived_risks(tmp_path) == {(A, REQ["code"]): expected}
    assert c_risk_history.replay_risks(CONFIG, tmp_path)[A, REQ["code"]] == expected


@pytest.mark.parametrize("first, final, expected", [
    ("LIMIT", "NORMAL", "LIMIT"), ("BLOCK", "NORMAL", "BLOCK"), ("BLOCK", "LIMIT", "BLOCK"),
    ("LIMIT", "UNKNOWN", "UNKNOWN"), ("NORMAL", "BLOCK", "BLOCK")])
def test_reconciliation_keeps_earlier_tightening(tmp_path, first, final, expected):
    _collect(tmp_path, first, when=bj(S, "2130"))
    _collect(tmp_path, final, when=bj(A, "0833"))
    assert c_risk_history.archived_risks(tmp_path) == {(A, REQ["code"]): expected}


def test_republish_drops_receipt_from_an_earlier_round(tmp_path):
    """晚间复查后，收盘那轮的旧凭据不能随行情重发再次送达。"""
    market = _market(tmp_path)
    _collect(tmp_path, "NORMAL", when=bj(S, "1700"))
    meta = dict(signal_date=S, c_risk=task.receipt_for(tmp_path, REQ))
    assert meta["c_risk"]["stage"] == "CLOSE"
    assert builder.verified_receipt(meta, S, market) == meta["c_risk"]
    _collect(tmp_path, "NORMAL", when=bj(S, "2130"))
    assert builder.verified_receipt(meta, S, market) is None
    _collect(tmp_path, "UNKNOWN", when=bj(A, "0833"))
    assert builder.verified_receipt(dict(meta, c_risk=task.receipt_for(tmp_path, REQ)), S, market) is None


def test_evidence_alarm_only_for_live_days_without_receipt(tmp_path):
    """冻结历史的待核（2024-12-05 仁智股份）不报警；实盘日缺凭据或只有待核照常报警。"""
    risks = c_risk_history.replay_risks(CONFIG, tmp_path)
    plans = {"20241205": [dict(strategy_leg="C", ts_code="002629.SZ")],
             "20240701": [dict(strategy_leg="C", ts_code="600076.SH")],
             A: [dict(strategy_leg="C", ts_code=REQ["code"])],
             "20261218": [dict(strategy_leg="A", ts_code="600000.SH")]}
    days = ["20240701", "20241205", A, "20261218"]
    assert risks["20241205", "002629.SZ"] == "UNKNOWN"
    assert c_risk_history.evidence_gaps(days, plans, risks) == [A]
    _collect(tmp_path, "UNKNOWN", when=bj(A, "0833"))
    assert c_risk_history.evidence_gaps(days, plans, c_risk_history.replay_risks(CONFIG, tmp_path)) == [A]
    _collect(tmp_path, "NORMAL", when=bj(A, "0835"))
    assert c_risk_history.evidence_gaps(days, plans, c_risk_history.replay_risks(CONFIG, tmp_path)) == []
