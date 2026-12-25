"""七类红线、跨轮取证、真实候选入口与意图执行器隔离测试。"""

import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from qmt_native_phase0 import qn_candidate_rules as rules, qn_candidate_gate as gate
from qmt_native_phase0 import qn_candidate_review as review, qn_candidate_pdf as pdf
from qmt_native_phase0 import qn_candidate_evidence as evidence
from src import candidate_risk as risk
from src.daemon import plans, reports
from tests.test_candidate_review import source, article, clock, S, B, STOCK
from tests import test_broker_execution_service as broker_test
from tests.test_equity_curve_stop import make_engine
from tests.test_open_plan_notification import notice, _notice_for_al


def inspect(title, text="", date=S):
    api = source([article("示例:" + title, date=date, indexed="2025-11-06 17:00:00")])
    api.body.return_value = text
    return evidence.inspect_candidate(api, STOCK, S, B, clock())


@pytest.mark.parametrize(
    "title,text,expected",
    [
        ("关于公司收到中国证券监督管理委员会立案告知书的公告", "", rules.CASE),
        ("关于收到中国证监会行政处罚决定书", "经查，本公司2024年年度报告存在重大虚假记载。", rules.FALSE),
        ("关于公司股票可能被实施退市风险警示的提示性公告", "", rules.ST),
        ("关于股票存在终止上市风险的公告", "", rules.EXIT),
        ("关于现金选择权的提示性公告", "公司股票自2025年11月10日开市起连续停牌。", rules.HALT),
        ("公司年度财务报表被出具无法表示意见审计报告", "", rules.AUDIT),
        ("公司财务报告被出具否定意见的审计报告", "", rules.AUDIT),
        ("关于公司持续经营能力存在重大不确定性的公告", "", rules.DISTRESS),
        ("法院裁定受理公司破产重整的公告", "", rules.DISTRESS),
        ("关于重大事项公告", "本公司股票可能被实施其他风险警示。", rules.ST),
    ],
)
def test_seven_confirmed_issuer_facts(title, text, expected):
    result = inspect(title, text)
    assert expected in result["red"]
    assert result["events"][0]["red"]


@pytest.mark.parametrize(
    "title",
    [
        "股东个人被证监会立案调查",
        "控股股东收到中国证监会立案告知书",
        "关于公司收到立案告知书",
        "公司不存在财务造假",
        "关于股票不会被实施风险警示的公告",
        "董事会就是否可能终止上市的说明",
        "申请撤销其他风险警示",
        "可转换债券停牌的公告",
        "公司股票复牌的公告",
        "股票停牌前交易情况说明",
        "关于内部控制被出具否定意见审计报告",
        "公司股票可能停牌的公告",
        "公司被申请预重整的提示性公告",
        "参股公司破产重整的公告",
        "关于公司年度业绩预告修正的公告",
        "股价异常波动公告",
        "关于收到行政处罚事先告知书",
    ],
)
def test_not_red(title):
    assert not inspect(title)["red"]


def test_not_published_not_active_or_already_resolved():
    assert not inspect("股票停牌公告", "股票自2025年10月21日开市起停牌。")["red"]
    api = source([article("关于公司股票可能被实施其他风险警示", indexed="2025-11-06 20:00:00")])
    assert not evidence.inspect_candidate(api, STOCK, S, B, clock())["red"]
    matching = [
        dict(article(title, date=day), art=art) for art, (_, day, title, _) in evidence.VERIFIED.items()
    ]
    for n, expected in [(1, [rules.CASE]), (2, [])]:
        assert evidence.inspect_candidate(source(matching[:n]), STOCK, S, B, clock())["red"] == expected
    assert rules.exclusions(dict(audit=dict(opinion="无法表示意见")), []) == [rules.AUDIT]
    assert not rules.exclusions(dict(audit=dict(opinion="保留意见")), [])


def test_halt_start_not_registration_end_date_or_hypothetical():
    clause = "股权登记日为2025年11月7日，公司股票自2025年11月10日开市起连续停牌。"
    assert rules.halt_date(clause, B) == "20251110"
    assert (
        rules.halt_date(
            "本次配股认购期间，即2025年11月7日（T+1日）至2025年11月14日（T+6日），公司股票停牌", B
        )
        == B
    )
    for bad in [
        "若公司未按时披露，公司股票于2025年11月10日停牌。",
        "可转债自2025年11月7日停牌。",
        "公司预计股票将自2025年11月10日停牌。",
        "公司股票自2025年11月31日停牌。",
    ]:
        assert not rules.halt_date(bad, B)


def report(stocks, stage="CLOSE", when=None):
    return dict(
        stage=stage,
        signal=S,
        buy=B,
        checked_at=(when or clock()).isoformat(),
        stocks=stocks,
        picks=stocks,
        missing=[],
    )


def test_red_sticks_through_outage_and_replacement_and_cannot_leak_to_new_day():
    stock = dict(inspect("公司股票将被实施退市风险警示"), legs=["A", "M递补2"])
    first = gate.receipt(report({STOCK: stock}), {})
    second = gate.receipt(report({}, "NIGHT", clock(S + "2110")), {"receipt": first})
    stock.update(red=[], issues=["取证异常 TimeoutError"], observed_at=clock(B + "0834").isoformat())
    third = gate.receipt(report({STOCK: stock}, "PREOPEN", clock(B + "0835")), {"receipt": second})
    assert STOCK not in third["covered"]
    for leg in "ACML":
        assert risk.check(third, leg, STOCK, S, B, B + "092000").startswith(risk.RED)
    assert risk.check(third, "L", STOCK, B, "20251110", "20251110091000") == risk.PENDING


def payload(covered, red=None, signal=S, buy=B):
    return dict(
        version=risk.VERSION,
        signal=signal,
        buy=buy,
        checked=buy + "083500",
        red=red or {},
        covered=covered,
        stage="PREOPEN",
    )


@pytest.mark.parametrize("title", [
    "关于公司收到立案告知书", "关于公司及相关责任人收到行政处罚决定书的公告", "关于收到行政处罚事先(听证)告知书的公告",
    "重整计划(草案)", "关于申请撤销公司股票退市风险警示的公告", "关于公司股票可能被终止上市的风险提示公告",
])
def test_unread_original_gets_no_permission(title):
    lost = inspect(title)
    assert list(lost["unread"].values()) == ["示例:" + title]
    assert gate.blocked(lost, STOCK) and not gate.failed(lost, STOCK)
    read = inspect(title, "公司收到通知，内容见原文。")
    assert read["unread"] == {} and not gate.blocked(read, STOCK)


@pytest.mark.parametrize("title", [
    "联合资信评估股份有限公司关于示例股份有限公司被中国证券监督管理委员会立案的公告", "独立董事关于公司股票是否存在被实施其他风险警示的独立意见",
    "关于公司招股说明书等申请文件如存在虚假记载之回购承诺事项", "关于董事收到行政处罚决定书的公告", "关于子公司收到行政处罚决定书的公告",
    "关于收到浙江证监局责令改正决定的整改报告", "2024年年度审计报告", "关于股票复牌的公告", "关于收到结案告知书的公告",
])
def test_other_unread_titles_only_keep_the_note(title):
    stock = inspect(title)
    assert stock["unread"] == {} and not gate.blocked(stock, STOCK)


def install(monkeypatch, value):
    monkeypatch.setattr(risk, "_stamp", lambda: value["buy"] + "092000")
    fake = SimpleNamespace(candidate_risk_feed=lambda: risk.encode(value))
    monkeypatch.setitem(sys.modules, "qn_host", fake)
    return fake


@pytest.mark.parametrize("raw", ["", "bad", "NONE|{}", "v1|{}", None])
def test_receipt_integrity_no_reuse_or_early_read(monkeypatch, raw):
    value = payload({STOCK: ["M"]})
    fake = install(monkeypatch, value)
    assert not risk.candidate_reason("M", STOCK, S, B)
    assert risk.candidate_reason("A", STOCK, S, B) == risk.PENDING
    assert risk.candidate_reason("M", STOCK, "20251105", B) == risk.PENDING
    assert risk.check(value, "M", STOCK, S, B, B + "083400") == risk.PENDING
    fake.candidate_risk_feed = lambda: raw
    assert risk.candidate_reason("M", STOCK, S, B) == (risk.PENDING if raw is not None else "")


def test_yellow_or_orange_does_not_block_and_m_keeps_rank(monkeypatch):
    stock = dict(inspect("关于公司收到立案告知书", "公司收到通知，内容见原文。"), legs=["M递补2"])
    assert stock["level"] == 2 and not stock["red"]
    stock["observed_at"] = clock(B + "0834").isoformat()
    val = gate.receipt(report({STOCK: stock}, "PREOPEN", clock(B + "0840")), {})
    val["red"]["600001.SH"] = [rules.ST]
    install(monkeypatch, val)
    original = dict(
        signal_date=S, candidates=[dict(ts_code="600001.SH", rank=1), dict(ts_code=STOCK, rank=2)]
    )
    selected, notes = risk.filter_m(original, B)
    assert selected["ts_code"] == STOCK and selected["candidates"][0]["rank"] == 2
    assert len(original["candidates"]) == 2 and len(notes) == 1


@pytest.mark.parametrize("leg", ["A", "C"])
def test_red_removed_before_combined_plan_no_fallback(monkeypatch, leg):
    engine = make_engine(allowed=True)
    row = dict(
        strategy_leg=leg,
        ts_code=STOCK,
        signal_date="20260918",
        side="BUY",
        planned_order_date="20260921",
        reference_price=10.0,
        round_lot_shares=100,
    )
    second = [dict(row, strategy_leg="C", ts_code="600001.SH")] if leg == "A" else []
    engine.load_latest_abc_orders = lambda: (None, pd.DataFrame([row] + second))
    proof = payload({STOCK: [leg], "600001.SH": ["C"]}, {STOCK: [rules.EXIT]}, "20260918", "20260921")
    install(monkeypatch, proof)
    _, decisions, orders = engine.build_mode1_plan("20260921")
    assert orders.empty and any(risk.RED in reason for reason in decisions.reason)
    proof["red"].clear()
    assert list(engine.build_mode1_plan("20260921")[2].strategy_leg) == [leg]


def test_l_no_fallback_and_no_false_budget(monkeypatch, notice):
    from src import rolling_signal_store
    from src.strategy_l import L_VERSION

    _notice_for_al(notice, leg="A")
    plan = notice.plan
    sig, buy = plan["signal_date"], plan["action_date"]
    a = plan["final_buy"]["ts_code"]
    code = notice.l_signal["ts_code"]
    val = payload({code: ["L"], a: ["A"]}, {code: [rules.HALT], a: [rules.ST]}, sig, buy)
    install(monkeypatch, val)
    title, body, _ = reports._render_open_plan_notice(plan, "早盘")
    assert risk.RED in body and "不递补" in body and "分仓】" not in body
    signal = dict(signal_date=sig, ts_code=code, status="SIGNAL_READY", l_allowed=True, l_version=L_VERSION)
    monkeypatch.setattr(rolling_signal_store, "latest_signal_for_buy_date", lambda *_: signal)
    assert plans._l_plan_signal(buy, calendar_loader=lambda: ([sig, buy], None)) is None
    val["red"].clear()
    assert plans._l_plan_signal(buy, calendar_loader=lambda: ([sig, buy], None)) == signal


@pytest.mark.parametrize("leg", ["A", "C", "M", "L"])
def test_all_buy_channels_reject_at_executor_and_exit_still_works(tmp_path, monkeypatch, leg):
    test = broker_test.IntentBrokerExecutionServiceTests()
    service, adapter = test._service(tmp_path / "mock.sqlite3")
    request = replace(test._request(), strategy_leg=leg)
    install(
        monkeypatch,
        payload(
            {request.ts_code: [leg]},
            {request.ts_code: [rules.ST]},
            request.signal_date,
            request.business_date,
        ),
    )
    proxy = service.proxy(lambda: adapter)
    try:
        sent = proxy.place_order(request)
        assert not sent.accepted and "CANDIDATE_RISK" in sent.message and not adapter.calls
        sold = proxy.place_order(
            replace(request, side="SELL", purpose="CLOSE", source_key="SELL", remark="卖出")
        )
        assert sold.accepted and adapter.calls == ["place:卖出"]
    finally:
        service.shutdown()


def test_pdf_fallback_and_duplicate_ids(monkeypatch):
    rec = article("关于公司股票停复牌的提示性公告")
    api = source([rec])
    api.session = Mock()
    api.body.side_effect = evidence.EvidenceError("正文缺失")
    read = Mock(return_value=("公司股票将自2025年11月7日开市起停牌。", dict(sha256="example")))
    monkeypatch.setattr(evidence, "read_pdf", read)
    found = evidence.inspect_candidate(api, STOCK, S, B, clock())
    assert found["red"] == [rules.HALT] and found["events"][0]["attachments"]
    api.body.side_effect = evidence.EvidenceError("正文编号不符")
    failed = evidence.inspect_candidate(api, STOCK, S, B, clock())
    assert not failed["red"] and failed["issues"] and read.call_count == 1
    for link in ["http://malicious.invalid/fake.pdf", "https://pdf.dfcfw.com/pdf/H2_AN111111111111_1.pdf"]:
        with pytest.raises(ValueError):
            pdf.documents({"attach_url": link}, rec["art"])


def test_actual_round_writes_receipt_without_pushing_raw_candidates(tmp_path):
    result = dict(inspect("公司股票可能被实施其他风险警示"), legs=["A"], name="示例")
    writer = Mock()
    for time in [S + "1800", S + "1810", B + "0840"]:
        review.run(
            tmp_path,
            tmp_path,
            review.window(clock(time), [S, B]),
            [S, B],
            {},
            lambda: clock(time),
            lambda *_: ({STOCK: dict(legs=["A"], name="示例")}, []),
            lambda *_: {STOCK: dict(result, observed_at=clock(time).isoformat())},
            writer=writer,
        )
    assert writer.call_args.args[0]["red"] == {STOCK: [rules.ST]}
    assert writer.call_args.args[0]["stage"] == "PREOPEN" and writer.call_count >= 2
    assert not (tmp_path / "reports" / "candidate_risk" / S / "notified.json").exists()


def test_atomic_transport_real_reader_and_shadow_isolation(monkeypatch):
    from qmt_native.inqmt import qn_host
    from contextlib import nullcontext

    registry = {}

    def put(key, name, reserved, kind, text):
        registry[(key, name)] = text

    reader = Mock(side_effect=lambda key, name: (registry[(key, name)], 1))
    mock = SimpleNamespace(
        HKEY_CURRENT_USER=0,
        KEY_SET_VALUE=2,
        REG_SZ=1,
        CreateKeyEx=lambda root, key, *args: nullcontext(key),
        OpenKey=lambda root, key: nullcontext(key),
        SetValueEx=put,
        QueryValueEx=reader,
    )
    monkeypatch.setitem(sys.modules, "winreg", mock)
    publish = payload({STOCK: ["A"]}, {STOCK: [rules.AUDIT]})
    gate.publish(publish)
    shim = install(monkeypatch, publish)
    shim.candidate_risk_feed = qn_host._qn_candidate_reader(False)
    assert not risk.candidate_reason("A", STOCK, S, B)
    assert not reader.called
    shim.candidate_risk_feed = qn_host._qn_candidate_reader(True)
    assert risk.candidate_reason("A", STOCK, S, B).startswith(risk.RED)
    assert reader.call_args.args == (qn_host.QN_SWITCH_KEY, risk.VALUE)
    registry[(qn_host.QN_SWITCH_KEY, risk.VALUE)] += "x"
    assert risk.candidate_reason("A", STOCK, S, B) == risk.PENDING
    reader.side_effect = OSError
    assert risk.candidate_reason("A", STOCK, S, B) == risk.PENDING


def test_only_current_round_can_issue_final_receipts(monkeypatch):
    result = dict(inspect("大股东被证监会立案"), legs=["A"])
    close = gate.receipt(report({STOCK: result}), {})
    assert not risk.check(close, "A", STOCK, S, B, S + "190000", preview=True)
    assert risk.check(close, "A", STOCK, S, B, B + "092000") == risk.PENDING
    with pytest.raises(ValueError):
        gate.receipt(report({STOCK: result}, "PREOPEN", clock(B + "0840")), {})
    result.update(observed_at=clock(B + "0834").isoformat(), issues=["公告索引待核 " + STOCK])
    assert not gate.receipt(report({STOCK: result}, "PREOPEN", clock(B + "0840")), {})["covered"]


def test_issuer_ambiguity_and_different_annual_opinion():
    assert not inspect("收到中国证券监督管理委员会立案告知书")["red"]
    assert not inspect("关于公司收到问询函", "若公司发生重大违法，公司股票将可能被实施退市风险警示。")["red"]
    assert not inspect("关于公司收到中国证监会行政处罚决定书", "本公司保证本公告内容没有虚假记载。")["red"]
    assert not inspect("董事会关于内部控制审计报告被出具否定意见的说明")["red"]
    assert not inspect("公司股票预计停牌的公告", "若无法按期披露，本公司股票预计于2025年11月10日停牌。")[
        "red"
    ]
    event = dict(
        code=STOCK, available_at=S, facts=[rules.AUDIT], active=2, kind="审计公告待核", title="无法表示意见"
    )
    assert not rules.exclusions({"audit": {"opinion": "标准无保留意见", "disclosed": B}}, [event])


def test_future_or_other_issuer_pdf_cannot_produce_red(monkeypatch):
    rec = article("公司股票停复牌提示")
    api = source([rec])
    api.session = Mock()
    api.body.side_effect = evidence.EvidenceError("正文时间待核")
    read = Mock()
    monkeypatch.setattr(evidence, "read_pdf", read)
    assert api.evidence_text(rec, clock(), [STOCK], []) == ("", [])
    assert not read.called
    link = "https://pdf.dfcfw.com/pdf/H2_" + rec["art"] + "_2.pdf"
    api.body.side_effect = None

    def text(*_):
        api._attachments = pdf.documents({"attach_list_ch": [{"attach_url": link}]}, rec["art"])
        return "公告正文，详见附件。"

    api.body.side_effect = text
    read.return_value = ("公司股票将自2025年11月7日开市起停牌。", dict(source=link, sha256="example"))
    assert evidence.inspect_candidate(api, STOCK, S, B, clock())["red"] == [rules.HALT]
    assert read.call_args.args[1] == link


def test_m_does_not_promote_a_lower_rank_over_an_unchecked_stock(monkeypatch):
    proof = payload({STOCK: ["M"]})
    install(monkeypatch, proof)
    signal = {
        "signal_date": S,
        "candidates": [{"rank": 1, "ts_code": "600002.SH"}, {"rank": 2, "ts_code": STOCK}],
    }
    assert risk.filter_m(signal, B)[0] is None
