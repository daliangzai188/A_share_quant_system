"""同批原件和夜间增量。虚拟北京时间、模拟响应，禁止读取生产凭据或请求真实网络。"""
from unittest.mock import Mock

import pytest
import requests

from qmt_native_phase0 import qn_candidate_evidence as ev, qn_candidate_review as review
from qmt_native_phase0 import qn_candidate_rules as rules
from qmt_native_phase0.qn_candidate_documents import DocumentBatch
from tests.test_candidate_review import S, B, CODE, OLD, STOCK, article, clock, source

NIGHT = clock(S + "2130")
AM = clock(B + "0815")
PRE = clock(B + "0832")
ROW = article("示例:股票异常波动暨停牌核查公告", date=S, indexed="2025-11-06 16:10:00")
LATE = dict(ROW, indexed="2025-11-06 22:44:55")
TEXT = "证券代码：300437 本公司股票将自2025年11月7日开市起停牌。"
PRIMARY = "https://pdf.dfcfw.com/pdf/H2_" + ROW["art"] + "_1.pdf"
DOC = dict(source=PRIMARY, sha256="1" * 64)


def api_for(batch, rows=(ROW,)):
    api = source(rows)
    api.session = Mock()
    api.bind(batch, S, B)
    api.body.side_effect = ev.TemporaryFetchError("网络超时")
    return api


@pytest.fixture
def saved(monkeypatch):
    batch = DocumentBatch(S, B)
    api = api_for(batch)
    download = Mock(return_value=(TEXT, DOC.copy()))
    monkeypatch.setattr(ev, "read_pdf", download)
    assert api.evidence_text(ROW, NIGHT, [STOCK], []) == (TEXT, [DOC])
    download.side_effect = TimeoutError()
    return batch


def test_transport_outage_requires_current_index_and_fresh_inspection(saved, monkeypatch):
    api = api_for(saved)
    actual = ev.inspect_candidate(api, STOCK, S, B, PRE)
    assert actual["red"] == [rules.HALT]
    assert actual["reused_documents"][ROW["art"]]["observed"] == NIGHT.isoformat()
    assert actual["issues"] and api.body.called
    api = api_for(saved, [])
    assert not ev.inspect_candidate(api, STOCK, S, B, PRE)["red"]
    api.announcement_file.side_effect = ev.EvidenceError("中断")
    result = ev.inspect_candidate(api, STOCK, S, B, PRE)
    assert not result["red"] and any("公告索引待核" in s for s in result["issues"])
    assert not api.body.called
    assert api_for(DocumentBatch(S, B)).evidence_text(ROW, PRE, [STOCK], []) == ("", [])


@pytest.mark.parametrize("change", [
    dict(art="AN2025110600000002"), dict(title="更正公告"), dict(date=B), dict(visible=B),
    dict(indexed="2025-11-06 16:10:01"), dict(displayed="2025-11-07 08:33:00"),
    dict(indexed=""), dict(indexed="bad"),
])
def test_identity_conflict_never_uses_old_text(saved, change):
    api = api_for(saved)
    assert not api.evidence_text(dict(ROW, **change), PRE, [STOCK], [])[0]
    if "art" not in change:
        assert not api.evidence_text(ROW, PRE, [STOCK], [])[0]


def test_wrong_code_period_or_corrupt_original(saved):
    assert not saved.restore(ROW, [STOCK], NIGHT)
    assert not saved.restore(ROW, [STOCK], clock(B + "0912"))
    api = api_for(saved)
    api.bind(saved, S, "20251110")
    assert not api.evidence_text(ROW, PRE, [STOCK], [])[0]
    assert not saved.restore(ROW, [CODE, OLD], PRE)
    assert not saved.restore(ROW, [STOCK], PRE)
    clean = DocumentBatch(S, B)
    clean.remember(ROW, [STOCK], NIGHT, TEXT, [DOC])
    clean.items[ROW["art"]] = clean.items[ROW["art"]]._replace(text=TEXT + "更正")
    assert not clean.restore(ROW, [STOCK], PRE)


@pytest.mark.parametrize("corrupt", [
    dict(source=PRIMARY + "?x"), dict(source=PRIMARY.replace("_1.pdf", "_11.pdf")),
    dict(sha256="2" * 64),
])
def test_changed_attachment_cannot_be_reused(saved, corrupt):
    saved.remember(ROW, [STOCK], AM, TEXT, [dict(DOC, **corrupt)])
    assert not saved.restore(ROW, [STOCK], PRE)


@pytest.mark.parametrize("error", [ValueError("附件主体待核"), FileNotFoundError(), requests.exceptions.SSLError()])
def test_pdf_errors_do_not_fall_back(saved, monkeypatch, error):
    monkeypatch.setattr(ev, "read_pdf", Mock(side_effect=error))
    issues = []
    assert not api_for(saved).evidence_text(ROW, PRE, [STOCK], issues)[0]
    assert issues and not saved.restore(ROW, [STOCK], PRE)


@pytest.mark.parametrize("error", ["正文编号不符", "正文标题不符", "正文时间待核", "公告正文访问受限",
                                   "公告正文响应不完整", "正文缺页或重复"])
def test_identity_access_and_parse_errors_not_retried_from_memory(saved, error):
    api = api_for(saved)
    api.body.side_effect = ev.EvidenceError(error)
    assert not api.evidence_text(ROW, PRE, [STOCK], [])[0]
    assert not saved.restore(ROW, [STOCK], PRE)


def test_changed_body_wins_but_can_never_replace_archive(saved, monkeypatch):
    fresh = TEXT.replace("停牌", "复牌")
    monkeypatch.setattr(ev, "read_pdf", Mock(return_value=(fresh, DOC)))
    assert api_for(saved).evidence_text(ROW, AM, [STOCK], [])[0] == fresh
    assert not saved.restore(ROW, [STOCK], PRE)


def test_wrong_subject_and_partial_response(saved):
    api = api_for(saved)
    api.body.side_effect = None
    api.body.return_value = TEXT.replace("300437", "300290")
    assert not api.evidence_text(ROW, AM, [STOCK], [])[0]
    assert not saved.restore(ROW, [STOCK], PRE)
    other = DocumentBatch(S, B)
    api.bind(other, S, B)
    api.body.return_value = TEXT + "详见附件"
    issues = []
    assert api.evidence_text(ROW, AM, [STOCK], issues)[0] == TEXT + "详见附件"
    assert issues and not other.items


def test_increment_only_uses_published_material_and_old_exchange_codes(monkeypatch):
    batch = DocumentBatch(S, B)
    api = api_for(batch)
    recs = [LATE, dict(ROW, art="AN2025110600000002"),
            dict(LATE, art="AN2025110600000003", displayed="2025-11-07 08:16:00"),
            dict(LATE, art="AN2025110600000004", indexed=""),
            dict(LATE, art="AN2025110600000005", title="公司章程")]
    api.notices.return_value = {r["art"]: r for r in recs}
    doc = TEXT.replace("300437", OLD[:6])
    monkeypatch.setattr(ev, "read_pdf", Mock(return_value=(doc, DOC)))
    review.overnight(api, CODE, AM)
    assert api.notices.call_count == 2
    api.body.assert_called_once_with(LATE, AM)
    assert batch.restore(LATE, [CODE, OLD], PRE).text == doc
    assert not batch.restore(LATE, [CODE], PRE)


def test_increment_no_new_receipt_and_no_replacement_of_preopen(tmp_path, monkeypatch):
    cache = {}
    picks = {STOCK: dict(name="示例", legs=["A", "M递补2"])}
    writer = Mock()
    monkeypatch.setattr(review, "_token", lambda root: "")
    monkeypatch.setattr(ev.ReviewSource, "aliases", lambda self, code: [code])
    notices = Mock(return_value={LATE["art"]: LATE})
    monkeypatch.setattr(ev.ReviewSource, "notices", notices)
    monkeypatch.setattr(ev.ReviewSource, "body", Mock(side_effect=ev.TemporaryFetchError("超时")))
    read = Mock(return_value=(TEXT, DOC))
    monkeypatch.setattr(ev, "read_pdf", read)

    def gather(root, names, signal, buy, stage, prior, now):
        return {k: dict(ev.summarize(k, S, B, now(), {}, [], [], []), **v) for k, v in names.items()}

    def run(stamp, actual=False):
        review.run(tmp_path, tmp_path, review.window(stamp, [S, B]), [S, B], cache,
                   lambda: stamp, lambda *_: (picks, []), None if actual else gather, writer)

    run(NIGHT)
    path = tmp_path / "reports/candidate_risk" / S / "latest.json"
    old = path.read_bytes()
    run(clock(B + "0814"))
    assert not notices.called
    run(AM)
    run(clock(B + "0816"))
    notices.assert_called_once_with(STOCK, S, B)
    assert writer.call_count == 1 and path.read_bytes() == old
    assert read.call_count == 1
    monkeypatch.setattr(ev.ReviewSource, "announcement_file", Mock(return_value=[LATE]))
    monkeypatch.setattr(ev.ReviewSource, "tushare", Mock(side_effect=ev.EvidenceError("缺资料")))
    read.side_effect = TimeoutError()
    run(PRE, True)
    report = review.load(path)
    assert report["stage"] == "PREOPEN" and report["attempt"] == 1 and writer.call_count == 2
    assert report["receipt"]["red"][STOCK] == [rules.HALT]
    assert report["overnight"]["added"][STOCK] == [ROW["art"]]
    assert report["stocks"][STOCK]["reused_documents"] and TEXT not in path.read_text()
    run(clock(B + "0834"), True)
    assert review.load(path)["attempt"] == 2


def test_no_weekend_or_late_fetch_and_new_candidate_only(tmp_path, monkeypatch):
    batch = DocumentBatch(B, "20251110")
    work = Mock(side_effect=TimeoutError("敏感响应不记录"))
    monkeypatch.setattr(review, "overnight", work)
    monkeypatch.setattr(review, "_token", lambda root: "")
    for when in ("202511080815", "202511100827", "202511100832"):
        review.prefetch(tmp_path, {STOCK}, batch, lambda: clock(when))
    assert not work.called
    for picks in ({STOCK}, {STOCK, CODE}, {CODE}):
        review.prefetch(tmp_path, picks, batch, lambda: clock("202511100815"))
    assert work.call_count == 2 and batch.failures == {CODE: "TimeoutError", STOCK: "TimeoutError"}


@pytest.mark.parametrize("error,allowed", [
    (503, True), (408, True), (429, False), (403, False), (404, False),
    (requests.Timeout(), True), (requests.ConnectionError(), True),
    (requests.exceptions.SSLError(), False), (ValueError("解析失败"), False),
])
def test_only_temporary_http_errors_can_restore(saved, monkeypatch, error, allowed):
    api = ev.ReviewSource(Mock(), "")
    api.bind(saved, S, B)
    monkeypatch.setattr("time.sleep", lambda _: None)
    if isinstance(error, int):
        response = api.session.request.return_value.__enter__ = Mock()
        response.return_value.status_code = error
        api.session.request.return_value.__exit__ = Mock(return_value=False)
    else:
        api.session.request.side_effect = error
    assert bool(api.evidence_text(ROW, PRE, [STOCK], [])[0]) == allowed


def test_unfinished_pages_are_not_transient(saved):
    api = ev.ReviewSource(Mock(), "")
    api.bind(saved, S, B)
    api.fetch = Mock(side_effect=[
        dict(data=dict(art_code=ROW["art"], notice_title=ROW["title"], notice_content="首页",
                       eitime=ROW["indexed"], page_size_ch=2)),
        ev.TemporaryFetchError("正文获取中断")
    ])
    assert not api.evidence_text(ROW, PRE, [STOCK], [])[0]
    assert not saved.restore(ROW, [STOCK], PRE)


def test_time_changed_and_limits_do_not_displace_verified_text(saved):
    api = ev.ReviewSource(Mock(), "")
    api.bind(saved, S, B)
    api.fetch = Mock(return_value=dict(data=dict(art_code=ROW["art"], notice_title=ROW["title"],
                                                 eitime="2025-11-06 16:11:00",
                                                 notice_content=TEXT * 8, page_size_ch=1)))
    api.evidence_text(ROW, AM, [STOCK], [])
    assert not saved.restore(ROW, [STOCK], PRE)
    bounded = DocumentBatch(S, B)
    bounded.MAX_CHARS = len(TEXT)
    bounded.remember(ROW, [STOCK], NIGHT, TEXT, [DOC])
    bounded.remember(dict(ROW, art="AN2025110600000003"), [STOCK], NIGHT, TEXT, [])
    assert len(bounded.items) == 1 and bounded.restore(ROW, [STOCK], PRE)


def test_expired_budget_preserves_original_without_network_or_new_coverage(saved):
    api = ev.ReviewSource(Mock(), "")
    api.bind(saved, S, B)
    api.until = 0
    issues = []
    assert api.evidence_text(ROW, PRE, [STOCK], issues) == (TEXT, [DOC])
    assert api.reused[ROW["art"]]["body_error"] == "FetchBudgetExpired"
    assert not issues and not api.session.request.called
    missing = dict(ROW, art="AN2025110600000008")
    assert not api.evidence_text(missing, PRE, [STOCK], issues)[0]
    assert issues and not api.session.request.called
    # 无当轮索引时即便内存有原件也无法取用。
    api.bind(saved, S, B)
    assert not ev.filings(api, STOCK, S, B, PRE, issues)
    assert not api.reused and any("公告索引待核" in item for item in issues)


def test_deadline_cannot_hide_malformed_first_response(saved, monkeypatch):
    from unittest.mock import MagicMock
    api = ev.ReviewSource(MagicMock(), "")
    api.bind(saved, S, B)
    response = api.session.request.return_value.__enter__.return_value
    response.status_code = 200

    def broken():
        api.until = 0
        raise ValueError("损坏响应")

    monkeypatch.setattr("time.sleep", lambda _: None)
    response.json.side_effect = broken
    assert not api.evidence_text(ROW, PRE, [STOCK], [])[0]
    assert not saved.restore(ROW, [STOCK], PRE) and not api.reused
