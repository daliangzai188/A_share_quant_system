"""外部候选风险核验。所有测试使用隔离文件、虚拟时钟和只读接口替身。"""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from qmt_native_phase0 import qn_candidate_evidence as ev
from qmt_native_phase0 import qn_candidate_review as review
from qmt_native_phase0 import qn_disclosures as rules
from src.c_risk import request_for

S, B = "20251106", "20251107"
STOCK = "300437.SZ"
CODE = "920526.BJ"
OLD = "831526.BJ"


def clock(value="202511061800"):
    return dt.datetime.strptime(value, "%Y%m%d%H%M").replace(tzinfo=ev.BJ)


def article(title, num=1, date="20251001", indexed=""):
    return dict(title=title, art="AN20250930%08d" % num, date=date, visible=date, indexed=indexed, displayed="")


def source(notices=()):
    client = ev.ReviewSource(None, "")
    client.announcement_file = Mock(return_value=list(notices))
    client.body = Mock(return_value="")
    client.notices = Mock(return_value={})
    def call(api, columns, **params):
        code = params.get("ts_code")
        if api == "bse_mapping":
            return [dict(o_code=OLD, n_code=CODE)]
        if api == "namechange":
            return [dict(ts_code=code, ann_date="20201001", start_date="20201001", name="示例", change_reason="其他")]
        if api == "fina_audit":
            return [] if code == CODE else [dict(ann_date="20250415", end_date="20241231",
                                                  audit_result="标准无保留意见", ts_code=code)]
        if api in ("income", "balancesheet"):
            return [dict(ts_code=code, ann_date="20250415", f_ann_date="20250415", end_date="20241231",
                         report_type="1", n_income_attr_p=100, total_hldr_eqy_exc_min_int=1000)]
        if api == "forecast":
            return []
        if api == "suspend_d":
            if code != OLD:
                return []
            return [dict(suspend_type="S", suspend_timing="", ts_code=OLD, trade_date="202510%02d" % i)
                    for i in range(13, 18)]
        if api == "trade_cal":
            start = ev._date(params["start_date"])
            days = [start + dt.timedelta(days=i) for i in range(366)]
            return [dict(exchange="SSE", cal_date=t.strftime("%Y%m%d"), is_open=int(t.weekday() < 5)) for t in days]
        raise AssertionError(api)
    client.tushare = Mock(side_effect=call)
    return client


class DisclosureTests(unittest.TestCase):
    def test_real_filing_and_close_titles(self):
        rows = [dict(article(title, date=day), art=art) for art, (_, day, title, _) in rules.VERIFIED.items()]
        rows.append(dict(rows[0], art="AN202501209001878790"))
        rows.append(dict(rows[1], art="AN202504309002140084"))
        z = ev.inspect_candidate(source(rows), STOCK, S, B, clock())
        self.assertEqual(z["level"], 0)
        self.assertEqual(len(z["events"]), 2)
        self.assertEqual(z["events"][0]["closed_by"], rows[1]["art"])
        self.assertEqual(z["events"][0]["case"], "0122025003")
        self.assertEqual(z["events"][0]["active"], 0)
        self.assertEqual(z["status"], "已核对")

    def test_case_number_body_and_multiple_cases(self):
        first = article("关于公司收到中国证监会立案告知书的公告")
        close = article("关于公司收到结案告知书的公告", 2, "20251004")
        client = source([first, close])
        client.body.side_effect = ["证监立案字0100001号", "关于证监立案字0100002号调查终结"]
        out = ev.inspect_candidate(client, STOCK, S, B, clock())
        self.assertEqual(out["level"], 2)
        client.body.side_effect = ["证监立案字0100001号", "关于证监立案字0100001号调查终结"]
        self.assertEqual(ev.inspect_candidate(client, STOCK, S, B, clock())["level"], 0)

    def test_same_day_or_another_issuer_cannot_release(self):
        a = rules.event(STOCK, article("关于公司被证监会立案调查"), "20250101", "证监立案字012345号")
        for when, code, who in [("20250101", STOCK, "公司"), ("20250102", CODE, "公司"),
                                ("20250103", STOCK, "实际控制人")]:
            end = rules.event(code, article("关于%s收到结案告知书" % who, 2), when, "证监立案字012345号")
            self.assertEqual(rules.resolve([a, end])[0]["active"], 2)

    def test_ambiguous_resolution_or_halt_remains_visible(self):
        for title in ["公司立案调查尚未结案", "关于申请终止调查", "关于撤销退市风险警示暨停复牌公告"]:
            self.assertGreaterEqual(rules.classify(title)[2], 2)

    def test_negative_titles_and_case_actors(self):
        for title in ["幸福蓝海:关于重大诉讼进展暨收到执行立案通知的公告",
                      "审计机构被立案调查事项的核查意见", "关于美国终止对产品反规避立案调查",
                      "关于控股股东收到立案告知书", "关于子公司收到立案通知书",
                      "立信会计师事务所关于收到中国证监会行政处罚、立案调查的专项核查意见",
                      "关于公司未收到立案告知书", "关于公司不存在被立案的情况说明"]:
            self.assertLess(rules.classify(title)[2], 2, title)
        self.assertEqual(rules.classify("公司及实际控制人收到立案告知书"), ("公司", "立案", 2))
        self.assertEqual(rules.classify("关于公司被债权人申请重整的公告")[2], 2)

    def test_distinguish_officer_shareholder_auditor_and_other_cases(self):
        for expected, who in [("董监高或任职人", "财务总监"), ("股东或实控人", "公司控股股东"),
                              ("中介机构", "会计师事务所"), ("子公司或关联方", "全资子公司")]:
            self.assertEqual(rules.classify("关于" + who + "收到中国证监会结案告知书的公告")[0], expected)
        self.assertEqual(rules.classify("关于公司签订执行和解协议及执行结案的公告")[0], "其他案件")
        self.assertEqual(rules.classify("关于保险理赔结案的公告")[0], "其他案件")

    def test_generic_title_does_not_clear_another_recipient(self):
        title = "关于收到中国证监会结案告知书的公告"
        private = "公司控股股东张某收到中国证监会《结案告知书》，证监立案字012345号"
        close = rules.event(STOCK, article(title, 2), "20250102", private)
        self.assertEqual(close["actor"], "股东或实控人")
        self.assertEqual(close["case"], "")
        self.assertEqual(rules.classify(title, "公司收到结案告知书。" + private)[0], "主体待核")

    def test_finance_and_false_positive(self):
        self.assertIsNone(rules.classify("2025年度非经营性资金占用专项审计报告"))
        self.assertIsNone(rules.classify("关于不存在违规担保的公告"))
        self.assertEqual(rules.classify("存在违规担保和资金占用")[2], 1)
        title = "关于公司收到中国证监会行政处罚决定书的公告"
        self.assertEqual(rules.classify(title, "中国证监会。本公司保证没有虚假记载")[2], 2)
        self.assertEqual(rules.classify(title, "中国证监会查明公司年报存在虚假记载")[2], 3)
        self.assertEqual(rules.classify("关于收到责令改正决定书的公告")[1], "整改")
        self.assertEqual(rules.classify("收到行政处罚事先告知书")[1], "处罚预告")
        self.assertEqual(rules.classify(title, fact="REPORT_MISSTATEMENT")[1], "财报失实处罚")

    def test_stock_vs_bond_and_risk_warning(self):
        self.assertIsNone(rules.classify("关于可转债停牌暨暂停转股的提示性公告"))
        self.assertEqual(rules.classify("股票及可转债交易严重异常波动暨停牌核查的公告")[2], 3)
        self.assertEqual(rules.classify("公司股票可能被实施退市风险警示的提示性公告")[2], 2)
        self.assertEqual(rules.classify("撤销退市风险警示并继续实施其他风险警示")[2], 3)
        self.assertEqual(rules.classify("撤销其他风险警示暨股票复牌")[2], 0)

    def test_late_notices_and_future_dates(self):
        row = article("关于股票停牌的公告", date=B, indexed="2025-11-06 21:25:49:000")
        self.assertFalse(rules.available(row, clock()))
        self.assertTrue(rules.available(row, clock(B+"0832")))
        with self.assertRaises(ev.EvidenceError):
            rules.available(dict(row, indexed=""), clock(B+"0832"))
        self.assertFalse(rules.available(dict(row, displayed="2025-11-07 09:31:00"), clock(B+"0832")))

    def test_missing_and_partial_evidence(self):
        v = source([article("关于股票停牌的公告", date=B), article("公司收到立案告知书", 2)])
        v.body.side_effect = ev.EvidenceError("正文失败")
        y = ev.inspect_candidate(v, STOCK, S, B, clock())
        self.assertEqual(y["level"], 2)
        self.assertEqual(y["status"], "资料不足")
        self.assertEqual(len(y["issues"]), 2)
        self.assertIn("https://pdf.dfcfw.com/", y["events"][0]["source"])

    def test_bj_mapping_both_directions(self):
        for code in [OLD, CODE]:
            client = source()
            data = ev.inspect_candidate(client, code, S, B, clock())
            self.assertEqual(set(data["data"]["aliases"]), {OLD, CODE})
            self.assertEqual(data["data"]["audit"]["period"], "20241231")
            self.assertEqual(data["data"]["longest_halt"], 5)
            self.assertEqual(data["level"], 1)
        client = source()
        client.tushare.side_effect = None
        client.tushare.return_value = [dict(o_code=OLD, n_code=CODE)] * 2
        with self.assertRaises(ev.EvidenceError):
            client.aliases(CODE)

    def test_old_number_index_survives_partial_outage(self):
        client = source()
        client.announcement_file.side_effect = ev.EvidenceError("缺页")
        rec = article("关于公司股票即将停牌", date=B, indexed="2025-11-06 16:00:00")
        client.notices.return_value = {rec["art"]: rec}
        data = ev.inspect_candidate(client, CODE, S, B, clock())
        self.assertEqual(data["level"], 3)
        self.assertEqual(data["status"], "资料不足")
        self.assertEqual(client.notices.call_args.args[0], OLD)

    def test_data_loss_does_not_hide_alert(self):
        client = source([article("公司股票将被实施其他风险警示")])
        client.tushare.side_effect = ev.EvidenceError("服务不可用")
        data = ev.inspect_candidate(client, CODE, S, B, clock())
        self.assertEqual(data["level"], 3)
        self.assertEqual(data["status"], "资料不足")
        self.assertNotIn("audit", data["data"])

    def test_body_identity_and_pages(self):
        client = ev.ReviewSource(None, '')
        rec = article("示例:关于收到结案告知书的公告")
        def data(text):
            return dict(data=dict(art_code=rec["art"], notice_title=rec["title"], notice_content=text,
                                  page_size_ch=2, eitime="2025-10-01 20:00:00"))
        client.fetch = Mock(side_effect=[data("文书"), data("正文")])
        self.assertEqual(client.body(rec, clock()), "文书正文")
        client.fetch.side_effect = [data("重复"), data("重复")]
        with self.assertRaises(ev.EvidenceError):
            client.body(rec, clock())
        client.fetch.side_effect = [data("原文")]
        with self.assertRaises(ev.EvidenceError):
            client.body(dict(rec, art="AN202010101234"), clock())


def msignal():
    return dict(strategy_leg="M", signal_date=S, planned_buy_date=B, status="SIGNAL_READY",
                candidates=[dict(ts_code=STOCK, name="清水源", rank=1), dict(ts_code=CODE, name="凯华材料", rank=2)])


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.folder = self.root / "reports/candidate_risk" / S
        self.push = Mock(return_value=True)
        self.rows = {STOCK: dict(name="清水源", legs=["A", "M"])}
        self.cache = {}
        self.read = Mock(return_value=(self.rows, []))
        self.gather = Mock(side_effect=self.make_result)
        self.level = 2
        self.bad = False

    def make_result(self, root, picks, signal, buy, stage, old, when):
        return {k: dict(ev.summarize(k, S, B, when(), {}, [(self.level, "重点事项")] if self.level else [],
                                     [], ["待重查"] if self.bad else []), **v) for k, v in picks.items()}

    def invoke(self, value="202511061800", read=None, clock_fn=None):
        timer = clock_fn or (lambda: clock(value))
        review.run(self.root, self.root, review.window(clock(value), [S, B]), [S, B], self.cache, self.push,
                   timer, read or self.read, self.gather)

    def test_stages_weekend_and_late_replacement(self):
        weekdays = ["20251107", "20251110"]
        for stamp, expect in [("202511071459", None), ("202511071501", "CLOSE"), ("202511072100", "NIGHT"),
                              ("202511081010", "NIGHT"), ("202511100831", "NIGHT"), ("202511100832", "PREOPEN"),
                              ("202511100909", "PREOPEN"), ("202511100912", None)]:
            stage = review.window(clock(stamp), weekdays)
            self.assertEqual(stage[-1] if stage else None, expect)
        self.assertIsNone(review.window(clock(), [S]))

    def test_read_actual_formats_and_m_replacements(self):
        lfile = self.root / review.L_FILE
        path = self.root / "reports/qmt_native" / ("XtClient_FormulaOutput_" + S + ".log")
        for file in (path, lfile):
            file.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"┃ 信号日：{S}；操作日：{B}\n┃ ① A主策略：成立｜候选 {STOCK} 清水源\n"
                        "┃ ② C强势龙头：不触发（当前有持仓）｜候选 600000.SH 浦发银行\n", encoding="utf-8")
        lfile.write_text(json.dumps(dict(signals=[dict(strategy_leg="L", status="SIGNAL_READY",
                         signal_date=S, planned_buy_date=B, ts_code=CODE, name="凯华材料")])), encoding="utf-8")
        read = Mock(return_value=(clock().isoformat(), {review.M_FILE: json.dumps([msignal()]).encode()}))
        roster = lambda: review.roster(self.root, self.root, S, B, clock(), self.cache, read)
        out, missing = roster()
        self.assertFalse(missing)
        self.assertEqual(out[STOCK]["legs"], ["A", "M"])
        self.assertEqual(out[CODE]["legs"], ["M递补2", "L"])
        self.assertEqual(out["600000.SH"]["legs"], ["C"])
        path.write_text(f"┃ 信号日：{S}\n┃ ① A主策略：已计算｜候选2只｜第一名 000001.SZ 平安银行\n"
                        "┃ ② C强势龙头：已计算｜候选0只\n", encoding="utf-8")
        out, missing = roster()
        self.assertIn("000001.SZ", out)
        self.assertFalse(missing)
        self.assertNotIn("600000.SH", out)
        path.write_text(f"┃ 信号日：{S}；操作日：{S}\n┃ ① A主策略：不触发｜无候选\n", encoding="utf-8")
        read.side_effect = ValueError("摘要错误")
        lfile.write_text("{}", encoding="utf-8")
        self.assertEqual(roster(), ({}, list("ACML")))

    def test_stale_duplicate_or_invalid_inputs_are_not_empty_plans(self):
        for rows in [[dict(msignal(), planned_buy_date=S)], [msignal()] * 2, [dict(msignal(), status="ERROR")],
                     [dict(msignal(), candidates=[])], [dict(msignal(), status="NO_CANDIDATE")],
                     [dict(msignal(), candidates=list(reversed(msignal()["candidates"])))]]:
            with self.assertRaises(ValueError):
                review.rolling(json.dumps(rows).encode(), "M", S, B)
        self.assertEqual(review.rolling(json.dumps([dict(msignal(), candidates=[], status="NO_CANDIDATE")]).encode(),
                                        "M", S, B), [])

    def test_repeat_restart_and_stage_change(self):
        self.invoke()
        self.cache.clear()
        self.invoke()
        self.invoke("202511062109")
        self.invoke(B + "0832")
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.gather.call_count, 3)
        self.assertEqual(len(list(self.folder.glob("*_*.json"))), 3)
        self.assertIn("未改变交易计划", self.push.call_args.args[1])
        self.assertTrue(review.load(self.folder / "latest.json")["readonly"])
        for f in self.root.rglob("*"):
            if f.is_file():
                self.assertEqual(f.parent, self.folder)

    def test_source_or_stage_change_during_review_discarded(self):
        self.invoke(read=Mock(side_effect=[(self.rows, []), ({}, ["L"])]))
        self.invoke(clock_fn=Mock(side_effect=[clock(), clock(), clock("202511062101")]))
        self.assertFalse(self.folder.exists())
        self.push.assert_not_called()

    def test_replaced_l_and_changed_facts(self):
        self.invoke()
        self.level = 3
        self.invoke("202511062100")
        self.assertEqual(self.push.call_count, 2)
        self.read.return_value = ({CODE: dict(name="凯华材料", legs=["L"])}, [])
        self.invoke("202511062103")
        self.assertEqual(self.push.call_count, 4)
        self.assertEqual(list(review.load(self.folder / "notified.json")["items"]), [CODE])

    def test_push_retry_without_refetch_and_no_false_recovery(self):
        self.push.side_effect = [False, True, True]
        self.invoke()
        self.assertFalse((self.folder / "notified.json").exists())
        self.invoke("202511061801")
        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(self.gather.call_count, 1)
        self.read.return_value = ({}, ["A", "M"])
        self.invoke("202511061803")
        self.assertEqual(self.push.call_count, 2)
        self.invoke(B + "0832")
        self.assertIn("未核实", self.push.call_args.args[1])
        self.assertIn(STOCK, review.load(self.folder / "notified.json")["items"])

    def test_failed_source_retry_and_clear_once(self):
        self.bad, self.level = True, 0
        self.invoke()
        self.invoke("202511061802")
        self.push.assert_not_called()
        self.assertEqual(self.gather.call_count, 1)
        self.invoke(B + "0832")
        self.assertEqual(self.push.call_count, 1)
        self.bad = False
        self.invoke(B + "0834")
        self.invoke(B + "0836")
        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(self.gather.call_count, 3)

    def test_limit_retries_without_delaying_corrections(self):
        self.bad = True
        for hhmm in ("1800", "1812", "1824", "1900", "2000"):
            self.cache.clear()
            self.invoke(S + hhmm)
        self.assertEqual(self.gather.call_count, 3)
        self.read.return_value = ({CODE: dict(name="凯华材料", legs=["L"])}, [])
        self.invoke(S + "2002")
        self.invoke(S + "2101")
        self.assertEqual(self.gather.call_count, 5)

    def test_worker_is_bounded_and_sanitizes_failures(self):
        log, runner = Mock(), {}
        fake = Mock()
        fake.return_value.is_alive.return_value = True
        for _ in range(2):
            review.tick(self.root, self.root, runner, [S, B], self.push, log, clock, fake)
        fake.assert_called_once()
        self.assertTrue(fake.call_args.kwargs["daemon"])
        with patch.object(review, "run", side_effect=ValueError("sensitive")):
            fake.call_args.kwargs["target"]()
        self.assertNotIn("sensitive", str(log.call_args))

    def test_forwarder_routing_and_no_trading_time_requests(self):
        from qmt_native_phase0 import qmt_notify_forwarder as forwarder
        runner = {}
        with patch.object(forwarder, "open_dates", return_value=[S, B]) as dates, \
                patch.object(review, "tick") as tick, patch.object(forwarder.time, "time") as ts:
            ts.return_value = clock(S+"1030").timestamp()
            forwarder.review_candidates("live", runner)
            ts.return_value = clock().timestamp()
            forwarder.review_candidates("paper", runner)
            dates.assert_not_called()
            forwarder.review_candidates("live", runner)
            forwarder.review_candidates("live", runner)
            tick.assert_called_once_with(forwarder.ROOT, forwarder.BASE, runner, [S, B],
                                         forwarder.candidate_push, forwarder.log)
        with patch.object(forwarder, "send", return_value=True) as send, \
                patch.object(forwarder, "bark_base", return_value="https://example.invalid"):
            self.assertTrue(forwarder.candidate_push("风险", "https://example.invalid/a.pdf", True))
            self.assertEqual(send.call_args.args[1].count("/"), 2)
            self.assertIn("%2F", send.call_args.args[1])

    def test_public_warning_survives_missing_token(self):
        rec = article("关于公司股票将被实施退市风险警示的公告")
        with patch.object(review, "_token", side_effect=OSError("不可读")), \
                patch.object(ev.ReviewSource, "announcement_file", return_value=[rec]), \
                patch.object(ev.ReviewSource, "fetch") as fetch:
            stocks = review.collect(self.root, self.rows, S, B, "CLOSE", {}, clock)
        fetch.assert_not_called()
        self.assertEqual(stocks[STOCK]["grade"], "高风险")
        self.assertEqual(stocks[STOCK]["status"], "资料不足")

    def test_readonly_no_trading_release_or_approval(self):
        for leg in "AML":
            self.assertEqual(request_for(dict(strategy_leg=leg, ts_code=STOCK), B), {})
        with patch.object(review, "_token", return_value=""), \
                patch.object(ev.ReviewSource, "announcement_file", return_value=[]):
            stocks = review.collect(self.root, self.rows, S, B, "CLOSE", {}, clock)
        self.assertEqual(stocks[STOCK]["grade"], "资料不足")
        self.assertNotIn("decision", stocks[STOCK])
