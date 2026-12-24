"""C 策略盘前核验取不到东方财富公告时，改用巨潮核对。全部离线，不访问网络和生产账本。"""
import datetime as dt
import json
from unittest.mock import Mock

import pytest

from qmt_native_phase0 import qn_candidate_backup as backup, qn_c_risk_evidence as risk, qn_c_risk_task as task
from src import c_risk
from src.c_risk_history import checked_decision
from tests.test_candidate_backup import B, KNOWN, MOVE, S, STOCK, clock, quick, site  # noqa: F401  quick 自动生效

REQ = dict(version=c_risk.VERSION, signal_date=S, planned_buy_date=B, code=STOCK)
FLAGS = dict.fromkeys(("unresolved", "warning", "reorganization", "adverse", "financial", "clean_years",
                       "former_st", "long_halt", "unknown", "announced_halt"), 0)
NIGHT, PRE = clock(S + "2110"), clock(B + "0833")


def evidence(when, decision="NORMAL", seen=KNOWN):
    flags = dict(FLAGS, former_st=int(decision == "LIMIT"), unresolved=int(decision == "BLOCK"),
                 unknown=int(decision == "UNKNOWN"))
    facts = dict(flags=flags, verified_date_limit=S, notice_through=B, fresh_events=[], observed_at=when.isoformat())
    if seen is not None:
        facts["recent_titles"] = [day + " " + risk.title_key(t) for day, t in seen]
    return dict(code=STOCK, signal_date=S, decision=decision, reason="已核依据", facts=facts, same_day_alerts=[], fetched=True)


def down(*args):
    return dict(code=STOCK, signal_date=S, decision="UNKNOWN", reason="公告索引连接或解析失败", facts={},
                same_day_alerts=[], fetched=False)


def collect(root, when, result):
    task.collect(root, REQ, lambda *args: result, now=lambda: when)
    return task.read_object(task.archive_path(root, REQ))


@pytest.fixture
def online(monkeypatch):
    """巨潮正常。返回的函数可以换成有新公告、条数不符等情形。"""
    plain, state = backup.recheck_c, dict(session=site([(S, MOVE)]))
    monkeypatch.setattr(backup, "recheck_c", lambda *args: plain(*args, session=state["session"]))
    return lambda session: state.update(session=session)


@pytest.mark.parametrize("decision", ["NORMAL", "LIMIT"])
def test_preopen_outage_keeps_the_same_grade(tmp_path, online, decision):
    collect(tmp_path, NIGHT, evidence(NIGHT, decision))
    row = collect(tmp_path, PRE, down())
    assert (row["decision"], row["stage"], row["backup"]["source"]) == (decision, "PREOPEN", "巨潮资讯")
    assert row["backup"]["base"] == NIGHT.isoformat() and row["backup"]["reason"] == ["公告索引连接或解析失败"]
    receipt = task.receipt_for(tmp_path, REQ)
    assert receipt["decision"] == decision and receipt["observed"] == B + "083300"
    assert checked_decision(row) == decision


def test_stricter_earlier_grade_is_kept(tmp_path, online):
    collect(tmp_path, clock(S + "1800"), evidence(clock(S + "1800"), "LIMIT"))
    night = collect(tmp_path, NIGHT, evidence(NIGHT))
    assert night["decision"] == "LIMIT"
    row = collect(tmp_path, PRE, down())
    assert row["decision"] == "LIMIT" and row["backup"]["base"] == NIGHT.isoformat()


def test_night_outage_falls_back_to_the_close_round(tmp_path, online):
    close = clock(S + "1800")
    collect(tmp_path, close, evidence(close))
    assert collect(tmp_path, NIGHT, down())["decision"] == "UNKNOWN"  # 晚上不用备用来源，继续等
    row = collect(tmp_path, PRE, down())
    assert row["decision"] == "NORMAL" and row["backup"]["base"] == close.isoformat()


def test_new_notice_or_bad_answer_is_not_waved_through(tmp_path, online):
    collect(tmp_path, NIGHT, evidence(NIGHT))
    online(site([(S, MOVE), (B, "关于公司收到中国证监会立案告知书的公告")]))
    row = collect(tmp_path, PRE, down())
    assert row["decision"] == "UNKNOWN" and "立案告知书" in row["reason"] and not task.receipt_for(tmp_path, REQ)
    online(site([(S, MOVE)], total=3))
    assert collect(tmp_path, clock(B + "0834"), down())["decision"] == "UNKNOWN"
    online(site([(S, MOVE)]))  # 之后任何一次核成就放行
    assert collect(tmp_path, clock(B + "0836"), down())["decision"] == "NORMAL"


@pytest.mark.parametrize("change", [dict(decision="BLOCK"), dict(decision="UNKNOWN"), dict(seen=None)])
def test_needs_a_complete_and_allowed_round(tmp_path, online, change):
    session = site([(S, MOVE)])
    online(session)
    collect(tmp_path, NIGHT, evidence(NIGHT, **change))
    row = collect(tmp_path, PRE, down())
    assert row["decision"] == "UNKNOWN" and "没有同一批次的完整核验" in row["reason"] and not session.request.called


def test_earlier_exclusion_always_wins(tmp_path, online):
    close = clock(S + "1800")
    collect(tmp_path, close, evidence(close, "BLOCK"))
    assert collect(tmp_path, NIGHT, evidence(NIGHT))["decision"] == "BLOCK"
    assert collect(tmp_path, PRE, down())["decision"] == "UNKNOWN"
    empty = tmp_path / "empty"
    assert collect(empty, PRE, down())["decision"] == "UNKNOWN"


def test_only_used_when_nothing_was_fetched(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "recheck_c", Mock(side_effect=AssertionError("不该查备用来源")))
    collect(tmp_path, NIGHT, evidence(NIGHT))
    assert collect(tmp_path, PRE, evidence(PRE, "UNKNOWN"))["decision"] == "UNKNOWN"  # 取到了但判不清
    assert collect(tmp_path, clock(B + "0835"), evidence(clock(B + "0835")))["decision"] == "NORMAL"


def test_broken_round_archive_is_skipped(tmp_path, online):
    close = clock(S + "1800")
    collect(tmp_path, close, evidence(close))
    (tmp_path / "reports/c_risk/rounds" / (S + "_" + STOCK + "_NIGHT.json")).write_text("{broken")
    assert collect(tmp_path, PRE, down())["decision"] == "NORMAL"


def test_backup_round_is_never_the_base_of_another(tmp_path, online):
    collect(tmp_path, NIGHT, evidence(NIGHT))
    row = collect(tmp_path, PRE, down())
    folder = tmp_path / "reports/c_risk"
    assert backup.last_complete_c(folder, REQ)["facts"]["observed_at"] == NIGHT.isoformat()
    (folder / "rounds" / (S + "_" + STOCK + "_NIGHT.json")).unlink()
    assert row["backup"] and backup.last_complete_c(folder, REQ) is None


def test_collector_records_what_it_has_seen(monkeypatch, tmp_path):
    now = dt.datetime.now(risk.BJ)
    today, before = now.strftime("%Y%m%d"), (now - dt.timedelta(days=2)).strftime("%Y%m%d")
    record = dict(art="AN1", title="示例:" + MOVE, date=before, visible=before, indexed="", displayed="")
    monkeypatch.setattr(risk, "_token", lambda root: "x")
    monkeypatch.setattr(risk.Source, "fundamentals", lambda *args: ())
    monkeypatch.setattr(risk.Source, "announcement_file", lambda *args: [record])
    monkeypatch.setattr(risk, "_judge", lambda *args: dict(decision="NORMAL", facts={}))
    result = risk.build_evidence(STOCK, today, tmp_path)
    assert result["facts"]["recent_titles"] == [before + " " + risk.title_key(MOVE)]
    monkeypatch.setattr(risk, "_judge", Mock(side_effect=risk.EvidenceError("证据矛盾")))
    assert risk.build_evidence(STOCK, today, tmp_path)["fetched"] is True
    monkeypatch.setattr(risk.Source, "announcement_file", Mock(side_effect=risk.EvidenceError("断线")))
    result = risk.build_evidence(STOCK, today, tmp_path)
    assert result["fetched"] is False and result["decision"] == "UNKNOWN" and json.dumps(result)
