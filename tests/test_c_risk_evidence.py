"""C 分级证据。无网络、无真实凭据、不启动任何 QMT 进程。"""
from __future__ import annotations

import datetime as dt
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from qmt_native_phase0 import qn_c_risk_evidence as risk


CODE = "000001.SZ"
DAY = "20250708"


def notice(title, visible="20250707", art="AN202507071111"):
    return dict(art=art, title=title, date=visible, visible=visible)


def annual(year, result=risk.AUDIT_OK, ann=None):
    return dict(ann_date=ann or str(year + 1) + "0401", end_date=str(year) + "1231", audit_result=result)


def name(start, label, ann=None):
    return dict(start_date=start, ann_date=ann or start, name=label)


def halt(day, timing=None):
    return dict(suspend_type="S", suspend_timing=timing, trade_date=day)


def sessions(day):
    first = risk._date(risk._start(day))
    result = []
    for i in range(366):
        d = first + dt.timedelta(days=i)
        result.append(dict(exchange="SSE", cal_date=d.strftime("%Y%m%d"), is_open=int(d.weekday() < 5)))
    return result


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.names = [name("20140101", "样例")]
        self.audits = [annual(2024), annual(2023)]
        self.halts = []
        self.calendar = sessions(DAY)
        self.records = [notice("样例:分红公告", "20250606", "AN202506065555")]
        self.table = {}

    def calculate(self):
        public = (self.names, self.audits, self.halts, self.calendar)
        return risk._judge(CODE, DAY, public, self.records, self.table)

    def fact(self, kind, date, title="样例:关于收到行政处罚决定书的公告", published=None):
        art = "AN" + date + "1111"
        self.records.append(notice(title, date, art))
        self.table[art] = dict(code=CODE, title=title, published=published or date, fact=kind,
                               source="https://example.org/" + art)

    def test_normal(self):
        self.assertEqual(self.calculate()["decision"], "NORMAL")

    def test_third_parties_do_not_suppress_issuer(self):
        for t in ["控股股东被立案调查", "关于控股子公司收到行政处罚决定书的公告",
                  "关于董事长收到立案告知书的公告", "关于实际控制人收到行政处罚事先告知书的公告"]:
            with self.subTest(t=t):
                self.records[0]["title"] = t
                self.assertEqual(self.calculate()["decision"], "NORMAL")
        self.records[0]["title"] = "关于公司及实际控制人收到《立案告知书》的公告"
        self.assertEqual(self.calculate()["decision"], "BLOCK")

    def test_same_day_and_future_not_used(self):
        self.records.append(notice("上市公司收到立案告知书", DAY))
        self.records.append(notice("上市公司收到结案通知书", "20250709", "AN202507091234"))
        out = self.calculate()
        self.assertEqual(out["decision"], "NORMAL")
        self.assertEqual(len(out["same_day_alerts"]), 1)
        self.assertEqual(out["same_day_alerts"][0]["fact"], "PENDING")
        self.assertIn("信号日另有1条相关公告", out["reason"])
        self.assertIn("上市公司收到立案告知书", out["reason"])
        self.assertNotIn("结案通知书", out["reason"])
        self.assertEqual(out["facts"]["announcement_count"], 1)

    def test_today_reminder_keeps_frozen_decision_and_reason(self):
        self.records.append(notice("上市公司收到立案告知书"))
        prior = self.calculate()
        self.records.append(notice("上市公司收到结案通知书", DAY, "AN202507081234"))
        out = self.calculate()
        self.assertEqual(out["decision"], "BLOCK")
        self.assertEqual(out["facts"], prior["facts"])
        self.assertTrue(out["reason"].startswith(prior["reason"]))
        self.assertIn("不计入本次分级", out["reason"])

    def test_supplementary_regulator_date(self):
        self.fact("OTHER_DECISION", "20250601", "公司收到行政处罚事先告知书", DAY)
        self.assertEqual(self.calculate()["decision"], "BLOCK")
        next(iter(self.table.values()))["published"] = "20250707"
        self.assertEqual(self.calculate()["decision"], "NORMAL")

    def test_unknown_penalty_not_automatic_closure(self):
        self.records.append(notice("公司收到《行政处罚决定书》"))
        result = self.calculate()
        self.assertEqual(result["decision"], "UNKNOWN")
        self.assertEqual(result["facts"]["flags"]["unknown"], 1)

    def test_only_subsequent_annual_reports_count(self):
        self.fact("REPORT_MISSTATEMENT", "20230103")
        out = self.calculate()
        self.assertEqual(out["decision"], "LIMIT")
        self.assertEqual(out["facts"]["standard_after_penalty"], 2)
        self.audits = [annual(2022), annual(2024)]
        self.assertEqual(self.calculate()["decision"], "BLOCK")
        self.audits = [annual(2023), annual(2024, "带强调事项段的无保留意见")]
        self.assertEqual(self.calculate()["decision"], "BLOCK")

    def test_nonconsecutive_years_do_not_clear(self):
        self.fact("REPORT_MISSTATEMENT", "20210103")
        self.audits = [annual(2022), annual(2024)]
        self.assertEqual(self.calculate()["decision"], "BLOCK")

    def test_new_report_same_day_not_visible(self):
        self.fact("REPORT_MISSTATEMENT", "20210103")
        self.audits = [annual(2023), annual(2024, "保留意见"), annual(2024, ann=DAY)]
        self.assertEqual(self.calculate()["decision"], "BLOCK")

    def test_unverified_filing_or_missing_evidence(self):
        self.fact("REPORT_MISSTATEMENT", "20230103")
        self.records[-1]["title"] += "正文已变化"
        with self.assertRaises(risk.EvidenceError):
            self.calculate()
        self.records.pop()
        with self.assertRaises(risk.EvidenceError):
            self.calculate()

    def test_recurring_investigation(self):
        self.fact("OTHER_DECISION", "20250610")
        self.records.append(notice("收到立案告知书"))
        self.assertEqual(self.calculate()["decision"], "BLOCK")

    def test_qualified_is_different_from_adverse(self):
        self.audits = [annual(2024, "保留意见")]
        self.assertEqual(self.calculate()["decision"], "UNKNOWN")
        self.fact("AUDIT_REVIEWED", "20250401", "非标事项专项说明")
        self.assertEqual(self.calculate()["decision"], "NORMAL")
        for result in ["无法表示意见", "否定意见"]:
            self.audits = [annual(2024, result)]
            self.assertEqual(self.calculate()["decision"], "BLOCK")

    def test_warning_and_removal(self):
        self.names.extend([name("20241010", "*ST样例"), name("20250202", "样例")])
        self.assertEqual(self.calculate()["decision"], "LIMIT")
        self.names.append(name("20250709", "ST样例", "20250707"))
        self.assertEqual(self.calculate()["decision"], "BLOCK")

    def test_recent_halt_streak_skips_weekends_only(self):
        self.halts.extend(halt(d) for d in ("20250701", "20250702", "20250703", "20250704", "20250707"))
        self.assertEqual(self.calculate()["decision"], "LIMIT")
        self.halts[-1]["suspend_timing"] = "09:30-10:30"
        self.assertEqual(self.calculate()["decision"], "NORMAL")

    def test_announcement_suspension_and_resumption(self):
        self.records.append(notice("关于公司股票将停牌的公告", "20250704"))
        self.assertEqual(self.calculate()["decision"], "BLOCK")
        self.records.append(notice("关于公司股票复牌的公告", "20250707", "AN202507071222"))
        self.assertEqual(self.calculate()["decision"], "NORMAL")

    def test_risk_titles(self):
        for title in ["关于公司被债权人申请重整的公告", "公司股票可能被实施退市风险警示",
                      "年度报告存在持续经营重大不确定性", "股票可能被终止上市"]:
            with self.subTest(title=title):
                self.records[0]["title"] = title
                self.assertEqual(self.calculate()["decision"], "BLOCK")

    def test_bad_inputs(self):
        for items in (self.records, self.calendar, self.names, self.audits):
            original = items[:]
            items.clear()
            with self.assertRaises(risk.EvidenceError):
                self.calculate()
            items.extend(original)
        self.calendar.pop(5)
        with self.assertRaises(risk.EvidenceError):
            self.calculate()

    def test_known_facts_are_disclosures_only(self):
        table = risk._registry()
        self.assertTrue(table)
        for art, row in table.items():
            self.assertEqual(set(row), {"code", "published", "title", "fact", "source", "note"})
            self.assertRegex(art, r"^AN\d+$")
            self.assertRegex(row["code"], r"^\d{6}\.(SH|SZ|BJ)$")
            self.assertGreaterEqual(row["published"], art[2:10])

    def test_public_wrapper_sanitizes_errors(self):
        with TemporaryDirectory() as root, patch.dict("os.environ", {"TUSHARE_TOKEN": ""}):
            for code, day in [(CODE, DAY), (CODE, "20250229"), ("unknown", DAY), (CODE, "99990101")]:
                self.assertEqual(risk.build_evidence(code, day, root)["decision"], "UNKNOWN")
            with patch.object(risk, "_token", return_value="test-only"), patch.object(
                    risk.Source, "fundamentals", side_effect=RuntimeError("test-only")):
                result = risk.build_evidence(CODE, DAY, root)
                self.assertEqual(result["decision"], "UNKNOWN")
                self.assertNotIn("test-only", json.dumps(result))


class SourceTest(unittest.TestCase):
    def setUp(self):
        self.source = risk.Source(None, "")
        self.item = dict(codes=[dict(stock_code=CODE[:6])], notice_date="2025-07-05",
                         eiTime="2025-07-06 01:00:00", display_time="2025-07-07 22:00:00",
                         title="示例：关于<em>立案</em>的公告", art_code="AN20250705000001")

    def test_date_takes_latest(self):
        rec = risk._notice(self.item, CODE)
        self.assertEqual(rec["visible"], "20250707")
        self.assertEqual(rec["title"], "示例:关于立案的公告")
        with self.assertRaises(risk.EvidenceError):
            risk._notice(self.item, "000002.SZ")

    def test_truncated_page(self):
        data = dict(page_size=100, page_index=1, total_hits=2, list=[self.item])
        with patch.object(self.source, "fetch", return_value=dict(data=data)):
            with self.assertRaises(risk.EvidenceError):
                self.source.notices(CODE, "20250101", DAY)

    def test_keyword_splitting(self):
        data = dict(page_size=100, page_index=1, total_hits=1, list=[self.item])
        with patch.object(self.source, "fetch", return_value=dict(data=data)):
            self.assertFalse(self.source.notices(CODE, "20250101", DAY, "终止调查"))
            self.assertTrue(self.source.notices(CODE, "20250101", DAY, "立案"))

    def test_inconsistent_recent_and_older_results(self):
        rows = {"AN202507041234": notice("立案告知书", art="AN202507041234")}
        with patch.object(self.source, "notices", side_effect=[rows, {}]):
            with self.assertRaises(risk.EvidenceError):
                self.source.announcement_file(CODE, DAY)

    def test_wrong_stock_or_missing_field_rejected(self):
        data = dict(fields=["ts_code"], items=[["000002.SZ"]])
        with patch.object(self.source, "fetch", return_value=dict(code=0, data=data)):
            for required in [("ts_code",), ("ts_code", "other")]:
                with self.assertRaises(risk.EvidenceError):
                    self.source.tushare("test", required, ts_code=CODE)


class RenzhiDecisionRegistryTest(unittest.TestCase):
    """仁智股份 2024-12-03 晚的处罚决定书已核正文（浙江局〔2024〕37号、38号）。

    认定关联交易未及时披露、相关定期报告重大遗漏，未认定虚假记载，登记为其他处罚。
    以后再成为 C 候选时按 2017 年报虚假记载前案和其后的标准年审限仓，不再因这份决定书待核。
    冻结历史表 2024-12-05 仍按当时未核记待核，不受核对表影响。
    """

    CODE = "002629.SZ"
    DAY = "20261216"
    DECISION = "AN202412031641164670"

    def calculate(self, registry):
        public = ([name("20110101", "仁智股份")], [annual(2025), annual(2024), annual(2023)], [],
                  sessions(self.DAY))
        records = [
            notice("ST仁智:关于收到《行政处罚决定书》及《市场禁入决定书》的公告", "20200922",
                   "AN202009211415469977"),
            notice("仁智股份:关于收到中国证券监督管理委员会立案告知书的公告", "20240326", "AN202403251630000001"),
            notice("仁智股份:关于收到《行政处罚事先告知书》的公告", "20241008", "AN202410071640181577"),
            notice("仁智股份:关于收到行政处罚决定书的公告", "20241204", self.DECISION),
            notice("仁智股份:关于召开临时股东大会的通知", "20261120", "AN202611201630000001"),
        ]
        return risk._judge(self.CODE, self.DAY, public, records, registry)

    def test_registered_decision_resolves_to_prior_misstatement_limit(self):
        table = risk._registry()
        row = table[self.DECISION]
        self.assertEqual((row["code"], row["fact"], row["published"]), (self.CODE, "OTHER_DECISION", "20241204"))
        out = self.calculate(table)
        self.assertEqual(out["decision"], "LIMIT")
        self.assertIn("财报失实后已连续至少两次标准年审", out["reason"])
        self.assertEqual(out["facts"]["standard_after_penalty"], 3)

    def test_without_body_review_the_decision_stays_unknown(self):
        table = {k: v for k, v in risk._registry().items() if k != self.DECISION}
        out = self.calculate(table)
        self.assertEqual(out["decision"], "UNKNOWN")
        self.assertIn(self.DECISION, out["reason"])


if __name__ == "__main__":
    unittest.main()
