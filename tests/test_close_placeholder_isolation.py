"""停牌占位只从参考副本剔除，个股风控只处理正式候选。网络与注册表均用替身。"""

import json
from unittest.mock import Mock

import pandas as pd
import pytest

from qmt_native_phase0 import qn_candidate_gate as gate, qn_candidate_review as review, qn_market_review as market
from qmt_native_phase0.qn_candidate_rules import ST
from scripts import build_close_reference as builder
from src import candidate_risk as risk, close_data_check as close
from src.data_collector import DataCollector
from src.limit_source_quality import checked_local_pool, confirmed_placeholders
from tests.test_close_data_check import A, ON, PREV, S, FakeSource, bj, daily_rows, limit_row


# 测试日线从 600000.SH 连续生成 4100 只，停牌样例必须在这些代码之外。
HALT, LIVE = "605360.SH", "600001.SH"


def suspended(code=HALT):
    return dict(limit_row(code, "示例", fd=0, close=13.13), first_time="0", last_time="0",
                pct_chg=-100, open_times=0)


def halt_record(day, code=HALT):
    return dict(trade_date=day, ts_code=code, suspend_type="S", suspend_timing=None)


class Source(FakeSource):
    def __init__(self, day=S):
        bars = daily_rows()
        for row in bars:
            if row["ts_code"] != LIVE:
                row["close"] = 10.5
        super().__init__(daily=bars, limits={d: [limit_row(LIVE, "候选")] for d in (PREV, S)})
        self.limits[day].append(suspended())
        self.suspended_days = []

    def get_daily(self, trade_date, fields=None):
        return pd.DataFrame(self.daily).assign(trade_date=trade_date)

    def get_daily_basic(self, trade_date, fields):
        return self.get_daily(trade_date)[["ts_code", "trade_date"]]

    def _call(self, api, *, trade_date, fields):
        if api == "suspend_d":
            self.suspended_days.append(trade_date)
            return pd.DataFrame([halt_record(trade_date)])
        assert api == "stk_limit"
        quotes = self.get_daily(trade_date)[["ts_code", "trade_date", "pre_close"]].assign(up_limit=11.)
        return pd.concat([quotes, pd.DataFrame([dict(ts_code=HALT, trade_date=trade_date,
                                                     pre_close=13.13, up_limit=14.44)])], ignore_index=True)


def publish(source, folder, sink):
    return builder.run(S, source=source, settings=dict(close.settings_from_config(ON), reference_days=2),
                       limit_fields=None, days=[PREV, S], output_dir=folder, now=lambda: bj(S, "1700"),
                       registry_writer=lambda feed, stamp: sink.append(feed))


@pytest.mark.parametrize("day", [S, PREV])
@pytest.mark.parametrize("price", [13.13, 0.0])
def test_halted_row_only_removed_from_matching_day_and_stable_twice(tmp_path, day, price):
    src, sink = Source(day), []
    src.limits[day][-1]["close"] = price
    original = json.dumps(src.limits)
    assert publish(src, tmp_path, sink) == builder.EXIT_NOT_READY and not sink
    assert publish(src, tmp_path, sink) == builder.EXIT_DONE
    assert len(sink) == 1 and src.suspended_days == [day, day]
    payload, error = close.decode_feed(sink[0])
    assert not error and len(close.reference_daily_rows(payload, S)) == len(src.daily)
    for date in (PREV, S):
        assert [r["ts_code"] for r in close.reference_limit_rows(payload, date)] == [LIVE]
    proof, = payload["suspended_placeholders"]
    assert (proof["ts_code"], proof["trade_date"], proof["close"]) == (HALT, day, price)
    assert json.dumps(src.limits) == original
    assert publish(src, tmp_path, sink) == builder.EXIT_DONE and len(sink) == 1


def test_source_change_even_if_cleaned_pool_same_requires_confirmation(tmp_path):
    src, sink = Source(), []
    assert publish(src, tmp_path, sink) == builder.EXIT_NOT_READY
    src.limits[S][-1]["close"] = 0
    assert publish(src, tmp_path, sink) == builder.EXIT_NOT_READY and not sink
    assert publish(src, tmp_path, sink) == builder.EXIT_DONE and len(sink) == 1


def test_real_missing_stock_is_never_discarded_with_placeholder(tmp_path):
    src, sink = Source(), []
    src.limits[S].append(limit_row("688001.SH", "真实涨停"))
    for _ in range(2):
        assert publish(src, tmp_path, sink) == builder.EXIT_NOT_READY
    assert not sink and not list(tmp_path.glob("probe_*"))
    src.limits[S] = [suspended()]
    assert publish(src, tmp_path, sink) == builder.EXIT_NOT_READY and not sink


def test_no_extra_checks_on_ordinary_data(tmp_path):
    src, sink = Source(), []
    src.limits[S].pop()
    src.get_daily_basic = Mock(side_effect=AssertionError("正常行情不补查"))
    assert publish(src, tmp_path, sink) == builder.EXIT_NOT_READY
    assert publish(src, tmp_path, sink) == builder.EXIT_DONE and not src.suspended_days
    assert "suspended_placeholders" not in close.decode_feed(sink[0])[0]


def evidence():
    rows = [dict(suspended(), trade_date=S)]
    prices = pd.DataFrame([dict(ts_code=HALT, trade_date=S, pre_close=13.13, up_limit=14.44)])
    basic = pd.DataFrame([dict(ts_code=LIVE, trade_date=S)])
    stops = pd.DataFrame([halt_record(S)])
    return rows, {LIVE}, basic, prices, stops


@pytest.mark.parametrize("mutation", [
    "有日线", "仍有每日指标", "冲突复牌", "盘中停牌", "未知停牌时段", "仅复牌", "无停牌表", "停牌日期错误",
    "停牌代码错误", "重复涨停", "日期错误", "缺昨收", "价格异常", "有封单", "有首次时间", "有末次时间",
    "有打开次数", "缺时间", "非数字", "有成交金额", "非涨停池", "涨停价冲突", "基本面不全",
])
def test_missing_or_conflicting_evidence_does_not_authorize_deletion(mutation):
    rows, traded, basic, bands, stops = evidence()
    if mutation == "有日线":
        traded.add(HALT)
        basic.loc[1] = [HALT, S]
    elif mutation == "仍有每日指标":
        basic.loc[1] = [HALT, S]
    elif mutation == "冲突复牌":
        stops.loc[1] = [S, HALT, "R", None]
    elif mutation == "盘中停牌":
        stops["suspend_timing"] = "09:30-10:30"
    elif mutation == "未知停牌时段":
        del stops["suspend_timing"]
    elif mutation == "仅复牌":
        stops["suspend_type"] = "R"
    elif mutation == "无停牌表":
        stops = pd.DataFrame()
    elif mutation == "停牌日期错误":
        stops["trade_date"] = PREV
    elif mutation == "停牌代码错误":
        stops["ts_code"] = LIVE
    elif mutation == "重复涨停":
        rows.append(rows[0].copy())
    elif mutation == "日期错误":
        rows[0]["trade_date"] = PREV
    elif mutation == "缺昨收":
        del bands["pre_close"]
    elif mutation == "涨停价冲突":
        bands["up_limit"] = 13.13
    elif mutation == "基本面不全":
        basic = pd.DataFrame()
    elif mutation == "缺时间":
        del rows[0]["last_time"]
    else:
        key, value = {"价格异常": ("close", 10.), "有封单": ("fd_amount", 1.),
                      "有首次时间": ("first_time", "093000"), "有末次时间": ("last_time", "093000"),
                      "有打开次数": ("open_times", 1), "非数字": ("fd_amount", float("nan")),
                      "有成交金额": ("limit_amount", 2.), "非涨停池": ("limit", "D")}[mutation]
        rows[0][key] = value
    with pytest.raises((ValueError, KeyError, TypeError)):
        confirmed_placeholders(S, rows, traded, basic, bands, stops)


def test_independent_review_keeps_other_rows_and_original_input():
    rows, _, basic, bands, stops = evidence()
    original = pd.DataFrame(rows + [dict(limit_row(LIVE, "示例"), trade_date=S)])
    before = original.copy(deep=True)
    client = Mock()
    client.stk_limit.return_value, client.suspend_d.return_value = bands, stops
    bars = pd.DataFrame(index=[LIVE])
    filtered, proof = market._review_limit_copy(original, S, bars, basic, client)
    assert filtered.ts_code.tolist() == [LIVE] and list(proof) == [HALT]
    pd.testing.assert_frame_equal(original, before)
    with pytest.raises(ValueError):
        market._review_limit_copy(original, S, bars, basic, None)
    assert market._review_limit_copy(filtered, S, bars, basic, None)[1] == {}


def test_zero_price_without_own_band_still_requires_all_traded_codes():
    rows, traded, basic, _, stops = evidence()
    rows[0].update(close=0., limit_amount="")
    bands = pd.DataFrame([dict(ts_code=LIVE, trade_date=S, pre_close=10., up_limit=11.)])
    proof = confirmed_placeholders(S, rows, traded, basic, bands, stops)
    assert proof[HALT]["close"] == 0 and proof[HALT]["pre_close"] is None
    with pytest.raises((KeyError, ValueError)):
        confirmed_placeholders(S, rows, traded, basic, bands.iloc[:0], stops)
    rows[0]["close"] = 13.13
    with pytest.raises((KeyError, ValueError)):
        confirmed_placeholders(S, rows, traded, basic, bands, stops)


def local_inputs(raw):
    src = Source()
    for folder in ("daily", "daily_basic", "limit_list"):
        (raw / folder).mkdir()
    frame = pd.DataFrame(src.limits[S]).assign(trade_date=S, limit_data_source="limit_list_d")
    frame.to_csv(raw / "limit_list" / (S + ".csv"), index=False)
    src.get_daily(S).to_csv(raw / "daily" / (S + ".csv"), index=False)
    src.get_daily_basic(S, None).to_csv(raw / "daily_basic" / (S + ".csv"), index=False)
    collector = DataCollector.__new__(DataCollector)
    collector.data_source, collector.logger, collector.calendar = Mock(), Mock(), Mock()
    collector.limit_list_dir = raw / "limit_list"
    collector.data_source.get_stk_limit.return_value = src._call("stk_limit", trade_date=S, fields="")
    collector.data_source._call.return_value = src._call("suspend_d", trade_date=S, fields="")
    collector.calendar.get_open_dates.return_value = [S, A]
    collector.collect_limit_by_date = Mock(return_value=False)
    return frame, collector


@pytest.mark.parametrize("changed", ["新日线", "新指标", "价格变化", "文件损坏", "数据源变化"])
def test_evidence_rechecked_on_local_replay(tmp_path, changed):
    frame, collector = local_inputs(tmp_path)
    with pytest.raises(ValueError, match="缺少停复牌证据"):
        checked_local_pool(tmp_path, S, frame, strict=True)
    before = {f: f.read_bytes() for f in tmp_path.rglob("*.csv")}
    for _ in range(2):
        collector.collect_limit_data(S, A, overwrite=False)
        assert checked_local_pool(tmp_path, S, frame).ts_code.tolist() == [LIVE]
    assert all(path.read_bytes() == data for path, data in before.items())
    collector.data_source.get_stk_limit.assert_called_once()
    collector.data_source._call.assert_called_once()
    if changed == "数据源变化":
        native = frame.assign(limit_data_source="qmt_native")
        assert checked_local_pool(tmp_path, S, native) is native
        return
    if changed == "文件损坏":
        path = tmp_path / "limit_evidence" / (S + ".json")
        path.write_text(path.read_text().replace('"suspend_type":"S"', '"suspend_type":"R"'))
    elif changed == "价格变化":
        frame.loc[frame.ts_code == HALT, "close"] = 13.15
    else:
        path = tmp_path / ("daily" if changed == "新日线" else "daily_basic") / (S + ".csv")
        table = pd.read_csv(path)
        pd.concat([table, table.iloc[:1].assign(ts_code=HALT)]).to_csv(path, index=False)
    with pytest.raises(ValueError):
        checked_local_pool(tmp_path, S, frame)


def test_network_failure_keeps_collecting_and_cannot_reuse_stale_evidence(tmp_path):
    frame, collector = local_inputs(tmp_path)
    collector._collect_halt_evidence(S, refresh=True)
    collector.data_source._call.side_effect = TimeoutError("不打印请求内容")
    collector.collect_limit_by_date.return_value = True
    collector.collect_limit_data(S, A, overwrite=True)
    assert collector.collect_limit_by_date.call_count == 2
    assert "不打印请求内容" not in str(collector.logger.warning.call_args_list)
    with pytest.raises(ValueError):
        checked_local_pool(tmp_path, S, frame, strict=True)


@pytest.mark.parametrize("broken", ["", "日线不全", "有日线", "只有指标"])
def test_missing_evidence_only_drops_the_halted_row(tmp_path, caplog, broken):
    """一只停牌股取证失败不能让整天算不出来；本地行情证明不了的仍然报错。"""
    frame, collector = local_inputs(tmp_path)
    if broken == "日线不全":
        path = tmp_path / "daily" / (S + ".csv")
        pd.read_csv(path).iloc[:100].to_csv(path, index=False)
    elif broken:
        for folder in ("daily", "daily_basic") if broken == "有日线" else ("daily_basic",):
            path = tmp_path / folder / (S + ".csv")
            table = pd.read_csv(path)
            pd.concat([table, table.iloc[:1].assign(ts_code=HALT)]).to_csv(path, index=False)
    if broken:
        with pytest.raises(ValueError, match="不能证明"):
            checked_local_pool(tmp_path, S, frame)
        return
    assert checked_local_pool(tmp_path, S, frame).ts_code.tolist() == [LIVE]
    assert HALT in caplog.text
    # 证据文件没有时，采集端仍要继续补取，不能因为读取端放过而不再取证。
    collector.collect_limit_data(S, A, overwrite=False)
    assert (tmp_path / "limit_evidence" / (S + ".json")).is_file()


@pytest.mark.parametrize("mode", ["超时", "红色"])
def test_one_bad_candidate_does_not_prevent_independent_candidate(tmp_path, monkeypatch, mode):
    names = {LIVE: dict(name="第一只", legs=["A", "M"]), HALT: dict(name="另一只", legs=["L"])}
    seen = []

    def inspect(source, code, signal, buy, observed, **kwargs):
        seen.append(code)
        if code == LIVE and mode == "超时":
            raise TimeoutError("不可输出的原文")
        return dict(code=code, signal=signal, buy=buy, observed_at=observed.isoformat(), issues=[],
                    data={}, events=[], red=[ST] if code == LIVE else [])

    monkeypatch.setattr(review, "_public_token", lambda _: "test")
    monkeypatch.setattr(review.ReviewSource, "announcement_file", lambda *a, **kw: [])
    monkeypatch.setattr(review, "inspect_candidate", inspect)
    stocks = review.collect(tmp_path, names, S, A, "PREOPEN", {}, lambda: bj(A, "0835"))
    assert seen == list(names) and "不可输出的原文" not in str(stocks)
    report = dict(signal=S, buy=A, stage="PREOPEN", checked_at=bj(A, "0836").isoformat(),
                  stocks=stocks, picks=names, missing=[])
    receipt = gate.receipt(report, {})
    for leg in ("A", "M"):
        assert risk.check(receipt, leg, LIVE, S, A, A + "092000").startswith(
            risk.PENDING if mode == "超时" else risk.RED)
    assert risk.check(receipt, "L", HALT, S, A, A + "092000") == ""
