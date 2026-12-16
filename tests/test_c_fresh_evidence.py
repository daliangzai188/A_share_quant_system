"""仅用离线快照验证收盘到次日开仓前的取证，无生产凭据、通知或网络调用。"""
from __future__ import annotations

import datetime as dt
import unittest
from unittest.mock import patch

from qmt_native_phase0 import qn_c_risk_evidence as risk
from src.c_risk_history import classification

STOCK = "000001.SZ"
SIGNAL = "20250704"  # 周五
BUY = "20250707"     # 周一
MORNING = "2025-07-07 08:43:00"


def article(title, indexed="2025-07-04 18:00:00:000", date="2025-07-04", num=1, display=""):
    return risk._notice(dict(art_code="AN20250704%05d" % num, title="样例：" + title,
                             codes=[dict(stock_code=STOCK[:6])], notice_date=date,
                             eiTime=indexed, display_time=display), STOCK)


class FreshEvidenceTest(unittest.TestCase):
    def setUp(self):
        first = risk._date(risk._start(SIGNAL))
        sessions = [first + dt.timedelta(days=d) for d in range(366)]
        self.names = [dict(start_date="20010101", ann_date="20010101", name="样例")]
        self.audits = [dict(ann_date="20250430", end_date="20241231", audit_result=risk.AUDIT_OK)]
        self.base = (self.names, self.audits, [], [
            dict(cal_date=d.strftime("%Y%m%d"), is_open=int(d.weekday() < 5), exchange="SSE")
            for d in sessions])
        self.records = [article("股东大会决议", "2025-06-03 18:30:00", "2025-06-03", num=0)]
        self.registry = {}

    def verify(self, expected, *items, at=MORNING):
        stamp = dt.datetime.fromisoformat(at).replace(tzinfo=risk.BJ)
        result = risk._judge(STOCK, SIGNAL, self.base, self.records + list(items),
                             self.registry, observed_at=stamp, notice_through=BUY)
        facts = result["facts"]
        self.assertEqual(result["decision"], expected, result["reason"])
        self.assertEqual(classification(facts["flags"]), expected)
        self.assertEqual(facts["observed_at"], stamp.isoformat())
        self.assertEqual(facts["notice_through"], BUY)
        self.assertEqual(facts["verified_date_limit"], SIGNAL)
        self.assertNotIn("仅提示", result["reason"])
        return result

    def test_same_day_evening_notice_dated_next_session(self):
        pending = article("公司收到《立案告知书》", "2025-07-04 18:33:21:018", "2025-07-07")
        result = self.verify("BLOCK", pending, at="2025-07-04 18:33:21.018")
        self.assertTrue(result["facts"]["flags"]["unresolved"])
        self.assertEqual(result["same_day_alerts"], result["facts"]["fresh_events"])
        event, = result["same_day_alerts"]
        self.assertEqual(event["notice_date"], BUY)
        self.assertEqual(event["available_at"], "2025-07-04T18:33:21.018000+08:00")
        self.assertIn("立案告知书", result["reason"])

    def test_friday_weekend_and_morning_are_all_checked(self):
        for when, label, title, field in [
            ("2025-07-04 14:55:01.0", "2025-07-04", "公司可能被实施退市风险警示", "warning"),
            ("2025-07-04 20:04:00", "2025-07-05", "公司被证监会立案的公告", "unresolved"),
            ("2025-07-05 17:13:00:000", "2025-07-07", "公司被债权人申请重整", "reorganization"),
            ("2025-07-06 16:45:00", "2025-07-07", "公司股票可能被终止上市", "warning"),
            ("2025-07-07 08:28:00", "2025-07-07", "关于公司股票停牌的公告", "announced_halt"),
            ("2025-07-07 08:37:00", "2025-07-03", "公司及董事长收到立案告知书", "unresolved"),
        ]:
            with self.subTest(when=when, title=title):
                out = self.verify("BLOCK", article(title, when, label))
                self.assertEqual(out["facts"]["flags"][field], 1)

    def test_visible_time_is_latest_actual_time_no_future_details(self):
        pending = article("公司收到立案告知书", date="2025-07-07", display="2025-07-07 08:43:00:001")
        out = self.verify("UNKNOWN", pending)
        self.assertFalse(out["same_day_alerts"])
        self.assertNotIn("立案告知书", str(out))
        self.verify("BLOCK", pending, at="2025-07-07 08:43:01")
        for bad in ("", "2025-07-04", "2025-07-04 27:15:00", "2025-07-07 09:01:00"):
            with self.subTest(value=bad):
                self.verify("UNKNOWN", article("公司股票停牌公告", bad))
        self.verify("BLOCK", article("公司股票停牌公告", "", display="2025-07-07T00:28:00Z"))

    def test_known_new_risk_not_hidden_by_an_incomplete_record(self):
        self.verify("BLOCK", article("收到行政处罚决定书", ""),
                    article("股票停牌公告", num=2), article("股票复牌公告", num=3))

    def test_no_loosening_on_resolution_or_recovery(self):
        self.records.append(article("收到立案告知书", "2025-06-30 19:00:00", "2025-06-30", 2))
        self.verify("BLOCK", article("收到结案通知书"))
        self.records.pop()
        self.names.extend([dict(start_date="20240920", ann_date="20240919", name="*ST样例"),
                           dict(start_date="20250201", ann_date="20250131", name="样例")])
        self.verify("LIMIT", article("关于股票复牌的公告"))
        self.verify("BLOCK", article("关于股票停牌的公告"))

    def test_no_blanket_ban_ordinary_or_shareholder_only(self):
        for title in ("关于股东减持进展的公告", "控股股东收到立案告知书", "子公司收到行政处罚决定书",
                      "公司董事收到《立案告知书》", "公司债券停牌公告", "关于获得标准无保留意见的公告"):
            with self.subTest(title=title):
                self.verify("NORMAL", article(title))
        for title in ("公司收到行政处罚决定书", "关于财务造假的公告", "关于股票停复牌的公告",
                      "关于董事会对非标准审计意见涉及事项的专项说明"):
            with self.subTest(title=title):
                self.verify("UNKNOWN", article(title))

    def test_live_audit_includes_disclosures_to_collection_day_only(self):
        source = risk.Source(None, "")
        with patch.object(source, "tushare", return_value=[]) as calls:
            for end, expected in [(None, "20250703"), (SIGNAL, SIGNAL), ("20250706", "20250706"), (BUY, BUY)]:
                source.fundamentals(STOCK, SIGNAL, end)
                self.assertEqual(len(calls.call_args_list), 4)
                by_name = {r.args[0]: r.kwargs for r in calls.call_args_list}
                self.assertEqual(by_name["fina_audit"]["start_date"], risk.HISTORY_START)
                self.assertEqual(by_name["fina_audit"]["end_date"], expected)
                self.assertEqual(by_name["suspend_d"]["end_date"], "20250703")
                self.assertEqual(by_name["trade_cal"]["end_date"], SIGNAL)
                calls.reset_mock()

    def test_new_adverse_audit_or_name_change_without_clock(self):
        self.audits.append(dict(ann_date=SIGNAL, end_date="20241231", audit_result="否定意见"))
        self.verify("UNKNOWN", at="2025-07-04 20:30:00")
        self.verify("BLOCK")
        self.audits.pop()
        self.names.append(dict(start_date=BUY, ann_date=SIGNAL, name="*ST样例"))
        self.verify("UNKNOWN", at="2025-07-04 20:30:00")
        self.verify("BLOCK")

    def test_subsequent_registry_not_backfilled(self):
        rec = article("公司收到行政处罚决定书")
        self.registry[rec["art"]] = dict(code=STOCK, title=rec["title"], published="20250706",
                                         source="https://example.com/", fact="REPORT_MISSTATEMENT")
        self.verify("UNKNOWN", rec, at="2025-07-04 20:30:00")
        self.verify("UNKNOWN", rec, at="2025-07-06 16:00:00")
        self.verify("BLOCK", rec)

    def test_public_capture_calls_all_indexes_until_buy_and_preserves_history(self):
        now = dt.datetime.fromisoformat("2025-07-04 20:03:00").replace(tzinfo=risk.BJ)

        class FrozenClock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        new = article("公司收到立案告知书", date="2025-07-07")
        records = {row["art"]: row for row in self.records + [new]}
        with patch.object(risk.dt, "datetime", FrozenClock), patch.object(risk, "_token", return_value="mock"), \
                patch.object(risk, "_registry", return_value={}), \
                patch.object(risk.Source, "fundamentals", return_value=self.base) as common, \
                patch.object(risk.Source, "notices", return_value=records) as lookup:
            out = risk.build_evidence(STOCK, SIGNAL, None, BUY)
            self.assertEqual(out["decision"], "BLOCK")
            self.assertEqual(out["facts"]["observed_at"], now.isoformat())
            self.assertEqual(out["facts"]["notice_through"], BUY)
            common.assert_called_once_with(STOCK, SIGNAL, SIGNAL)
            self.assertEqual(len(lookup.call_args_list), 1 + len(risk.HISTORY_TITLES))
            lookup.assert_any_call(STOCK, risk._start(SIGNAL), BUY)
            for word in risk.HISTORY_TITLES:
                lookup.assert_any_call(STOCK, risk.HISTORY_START, BUY, word)
            lookup.reset_mock()
            self.assertEqual(risk.build_evidence(STOCK, SIGNAL, None, SIGNAL)["decision"], "UNKNOWN")
            lookup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
