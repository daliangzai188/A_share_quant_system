"""只读预警增量，所有日期均用虚拟时钟，测试不访问网络。"""
import datetime as dt
import json
from unittest.mock import Mock

import pytest

from qmt_native_phase0 import qn_candidate_evidence as ev
from qmt_native_phase0 import qn_candidate_finance as finance
from qmt_native_phase0 import qn_disclosures as rules
from qmt_native_phase0 import qn_candidate_review as review
from tests.test_candidate_review import source, article, clock

CODE = "600000.SH"
SIGNAL, BUY = "20260427", "20260428"


def statement(period, day, profit=10, equity=100000):
    return dict(ts_code=CODE, end_date=period, ann_date=day, f_ann_date=day, report_type="1",
                n_income_attr_p=profit, total_hldr_eqy_exc_min_int=equity)


def forecast(low=-5, high=-2, day="20260131"):
    return dict(ts_code=CODE, end_date="20251231", ann_date=day, first_ann_date="20260131",
                net_profit_min=low, net_profit_max=high)


def client(articles=(), previous=10, third=-1, equity=100000, estimates=(), audit=None):
    api = source(articles)
    orig = api.tushare.side_effect
    annual = statement("20241231", "20250415", previous, equity)
    quarterly = statement("20250930", "20251023", third)
    data = dict(income=[annual, quarterly], balancesheet=[annual, quarterly], forecast=list(estimates))

    def query(name, columns, **kwargs):
        if name in data:
            rows = data[name]
            if isinstance(rows, Exception):
                raise rows
            return rows
        if name == "trade_cal":
            first = ev._date(kwargs["start_date"])
            last = ev._date(kwargs["end_date"])
            return [dict(cal_date=d.strftime("%Y%m%d"), is_open=int(d.weekday() < 5), exchange="SSE")
                    for d in (first + dt.timedelta(days=i) for i in range((last - first).days + 1))]
        rows = orig(name, columns, **kwargs)
        if name == "fina_audit" and audit:
            rows += [dict(ts_code=CODE, end_date="20251231", ann_date=BUY, audit_result=audit)]
        return rows
    api.tushare = Mock(side_effect=query)
    api.data = data
    return api


def check(api, stamp=SIGNAL + "1800", signal=SIGNAL, buy=BUY):
    result = ev.inspect_candidate(api, CODE, signal, buy, clock(stamp))
    assert not {"trade", "decision", "orders", "allow", "position_pct"} & set(result)
    json.dumps(result, ensure_ascii=False, allow_nan=False)
    return result


def test_last_five_sessions_and_fallback():
    assert check(client())["level"] == 1
    assert check(client(previous=-1))["level"] == 2
    assert check(client(estimates=[forecast(high=3)]))["level"] == 0
    assert check(client(), "202604221800", "20260422", "20260423")["level"] == 0
    assert check(client(), "202604231800", "20260423", "20260424")["level"] == 1


def test_exchange_calendar_missing_is_not_calendar_days():
    src = client()
    src.tushare.side_effect = ev.EvidenceError("没有日历")
    issues = []
    assert not finance._late(src, BUY, issues)
    assert issues


@pytest.mark.parametrize("lo,hi,expected", [(-10, -20, True), (-100, -9.99, False), (-20, 1, False)])
def test_forecast_units_and_better_bound(lo, hi, expected):
    result = check(client(estimates=[forecast(lo, hi)]))
    assert any("上年归母净资产" in s for s in result["reasons"]) is expected


def test_negative_equity_independent_of_profit():
    api = client(third=100, equity=0)
    assert check(api)["level"] == 2
    api = client(third=10)
    api.data["balancesheet"][1]["total_hldr_eqy_exc_min_int"] = -1
    assert "三季度" in check(api)["reasons"][0]


def test_no_current_day_or_parent_financials():
    api = client(third=2, estimates=[forecast(-100, -100, SIGNAL)])
    api.data["income"].append(dict(statement("20251231", "20260426", -100), f_ann_date=SIGNAL))
    api.data["balancesheet"].append(dict(statement("20251231", "20260425", equity=-1), report_type=6))
    result = check(api)
    assert result["level"] == 0
    assert "20251231" not in result["data"]["statements"]["income"]
    for req in api.tushare.call_args_list:
        if req.args[0] in finance.FIELDS:
            assert req.kwargs["end_date"] == "20260426"


def test_no_future_late_correction_or_stale_forecast():
    api = client(third=10, estimates=[forecast(-100, -100), forecast(4, 7, "20260302")])
    assert check(api)["level"] == 0
    api.data["forecast"].append(forecast(-200, -100, BUY))
    assert check(api)["level"] == 0
    api.data["income"].append(statement("20251231", "20260423"))
    api.data["balancesheet"].append(statement("20251231", "20260423"))
    api.data["forecast"] = [forecast(-100, -100)]
    assert check(api)["level"] == 0


def test_conflicts_keep_other_alerts_and_do_not_disclose_errors():
    api = client([article("公司股票将被实施退市风险警示")])
    api.data["balancesheet"].append(statement("20241231", "20250415", equity=50000))
    api.data["forecast"] = ev.EvidenceError("private")
    r = check(api)
    assert r["grade"] == "高风险" and r["status"] == "资料不足"
    assert "private" not in repr(r)
    assert r["data"]["statements"]["balancesheet"]["20241231"]["yuan"] is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), None, "bad"])
def test_malformed_values_do_not_clear(bad):
    api = client(estimates=[forecast(-22, bad)])
    r = check(api)
    assert r["issues"] and r["level"] == 1


def annual_pair():
    return (article("公司关于延期披露2025年年度报告的公告", 1, "20260401"),
            article("公司2025年年度报告", 2, BUY, "2026-04-27 21:05:00"))


def test_night_and_premarket_match_exact_annual_and_audit():
    api = client(annual_pair(), audit=ev.AUDIT_OK)
    assert check(api)["level"] == 2
    assert check(api, SIGNAL + "2200")["level"] == 2
    r = check(api, BUY + "0832")
    assert r["level"] == 0
    assert r["events"][0]["closed_by"] == annual_pair()[1]["art"]
    assert r["data"]["confirmed_reports"]["2025"]["date"] == BUY


@pytest.mark.parametrize("audit", ["否定意见", "无法表示意见", None])
def test_nonstandard_or_missing_does_not_cancel(audit):
    assert check(client(annual_pair(), audit=audit), BUY + "0832")["level"] >= 2


def test_wrong_year_or_no_time_or_late_title():
    first, final = annual_pair()
    for rec in [dict(final, title="2024年年度报告"), dict(final, indexed=""),
                dict(final, indexed="2026-04-28 08:33:00"), dict(final, title="2025年年度报告摘要")]:
        r = check(client([first, rec], audit=ev.AUDIT_OK), BUY + "0832")
        assert "closed_by" not in r["events"][0]


def test_report_never_clears_other_cases():
    api = client([*annual_pair(), article("关于公司收到证监会立案告知书", 3, "20260403")], audit=ev.AUDIT_OK)
    r = check(api, BUY + "0832")
    assert r["level"] == 2 and "公司立案" in r["reasons"][0]


def test_updated_annual_reason_retained_for_audit_only(tmp_path):
    api = client(annual_pair(), audit=ev.AUDIT_OK)
    for stamp, stage in [(SIGNAL+"1800", "CLOSE"), (SIGNAL+"2200", "NIGHT"), (BUY+"0832", "PREOPEN")]:
        stock = dict(check(api, stamp), legs=["L"], name="示例")
        review.save(tmp_path / (stage + ".json"), dict(format=review.FORMAT, stocks={CODE: stock}))
    stock = review.load(tmp_path / "PREOPEN.json")["stocks"][CODE]
    assert not stock["red"]
    assert any("对应年报" in e.get("history_reason", "") and e.get("closed_by") == annual_pair()[1]["art"]
               for e in stock["events"])
    assert not (tmp_path / "notified.json").exists()


@pytest.mark.parametrize("title", ["关于延期回复2025年年报问询函", "2025年半年度报告延期披露",
                                   "2025年三季度业绩预告修正", "取消延期披露2025年年报", "年报说明会延期"])
def test_not_annual(title):
    assert rules.annual_update(title) is None


def test_event_ambiguity_and_year():
    assert rules.annual_update("2025年度业绩预告修正公告") == ("年度业绩预告修正", "2025")
    assert rules.classify("非标审计事项消除情况的说明")[2] == 0
    assert rules.classify("非标审计事项尚未消除情况的说明")[2] == 2
    assert rules.classify("关于公司被立案调查暨收到其他案件结案告知书")[1] == "立案与结案并列待核"
    assert rules.classify("撤销退市风险警示暨实施其他风险警示")[2] == 3
    assert not list(rules.observations("年度关联方资金占用专项审计报告"))
    assert list(rules.observations("公司存在违规担保的风险提示"))[0][1] == 2


def test_move_counts_dates_not_reprints_and_not_old():
    events = [article("股票交易异常波动的公告", 1, "20260420"), article("股票交易异常波动的补充说明", 2, "20260420"),
              article("股票交易异常波动的公告", 3, "20260401")]
    assert check(client(events, third=1))["level"] == 0
    r = check(client(events + [article("股价异常波动", 4, "20260423")], third=1))
    assert r["level"] == 1 and len(r["data"]["move_dates"]) == 2
    assert "异动" in r["reasons"][0]


def test_halt_is_not_a_factory_stoppage():
    assert check(client([article("主要子公司持续停产的风险提示", 1, "20260406")], third=1))["level"] == 2
    assert check(client([article("关于股票交易严重异常波动暨停牌核查的公告")], third=1))["level"] == 3
    assert check(client([article("子公司停产", 1, "20250606")], third=1))["level"] == 0
    assert not list(rules.observations("关于公司已全面复产"))


def test_mixed_cases_have_no_matching_clearance():
    a = rules.event(CODE, article("公司收到证监会立案告知书"), "20250101", "证监立案字012345号")
    b = rules.event(CODE, article("公司及控股股东收到结案告知书", 2), "20250103",
                    "公司和股东分别收到结案告知书，证监立案字012345号")
    assert not b["case"] and rules.resolve([a, b])[0]["active"] == 2


def test_annual_and_quarter_joint_postponement():
    title = "日海智能:关于2021年年度报告、2022年第一季度报告延期披露的公告"
    assert rules.annual_update(title) == ("年报延期披露", "2021")
    assert not list(rules.observations("年度控股股东及其他关联方非经营性资金占用及清偿情况表"))


def test_stop_notice_does_not_vanish_on_financial_failure():
    api = client([article("关于股票停牌的公告", 1, "20260428", "2026-04-27 17:15:00")])
    api.data["income"] = ev.EvidenceError("取数超时")
    result = check(api)
    assert result["level"] == 3 and result["issues"] and "股票停牌公告" in result["reasons"]
