"""只用合成资料，严禁连接 QMT 或打开运行账本。"""

import base64
import hashlib
import json
import zlib
from collections import defaultdict

import pytest

from qmt_native_phase0.qn_execution_review import (
    ClosingPrices,
    by_version,
    close_values,
    consolidate,
    release,
    save_review,
    trade_row,
    write_account,
)
from qmt_native_phase0.qn_review_evidence import (
    DB,
    POSITIONS,
    auction_review,
    disk_snapshot,
    observations,
    parse_intents,
)

DAY = "20261215"
CODE = "300977.SZ"


def order(**updates):
    row = dict(
        side="BUY",
        day=DAY,
        code=CODE,
        leg="A",
        time="09:20:04",
        qty=6000,
        requested=6000,
        price=25.18,
        amount=129000.0,
        status="FILLED",
        version="v1",
    )
    return {**row, **updates}


def test_cash_rejection_is_not_a_proven_balance_failure():
    l = order(
        code="920222.BJ", leg="L", time="09:20:17", qty=0, requested=1109, price=27.45, status="REJECTED"
    )

    def check(info):
        return auction_review([order(), l], info, 1000)[0]

    row = check({DAY: ("09:20:01", 179192, 179192)})
    assert row["balance"] == -2330.05 and row["requested"] == 181522.05
    assert row["rejected"] == ["920222.BJ"] and row["result"] == "申报总额超过可用"
    assert check({})["result"] == "证据不足"
    assert check({DAY: ("09:20:15", 180000, 180000)})["balance"] is None
    assert check({DAY: ("09:20:01", 181522, 181522)})["result"] == "缓冲或取整边界"
    assert check({DAY: ("09:20:01", 185000, 185000)})["result"] == "覆盖申报额及缓冲"


def sample_account(**updates):
    return {
        **dict(
            date=DAY,
            ace_market_value="121400",
            m_market_value="0",
            l_market_value="0",
            other_market_value="0",
            position_count="1",
            available_cash="4000",
            total_asset="126400",
        ),
        **updates,
    }


def trade(**updates):
    return {
        **dict(
            entry_date=DAY,
            exit_date="",
            entry_filled_qty="6000",
            entry_fill_amount="129000",
            exit_filled_qty="0",
            exit_fill_amount="0",
            ts_code=CODE,
            strategy_leg="A",
            name="测试",
            entry_plan_source="LIVE_FROZEN",
            benchmark_open="0",
            planned_exit_date="20261216",
        ),
        **updates,
    }


def test_valuation_is_reconciled_not_written_back(tmp_path):
    original = sample_account()
    r = close_values(original, [trade()], [order()], lambda *_: (21.5, 20.4))
    assert r["review"] == "已校正" and r["ace_market_value"] == 122400
    assert r["corrected_by"]["ace_market_value"] == 1000 and original["ace_market_value"] == "121400"
    write_account(dict(account=[r]), tmp_path / "verified.csv")
    assert "已校正" in (tmp_path / "verified.csv").read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("change", ["unsettled", "qty", "cash", "other", "missing", "count"])
def test_uncertain_valuation_retains_raw_snapshot(change):
    account = sample_account()
    if change == "cash":
        account["available_cash"] = "3999"
    if change == "other":
        account["other_market_value"] = "100"
    if change == "count":
        account["position_count"] = "2"
    intents = [
        order(
            status="SUBMITTED" if change == "unsettled" else "FILLED", qty=5999 if change == "qty" else 6000
        )
    ]
    result = close_values(
        account, [trade()], intents, lambda *_: None if change == "missing" else (21.5, 20.4)
    )
    assert (
        result["review"] == "待核对"
        and result["corrected_by"] == {}
        and result["ace_market_value"] == "121400"
    )


def test_mixed_holding_and_delayed_partial_sale():
    # 跳过其他日的卖单。日终前一旦只有部分退出，不按全仓重建。
    acct = sample_account(position_count=2, total_asset=127400)
    q = trade(strategy_leg="L", ts_code="920222.BJ", entry_filled_qty=100)
    orders = [order(), order(leg="L", code=q["ts_code"], qty=100), order(day="20261216", side="SELL")]

    def run():
        return close_values(
            acct, [trade(), q], orders, lambda _, code: (10.0, 20.40 if code == CODE else 10.0)
        )

    assert run()["l_market_value"] == 1000.0
    orders.append(order(side="SELL", qty=100))
    assert run()["review"] == "待核对"


def test_daily_corruption_and_duplicate_records(tmp_path):
    (tmp_path / "daily").mkdir()
    line = f"{DAY},{CODE},21.50,21.7,20.1,20.40,100\n"
    (tmp_path / "daily" / (DAY + ".csv")).write_text(
        "trade_date,ts_code,open,high,low,close,vol\n" + line * 2
    )
    with pytest.raises(ValueError):
        ClosingPrices(tmp_path, {CODE})(DAY, CODE)
    with pytest.raises(ValueError):
        consolidate([trade(), trade()], ["entry_date", "ts_code"])


def test_cutoff_protection_takeprofit_and_cross_release():
    groups = defaultdict(list)
    groups[DAY, "A", CODE, "BUY"] = [order()]
    budget = dict(entry_target_amount="147833.334")

    def run(t):
        return trade_row(t, groups, lambda *_: (21.5, 22.01), budget, "20261216")

    base = trade(entry_target_amount="147833.33")
    entry = run(base)
    assert entry["completion"] == pytest.approx(129000 / 147833.334)
    assert not entry["closed"] and entry["price_edge"] is None
    assert run({**base, "entry_plan_source": "BACKFILLED"})["completion"] is None
    groups["20261216", "A", CODE, "SELL"] = [order(amount=132000, version="v2")]
    exit_row = {
        **base,
        "exit_date": "20261216",
        "exit_filled_qty": 6000,
        "exit_fill_amount": 132000,
        "benchmark_close": 22,
    }
    result = run(exit_row)
    assert result["price_edge"] == 0 and result["close_edge"] == -60
    assert by_version([result])[0]["same_release_closed"] == 0
    assert release([order(), order(version="v3")]) == "跨版本"
    groups["20261216", "A", CODE, "SELL"][0]["version"] = "v1"
    assert by_version([run(exit_row)])[0]["same_release_closed"] == 1
    bad = run({**exit_row, "exit_fill_amount": 130000})
    assert bad["issues"] and bad["price_edge"] is None


@pytest.mark.parametrize("file_key", [DB, POSITIONS])
def test_snapshot_integrity_and_cutoff(tmp_path, file_key):
    raw = b"example"
    packed = base64.b64encode(zlib.compress(raw))
    bid = hashlib.sha256(raw).hexdigest()[:32]
    content = json.dumps(
        dict(saved_at="2026-12-15 16:00:00", release="build-1", files={file_key: [bid, 1, len(raw), 1]})
    )
    m = base64.b64encode(zlib.compress(content.encode()))
    mid = hashlib.sha256(m).hexdigest()[:32]
    path = tmp_path / f"XtClient_FormulaOutput_{DAY}.log"
    log = f"[A_SYSTEM_STATE live] B {bid} 1/1 {packed.decode()}\n[A_SYSTEM_STATE live] M {mid} 1/1 {m.decode()}\n"
    path.write_text(log)
    with pytest.raises(ValueError):
        observations(tmp_path, DAY, bodies=True)
    path.write_text(log + f"[A_SYSTEM_STATE live] C {mid}\n")
    assert observations(tmp_path, DAY, bodies=True)[2][file_key] == raw
    folder = tmp_path / "state" / "live"
    folder.mkdir(parents=True)
    (folder / "pointer.json").write_text(json.dumps(dict(Pointer=mid)))
    (folder / ("M_" + mid)).write_bytes(m)
    (folder / ("B_" + bid)).write_bytes(packed)
    assert disk_snapshot(tmp_path, DAY)[1][file_key] == raw
    with pytest.raises(ValueError):
        disk_snapshot(tmp_path, "20261214")
    (folder / ("B_" + bid)).write_bytes(base64.b64encode(zlib.compress(b"bad")))
    with pytest.raises(ValueError):
        disk_snapshot(tmp_path, DAY)


def test_intents_no_sql_execution_no_lookahead_no_identity(tmp_path):
    fields = "intent_id business_date created_at account_fingerprint target_qty filled_qty filled_amount side status error_code error_message limit_price strategy_leg ts_code"
    schema = "CREATE TABLE trade_intents (\n" + ",\n".join(f"{c} TEXT" for c in fields.split()) + "\n);\n"
    line = """INSERT INTO "trade_intents" VALUES('tag','20261215','2026-12-15T01:20:17+00:00','private',100,0,0,'BUY','REJECTED','QMT_REJECTED','BROKER_REJECTED',15.12,'L','920222.BJ');\n"""
    stamp = {DAY: [("09:16:00", "before"), ("09:20:19", "after")]}
    rows = parse_intents((schema + line).encode(), DAY, stamp)
    assert rows[0]["version"] == "before" and rows[0]["reason"] == "BROKER_REJECTED"
    assert "private" not in str(rows)
    detail = line.replace("BROKER_REJECTED", "BROKER_REJECTED 88009 价格错误")
    assert parse_intents((schema + detail).encode(), DAY, stamp)[0]["reason"] == "88009"
    with pytest.raises(ValueError):
        parse_intents((schema + line + line).encode(), DAY, stamp)
    save_review(dict(asof=DAY, orders=rows), tmp_path)
    assert json.loads((tmp_path / "execution_review_latest.json").read_text())["orders"] == rows


def test_selection_obeys_cutoff_and_unknown_is_not_confirmed():
    from types import SimpleNamespace

    from qmt_native_phase0.qn_execution_review import selection_review

    result = {"trades": [dict(day=DAY, code=CODE), dict(day="20261211", code="300001.SZ")]}
    selection_review(result, None, DAY)
    assert result["trades"][0]["selection_review"] == "未覆盖"
    selection_review(result, [], DAY)
    assert result["trades"][0]["selection_review"] == "未报选股差异"
    assert result["trades"][1]["selection_review"] == "未覆盖"
    selection_review(
        result,
        [
            SimpleNamespace(key="alignment:extra:" + DAY + ":" + CODE),
            SimpleNamespace(key="alignment:l_missing:" + DAY + ":920222.BJ"),
            SimpleNamespace(key="other:private"),
        ],
        DAY,
    )
    assert len(result["selection"]["events"]) == 2
    assert result["trades"][0]["selection_flags"] == ["extra"]
    assert not result["selection"]["m_missing_checked"] and "private" not in str(result)


def test_daily_from_real_disk_protocol_and_review_exports(tmp_path):
    from qmt_native_phase0.qn_execution_review import after_close
    from qmt_native_phase0.qn_review_evidence import ACCOUNT, SUMMARY

    raw = tmp_path / "data" / "raw" / "daily"
    raw.mkdir(parents=True)
    (raw / (DAY + ".csv")).write_text(
        "trade_date,ts_code,open,high,low,close,vol\n" + f"{DAY},{CODE},21.5,21.7,20.1,20.4,100\n"
    )
    state = tmp_path / "local" / "state" / "live"
    state.mkdir(parents=True)

    def csv_row(data):
        return (",".join(data) + "\n" + ",".join(map(str, data.values())) + "\n").encode()

    fields = (
        "intent_id business_date created_at account_fingerprint target_qty filled_qty filled_amount "
        "side status error_code error_message limit_price strategy_leg ts_code"
    )
    schema = "CREATE TABLE trade_intents (\n" + ",\n".join(f"{c} TEXT" for c in fields.split()) + "\n);\n"
    line = """INSERT INTO "trade_intents" VALUES('tag','20261215','2026-12-15T01:20:17+00:00','private',6000,6000,129000,'BUY','FILLED','','',25.18,'A','300977.SZ');\n"""
    docs = {
        DB: (schema + line).encode(),
        SUMMARY: csv_row(trade(trade_key="one", entry_plan_source="BACKFILLED")),
        ACCOUNT: csv_row(sample_account()),
    }
    meta = dict(saved_at="2026-12-15 16:00:00", release="v1", files={})
    for key, blob in docs.items():
        bid = hashlib.sha256(blob).hexdigest()[:32]
        meta["files"][key] = [bid, 0, len(blob), 1]
        (state / ("B_" + bid)).write_bytes(base64.b64encode(zlib.compress(blob)))
    packed = base64.b64encode(zlib.compress(json.dumps(meta).encode()))
    mid = hashlib.sha256(packed).hexdigest()[:32]
    (state / ("M_" + mid)).write_bytes(packed)
    (state / "pointer.json").write_text(json.dumps({"Pointer": mid}))
    before = {f.name: f.read_bytes() for f in state.iterdir()}
    result = after_close(tmp_path, tmp_path / "local", DAY, dict(live_trade={}), alignment=[], start=DAY)
    output = tmp_path / "reports" / "qmt_native" / "execution_review"
    assert json.loads((output / "execution_review_latest.json").read_text()) == result
    assert "已校正" in (tmp_path / "data" / "live_trades" / "account_daily_verified.csv").read_text()
    assert result["trades"][0]["buy_release"] == "未知"
    assert result["trades"][0]["target"] is None and result["account"][0]["ace_market_value"] == 122400
    assert before == {f.name: f.read_bytes() for f in state.iterdir()}


def test_historical_full_outer_join_keeps_unmatched_and_zero():
    from research.execution_review import align

    a = dict(day=DAY, leg="A", code=CODE, qty=6000, vwap=21.50, issues=[], target=145000.0)
    ref = dict(action_date=DAY, leg="A", code=CODE, qty=5900, gross=5900 * 21.6, budget=144000.0)
    extra = dict(ref, leg="M", code="300999.SZ", qty=0, gross=0)
    result = align([a, dict(a, leg="L", code="920222.BJ")], [ref, extra], DAY, DAY)
    assert [r["result"] for r in result] == ["同日同股", "仅实盘", "仅回放意图"]
    assert result[0]["price_diff"] == pytest.approx(-0.1)
    assert result[0]["quantity_diff"] == 100 and result[0]["budget_diff"] == 1000
    for live, rows in (([a, a], [ref]), ([a], [ref, ref]), ([a], [dict(ref, qty=0)])):
        with pytest.raises(ValueError):
            align(live, rows, DAY, DAY)


def test_dual_match_shared_cash_missing_input_and_attribution():
    from research.execution_review import dual_match
    from tests.test_research_causality import CFG, A, L, bar
    from tests.test_research_causality import DAY as day

    a = dict(
        day=day,
        leg="A",
        code=A,
        target=82500.0,
        issues=[],
        open=10.0,
        qty=8000,
        vwap=10.0,
        amount=80000.0,
        closed=True,
        sell_reference=11.0,
        sell_edge=0.0,
        gross=8000.0,
    )
    l = dict(a, leg="L", code=L, target=17000.0, qty=1600, amount=16000.0, gross=1600.0)
    report = dict(trades=[l, a], auction=[], missing=[])
    bars = {day + "|" + A: bar(), day + "|" + L: bar(up=13.0)}
    funds = {day: dict(available=100000, asset=100000)}
    config = dict(live_trade=CFG)
    assert all("缺盘前" in x["status"] for x in dual_match(report, bars, {}, config))
    assert all(x["status"] != "OK" for x in dual_match(report, {}, funds, config))
    assert all(
        x["status"] != "OK" for x in dual_match(dict(report, missing=[dict(day=day)]), bars, funds, config)
    )
    results = dual_match(report, bars, funds, config)
    assert [x["leg"] for x in results] == ["A", "L"]
    assert sum(x["auction_qty"] * x["auction_price"] for x in results) <= 100000 - CFG.get(
        "cash_buffer_amount", 1000
    )
    for r in results:
        for model in ("standard", "conservative"):
            v = r[model]
            assert v["gross_edge"] == pytest.approx(v["quantity_edge"] + v["buy_edge"] + v["sell_edge"])

    a.update(external_exit=True, sell_edge=None)
    external, regular = dual_match(report, bars, funds, config)
    assert "gross_edge" not in external["standard"] and "sell_edge" not in external["conservative"]
    assert "gross_edge" in regular["standard"]


def test_metadata_cache_is_optional_and_rechecked(tmp_path):
    log = tmp_path / "XtClient_FormulaOutput_20261214.log"
    cache = tmp_path / "cache.json"
    cache.write_text("corrupt")
    stamp = "2026-12-14 09:20:00 实盘定仓：策略A 可用资金65000元，总资产70000元\n"
    log.write_text(stamp)
    first = observations(tmp_path, DAY, cache=cache)
    assert first[1]["20261214"][1] == 65000
    assert first == observations(tmp_path, DAY, cache=cache)
    log.write_text(stamp.replace("65000", "65000.25"))
    assert observations(tmp_path, DAY, cache=cache)[1]["20261214"][1] == 65000.25
    assert observations(tmp_path, DAY)[1]["20261214"][1] == 65000.25


def test_no_intraday_quote_correction_and_frozen_plan_mismatch():
    original = sample_account(recorded_at="2026-12-15 14:59:59")
    result = close_values(original, [trade()], [order()], lambda *_: (21.5, 20.4))
    assert result["review"] == "待核对" and not result["corrected_by"]
    plan = dict(
        entry_target_qty=6000,
        entry_date=DAY,
        ts_code=CODE,
        strategy_leg="A",
        entry_target_amount=129000,
        auction_planned_qty=5600,
        pov_planned_qty=400,
    )
    buy = trade(**plan, auction_filled_qty=5600, pov_filled_qty=400, other_buy_filled_qty=0)
    group = {(DAY, "A", CODE, "BUY"): [order()]}

    def check(**update):
        return trade_row(buy, group, lambda *_: (21.5, 20.4), {**plan, **update}, DAY)

    assert check()["quantity_delta"] == 0 and not check()["issues"]
    assert check(ts_code="300001.SZ")["issues"]
    assert check(entry_target_qty=5700)["issues"]
    assert check(auction_planned_qty=5500)["issues"]


def test_external_failure_replaces_latest_and_keeps_existing_archive(tmp_path, monkeypatch, capsys):
    import importlib.util
    from pathlib import Path
    from qmt_native_phase0 import qn_execution_review as review_module

    src = Path(__file__).resolve().parents[1] / "qmt_native_phase0" / "qmt_external_checks.py"
    spec = importlib.util.spec_from_file_location("offline_checks", src)
    wrapper = importlib.util.module_from_spec(spec)
    monkeypatch.setenv("A_SYSTEM_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    spec.loader.exec_module(wrapper)
    folder = tmp_path / "reports" / "qmt_native" / "execution_review"
    save_review(dict(asof="20261214", trades=[]), folder)

    def fail(root, base, day, config, *, alignment, start):
        assert start == "20261201"
        raise ValueError("sensitive text")

    monkeypatch.setattr(review_module, "after_close", fail)
    wrapper.execution_review(DAY, {}, [], "20261101", dict(ac_start_date="20261201"))
    latest = json.loads((folder / "execution_review_latest.json").read_text())
    assert latest == dict(status="ERROR", reason="ValueError", asof=DAY)
    assert "sensitive" not in capsys.readouterr().out
    assert (folder / "execution_review_20261214.json").is_file()


def outside_input(leg="A"):
    from qmt_native_phase0.qn_execution_review import BROKER_EXIT_SOURCE

    t = trade(strategy_leg=leg, trade_key="one", entry_plan_source="BACKFILLED",
              execution_status="已平仓", exit_date="20261216", exit_fill_amount=132000,
              exit_filled_qty=6000, exit_other_filled_qty=6000, exit_other_fill_amount=132000,
              exit_remaining_qty=0, benchmark_close=21)
    orders = [order(leg=leg), order(leg=leg, day=t["exit_date"], side="SELL",
                                   status="CANCELLED", qty=0, amount=0)]
    parts = [
        dict(order_id="private-id-" + str(n), buy_date=DAY, sell_date=t["exit_date"],
             strategy_leg=leg, ts_code=CODE, entry_shares=n, sell_price=22, status="closed",
             broker_confirmed_absent=True, ghost_clear_source="逐票同步-账户心跳",
             broker_confirmed_absent_at="2026-12-16 10:15:00",
             sell_price_backfilled_at="2026-12-16 15:01:01", sell_price_source=BROKER_EXIT_SOURCE,
             sell_price_evidence=dict(broker_sell_qty=6000, broker_sell_amount=132000,
                                      broker_order_ids=["private-ticket"], local_applied_qty_before=0),
             exit_fills_by_date={"20261216": dict(qty=n, amount=n * 22)})
        for n in (5000, 1000)
    ]
    return t, orders, parts


def outside_review(monkeypatch, t, orders, parts):
    import qmt_native_phase0.qn_execution_review as audit

    flat = dict(position_count=0, total_asset=135000, available_cash=135000)
    accounts = [sample_account(), sample_account(date="20261216", **flat),
                sample_account(date="20261217", **flat)]
    files = {audit.DB: b"", audit.SUMMARY: b"summary", audit.ACCOUNT: b"daily"}
    if parts is not None:
        files[audit.POSITIONS] = json.dumps(parts).encode()
    monkeypatch.setattr(audit, "parse_intents", lambda *_: orders)
    monkeypatch.setattr(audit, "ClosingPrices", lambda *_: lambda *_: (21.5, 20.4))
    monkeypatch.setattr(audit, "rows", lambda payload: {b"summary": [t], b"daily": accounts, b"": []}[payload])
    return audit.review("20261217", files, {}, {}, None, 1000)


@pytest.mark.parametrize("leg", ["A", "L", "E"])
def test_external_exit_once_per_stock_from_exit_day(monkeypatch, tmp_path, leg):
    from research.execution_review import export_tables

    t, orders, parts = outside_input(leg)
    original = json.dumps((t, orders, parts))
    result = outside_review(monkeypatch, t, orders, parts)
    assert original == json.dumps((t, orders, parts))
    assert result["external_exits"] == [
        dict(entry=DAY, day="20261216", leg=leg, code=CODE, qty=6000, amount=132000)
    ]
    assert "private" not in json.dumps(result)
    assert not any(r["issues"] for r in result["account"])
    field = "l_market_value" if leg == "L" else "ace_market_value"
    assert [r[field] for r in result["account"]] == [122400, 0, 0]
    assert result["orders"] + result["legacy_orders"] == orders
    if leg == "E":
        assert not result["orders"] and not result["trades"] and not result["versions"]
        assert result["legacy_orders"] == orders and result["auction"][0]["legs"] == ["E"]
    else:
        row, = result["trades"]
        assert row["external_exit"] and row["closed"] and row["sell_release"] == "系统外卖出"
        assert row["sell_vwap"] == 22 and row["gross"] == 3000 and not row["issues"]
        assert row["price_edge"] is None and row["sell_edge"] is None
        version, = result["versions"]
        assert version["external_closed"] == 1 and version["closed"] == version["same_release_closed"] == 0
    export_tables(result, tmp_path)
    assert "132000" in (tmp_path / "系统外卖出.csv").read_text(encoding="utf-8-sig")
    assert all("private" not in p.read_text(encoding="utf-8-sig") for p in tmp_path.glob("*.csv"))


@pytest.mark.parametrize("bad", [
    "missing", "incomplete", "unconfirmed", "sold_by_system", "wrong_day", "future", "duplicate",
    "different_leg", "different_stock", "wrong_entry", "partial", "mismatch", "bad_fill",
    "wrong_amount", "pending", "mixed", "bad_buy", "missing_qty",
])
def test_unconfirmed_external_exit_still_reports_differences(monkeypatch, bad):
    t, orders, parts = outside_input()
    first = parts[0]
    if bad == "missing":
        parts = None
    elif bad == "incomplete":
        parts.pop()
    elif bad == "unconfirmed":
        first["broker_confirmed_absent"] = False
    elif bad == "sold_by_system":
        first["sell_price_source"] = "QMT当天系统卖单成交（逐票同步关仓后补价）"
    elif bad == "wrong_day":
        first["sell_date"] = "20261217"
    elif bad == "future":
        first["sell_price_backfilled_at"] = "2026-12-18 08:00:00"
    elif bad == "duplicate":
        first["order_id"] = parts[1]["order_id"]
    elif bad == "different_leg":
        first["strategy_leg"] = "M"
    elif bad == "different_stock":
        first["ts_code"] = "300001.SZ"
    elif bad == "wrong_entry":
        first["buy_date"] = "20261214"
    elif bad == "partial":
        first["sell_price_evidence"]["local_applied_qty_before"] = 100
    elif bad == "mismatch":
        first["sell_price_evidence"]["broker_sell_amount"] += 1
    elif bad == "bad_fill":
        first["exit_fills_by_date"]["20261216"]["qty"] -= 1
    elif bad == "wrong_amount":
        t["exit_fill_amount"] -= 1
    elif bad == "pending":
        orders[-1]["status"] = "SUBMITTED"
    elif bad == "mixed":
        orders[-1].update(qty=100, amount=2200)
    elif bad == "bad_buy":
        orders[0]["amount"] -= 1
    elif bad == "missing_qty":
        first["sell_price_evidence"].pop("broker_sell_qty")
    result = outside_review(monkeypatch, t, orders, parts)
    assert not result["external_exits"]
    assert "卖方委托与成交不一致" in result["trades"][0]["issues"]
    assert all("成交数量与持仓不符" in r["issues"] for r in result["account"][1:])
    assert all(r["corrected_by"] == {} for r in result["account"][1:])


def test_ambiguous_exit_cannot_be_reused_by_another_leg():
    from qmt_native_phase0.qn_execution_review import external_exits

    t, orders, parts = outside_input()
    assert not external_exits(json.dumps(parts).encode(), [t, dict(t, strategy_leg="E")], orders, "20261217")
