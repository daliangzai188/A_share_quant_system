"""盘前公告没核完：一直重试到 09:12，并提醒今天可能不开仓。网络、时钟和推送都用替身。"""
import datetime as dt
import json
import os

import pytest

from qmt_native_phase0 import qn_candidate_clearance as clearance, qn_candidate_review as review
from src.candidate_risk import PENDING, check

S, B, NEXT = "20261222", "20261223", "20261224"
DAYS = ["20261221", S, B, NEXT]
CODE, OTHER = "301268.SZ", "688137.SH"
PICKS = {CODE: dict(name="铭利达", legs=["A"])}


class Desk:
    def __init__(self, root, picks=PICKS):
        self.root, self.picks, self.cache, self.sent, self.receipts, self.calls = root, picks, {}, [], [], []
        self.fail_until, self.ok, self.red = "0000", True, {}

    def gather(self, root, picks, signal, buy, stage, prior, clock):
        self.calls.append((clock().strftime("%H%M%S"), sorted(picks)))
        out = {}
        for code, item in picks.items():
            bad = ["公告索引待核 " + code] if clock().strftime("%H%M") < self.fail_until and code == CODE else ["公告正文待核 AN1"]
            stock = review.summarize(code, signal, buy, clock(), {}, [], [], bad)
            out[code] = dict(stock, red=self.red.get(code, []), **item)
        return out

    def push(self, title, body, alert=False):
        if self.ok:
            self.sent.append((self.now.strftime("%H%M"), title, body, alert))
        return self.ok

    def play(self, start, end, day=B, step=30):
        self.now = dt.datetime.strptime(day + start, "%Y%m%d%H%M").replace(tzinfo=review.BJ)
        while self.now.strftime("%H%M") < end:
            period = review.window(self.now, DAYS)
            if period:
                review.run(self.root, self.root, period, DAYS, self.cache, clock=lambda: self.now,
                           read=lambda *a: (self.picks, []), gather=self.gather, writer=self.receipts.append)
            review.alert_unfinished(self.root, DAYS, self.now, self.push)
            review.alert_cleared(self.root, DAYS, self.now, self.push)
            self.now += dt.timedelta(seconds=step)

    def verdict(self, code=CODE, leg="A"):
        return check(self.receipts[-1], leg, code, S, B, B + "092000")


def test_short_outage_no_longer_loses_the_day(tmp_path):
    desk = Desk(tmp_path)
    desk.fail_until = "0850"
    desk.play("0832", "0930")
    assert desk.verdict() == ""
    assert len(desk.calls) > review.MAX_TRIES and desk.calls[-1][0] < "085300"  # 核成后不再加试
    assert desk.sent == []  # 09:00 前已核完，不打扰


def test_unfinished_warned_retried_to_deadline_and_final(tmp_path):
    desk = Desk(tmp_path)
    desk.fail_until = "2400"
    desk.play("0832", "0935")
    assert desk.verdict() == PENDING
    assert "091000" <= desk.calls[-1][0] < "091200"
    assert [(when, title) for when, title, _, _ in desk.sent] == [
        ("0900", "⚠️ 公告还没核完，今天可能不开仓"), ("0912", "⛔ 公告没核完，今天不开仓")]
    assert all("铭利达" in body and alert for _, _, body, alert in desk.sent)
    assert "公告索引待核" in desk.sent[0][2]


@pytest.mark.parametrize("red,text", [({}, "按原计划执行"), ({CODE: ["财报审计否定或无法表示意见"]}, "不开仓")])
def test_recovery_after_warning_is_announced_once(tmp_path, monkeypatch, red, text):
    monkeypatch.setattr("qmt_native_phase0.qn_candidate_gate.EXCLUDE", {"财报审计否定或无法表示意见"})
    desk = Desk(tmp_path)
    desk.fail_until, desk.red = "0905", red
    desk.play("0832", "0930")
    assert [title for _, title, _, _ in desk.sent] == ["⚠️ 公告还没核完，今天可能不开仓", "✅ 候选公告已核完"]
    assert text in desk.sent[1][2]


def test_extra_rounds_only_touch_the_unfinished_stock(tmp_path):
    desk = Desk(tmp_path, {CODE: dict(name="铭利达", legs=["A"]), OTHER: dict(name="近岸蛋白", legs=["L"])})
    desk.fail_until = "0850"
    desk.play("0832", "0900")
    assert all(codes == sorted([CODE, OTHER]) for _, codes in desk.calls[:3])
    assert len(desk.calls) > 3 and all(codes == [CODE] for _, codes in desk.calls[3:])
    assert desk.verdict() == "" and desk.verdict(OTHER, "L") == ""


def test_push_failure_is_retried_and_partial_evidence_is_silent(tmp_path):
    desk = Desk(tmp_path)
    desk.fail_until, desk.ok = "2400", False
    desk.play("0832", "0903")
    desk.ok = True
    desk.play("0903", "0906")
    assert [when for when, *_ in desk.sent] == ["0903"]
    quiet = Desk(tmp_path / "quiet")  # 只有正文待核，凭据已签发，照常开仓，不推送
    quiet.play("0832", "0930")
    assert quiet.sent == [] and len(quiet.calls) == review.MAX_TRIES


def test_never_ran_or_only_backups(tmp_path):
    desk = Desk(tmp_path)
    desk.now = dt.datetime(2026, 12, 23, 9, 1, tzinfo=review.BJ)
    review.alert_unfinished(tmp_path, DAYS, desk.now, desk.push)
    assert "核验没有运行" in desk.sent[0][2]
    backup = Desk(tmp_path / "m", {CODE: dict(name="铭利达", legs=["M递补2"]), OTHER: dict(name="近岸蛋白", legs=["A"])})
    backup.fail_until = "2400"
    backup.play("0832", "0930")
    assert backup.sent == []  # 递补票没核完不影响今天的 A
    holiday = Desk(tmp_path / "h")
    holiday.now = dt.datetime(2026, 12, 26, 9, 1, tzinfo=review.BJ)
    review.alert_unfinished(tmp_path / "h", DAYS, holiday.now, holiday.push)
    assert holiday.sent == []


PENALTY = "铭利达:关于收到行政处罚决定书的公告"


class Reader(Desk):
    """有一份处罚公告。readable 给出每一轮能不能读到原文。"""
    date, facts, readable = "20240105", (), staticmethod(lambda now: False)

    def gather(self, root, picks, signal, buy, stage, prior, clock):
        self.calls.append((clock().strftime("%H%M%S"), sorted(picks)))
        read = self.readable(clock())
        row = event("AN20240104000001", self.date, PENALTY, kind="处罚决定待核", level=2, active=2, code=CODE, case="",
                    available_at=self.date, verified=False, body_checked=read, facts=list(self.facts) if read else [])
        info = dict(aliases=[CODE], audit={}, removed="")
        stock = review.summarize(CODE, signal, buy, clock(), info, [], [row], [] if read else ["公告正文待核 " + row["art"]])
        return {CODE: dict(stock, **picks[CODE])}

    def night(self, start="2100", end="2230"):
        self.now = dt.datetime.strptime(S + start, "%Y%m%d%H%M").replace(tzinfo=review.BJ)
        while self.now.strftime("%H%M") < end:
            review.run(self.root, self.root, review.window(self.now, DAYS), DAYS, self.cache, clock=lambda: self.now,
                       read=lambda *a: (self.picks, []), gather=self.gather, writer=self.receipts.append)
            review.alert_unread(self.root, DAYS, self.now, self.push)
            self.now += dt.timedelta(seconds=60)


def test_unread_penalty_warns_at_night_and_is_not_bought(tmp_path):
    desk = Reader(tmp_path)
    desk.night()
    assert len(desk.calls) == review.MAX_TRIES  # 扫描件反复读也读不出，夜间不空转
    assert len(desk.sent) == 1 and PENALTY in desk.sent[0][2] and "08:30 前登记" in desk.sent[0][2]
    desk.sent.clear()
    desk.play("0832", "0935")
    assert desk.verdict() == PENDING and "091000" <= desk.calls[-1][0] < "091200"
    assert [when for when, *_ in desk.sent] == ["0900", "0912"]
    assert all("《%s》没读到原文" % PENALTY in body for _, _, body, _ in desk.sent)


def test_unread_penalty_is_released_once_read(tmp_path):
    desk = Reader(tmp_path)
    desk.readable = lambda now: now.strftime("%H%M") >= "0850"
    desk.play("0832", "0930")
    assert desk.verdict() == "" and desk.sent == [] and desk.calls[-1][0] < "085300"


@pytest.mark.parametrize("facts,verdict", [((), ""), (("公司财务造假或财报重大虚假记载",), "公司财务造假或财报重大虚假记载")])
def test_original_read_at_night_still_counts_in_the_morning(tmp_path, facts, verdict):
    desk = Reader(tmp_path)
    desk.facts, desk.readable = facts, lambda now: now.strftime("%Y%m%d") == S
    desk.night()
    desk.play("0832", "0930")
    assert desk.sent == [] and (desk.verdict() == "" if not verdict else verdict in desk.verdict())


def test_same_day_notice_does_not_offer_registration(tmp_path):
    desk = Reader(tmp_path)
    desk.date = B
    desk.night()
    assert len(desk.sent) == 1 and "登记" not in desk.sent[0][2]


def event(art, date, title, **more):
    return dict(dict(art=art, date=date, title=title, actor="公司", kind="", active=1, red=[]), **more)


def test_possible_clearance_is_hinted_not_released(tmp_path):
    case = event("AN1", "20241220", "新迅达:关于公司收到《立案告知书》的公告", red=["公司被证监会立案且未核到结案"])
    done = event("AN2", "20241227", "新迅达:关于公司收到《行政处罚决定书》的公告")
    officer = event("AN3", "20250101", "新迅达:董事收到行政处罚决定书的公告", actor="董监高或任职人")
    earlier = event("AN4", "20230101", "新迅达:关于会计差错更正的公告")
    stock = dict(red=case["red"], events=[case, done, officer, earlier])
    assert review.cleared_hints(stock) == [done["title"]]
    assert review.cleared_hints(dict(stock, red=[])) == []
    assert review.cleared_hints(dict(stock, events=[case, officer, earlier])) == []
    folder = tmp_path / "reports/candidate_risk" / S
    review.save(folder / "latest.json", dict(format=review.FORMAT, signal=S, buy=B, stage="CLOSE", picks=PICKS,
                                             stocks={CODE: stock}))
    sent = []
    for hhmm, day in (("1800", S), ("1801", S), ("2105", S), ("0840", B)):
        stamp = dt.datetime.strptime(day + hhmm, "%Y%m%d%H%M").replace(tzinfo=review.BJ)
        review.alert_cleared(tmp_path, DAYS, stamp, lambda *a: sent.append(a) or True)
    assert len(sent) == 1 and "行政处罚决定书" in sent[0][1] and "不处理就不开仓" in sent[0][1]
    assert review.load(folder / "latest.json")["stocks"][CODE]["red"] == case["red"]


def test_tick_alerts_after_deadline_without_fetching(tmp_path, monkeypatch):
    now = dt.datetime(2026, 12, 23, 9, 15, tzinfo=review.BJ)
    ran = []
    monkeypatch.setattr(review, "run", lambda *a, **k: ran.append(a))

    class Direct:
        def __init__(self, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

        def is_alive(self):
            return False

    sent, logs = [], []
    review.tick(tmp_path, tmp_path, {}, DAYS, logs.append, lambda: now, Direct, push=lambda *a: sent.append(a) or True)
    assert ran == [] and "今天不开仓" in sent[0][0] and logs == []
    review.tick(tmp_path, tmp_path, {}, DAYS, logs.append, lambda: now, Direct)
    assert len(sent) == 1


def test_new_registration_takes_effect_without_restart(tmp_path, monkeypatch):
    """长时间运行的转发程序要能读到新登记；写坏的文件不能清空、也不能放行。"""
    rows = json.loads(clearance.REGISTER.read_text(encoding="utf-8"))
    target = tmp_path / "register.json"
    monkeypatch.setattr(clearance, "REGISTER", target)
    monkeypatch.setattr(clearance, "_LOADED", {})
    simple = [row for row in rows if not row.get("requires_correction")]

    def write(text, stamp):
        target.write_text(text, encoding="utf-8")
        os.utime(target, (stamp, stamp))

    write(json.dumps(simple[:1], ensure_ascii=False), 1000)
    first = dict(clearance.verified())
    write(json.dumps(simple[:2], ensure_ascii=False), 2000)
    second = clearance.verified()
    assert len(second) > len(first) and set(first) < set(second)
    write("[{坏", 3000)
    assert clearance.verified() is second
    write(json.dumps([dict(simple[0], note="")], ensure_ascii=False), 4000)
    assert clearance.verified() is second
    write(json.dumps(simple[:1], ensure_ascii=False), 5000)
    assert set(clearance.verified()) == set(first)
    monkeypatch.setattr(clearance, "_LOADED", {})
    write("[{坏", 6000)
    with pytest.raises(ValueError):
        clearance.verified()
