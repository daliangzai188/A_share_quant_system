"""盘前东方财富公告目录连不上时改用巨潮核对。全部离线，巨潮响应用替身，不访问网络和生产账本。"""
import datetime as dt
import json
from unittest.mock import Mock

import pytest

from qmt_native_phase0 import qn_candidate_backup as backup, qn_candidate_evidence as ev, qn_candidate_gate as gate
from qmt_native_phase0 import qn_candidate_review as review, qn_candidate_rules as rules
from qmt_native_phase0.qn_c_risk_evidence import seen_titles, title_key
from src import candidate_risk
from tests.test_candidate_review import B, CODE as BEIJING, S, STOCK, article, clock, source

NIGHT, PRE = clock(S + "2110"), clock(B + "0833")
PICKS = {STOCK: dict(name="示例", legs=["L"])}
MOVE, BOARD = "关于股票交易异常波动的公告", "第三届董事会第十次会议决议公告"
KNOWN = [(S, "示例:" + MOVE), ("20251103", "示例:" + BOARD)]
DOWN = ["公告索引待核 " + STOCK]


def millis(day):
    return int(dt.datetime.strptime(day, "%Y%m%d").replace(tzinfo=ev.BJ).timestamp() * 1000)


def site(rows, total=None, code=STOCK, orgs=1, more=False, fail=()):
    """巨潮两个接口的替身。rows 为 [(日期, 标题)]，fail 为第几次请求出什么错。"""
    rows = [dict(secCode=code[:6], announcementId=str(i), announcementTitle=t, announcementTime=millis(day) if day else None)
            for i, (day, t) in enumerate(rows)]
    fail = dict(fail)

    def request(method, url, data, allow_redirects, timeout):
        assert method == "POST" and url.startswith("https://www.cninfo.com.cn/new/") and not allow_redirects and timeout <= 8
        if session.request.call_count in fail:
            raise fail[session.request.call_count]
        if url.endswith("topSearch/query"):
            body = [dict(code=STOCK[:6], category="A股", orgId="org%d" % i) for i in range(orgs)]
            body.append(dict(code=STOCK[:6], category="债券", orgId="bond"))
        else:
            assert data["stock"] == STOCK[:6] + ",org0" and data["column"] == "szse"
            assert data["seDate"] == "2025-11-03~2025-11-07"
            page = rows[(data["pageNum"] - 1) * backup.PAGE:data["pageNum"] * backup.PAGE]
            body = dict(totalAnnouncement=len(rows) if total is None else total, announcements=page or None,
                        hasMore=more or data["pageNum"] * backup.PAGE < len(rows))
        reply = Mock(status_code=200)
        reply.json.return_value = body
        reply.__enter__ = lambda self: reply
        reply.__exit__ = lambda *args: False
        return reply

    session = Mock()
    session.request.side_effect = request
    return session


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(backup, "PAUSE", 0)
    monkeypatch.setattr("requests.Session.request", Mock(side_effect=AssertionError("测试不得访问网络")))


def checked(when, issues=(), seen=KNOWN, red=()):
    row = dict(ev.summarize(STOCK, S, B, when, {}, [], [], list(issues)), **PICKS[STOCK])
    row["red"] = list(red)
    if seen is not None:
        row["recent_titles"] = sorted(day + " " + title_key(t) for day, t in seen)
    return row


def archive(root, stage="NIGHT", when=NIGHT, stock=None, **change):
    """按正式格式留一份上一轮报告。"""
    report = dict(format=review.FORMAT, rules=review.REVIEW_RULES, signal=S, buy=B, stage=stage, attempt=1,
                  checked=when.timestamp(), checked_at=when.isoformat(), stocks={STOCK: stock or checked(when)},
                  missing=[], picks=PICKS)
    report["receipt"] = gate.receipt(report, {})
    report.update(change)
    folder = root / "reports/candidate_risk" / S
    review.save(folder / (stage + "_" + when.strftime("%Y%m%d%H%M%S%f") + ".json"), report)
    review.save(folder / "latest.json", report)
    return folder


def ask(folder, session, current=None, picks=PICKS):
    return backup.recheck(folder, STOCK, picks[STOCK], S, B, PRE, current or checked(PRE, DOWN, None),
                          review.REVIEW_RULES, session)


def test_same_notice_on_both_sites_has_same_key():
    pairs = [("示例:关于股票交易异常波动的公告", MOVE), ("示例:审计报告(更正后)", "审计报告（更正后）"),
             ("示例:《2025年度报告》", "2025年度报告"), ("*ST示例:关于重整的公告", "*ST示例：关于重整的公告"),
             ("603938:三孚股份:2021年半年度报告", "三孚股份：2021年半年度报告"),
             ("示例:股票交易风险提示性公告(2021/09/14)", "股票交易风险提示性公告")]
    for left, right in pairs:
        assert title_key(left) == title_key(right)
    assert title_key("关于收到立案告知书的公告") != title_key("关于收到结案告知书的公告")


def test_no_new_related_notice_passes_with_fresh_time(tmp_path):
    session = site([(S, MOVE), (B, "投资者关系活动记录表"), (B, "2025年第三次临时股东会决议公告")])
    result, note = ask(archive(tmp_path), session)
    assert result["observed_at"] == PRE.isoformat() and not result["issues"] and "巨潮" in note
    assert result["backup"]["new"] == 2 and result["backup"]["reason"] == DOWN
    report = dict(signal=S, buy=B, stage="PREOPEN", checked_at=PRE.isoformat(), stocks={STOCK: result}, missing=[], picks=PICKS)
    assert candidate_risk.check(gate.receipt(report, {}), "L", STOCK, S, B, B + "092000") == ""


def test_stock_without_any_recent_notice_can_still_use_backup(tmp_path):
    folder = archive(tmp_path, stock=checked(NIGHT, seen=[]))
    assert ask(folder, site([]))[0]
    assert ask(folder, site([(B, "关于公司股票停牌的公告")]))[0] is None


@pytest.mark.parametrize("title", [
    "关于收到中国证监会立案告知书的公告", "关于公司股票停牌的公告", "关于公司股票可能被终止上市的风险提示公告",
    "关于公司股票被实施其他风险警示的公告", "关于收到行政处罚事先告知书的公告", "关于被申请重整的提示性公告",
    "董事会关于非标准审计意见的专项说明", "2025年年度报告", "2025年度审计报告", "股票交易风险提示公告",
])
def test_any_new_related_notice_is_never_waved_through(tmp_path, title):
    result, note = ask(archive(tmp_path), site([(S, MOVE), (B, title)]))
    assert result is None and title in note


def test_repeated_title_on_a_new_day_is_a_new_notice(tmp_path):
    warning = "股票交易风险提示公告"
    folder = archive(tmp_path, stock=checked(NIGHT, seen=[("20251105", "示例:" + warning)]))
    assert ask(folder, site([("20251105", warning)]))[0]
    assert ask(folder, site([("20251105", warning), (B, warning)]))[0] is None


@pytest.mark.parametrize("kwargs", [
    dict(rows=[(S, MOVE)], total=2), dict(rows=[(S, MOVE)], code="300438.SZ"), dict(rows=[], orgs=0), dict(rows=[], orgs=2),
    dict(rows=[(S, MOVE)], more=True), dict(rows=[(S, " ")]), dict(rows=[("", MOVE)]), dict(rows=[("20251001", MOVE)]),
    dict(rows=[(S, MOVE)], fail={1: ValueError()}), dict(rows=[(S, MOVE)], fail={2: ConnectionError(), 3: TimeoutError()}),
])
def test_incomplete_or_wrong_backup_answer_never_passes(tmp_path, kwargs):
    assert ask(archive(tmp_path), site(**kwargs))[0] is None


def test_one_slow_answer_is_retried_once(tmp_path):
    session = site([(S, MOVE)], fail={1: TimeoutError(), 3: ConnectionError()})
    assert ask(archive(tmp_path), session)[0] and session.request.call_count == 4


def test_error_page_never_passes(tmp_path):
    session = site([(S, MOVE)])
    plain = session.request.side_effect

    def broken(*args, **kwargs):
        reply = plain(*args, **kwargs)
        reply.status_code = 302
        return reply

    session.request.side_effect = broken
    assert ask(archive(tmp_path), session)[0] is None


def test_beijing_stocks_are_not_supported():
    session = Mock()
    with pytest.raises(backup.BackupError):
        backup.listing(session, BEIJING, "2025-11-03", "2025-11-07", 1e12)
    assert not session.request.called


def test_needs_a_complete_clean_round_of_the_same_batch(tmp_path):
    good = site([(S, MOVE)])
    cases = [dict(stock=checked(NIGHT, DOWN)), dict(stock=checked(NIGHT, seen=None)), dict(buy="20251110"),
             dict(signal="20251105"), dict(rules=review.REVIEW_RULES - 1),
             dict(stock=dict(checked(NIGHT), backup=dict(source="巨潮资讯"))),
             dict(stock=checked(NIGHT, red=[rules.HALT]))]
    for number, change in enumerate(cases):
        assert ask(archive(tmp_path / str(number), **change), good)[0] is None, change
    assert ask(tmp_path / "none", good)[0] is None
    assert not good.request.called
    folder = archive(tmp_path / "ok")
    assert ask(folder, good)[0]
    assert ask(folder, good, picks={STOCK: dict(name="示例", legs=["A", "L"])})[0] is None
    assert ask(folder, good, current=checked(PRE, DOWN, None, [rules.ST]))[0] is None


def test_later_red_round_blocks_older_clean_round(tmp_path):
    archive(tmp_path)
    folder = archive(tmp_path, when=clock(S + "2130"), stock=checked(clock(S + "2130"), red=[rules.CASE]))
    assert ask(folder, site([]))[0] is None


def test_newer_broken_archive_falls_back_to_older_complete_round(tmp_path):
    folder = archive(tmp_path)
    (folder / "NIGHT_20251106220000000000.json").write_text("{broken")
    archive(tmp_path, when=clock(S + "2230"), stock=checked(clock(S + "2230"), DOWN))
    result, _ = ask(folder, site([(S, MOVE)]))
    assert result["backup"]["base"] == NIGHT.isoformat()


def drive(root, cache, when, stock):
    gather = Mock(return_value={STOCK: stock})
    read = Mock(return_value=(PICKS, []))
    review.run(root, root, (S, B, review.window(when, [S, B])[2]), [S, B], cache, lambda: when, read, gather)
    return review.load(root / "reports/candidate_risk" / S / "latest.json"), gather


def allowed(report, at="0920"):
    return candidate_risk.check(report["receipt"], "L", STOCK, S, B, B + at + "00") == ""


def test_preopen_outage_uses_backup_and_opens(tmp_path, monkeypatch):
    archive(tmp_path)
    monkeypatch.setattr(review, "recheck", lambda *args: backup.recheck(*args, session=site([(S, MOVE)])))
    report, _ = drive(tmp_path, {}, PRE, checked(PRE, DOWN, None))
    assert allowed(report) and report["stocks"][STOCK]["backup"]["source"] == "巨潮资讯"
    assert report["receipt"]["notice_issues"] == []
    # 放行后不再重试，也不会被后面的断网收回。
    again, gather = drive(tmp_path, {}, clock(B + "0840"), checked(clock(B + "0840"), DOWN, None))
    assert not gather.called and allowed(again)


def test_timeout_and_crash_of_the_main_source_also_use_backup(tmp_path, monkeypatch):
    for number, issue in enumerate(["本轮取证时间不足", "取证异常 TimeoutError"]):
        archive(tmp_path / str(number))
        monkeypatch.setattr(review, "recheck", lambda *args: backup.recheck(*args, session=site([(S, MOVE)])))
        assert allowed(drive(tmp_path / str(number), {}, PRE, checked(PRE, [issue], None))[0])


def test_backup_never_replaces_risk_or_contradictory_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(review, "recheck", Mock(side_effect=AssertionError("不该查备用来源")))
    drive(tmp_path / "a", {}, NIGHT, checked(NIGHT, DOWN, None))  # 只在盘前用
    report, _ = drive(tmp_path / "b", {}, PRE, checked(PRE, ["公告正文待核 AN202512000001"]))
    assert allowed(report)  # 东方财富目录正常时不用
    report, _ = drive(tmp_path / "c", {}, PRE, checked(PRE, DOWN, None, [rules.ST]))
    assert not allowed(report)
    report, _ = drive(tmp_path / "d", {}, PRE, checked(PRE, ["公告未核全，公告核实表与索引冲突"], None))
    assert not allowed(report)


def test_refused_backup_keeps_waiting_and_main_source_can_still_recover(tmp_path, monkeypatch):
    archive(tmp_path)
    monkeypatch.setattr(review, "recheck", lambda *args: (None, "巨潮有新的相关公告：关于股票停牌的公告"))
    report, _ = drive(tmp_path, {}, PRE, checked(PRE, DOWN, None))
    assert not allowed(report) and report["stocks"][STOCK]["issues"] == DOWN
    sent = []
    review.alert_unfinished(tmp_path, [S, B], clock(B + "0901"), lambda *args: sent.append(args) or True)
    assert "公告索引待核" in sent[0][1] and "备用来源也没放行，巨潮有新的相关公告：关于股票停牌的公告" in sent[0][1]
    later = clock(B + "0836")
    report, gather = drive(tmp_path, {}, later, checked(later))
    assert gather.called and allowed(report)


def test_permission_of_this_morning_survives_a_later_outage(tmp_path, monkeypatch):
    monkeypatch.setattr(review, "recheck", Mock(side_effect=AssertionError("已有许可时不必再查")))
    report, _ = drive(tmp_path, {}, PRE, checked(PRE, ["公告正文待核 AN202512000001"]))
    assert allowed(report)
    later = clock(B + "0836")
    report, gather = drive(tmp_path, {}, later, checked(later, DOWN, None))
    assert gather.called and allowed(report)
    later = clock(B + "0840")
    report, _ = drive(tmp_path, {}, later, checked(later, DOWN, None, [rules.ST]))
    assert not allowed(report) and report["receipt"]["red"][STOCK] == [rules.ST]


def test_night_round_keeps_retrying_until_the_index_is_back(tmp_path):
    cache, when, calls = {}, NIGHT, 0
    for _ in range(8):
        report, gather = drive(tmp_path, cache, when, checked(when, DOWN, None))
        calls += gather.called
        when += dt.timedelta(minutes=11)
    assert calls == 8 > review.MAX_TRIES and STOCK not in report["receipt"]["covered"]
    report, _ = drive(tmp_path, cache, when, checked(when))
    assert report["receipt"]["covered"] == {STOCK: ["L"]}
    _, gather = drive(tmp_path, cache, when + dt.timedelta(minutes=11), checked(when))
    assert not gather.called


def test_only_public_and_timed_titles_count_as_reviewed():
    rows = [article("示例:" + MOVE, 1, S, "2025-11-06 16:00:00"),
            article("示例:关于收到立案告知书的公告", 2, B, "2025-11-07 07:30:00"),
            article("示例:关于股票停牌的公告", 3, B, ""), article("示例:旧公告", 4, "20250901", "2025-09-01 16:00:00")]
    assert seen_titles(rows, S, NIGHT) == [S + " " + title_key(rows[0]["title"])]
    result = ev.inspect_candidate(source(rows[:1]), STOCK, S, B, NIGHT)
    assert result["recent_titles"] == [S + " " + title_key(rows[0]["title"])]
    assert ev.inspect_candidate(source([]), STOCK, S, B, NIGHT)["recent_titles"] == []
    client = source(rows[:1])
    client.announcement_file.side_effect = ev.EvidenceError("断线")
    assert "recent_titles" not in ev.inspect_candidate(client, STOCK, S, B, NIGHT)
    assert json.dumps(result, ensure_ascii=False)


def test_manual_check_prints_what_needs_review(monkeypatch, capsys):
    monkeypatch.setattr(backup, "query", lambda code, first, last: [(S, MOVE), (B, "关于公司股票停牌的公告")])
    assert backup.main(["x", STOCK]) == 0
    text = capsys.readouterr().out
    assert "公告2条，其中要核对的1条" in text and "停牌的公告  ←要核对" in text
