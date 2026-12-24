"""候选复核的串并行等价、原件变更及审计报告不再读原件。全部离线，不访问生产账本。"""

import json
import threading
from unittest.mock import MagicMock, Mock

import pytest

from qmt_native_phase0 import qn_candidate_evidence as ev, qn_candidate_review as review
from qmt_native_phase0 import qn_candidate_gate as gate, qn_candidate_rules as rules, qn_candidate_pdf as pdf
from qmt_native_phase0.qn_candidate_documents import DocumentBatch
from tests.test_candidate_review import S, B, STOCK, article, clock, source
from tests.test_candidate_documents import NIGHT, PRE, ROW, TEXT, PRIMARY, DOC

OTHER = "300438.SZ"


def test_two_sources_overlap_and_join_with_separate_sessions(monkeypatch, tmp_path):
    """任何一侧必须能够先完成。仅共享本轮已完整查到的公共日历。"""
    money, public = threading.Event(), threading.Event()
    actual, sessions = source().tushare, []
    rows = {STOCK: dict(name="示例", legs=["A"]), OTHER: dict(name="另一只", legs=["L"])}
    warning = article("关于公司股票将被实施退市风险警示的公告")
    calls = []

    def index(self, code, day, through):
        calls.append((code, day, through))
        assert not self.token
        sessions.append(self.session)
        public.set()
        assert money.wait(3)
        if code == OTHER:
            raise ev.EvidenceError("索引不可用")
        return [warning]

    def load(self, name, columns, **params):
        money.set()
        assert public.wait(3)
        assert self.session is not sessions[0]
        return actual(name, columns, **params)

    monkeypatch.setattr(review, "_public_token", lambda _: "test")
    monkeypatch.setattr(ev.ReviewSource, "announcement_file", index)
    monkeypatch.setattr(ev.Source, "tushare", load)
    monkeypatch.setattr(ev.ReviewSource, "body", lambda *_: "")
    monkeypatch.setattr(ev, "read_pdf", Mock(side_effect=TimeoutError()))
    for _ in range(2):
        money.clear()
        public.clear()
        result = review.collect(tmp_path, rows, S, B, "CLOSE", {}, clock)
        receipt = gate.receipt(dict(signal=S, buy=B, stage="CLOSE", checked_at=clock().isoformat(),
                                    stocks=result, picks=rows, missing=[]), {})
        assert receipt["red"][STOCK] == [rules.ST]
        assert OTHER not in receipt["covered"]
        assert "公告索引待核 " + OTHER in result[OTHER]["issues"]
    assert calls == [(STOCK, S, B), (OTHER, S, B)] * 2
    assert sum(c.args[0] == "trade_cal" for c in actual.call_args_list) == 2
    assert sum(c.args[0] == "fina_audit" for c in actual.call_args_list) == 4


def test_calendar_incomplete_or_mutated_rows_not_reused(monkeypatch):
    client = ev.ReviewSource(None, "test")
    client.bind(None, B, "20251110")
    client.calendars = {}
    days = [dict(exchange="SSE", cal_date=S, is_open=1), dict(exchange="SSE", cal_date=B, is_open=1)]
    mock = Mock(side_effect=[days[:1], days[:1] * 2, days, days[1:]])
    monkeypatch.setattr(ev.Source, "tushare", mock)
    def query(start):
        return client.tushare("trade_cal", tuple(days[0]), exchange="SSE", start_date=start, end_date=B)
    assert len(query(S)) == 1
    assert query(S)[-1]["cal_date"] == S
    assert query(S) == days
    query(S)[0]["is_open"] = 0
    assert query(S)[0]["is_open"] == 1
    assert query(B) == days[1:] and mock.call_count == 4


def pdf_client(batch):
    api = ev.ReviewSource(MagicMock(), "")
    api.bind(batch, S, B)
    api.body = Mock(side_effect=ev.TemporaryFetchError("断网"))
    response = api.session.request.return_value.__enter__.return_value
    response.status_code = 200
    response.headers = {}
    response.iter_content.return_value = [b"%PDF-test"]
    return api, response


def test_cache_requires_new_same_pdf_and_index_even_with_same_id(monkeypatch):
    batch = DocumentBatch(S, B)
    api, response = pdf_client(batch)
    worker = Mock(return_value=TEXT)
    monkeypatch.setattr(pdf, "worker", worker)
    first = api.evidence_text(ROW, NIGHT, [STOCK], [])
    assert first[0] == TEXT and first[1][0]["source"] == PRIMARY
    assert api.evidence_text(ROW, PRE, [STOCK], []) == first
    assert worker.call_count == 1 and api.session.request.call_count == 2
    assert not api.reused
    response.iter_content.return_value = [b"%PDF-new!"]
    worker.return_value = TEXT + "补充"
    assert api.evidence_text(ROW, PRE, [STOCK], [])[0] == worker.return_value
    assert worker.call_count == 2 and not batch.restore(ROW, [STOCK], PRE)
    assert not batch.pdf_only


@pytest.mark.parametrize("reason", ["错代码", "新时间", "损坏", "跨批次", "混合", "多附件"])
def test_no_pdf_fast_path_on_conflict(monkeypatch, reason):
    batch = DocumentBatch(S, B)
    api, _ = pdf_client(batch)
    worker = Mock(return_value=TEXT)
    monkeypatch.setattr(pdf, "worker", worker)
    api.evidence_text(ROW, NIGHT, [STOCK], [])
    record, aliases = ROW, [STOCK]
    if reason == "错代码":
        aliases = [OTHER]
    elif reason == "新时间":
        record = dict(ROW, indexed="2025-11-06 16:10:01")
    elif reason == "损坏":
        batch.items[ROW["art"]] = batch.items[ROW["art"]]._replace(text="被替换")
    elif reason == "跨批次":
        api.bind(batch, S, "20251110")
    else:
        batch = DocumentBatch(S, B)
        api.bind(batch, S, B)
        refs = [DOC] * (1 if reason == "混合" else 2)
        batch.remember(ROW, aliases, NIGHT, TEXT, refs, pdf_only=len(refs) > 1)
        assert not batch.pdf_only
    api.evidence_text(record, PRE, aliases, [])
    assert worker.call_count == 2


ANNUAL = article("示例:2024年年度审计报告", date="20250415", indexed="2025-04-14 18:00:00")


@pytest.mark.parametrize("title", [
    "示例:2024年年度审计报告", "示例:2024年度审计报告", "示例:审计报告", "示例:2024年度审计报告(更正后)",
    "示例:会计师事务所关于示例股份有限公司2024年度审计报告及财务报表", "示例:2024年度审计报告【审字〔2025〕001号】",
])
def test_audit_report_itself_is_never_opened(title):
    """原件动辄上百页，读不完会让审核一直停在待核。结论由结构化年审给出。"""
    client = source([dict(ANNUAL, title=title)])
    client.evidence_text = Mock(side_effect=AssertionError("不应再读审计报告原件"))
    result = ev.inspect_candidate(client, STOCK, S, B, NIGHT)
    assert not rules.need_text(title, "")
    assert not result["issues"] and not result["red"] and result["status"] == "已核对"
    assert not client.evidence_text.called and not client.body.called


@pytest.mark.parametrize("title", [
    "示例:董事会关于2024年度审计报告保留意见涉及事项影响已消除的专项说明",
    "示例:关于2024年度审计报告的补充公告", "示例:关于2024年年度审计报告的更正公告",
    "示例:2024年度审计报告(更正公告)", "示例:董事会关于非标准审计报告的专项说明",
    "示例:关于2024年度财务报表被出具无法表示意见审计报告", "示例:2024年度审计报告否定意见的说明",
    "示例:带持续经营重大不确定性段落的无保留意见审计报告", "示例:关于公司股票可能被实施退市风险警示暨年度审计报告风险提示",
])
def test_notices_about_an_audit_report_are_still_read(title):
    assert rules.need_text(title, "")


@pytest.mark.parametrize("audit", ["否定意见", "无法表示意见"])
def test_adverse_structured_audit_still_excludes_without_reading_report(audit):
    client = source([ANNUAL])
    old = client.tushare.side_effect
    def fetch(name, columns, **params):
        data = old(name, columns, **params)
        if name == "fina_audit":
            data[0]["audit_result"] = audit
        return data
    client.tushare = Mock(side_effect=fetch)
    client.evidence_text = Mock(side_effect=AssertionError("不应再读审计报告原件"))
    assert rules.AUDIT in ev.inspect_candidate(client, STOCK, S, B, NIGHT)["red"]


def test_missing_structured_audit_is_still_reported_as_unknown():
    """不读原件不等于默认没问题。结构化年审取不到时照旧列为待核。"""
    client = source([ANNUAL])
    old = client.tushare.side_effect
    client.tushare = Mock(side_effect=lambda name, columns, **params: (
        [] if name == "fina_audit" else old(name, columns, **params)))
    result = ev.inspect_candidate(client, STOCK, S, B, NIGHT)
    assert result["issues"] and result["status"] == "资料不足"


def test_audit_report_does_not_hide_a_real_notice(monkeypatch):
    client = source([ANNUAL, ROW])
    client.evidence_text = Mock(return_value=(TEXT, [DOC]))
    result = ev.inspect_candidate(client, STOCK, S, B, NIGHT)
    assert result["red"] == [rules.HALT]
    assert [c.args[0]["art"] for c in client.evidence_text.call_args_list] == [ROW["art"]]


def test_page_limit_rejects_before_reading_any_page(monkeypatch):
    import sys
    from types import SimpleNamespace
    page = Mock()
    page.extract_text.return_value = "正文"
    reader = SimpleNamespace(is_encrypted=False, pages=[page] * (pdf.MAX_PAGES + 1))
    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=lambda _: reader))
    with pytest.raises(ValueError):
        pdf.extract(b"%PDF-test")
    assert not page.extract_text.called
    reader.pages = [page] * pdf.MAX_PAGES
    assert pdf.extract(b"%PDF-test").count("正文") == pdf.MAX_PAGES
    reader.is_encrypted = True
    with pytest.raises(ValueError):
        pdf.extract(b"%PDF-test")
    with pytest.raises(ValueError):
        pdf.extract(b"%PDF-" + b"x" * pdf.MAX_BYTES)


def test_finished_result_of_older_rules_is_reviewed_again(tmp_path):
    """换上新规则后，旧规则下已经试满次数、停在待核的结果要重新核，不能一直挂着。"""
    rows = {STOCK: dict(name="示例", legs=["L"])}
    path = tmp_path / "reports/candidate_risk" / S / "latest.json"
    stuck = dict(ev.summarize(STOCK, S, B, clock(), {}, [], [], ["公告附件待核 " + ANNUAL["art"]]), **rows[STOCK])
    def gather(root, picks, signal, buy, stage, old, when):
        assert not old
        return {k: dict(ev.summarize(k, S, B, when(), {}, [], [], []), **v) for k, v in picks.items()}
    gather = Mock(side_effect=gather)
    def go(version):
        old = dict(format=review.FORMAT, rules=version, signal=S, buy=B, stage="CLOSE", attempt=review.MAX_TRIES,
                   checked=clock().timestamp(), checked_at=clock().isoformat(), readonly=True,
                   stocks={STOCK: stuck}, missing=[], picks=rows)
        old["receipt"] = dict(gate.receipt(old, {}), notice_issues=[STOCK], notice_exhausted=True)
        review.save(path, old)
        review.run(tmp_path, tmp_path, (S, B, "CLOSE"), [S, B], {}, clock, Mock(return_value=(rows, [])), gather)
        return review.load(path)
    assert go(review.REVIEW_RULES)["receipt"]["notice_issues"] == [STOCK] and not gather.called
    fresh = go(review.REVIEW_RULES - 1)
    assert gather.call_count == 1 and fresh["rules"] == review.REVIEW_RULES
    assert fresh["receipt"]["notice_issues"] == [] and fresh["receipt"]["covered"] == {STOCK: ["L"]}


def test_stuck_stock_does_not_block_next_stock_or_write_late(monkeypatch, tmp_path):
    import time
    release, returned = threading.Event(), threading.Event()
    batch = DocumentBatch(S, B)
    rows = {STOCK: dict(name="超时", legs=["A"]), OTHER: dict(name="正常", legs=["L"])}

    def fetch(code, signal, buy, seen, deadline, token, documents, calendars, last):
        if code == STOCK:
            release.wait(5)
            documents.rejected.add("迟到")
            returned.set()
        else:
            documents.rejected.add("当轮")
        return ev.summarize(code, signal, buy, seen, {}, [], [], []), last

    monkeypatch.setattr(review, "STOCK_SECONDS", 1.2)
    monkeypatch.setattr(review, "_public_token", lambda _: "test")
    monkeypatch.setattr(review, "_fetch_one", fetch)
    start = time.monotonic()
    try:
        result = review.collect(tmp_path, rows, S, B, "CLOSE", {}, clock, batch)
        assert time.monotonic() - start < 4 and not returned.is_set()
        receipt = gate.receipt(dict(signal=S, buy=B, stage="CLOSE", checked_at=clock().isoformat(),
                                    stocks=result, picks=rows, missing=[]), {})
        assert receipt["covered"] == {OTHER: ["L"]}
        assert result[STOCK]["issues"] == ["取证异常 TimeoutError"]
    finally:
        release.set()
    assert returned.wait(3)
    assert batch.rejected == {"当轮"} and result[STOCK]["issues"]


def test_stalled_index_does_not_force_unbounded_wait(monkeypatch):
    import time
    from concurrent.futures import Future
    client = source()
    indexes = ev.ReviewSource(None, "")
    indexes.until = time.monotonic()
    job = Future()
    with pytest.raises(TimeoutError):
        ev.filings(client, STOCK, S, B, NIGHT, [], index_job=(job, indexes))
    assert not job.done()


def test_late_l_reconciliation_updates_notice_only_and_preserves_stamp(tmp_path):
    folder = (tmp_path / review.L_FILE).parent / "l_reconciliation"
    folder.mkdir(parents=True)
    path = folder / (S + ".json")
    data = dict(version="candidate-risk-1", signal=S, buy=B, checked=S+"151802", red={}, covered={STOCK:["A"]})
    report = dict(receipt=data, checked=clock().timestamp())
    sent, cache = [], {}
    audit = dict(signal_date=S, planned_buy_date=B, status="MATCHED", changed_candidates=False,
                 reconciled_at=clock().isoformat(), tushare_first=STOCK)
    def send(**kwargs):
        path.write_text(json.dumps(dict(audit, **kwargs)))
        review._send_receipt(tmp_path, report, cache, clock(), sent.append)

    send(signal_date=B)
    send(planned_buy_date=S)
    send(reconciled_at=clock(B+"0832").isoformat())
    send(status="APPLYING")
    send(status="MISMATCH", changed_candidates=True, plan_replaced=False)
    assert sent == [dict(data, notice_l_result=None)]
    send()
    send()
    assert sent[-1] == dict(data, notice_l_result=STOCK) and len(sent) == 2
    send(status="MISMATCH", changed_candidates=True, plan_replaced=True, tushare_first="")
    assert len(sent) == 3 and sent[-1] == dict(data, notice_l_result="")
    assert "notice_l_result" not in data
