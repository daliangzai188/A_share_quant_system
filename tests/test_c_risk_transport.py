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


def _collect(root, decision, req=REQ):
    flags = dict.fromkeys("unresolved warning reorganization adverse financial clean_years former_st long_halt unknown announced_halt".split(), 0)
    flags.update(former_st=int(decision=="LIMIT"), unresolved=int(decision=="BLOCK"), unknown=int(decision=="UNKNOWN"))
    evidence = dict(code=req["code"], signal_date=S, decision=decision, reason="模拟核验",
                    facts=dict(flags=flags, verified_date_limit=S))
    task.collect(root, req, lambda *args: evidence)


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
                  popen=launch, clock=lambda:t)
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
    _collect(tmp_path, "LIMIT")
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
    _collect(tmp_path, "BLOCK")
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
    assert (len(five), five.count("BLOCK"), five.count("LIMIT")) == (194, 11, 17)
    assert result["20240701", "600076.SH"] == "LIMIT"
    assert c_risk_history.archived_risks(tmp_path) == {}
