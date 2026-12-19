"""离线核验只写独立报告，所有接口使用内存样本。"""
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from qmt_native_phase0 import qn_market_replay as replay, qn_market_review as review
from research.causality.auction import minute_rows
from research.causality.signals import ListedBars
from research.execution_review import merge_opening
from src.market_data_quality import (
    auction_rows, compare_pools, digest, listed_by_day, listing_review, market_scope,
    opening_bar, prices, trading_date, unique_day,
)
from tests.test_research_causality import DAY, bar

CODE, BJ = "300508.SZ", "920157.BJ"


def daily(*codes):
    return pd.DataFrame([dict(ts_code=c, trade_date=DAY, open=10, close=11, high=11, low=9,
                              pre_close=10, vol=100, amount=102, pct_chg=10) for c in codes])


def master(*codes):
    return pd.DataFrame([dict(ts_code=c, name="普通股票", list_date="20200101", list_status="L") for c in codes])


@pytest.mark.parametrize("bad", ["20240230", "2024121", "2024-01-01", "", 20231245])
def test_real_calendar_dates_only(bad):
    with pytest.raises(ValueError):
        trading_date(bad)


@pytest.mark.parametrize("update", [dict(vol=-1), dict(amount=float("nan")), dict(high=10),
                                     dict(ts_code="300508"), dict(pre_close=0), dict(pct_chg=3),
                                     dict(trade_date="20240112"), dict(close=float("inf")), dict(vol=0)])
def test_daily_rejects_bad_records(update):
    with pytest.raises(ValueError):
        prices(daily(CODE).assign(**update), DAY)


def test_duplicate_rows_and_distinct_reasons():
    two = daily(CODE, CODE)
    with pytest.raises(ValueError):
        unique_day(two, DAY)
    unique_day(two.assign(reason=["a", "b"]), DAY, keys=("ts_code", "reason"))
    with pytest.raises(ValueError):
        unique_day(two.assign(reason="a"), DAY, keys=("ts_code", "reason"))


def test_units_and_anomalous_average_do_not_rewrite_raw():
    raw = daily(CODE)
    bars = prices(raw, DAY)
    assert bars.at[CODE, "shares"] == 10000 and bars.at[CODE, "yuan"] == 102000
    assert not bars.at[CODE, "outside"] and prices(raw.assign(amount=999), DAY).at[CODE, "outside"]
    assert "shares" not in raw and raw.vol.iloc[0] == 100


def test_listing_prior_to_first_quotation_is_not_inferred(tmp_path):
    raw = daily(CODE, BJ)
    local = master(CODE)
    new, report = listing_review(raw, local, master(CODE, BJ), DAY)
    assert BJ in new and report["added"] == [BJ] and len(local) == 1
    later = master(CODE, BJ)
    later.loc[1, "list_date"] = "20240116"
    _, report = listing_review(raw, local, later, DAY)
    assert report["unresolved"] == [BJ]
    updated = SimpleNamespace(stock_basic=lambda **_: master(CODE, BJ))
    out = {}
    review.refresh(updated, local, raw, DAY, tmp_path, out)
    path = tmp_path / ("stock_basic_" + DAY + ".json")
    before = path.read_bytes()
    assert json.loads(before)["review_only"] and json.loads(before)["sha256"] == out["fresh_sha256"]
    for invalid in (later, master(CODE, CODE), master(BJ), master(CODE, BJ).assign(list_date="20211201")):
        with pytest.raises(ValueError):
            review.refresh(SimpleNamespace(stock_basic=lambda **_: invalid), local, raw, DAY, tmp_path, {})
        assert path.read_bytes() == before
    assert listed_by_day(pd.concat([local, master("T600018.SH").assign(list_status="D")]), DAY) == {CODE: "20200101"}


def test_isolate_bj_before_listing_and_cache(monkeypatch, tmp_path):
    from scripts import run_strategy_l_signal as signal
    raw = daily(CODE, BJ)
    folder = tmp_path / "daily"
    folder.mkdir()
    raw.to_csv(folder / (DAY + ".csv"), index=False)
    monkeypatch.setattr(signal, "RAW", tmp_path)
    cache = ListedBars({BJ: "20240116"})
    assert set(cache.day(DAY)) == {CODE} and set(cache.day(DAY)) == {CODE}
    assert cache.excluded == {DAY: 1}
    assert market_scope(DAY, {BJ: {}}, {})[1][BJ] == "missing"
    assert BJ in market_scope(DAY, {BJ: {}}, {BJ: DAY})[0]
    raw.assign(ts_code=CODE).to_csv(folder / (DAY + ".csv"), index=False)
    with pytest.raises(ValueError):
        ListedBars({}).day(DAY)


def test_auction_and_continuous_minutes_are_disjoint(tmp_path):
    raw = daily(CODE, BJ)
    auction = raw.assign(high=10, low=10, close=10, vol=[100, 100], amount=[1000, 1001])
    table = prices(raw, DAY)
    out = {}
    review.auctions(SimpleNamespace(stk_auction_o=lambda **_: auction), table, DAY, tmp_path, out)
    assert out["auction"] == dict(valid=1, rejected=[BJ], missing=[], total=2)
    payload = json.loads((tmp_path / ("opening_auctions_" + DAY + ".json")).read_text())
    b = bar()
    del b["first_row_phase"]
    b["m"]["09:30"] = [10., 11., 9., 11., 1000, 10000]
    with pytest.raises(ValueError, match="混合"):
        minute_rows(b, DAY, CODE)
    with pytest.raises(ValueError):
        minute_rows(dict(b, first_row_phase="09:25"), DAY, CODE)
    bars = {DAY + "|" + CODE: b}
    merge_opening(bars, payload)
    assert minute_rows(b, DAY, CODE)[0][4:] == [100, 1000]
    del b["m"]["09:30"]
    assert len(minute_rows(b, DAY, CODE)) == 62
    payload["records"][CODE]["shares"] = 200
    with pytest.raises(ValueError, match="摘要"):
        merge_opening(bars, payload)
    b["m"]["09:31"][-1] *= 1000
    with pytest.raises(ValueError):
        minute_rows(b, DAY, CODE)


def test_auction_quarantine_bad_stage_date_and_duplicate():
    fields = dict(ts_code=CODE, trade_date=DAY, source="stk_auction_o", phase="09:25",
                  shares=100, yuan=1000, price=10)
    for update in (dict(ts_code=BJ), dict(trade_date="20240116"), dict(phase="09:30"), dict(price=10.2),
                   dict(shares=0), dict(yuan=1001), dict(shares=.5), dict(source="")):
        with pytest.raises(ValueError):
            opening_bar(dict(fields, **update), DAY, CODE, 10)
    with pytest.raises(ValueError):
        auction_rows(daily(CODE, CODE), DAY, prices(daily(CODE), DAY))


def test_snapshot_not_reused_for_another_trading_day(tmp_path):
    def fetch(stamp):
        return review.snapshot(tmp_path, DAY, lambda folder, paths: (stamp, {paths[0]: b"one"}))
    assert fetch("2024-01-15 15:05:00")[1]["sha256"] == digest(b"one")
    assert fetch("2024-01-16 03:30:00")[1]["close_status"] == "unknown"
    for stamp in ("2024-01-12 17:00:00", "2024-01-15 14:55:00", "2024-01-16 09:15:00"):
        with pytest.raises(ValueError):
            fetch(stamp)
    with pytest.raises(ValueError):
        review.snapshot(tmp_path, DAY, lambda folder, paths: ("2024-01-15 17:00:00", {}))


def test_manifest_and_inflight_changes(tmp_path):
    folder = tmp_path / "data/raw/daily"
    folder.mkdir(parents=True)
    data = daily(CODE).to_csv(index=False).encode()
    p = folder / (DAY + ".csv")
    p.write_bytes(data)
    inputs = review.Inputs(tmp_path)
    assert len(inputs.frame("daily", DAY)) == 1
    assert inputs.unverified == ["daily/" + DAY]
    (folder / "manifest.json").write_text(json.dumps({DAY: {"sha256": digest(data), "rows": 1}}))
    inputs = review.Inputs(tmp_path)
    inputs.frame("daily", DAY)
    assert not inputs.unverified
    p.write_bytes(data + b"\n")
    with pytest.raises(ValueError):
        inputs.verify()
    with pytest.raises(ValueError):
        review.Inputs(tmp_path).frame("daily", DAY)


def test_compare_empty_side_and_replacement_without_spurious_price_alerts():
    p = daily(CODE).assign(limit="U", fd_amount=100000, first_time=92500, last_time=145900,
                           limit_times=2, open_times=3)
    fields = compare_pools(p, p.assign(open_times=4), DAY)
    assert fields["open_times"][CODE] == [3, 4]
    assert compare_pools(p, p.assign(ts_code=BJ), DAY)["reference_only"] == [BJ]
    for bad in (dict(last_time=145970), dict(open_times=-1), dict(limit_times=.1), dict(fd_amount=-1)):
        with pytest.raises(ValueError):
            compare_pools(p, p.assign(**bad), DAY)
    result = dict(trade_date=DAY, batch="test", pools=fields, changes={})
    assert review.notice(result) is None
    result["changes"] = replay.compare_orders(dict(C=[CODE], M=[]), dict(C=[CODE, BJ], M=[CODE]))
    alert = review.notice(result)
    assert "第2位" in alert.detail and "无 / " + CODE in alert.detail
    assert alert.key == review.notice(result).key


def test_eastmoney_precision_does_not_hide_changes_in_selection():
    sh = "600127.SH"
    first = pd.DataFrame([dict(ts_code=sh, reason="日涨幅偏离值达到7%的前5只证券", amount=1523707366,
                               l_sell=100, l_buy=200, l_amount=300, net_amount=100)])
    gaps = replay.board_gap((first, pd.DataFrame()), (first.assign(amount=1523707400), pd.DataFrame()))
    assert gaps["possible_rounding"] == [sh] and not gaps["fields"]
    gap = replay.board_gap((first, pd.DataFrame()), (first.assign(amount=1523707600), pd.DataFrame()))
    assert gap["fields"] == {"amount": [sh]}
    assert review.notice(dict(changes={"L": [[], [sh]]}, batch="a", trade_date=DAY))


def test_missing_source_does_not_reuse_yesterdays_good_report(tmp_path):
    root, folder = tmp_path / "project", tmp_path / "review"
    root.mkdir()
    review.save(folder, "market_review_latest.json", dict(trade_date="20240112", acm={}))
    out = review.after_close(root, tmp_path, DAY, [DAY], {}, client=object(), folder=folder)
    assert out["pending"] and "一致" not in out["summary"] and "待核" in out["summary"]
    assert not list(root.iterdir())
    assert json.loads((folder / "market_review_latest.json").read_bytes()) == out
    assert review.notice(out) is None


def test_review_batch_version_and_external_error_separation(tmp_path, monkeypatch):
    folder = tmp_path / "review"
    raw = tmp_path / "data/raw"
    raw.mkdir(parents=True)
    target = raw / "trade_calendar.csv"
    target.write_text("cal_date\n" + DAY)
    def examine(inputs, base, dates, config, output, out, client, read):
        assert dates == [DAY]
        out["changes"]["C"] = [[], [CODE]]
        if client == "unstable":
            target.write_text("changed")
    monkeypatch.setattr(review, "examine", examine)
    def run(mode=None):
        return review.after_close(tmp_path, tmp_path, DAY, [DAY, "20240116"], {}, client=mode, folder=folder)
    one, two = run(), run()
    assert review.notice(one).key == review.notice(two).key
    assert len(list((folder / "versions").glob("*.json"))) == 1
    failed = run("unstable")
    assert "输入版本变化" in failed["pending"] and review.notice(failed) is None
    assert len(list((folder / "versions").glob("*.json"))) == 2


def test_dual_acm_can_compare_no_candidate_and_rank_change(tmp_path, monkeypatch):
    raw = tmp_path / "data/raw"
    for key in ("config/config.json", "config/strategy_config.json", "data/processed/fill_rate_table.csv",
                "data/processed/fill_rate_fallback.csv"):
        path = tmp_path / key
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"fixture")
    ref = daily(CODE).assign(limit="U", fd_amount=100, first_time=92500, last_time=145900,
                             limit_times=2, open_times=3)
    qmt = ref.assign(limit_data_source="qmt_native", open_times=5)
    (raw / "limit_list").mkdir(parents=True)
    ref.to_csv(raw / "limit_list" / (DAY + ".csv"), index=False)
    def read(folder, paths):
        return "2024-01-15 15:11:11", {paths[0]: qmt.to_csv(index=False).encode()}
    def select(root, day, data):
        import io
        c = [] if pd.read_csv(io.BytesIO(data)).iloc[0].open_times > 4 else [CODE]
        return dict(A=[], C=c, AC=c)
    monkeypatch.setattr(replay, "ac", select)
    monkeypatch.setattr(replay, "m", lambda dates, daily, limits, basic, listed, names, config: list(listed))
    out = dict(changes={}, pending={})
    review.acm(review.Inputs(tmp_path), [DAY], {}, prices(daily(CODE), DAY), None, tmp_path,
               {}, {}, {BJ: DAY}, None, None, out, read)
    assert out["changes"]["C"] == [[], [CODE]] and out["changes"]["M_qmt"] == [[], [BJ]]
    assert out["pools"]["open_times"] == {CODE: [5, 3]}
    assert not out["pending"]


def test_mixed_minutes_cannot_create_a_false_miss_for_shared_cash():
    from research.execution_review import dual_match
    from tests.test_research_causality import CFG
    a = dict(day=DAY, leg="A", code=CODE, qty=500, target=5000, issues=[])
    b, other = bar(), bar()
    del other["first_row_phase"]
    out = dual_match(dict(trades=[a, dict(a, leg="L", code=BJ)], auction=[], missing=[]),
                     {DAY + "|" + CODE: b, DAY + "|" + BJ: other},
                     {DAY: dict(available=100000, asset=100000)}, dict(live_trade=CFG))
    assert len(out) == 2 and all("缺独立竞价" in row["status"] for row in out)


def test_summary_uses_the_portfolio_report_groups():
    src = dict(pending={}, acm={}, l={"tushare": {}, "eastmoney": {}},
               changes={"M": [[], [CODE]], "L_tushare": [[], [BJ]]})
    s = review.summarize(src)
    assert "A/C/M双源候选有差异" in s and "L双源候选一致" in s and "核验副本的候选发生变化" in s


def test_legacy_integer_precision_never_masks_wrong_open_or_phase(tmp_path):
    code = "688203.SH"
    raw = daily(code).assign(open=20.34, high=21, low=19, close=20, pre_close=20,
                             pct_chg=0, vol=10000, amount=20100)
    source = pd.DataFrame([dict(ts_code=code, trade_date=DAY, price=20.34, amount=9055958., vol=445229)])
    client = SimpleNamespace(stk_auction_o=lambda **kw: pd.DataFrame(), stk_auction=lambda **kw: source)
    result = {}
    review.auctions(client, prices(raw, DAY), DAY, tmp_path, result)
    batch = json.loads((tmp_path / ("opening_auctions_" + DAY + ".json")).read_text())
    row = batch["records"][code]
    assert row["source"] == "stk_auction" and row["amount_residual"] == .14
    assert opening_bar(row, DAY, code, 20.34)[4:] == [445229, 9055958]
    assert opening_bar(dict(row, price=21.5001, shares=7627700, yuan=163996000), DAY, code, 21.5)[0] == 21.5
    for data, op in [(dict(row, source="stk_auction_o"), 20.34), (dict(row, yuan=9056058), 20.34),
                     (dict(row, price=48.1612, shares=321215, yuan=15470100), 48.08)]:
        with pytest.raises(ValueError):
            opening_bar(data, DAY, code, op)
    mixed = source.assign(open=20.34, close=20.35, high=20.35, low=20.34, amount=9055957.86)
    assert auction_rows(mixed, DAY, prices(raw, DAY)) == ({}, [code])
