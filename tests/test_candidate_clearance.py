"""逐公告解禁，不按证券放行，不修改任何计划比例。时间、正文和接口均隔离。"""
from copy import deepcopy

import pytest

from qmt_native_phase0 import qn_candidate_clearance as clear, qn_candidate_evidence as ev
from qmt_native_phase0 import qn_candidate_gate as gate, qn_candidate_rules as rules
from src import candidate_risk as risk
from tests.test_candidate_review import S, B, STOCK, article, clock, source
from tests.test_candidate_exclusions import report

DECISION = "中国证券监督管理委员会江苏监管局下发的《行政处罚决定书》（〔2024〕11号）"
TEXT = "本公司收到" + DECISION + "。经查，公司2020年度报告存在重大虚假记载，虚增营业收入。"
CHANGE = "根据" + DECISION + "，公司已完成对上述事项的会计差错更正及追溯调整。"
OTHERS = ("A", "C", "M", "L")


def dynamic(text=CHANGE, *, title="关于前期会计差错更正及追溯调整的公告",
            date="20241215", original="20241106", more=(), checked=None, penalty=TEXT):
    original_row = dict(article("关于公司收到中国证监会行政处罚决定书的公告", 1, original),
                        art="AN2024110500000001")
    correction = dict(article(title, 2, date), art="AN2024121400000002")
    api = source([original_row, *more])
    api.notices.return_value = {correction["art"]: correction}
    api.body.side_effect = lambda x, _: {original_row["art"]: penalty, correction["art"]: text}.get(x["art"], "")
    return dict(ev.inspect_candidate(api, STOCK, S, B, checked or clock()), legs=list(OTHERS))


def test_new_issuer_with_matched_correction_all_legs_and_no_weight_override():
    item = dynamic(checked=clock(B+"0835"))
    assert item["red"] == []
    closed = next(e for e in item["events"] if e.get("clearance"))
    assert closed["clearance"][rules.FALSE]["documents"] == ["AN2024121400000002"]
    assert closed["active"] == 0 and rules.FALSE in closed["facts"]
    data = gate.receipt(report({STOCK: item}, "PREOPEN", clock(B+"0836")), {})
    for leg in OTHERS:
        assert not risk.check(risk.decode(risk.encode(data)), leg, STOCK, S, B, B+"092000")
    assert not any("weight" in k or "budget" in k for k in data)


@pytest.mark.parametrize("kw", [
    {"text": ""}, {"text": CHANGE.replace("江苏", "浙江")}, {"text": CHANGE.replace("11号", "12号")},
    {"text": CHANGE.replace("已完成", "拟完成")}, {"text": CHANGE + "尚未完成全部更正。"},
    {"text": CHANGE.replace("公司已完成", "子公司已完成")},
    {"text": CHANGE + DECISION.replace("11号", "99号")}, {"text": "已完成更正。"},
    {"date": "20241105"}, {"date": S}, {"date": B}, {"original": "20241107"},
    {"title": "控股股东关于会计差错更正公告"}, {"title": "关于整改进展的公告"},
    {"title": "关于申请撤销其他风险警示的公告"},
])
def test_no_release_without_final_exact_prior_correction(kw):
    assert rules.FALSE in dynamic(**kw)["red"]


@pytest.mark.parametrize("fact", [rules.ST, rules.EXIT, rules.HALT, rules.CASE, rules.DISTRESS, rules.AUDIT, rules.FALSE])
def test_never_clear_a_second_fact(fact):
    stock = dynamic()
    evs = stock["events"] + [dict(art="AN2025110600000009", code=STOCK, date=S, available_at=S,
                                  title="新事件", facts=[fact], kind="其他", active=3)]
    assert rules.exclusions(stock["data"], evs) == [fact]


def test_month_boundary_including_leap_day():
    assert clear._anniversary("20240229") == "20250228"
    assert clear._anniversary("20230301") == "20240301"
    assert not dynamic()["red"]


def test_prior_block_does_not_vanish_on_outage_but_matching_document_can_clear():
    blocked = dynamic(text="")
    old = gate.receipt(report({STOCK: blocked}), {})
    missing = gate.receipt(report({}, "NIGHT", clock(S+"2135")), dict(receipt=old))
    assert missing["red"][STOCK] == [rules.FALSE]
    item = dynamic(checked=clock(B+"0835"))
    assert not gate.receipt(report({STOCK: item}, "PREOPEN", clock(B+"0836")), dict(receipt=missing))["red"]
    # 另一案或旧版无来源的红色不能被同一份证明撤销。
    for ids in ({}, {STOCK: {rules.FALSE: ["another"]}}):
        prior = dict(missing, risk_sources=ids)
        stock = deepcopy(item)
        assert gate.receipt(report({STOCK: stock}, "PREOPEN", clock(B+"0836")),
                            dict(receipt=prior))["red"][STOCK] == [rules.FALSE]


def test_new_same_issuer_investigation_survives_financial_correction():
    case = article("关于公司收到中国证监会立案告知书的公告", 3)
    assert dynamic(more=[case])["red"] == [rules.CASE]


def test_verified_references_require_complete_identity_time_and_name_status():
    for ((code, art, day, title), reason), record in clear.verified().items():
        info = dict(audit=dict(opinion=clear.AUDIT_OK, disclosed="20280420"), active_st=False,
                    pending_st="", effective_lifts=[record["lift"]] if record["lift"] else [])
        row = dict(code=code, art=art, date=day, title=title, available_at=day, facts=[reason])
        clear.apply(None, code, "20280509", clock("202805090832"), info, [row], [])
        assert row["clearance"][reason]["documents"] == [d["id"] for d in record["proof"]]
        for changed in [dict(art=art+"1"), dict(code="000001.SZ"), dict(date="20150101"), dict(title=title+"更正")]:
            other = dict(row, **changed)
            clear.apply(None, code, "20280509", clock("202805090832"), info, [other], [])
            assert "clearance" not in other
        for change in [dict(active_st=True), dict(pending_st="20280510"), dict(audit={}),
                       dict(audit=dict(disclosed="20270430", opinion="保留意见")),
                       dict(audit=dict(disclosed="20280509", opinion=clear.AUDIT_OK))]:
            clear.apply(None, code, "20280509", clock("202805090832"), dict(info, **change), [row], [])
            assert "clearance" not in row
        if record["lift"]:
            clear.apply(None, code, "20280509", clock("202805090832"), dict(info, effective_lifts=[]), [row], [])
            assert not row.get("clearance")
        if reason == rules.FALSE:
            prior = dict(info, audit=dict(disclosed=day, opinion=clear.AUDIT_OK))
            clear.apply(None, code, "20280509", clock("202805090832"), prior, [row], [])
            assert "clearance" not in row
        last = max(d["date"] for d in record["proof"])
        clear.apply(None, code, last, clock(last+"0832"), dict(info, audit=dict(
            disclosed="20150101", opinion=clear.AUDIT_OK)), [row], [])
        assert "clearance" not in row


def test_actual_name_change_and_no_early_lift():
    names = [dict(ann_date="20221231", start_date="20230101", name="*ST甲"),
             dict(ann_date="20230201", start_date="20230205", name="甲股份")]
    assert not clear.name_history(names, "20230204")
    assert clear.name_history(names, "20251101") == ["20230205"]


def test_same_code_does_not_release_wrong_announcement_or_future_effective_lift():
    a, reason = next(k for k, v in clear.verified().items() if v["kind"] == "audit")
    code, art, day, title = a
    event = dict(code=code, art=art, date=day, title=title, available_at=day, facts=[reason])
    info = dict(active_st=False, pending_st="", effective_lifts=["20220610"],
                audit=dict(opinion=clear.AUDIT_OK, disclosed="20220428"))
    for stamp in ("202206091900", "202206100830"):
        clear.apply(None, code, "20220610", clock(stamp), info, [event], [])
        assert bool(event.get("clearance")) == stamp.startswith("20220610")
    for bad in [dict(title="另一份文书"), dict(available_at="20220711")]:
        clear.apply(None, code, "20220711", clock("202207110831"), info, [event, dict(event, **bad)], [])
        assert "clearance" not in event


@pytest.mark.parametrize("change", ["计划", "如果", "若公司", "预计", "尚需", "仍在"])
def test_conditional_language_is_not_resolution(change):
    assert rules.FALSE in dynamic(change + CHANGE)["red"]


def test_disclosure_missing_or_different_issuer_never_deletes_risk():
    event = dynamic()["events"][0]
    for change in [dict(identity_conflict=True), dict(active_st=True), dict(pending_st=B)]:
        info = dict(dynamic()["data"], **change)
        clear.apply(None, STOCK, B, clock(), info, [event], [])
        assert rules.FALSE in rules.exclusions(info, [event])
