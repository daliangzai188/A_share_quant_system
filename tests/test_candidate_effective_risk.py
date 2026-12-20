"""候选资料归档、文书归属、盘前计划确实受影响及通知幂等。"""

from copy import deepcopy
from datetime import datetime
from unittest.mock import Mock

import pytest

from qmt_native_phase0 import qn_candidate_rules as rules, qn_candidate_gate as gate
from qmt_native_phase0 import qn_disclosures as disclosure
from src import candidate_risk as risk
from src.daemon import reports, plan_notice
from tests.test_candidate_exclusions import inspect, install, payload, report
from tests.test_candidate_review import S, B, STOCK, article, clock
from tests.test_open_plan_notification import notice, _notice_for_al


def event(fact):
    code, art, day, title = fact
    return disclosure.event(code, dict(art=art, date=day, title=title), day)


@pytest.mark.parametrize("start,finish", disclosure.CHECKED_CLOSURES.items())
def test_checked_document_pairs_require_both_exact_visible_filings(start, finish):
    opened, end = event(start), event(finish)
    assert opened["kind"] == "立案"
    for changed in [dict(code="123456.SZ"), dict(title="关于个人收到处罚决定书"),
                    dict(art="AN2025100100000000"), dict(date="20250101"),
                    dict(available_at=start[2])]:
        assert disclosure.resolve([deepcopy(opened), dict(end, **changed)])[0]["active"]
    result = disclosure.resolve([end, opened])
    assert not result[0]["active"] and result[0]["closed_by"] == finish[1]


@pytest.mark.parametrize("different", ["", "另外立案", "其他主体", "仅预告", "多案不全", "未终结"])
def test_final_decision_clears_only_same_issuer_and_full_case_numbers(different):
    title = "关于公司及实际控制人收到中国证监会立案告知书的公告"
    ids = "证监立案字1234567号、证监立案字1234568号"
    first = disclosure.event(STOCK, article(title), "20250101", ids)
    title = "关于公司及实际控制人收到行政处罚决定书的公告"
    text = "中国证监会决定对公司立案。" + ids + "。公司收到行政处罚决定书。本案现已调查、办理终结。对公司给予警告。"
    if different == "另外立案":
        text = text.replace("1234567", "1111111")
    if different == "其他主体":
        title = "关于控股股东收到行政处罚决定书"
    if different == "仅预告":
        title = "关于公司收到行政处罚事先告知书"
    if different == "多案不全":
        text = text.replace("证监立案字1234568号", "")
    if different == "未终结":
        text = text.replace("本案现已调查、办理终结", "本案尚未终结")
    final = disclosure.event(STOCK, article(title, 2), "20250102", text)
    assert bool(disclosure.resolve([first, final])[0]["active"]) == bool(different)


def test_case_retained_over_outage_then_remove_exact_investigation_only():
    item = dict(inspect("关于公司收到中国证监会立案告知书的公告"), legs=["A"])
    opened = item["events"][0]
    other = dict(opened, art="AN2025110600000002")
    item["events"].append(other)
    item["red"].append(rules.FALSE)
    first = gate.receipt(report({STOCK: item}), {})
    second = gate.receipt(report({}, "NIGHT", clock(S+"2110")), dict(receipt=first))
    close = dict(opened, red=[], closed_by="AN2025110700000001", active=0)
    item.update(red=[], events=[close], observed_at=clock(B+"0834").isoformat())
    third = gate.receipt(report({STOCK: item}, "PREOPEN", clock(B+"0835")), dict(receipt=second))
    assert set(third["red"][STOCK]) == {rules.CASE, rules.FALSE}
    assert third["case_sources"][STOCK] == [other["art"]]
    item.update(red=[], events=[dict(close, art=other["art"])])
    final = gate.receipt(report({STOCK: item}, "PREOPEN", clock(B+"0837")), dict(receipt=third))
    assert final["red"][STOCK] == [rules.FALSE]


def test_pdf_halt_header_does_not_negate_firm_start_or_bypass_conditions():
    header = "停牌起始日停牌期间停牌终止日复牌日688585上纬新材A股停牌2025/9/262、根据《自律监管指引第4号——停复牌》，"
    clause = "经向上海证券交易所申请，公司股票将于2025年9月26日（星期五）开市起停牌，自披露核查公告后复牌。"
    assert rules.halt_date(header + clause, "20250926") == "20250926"
    assert not rules.halt_date(header + "若公司未按时披露，" + clause, "20250926")
    assert not rules.halt_date(header + clause, "20250927")
    assert not rules.halt_date(header + clause.replace("公司股票", "公司可转债"), "20250926")
    assert not rules.halt_date(header + clause.replace("将于", "预计于"), "20250926")


def test_warning_avoided_is_not_a_new_st_notice():
    assert not inspect("关于重大事项公告", "由此避免了公司股票被实施退市风险警示处理。")["red"]
    assert rules.ST in inspect("关于重大事项公告", "曾避免了公司股票被实施退市风险警示处理，但本公司股票现将被实施风险警示。")["red"]


def plans_with_receipt(notice, monkeypatch, leg="A"):
    _notice_for_al(notice, leg=leg)
    notice.now = datetime(2026, 11, 18, 8, 50)
    a, l, m = (notice.plan["final_buy"]["ts_code"], notice.l_signal["ts_code"],
               notice.signal["candidates"][0]["ts_code"])
    val = payload({a: [leg], l: ["L"], m: ["M"]}, {}, "20261117", "20261118")
    install(monkeypatch, val)
    return a, l, m, val


@pytest.mark.parametrize("leg", ["A", "C"])
def test_formal_plan_only_once_and_only_when_otherwise_eligible(notice, monkeypatch, leg):
    a, l, m, val = plans_with_receipt(notice, monkeypatch, leg)
    monkeypatch.setattr(reports, "_c_candidate_status", lambda *_: ("NORMAL", ""))
    val["red"] = {a: [rules.CASE], l: [rules.HALT]}
    assert risk.RED not in notice.push("收盘")[1]
    body = notice.push("早盘")[1]
    assert body.count(risk.RED) == 2 and a in body and l in body
    notice.plan["ace_blocked_by_holdings"] = True
    notice.positions.append(dict(status="open", strategy_leg="L", ts_code="300123.SZ", shares=100))
    assert risk.RED not in notice.push("早盘")[1]


def test_preliminary_missing_and_inactive_signals_not_sent(notice, monkeypatch):
    a, l, m, val = plans_with_receipt(notice, monkeypatch)
    val.update(red={a: [rules.ST], l: [rules.ST]}, stage="NIGHT", checked="20261117220000")
    assert rules.ST not in notice.push("早盘")[1]
    val.update(red={l: [rules.HALT]}, stage="PREOPEN", checked="20261118083400")
    notice.config["strategy_l"]["enabled"] = False
    assert rules.HALT not in notice.push("早盘")[1]
    val.update(red={}, covered={})
    assert risk.RED not in notice.push("早盘")[1]


def test_m_only_first_eligible_not_unused_backup_or_ace_blocked(notice, monkeypatch):
    a, l, m, val = plans_with_receipt(notice, monkeypatch)
    other = "300300.SZ"
    val["covered"][other] = ["M"]
    notice.signal["candidates"].append(dict(ts_code=other, rank=2, name="备选"))
    val["red"] = {m: [rules.ST]}
    assert rules.ST not in notice.push("早盘")[1]
    notice.plan.update(final_buy=None)
    assert rules.ST in notice.push("早盘")[1]
    val["red"] = {other: [rules.ST]}
    assert rules.ST not in notice.push("早盘")[1]
    val["red"] = {m: [rules.ST], other: [rules.HALT]}
    body = notice.push("早盘")[1]
    assert body.count(risk.RED) == 1 and rules.HALT not in body


def test_failed_delivery_retries_and_metadata_changes_stay_silent(notice, monkeypatch, tmp_path):
    a, l, m, val = plans_with_receipt(notice, monkeypatch)
    val.update(red={l: [rules.ST]}, articles={l: "AN2025110112345678"})
    sink = Mock(side_effect=[False, True, True])
    dest = tmp_path / "notifications.json"

    def send(update=False):
        title, body, sections = reports._render_open_plan_notice(notice.plan, "早盘")
        return plan_notice.deliver_open_plan_notice(dest, val["buy"], "早盘", title, body, sections, sink,
                                                     exclusions_only=update)
    assert not send() and not dest.exists()
    assert send()
    assert "AN2025110112345678" in sink.call_args.args[2]
    val["articles"][l] = "AN2025110112345679"
    val["checked"] = "20261118090123"
    assert send(True) and sink.call_count == 2
    val["red"][a] = [rules.HALT]
    assert send(True) and sink.call_count == 3
    assert rules.HALT in sink.call_args.args[2] and rules.ST not in sink.call_args.args[2]
    assert send(True) and sink.call_count == 3


def test_explicit_joint_investigation_is_active_before_the_final_filing():
    text = ("公司及实际控制人分别收到中国证监会立案告知书，证监立案字1234567号、证监立案字1234568号。"
            "中国证监会决定对公司及公司实际控制人张某立案。")
    title = "关于公司及实际控制人收到中国证监会立案告知书的公告"
    assert rules.CASE in inspect(title, text)["red"]
    assert rules.CASE not in inspect(title, text.replace("决定对公司及公司", "决定对公司"))["red"]


def test_correction_after_morning_delivery_only_for_new_exclusion(notice, monkeypatch):
    a, l, m, value = plans_with_receipt(notice, monkeypatch)
    monkeypatch.setattr(reports, "_last_final_plan", notice.plan)
    notice.notify.return_value = True
    reports.push_open_plan_notification("早盘")
    assert notice.notify.call_count == 1
    reports._late_exclusion_notice()
    assert notice.notify.call_count == 1
    value["red"] = {a: [rules.ST]}
    reports._late_exclusion_notice()
    assert notice.notify.call_count == 2
    assert a in notice.notify.call_args.args[2] and rules.ST in notice.notify.call_args.args[2]
    reports._late_exclusion_notice()
    assert notice.notify.call_count == 2
    notice.state.unlink()


def test_already_zero_sized_ace_plan_does_not_trigger_red_message(notice, monkeypatch):
    a, l, m, value = plans_with_receipt(notice, monkeypatch)
    value["red"] = {a: [rules.ST]}
    notice.plan["live_sizing"]["shares"] = 0
    assert rules.ST not in notice.push("早盘")[1]
