"""离线核验发行人、同案终局、财报期间、跨轮独立风险。"""
from copy import deepcopy

import pytest

from qmt_native_phase0 import qn_candidate_clearance as clear, qn_candidate_evidence as ev
from qmt_native_phase0 import qn_candidate_gate as gate, qn_candidate_rules as rules
from tests.test_candidate_clearance import CHANGE, TEXT, dynamic
from tests.test_candidate_exclusions import inspect, report
from tests.test_candidate_review import S, B, STOCK, clock

TITLE = "关于收到中国证监会立案告知书的公告"
BODY = ("证券代码:" + STOCK[:6] + " 证券简称:示例。示例股份有限公司(以下简称“公司”)于2025年11月6日"
        "收到中国证券监督管理委员会(以下简称“中国证监会”)下发的《立案告知书》(证监立案字0012025001号)。"
        "因涉嫌信息披露违法违规，中国证监会决定对公司进行立案。")


def test_issuer_with_parenthetical_name_and_explicit_decision():
    stock = inspect(TITLE, BODY)
    assert stock["red"] == [rules.CASE]
    assert stock["events"][0]["case"] == "0012025001"


@pytest.mark.parametrize("text", [
    BODY.replace(STOCK[:6], "300222"), BODY.replace("0012025001", "待核"),
    BODY.replace("对公司", "对公司股东"), BODY.replace("对公司", "对子公司"),
    BODY.replace("中国证监会决定", "如果中国证监会决定"), BODY.replace("决定对公司", "未对公司"),
    BODY.replace("收到中国", "股东收到中国"),
    BODY + "另案立案告知书(证监立案字0012025002号)。",
])
def test_no_extra_case_from_ambiguous_identity_or_conditional_text(text):
    assert rules.CASE not in inspect(TITLE, text)["red"]


@pytest.mark.parametrize("kw", [
    dict(title="关于2021年度会计差错更正的公告"),
    dict(text=CHANGE + "涉及2020年半年度报告。"),
    dict(text=CHANGE + "涉及2020年第一季度报告。"),
    dict(penalty=TEXT.replace("2020年度报告", "2019年至2020年度报告")),
    dict(penalty=TEXT.replace("2020年度报告", "2019年度报告及2020年度报告")),
    dict(text=CHANGE.replace("公司已", "如果公司已")),
    dict(text=CHANGE.replace("公司已", "公司拟于本月")),
    dict(text=CHANGE.replace("公司已", "公司仍在核查。公司已")),
])
def test_unmatched_period_or_proposed_action_keeps_penalty(kw):
    assert rules.FALSE in dynamic(**kw)["red"]


def registered(code, reason):
    record = next(rec for (key, why), rec in clear.verified().items() if key[0] == code and why == reason)
    def event(doc, facts):
        return dict(code=code, art=doc["id"], title=doc["title"], date=doc["date"], available_at=doc["date"],
                    text_sha256=doc.get("text_sha256", ""), actor="公司", facts=facts, active=3, level=3,
                    case="同案", kind="立案" if facts == [rules.CASE] else "处罚")
    return event(record["sources"][0], [reason]), event(record["proof"][0], [rules.FALSE])


def info(**kw):
    return dict(dict(audit=dict(opinion=clear.AUDIT_OK, disclosed="20250430"), effective_lifts=[],
                     active_st=False, pending_st=""), **kw)


def test_case_and_financial_penalty_have_separate_lifetimes():
    code = "300159.SZ"
    opening, penalty = registered(code, rules.CASE)
    data = info(audit=dict(opinion="带强调事项段的无保留意见", disclosed="20240427"))
    before = ev.summarize(code, S, B, clock(), data, [], [opening], [])
    assert before["red"] == [rules.CASE]
    before["legs"] = ["A"]
    prior = gate.receipt(report({code: before}), {})
    after = ev.summarize(code, S, B, clock(S+"2130"), data, [], [opening, penalty], [])
    assert after["red"] == [rules.FALSE]
    after["legs"] = ["A"]
    new = gate.receipt(report({code: after}, "NIGHT", clock(S+"2131")), dict(receipt=prior))
    assert new["red"][code] == [rules.FALSE]
    assert code not in new.get("case_sources", {})
    # 原件发生冲突时，不能继承先前的解除记录。
    penalty["text_sha256"] = "0"*64
    stale = ev.summarize(code, S, B, clock(B+"0832"), data, [], [opening, penalty], [])
    assert set(stale["red"]) == {rules.CASE, rules.FALSE}


@pytest.mark.parametrize("field", ["art", "date", "title", "code", "text_sha256", "available_at"])
def test_conflict_never_releases_historical_case(field):
    code = "300159.SZ"
    opening, penalty = registered(code, rules.CASE)
    if field == "art":
        opening["art"] += "1"
    elif field == "date":
        penalty[field] = "20230120"
    else:
        penalty[field] = B if field == "available_at" else penalty[field] + "1"
    clear.apply(None, code, B, clock(), info(), [opening, penalty], [])
    assert rules.CASE not in opening.get("clearance", {})


def test_same_issuer_unrelated_investigation_not_removed_from_retry():
    code = "300159.SZ"
    opening, penalty = registered(code, rules.CASE)
    another = dict(deepcopy(opening), art="AN2025110600000007", case="另案")
    data = info()
    before = ev.summarize(code, S, B, clock(), data, [], [opening, another], [])
    before["legs"] = ["A"]
    old = gate.receipt(report({code: before}), {})
    after = ev.summarize(code, S, B, clock(S+"2130"), data, [], [opening, penalty], [])
    after["legs"] = ["A"]
    new = gate.receipt(report({code: after}, "NIGHT", clock(S+"2131")), dict(receipt=old))
    assert set(new["red"][code]) == {rules.CASE, rules.FALSE}
    assert set(new["case_sources"][code]) == {another["art"]}


@pytest.mark.parametrize("bad", [dict(body_checked=False), dict(body_checked=True, text_sha256=""),
                                 dict(actor="控股股东"), dict(actor="子公司")])
def test_incomplete_source_or_wrong_actor_never_releases(bad):
    code = "300801.SZ"
    opening, _ = registered(code, rules.EXIT)
    opening.update(bad)
    clear.apply(None, code, B, clock(), info(), [opening], [])
    assert rules.EXIT not in opening.get("clearance", {})


@pytest.mark.parametrize("sentence,block", [
    ("本案尚未结案", True), ("决定继续调查", True), ("决定撤销行政处罚决定", True),
    ("公司撤回前述更正", True), ("股东个人决定撤回更正", False),
    ("如果决定继续调查则另行披露", False), ("公司申请撤销行政处罚决定", False),
])
def test_newer_conflicts_versus_conditional_wording(sentence, block):
    code = "300159.SZ"
    opening, _ = registered(code, rules.CASE)
    extra = dict(code=code, art="AN2025100800000001", actor="公司", title="关于调查进展的公告",
                 date="20251008", available_at="20251008")
    clear.record_decision(extra, sentence)
    clear.apply(None, code, B, clock(), info(), [opening, extra], [])
    assert (rules.CASE in rules.exclusions(info(), [opening, extra])) == block


def test_no_period_and_no_evidence_of_full_correction():
    assert rules.FALSE in dynamic(penalty=TEXT.replace("2020年度报告", "多期年度报告"))["red"]


@pytest.mark.parametrize("day,same,blocked", [
    ("20251008", True, True), ("20251008", False, False), ("20251108", True, False)
])
def test_reopened_case_only_overrides_its_own_past_decision(day, same, blocked):
    code = "300159.SZ"
    opening, penalty = registered(code, rules.CASE)
    opening.update(active=0, closed_by=penalty["art"])
    newer = dict(code=code, art="AN2025100800000001", actor="公司", title="关于恢复立案调查的公告",
                 date=day, available_at=day, case=opening["case"] if same else "另案")
    clear.record_decision(newer, "决定继续调查。")
    clear.apply(None, code, B, clock(), info(), [opening, newer], [])
    assert (rules.CASE in rules.exclusions(info(), [opening])) == blocked


@pytest.mark.parametrize("day,opinion,lift,blocked", [
    ("20260613", clear.AUDIT_OK, True, True),
    ("20260614", clear.AUDIT_OK, True, False),
    ("20260614", "保留意见", True, True),
    ("20260614", clear.AUDIT_OK, False, True),
])
def test_docket_requiring_financial_correction_also_requires_audit_lift_and_anniversary(day, opinion, lift, blocked):
    code = "002141.SZ"
    first, penalty = registered(code, rules.CASE)
    data = info(audit=dict(opinion=opinion, disclosed="20260429"),
                effective_lifts=["20250630"] if lift else [])
    clear.apply(None, code, day, clock(day+"0832"), data, [first, penalty], [])
    assert bool(rules.exclusions(data, [first, penalty])) == blocked
