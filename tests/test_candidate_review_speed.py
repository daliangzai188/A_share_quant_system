"""候选复核的串并行等价、原件变更及长年审缺口。全部离线，不访问生产账本。"""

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
ANNUAL["displayed"] = ANNUAL["indexed"]
OPINION = ("审计报告示例审字第123456号示例股份有限公司全体股东：一、审计意见"
           "我们审计了示例股份有限公司2024年12月31日的资产负债表及2024年度利润表。"
           "我们认为，上述报表在所有重大方面公允反映了公司的情况。二、形成审计意见的基础")
END = "如果披露不充分，我们应当发表非无保留意见。中国注册会计师：示例\n二〇二四年四月十五日"


def run_long(monkeypatch, *, body=OPINION, text=OPINION, tail=END, audit=ev.AUDIT_OK, **extra):
    server = source([ANNUAL])
    old = server.tushare.side_effect
    def fetch(name, columns, **params):
        data = old(name, columns, **params)
        if name == "fina_audit":
            data[0]["audit_result"] = audit
        return data
    api, _ = pdf_client(DocumentBatch(S, B))
    del api.body
    api.tushare = Mock(side_effect=fetch)
    api.announcement_file = server.announcement_file
    values = dict(art_code=ANNUAL["art"], eitime=ANNUAL["indexed"], notice_title=ANNUAL["title"],
                  page_size=36, notice_date="2025-04-15", notice_content=body,
                  security=[dict(stock=STOCK[:6], short_name="示例")])
    values.update(extra)
    api.fetch = Mock(return_value=dict(data=values))
    def worker(payload, left, *, audit=False):
        if audit:
            return dict(pages=122, prefix=[text, tail])
        raise ValueError("页数超限")
    monkeypatch.setattr(pdf, "worker", worker)
    result = ev.inspect_candidate(api, STOCK, S, B, NIGHT)
    assert not api.batch.items and api.fetch.call_count == 1
    assert result["status"] == "资料不足" and result["issues"]
    return result


def test_audit_opinion_is_partial_not_full_and_flags_bad_year(monkeypatch):
    result = run_long(monkeypatch)
    note = result["audit_sections"][ANNUAL["art"]]
    assert note["opinion_matched"] and not note["complete"]
    assert note["signature_year"] == "2024" and "不符" in note["detail"]
    assert not result["red"] and "公告正文待核 " + ANNUAL["art"] in result["issues"]
    assert OPINION not in json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize("extra", [
    dict(security=[dict(stock=OTHER[:6], short_name="示例")]),
    dict(notice_date="2025-04-16"), dict(eitime="2025-04-14 18:00:01"),
    dict(notice_title="示例:2023年度审计报告"), dict(art_code="AN202612000002"),
    dict(text=OPINION.replace("123456", "123457")), dict(text=OPINION.replace("示例股份", "另一个股份")),
    dict(body=OPINION.replace("利润表", "现金流量表")), dict(text=OPINION.replace("公允反映", "不能公允反映")),
    dict(tail="与持续经营相关的重大不确定性"), dict(text="证券代码：" + OTHER[:6] + OPINION),
])
def test_ambiguous_or_conflicting_audit_never_confirmed(monkeypatch, extra):
    s = run_long(monkeypatch, **extra)
    assert not s.get("audit_sections", {}).get(ANNUAL["art"], {}).get("opinion_matched")


@pytest.mark.parametrize("audit", ["否定意见", "无法表示意见"])
def test_adverse_structured_audit_cannot_be_lifted_by_excerpt(monkeypatch, audit):
    s = run_long(monkeypatch, audit=audit)
    assert "audit_sections" not in s and rules.AUDIT in s["red"]


def test_oversize_extract_cannot_be_confused_with_full_attachment(monkeypatch):
    import sys
    from types import SimpleNamespace
    page = Mock()
    page.extract_text.return_value = "审计正文节选"
    reader = SimpleNamespace(is_encrypted=False, pages=[page] * 122)
    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=lambda _: reader))
    with pytest.raises(ValueError):
        pdf.extract(b"%PDF-test")
    assert not page.extract_text.called
    info = pdf.extract(b"%PDF-test", audit=True)
    assert info["pages"] == 122 and len(info["prefix"]) == page.extract_text.call_count == 12
    reader.pages = [page] * 60
    assert pdf.extract(b"%PDF-test") == pdf.extract(b"%PDF-test", audit=True)
    reader.is_encrypted = True
    with pytest.raises(ValueError):
        pdf.extract(b"%PDF-test", audit=True)
    with pytest.raises(ValueError):
        pdf.extract(b"%PDF-" + b"x" * pdf.MAX_BYTES, audit=True)


def test_with_little_time_left_use_original_pdf_check(monkeypatch):
    import time
    api, _ = pdf_client(DocumentBatch(S, B))
    api._audit_url = PRIMARY
    api.until = time.monotonic() + 10
    worker = Mock(return_value=TEXT)
    monkeypatch.setattr(pdf, "worker", worker)
    assert pdf.read_pdf(api, PRIMARY, [STOCK])[0] == TEXT
    assert worker.call_args.kwargs == {}


def test_conflicting_signer_never_changes_existing_red(monkeypatch):
    result = run_long(monkeypatch, tail=END)
    result.update(legs=["A"])
    report = dict(signal=S, buy=B, stage="NIGHT", checked_at=NIGHT.isoformat(),
                  stocks={STOCK:result}, picks={STOCK:dict(legs=["A"])}, missing=[])
    old = dict(receipt=dict(version=gate.VERSION, signal=S, buy=B, red={STOCK:[rules.CASE]}))
    assert gate.receipt(report, old)["red"][STOCK] == [rules.CASE]


def test_opinion_short_name_or_document_number_alone_is_insufficient(monkeypatch):
    body = OPINION.replace("示例股份有限公司2024年", "其他股份有限公司2024年")
    result = run_long(monkeypatch, body=body, text=body)
    assert not result["audit_sections"][ANNUAL["art"]]["opinion_matched"]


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
