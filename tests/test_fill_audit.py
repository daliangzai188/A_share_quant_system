import csv
import gzip
import json
from pathlib import Path

import pytest

from research.causality.auction import Order, match, minute_key
from research.fill_audit.__main__ import main, read, summary
from research.fill_audit.history import inventory
from research.fill_audit.orders import FIELDS, load_orders, predict, reconcile, verify_trades
from research.fill_audit.snapshots import compare
from research.fill_audit.windows import EvidencePolicy, assess, tail, vwap

DAY, CODE = "20240115", "300001.SZ"
K = DAY + "|" + CODE
BAR = [10., 10.2, 9.9, 10., 1000, 10000.]
OP = [10., 10., 10., 10., 1000, 10000.]
CONFIG = json.loads((Path(__file__).resolve().parents[1]/"config/config.json").read_text())["live_trade"]


def fixture(path, values):
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(FIELDS)
        for t, *v in values:
            writer.writerow([DAY, t, "L", CODE, "BUY", *v])
    return path


def bar():
    return dict(signal="20240112", op=10., up=12., base=10., first_row_phase="09:25",
                m={minute_key(i):list(BAR if i else OP) for i in range(62)})


def test_cli_receipts_independent_of_price(tmp_path):
    orders = fixture(tmp_path/"orders.csv", [
        ["09:20:00", 11, 500, "REJECTED", 0, 0],
        ["09:35:11", 10, 300, "CANCELLED", 100, 1000],
        ["09:40:12", 10, 100, "FILLED", 100, 999]])
    bars = tmp_path/"bars.json"
    bars.write_text(json.dumps({K:dict(bar(), auction=[10, 1000, 10000])}))
    result = tmp_path/"out"
    args = ["--orders", str(orders), "--bars", str(bars), "--out", str(result)]
    report = main(args)
    assert report["股票日方向"] == 1
    assert sum(i["复核多算"] for i in report["分阶段"]) == 1
    with (result/"成交按日汇总.csv").open(encoding="utf-8-sig") as f:
        total, = csv.DictReader(f)
    assert total["成交股数"] == "200" and float(total["加权成交价"]) == 9.995
    with pytest.raises(FileExistsError):
        main(args)


@pytest.mark.parametrize("state,requested,filled,cash", [
    ("FILLED", 100, 99, 990), ("CANCELLED", 100, 100.2, 999), ("FILLED", 100, 100, 1010),
    ("REJECTED", 100, 10, 100), ("CANCELLED", 100, 0, 10), ("FILLED", 100, 100, "nan"),
    ("CANCELLED", 100, 101, 999), ("PARTIAL_CANCELLED", 100, 0, 0)])
def test_bad_receipt(tmp_path, state, requested, filled, cash):
    with pytest.raises(ValueError):
        load_orders(fixture(tmp_path/"bad", [["09:35:11", 10, requested, state, filled, cash]]))


def test_ambiguous_key_and_unfinished_are_not_zero(tmp_path):
    request = ["09:35:11", 10, 100, "PENDING", 0, 0]
    with pytest.raises(ValueError, match="重复"):
        load_orders(fixture(tmp_path/"duplicate", [request]*2))
    orders = load_orders(fixture(tmp_path/"one", [request]))
    details, totals = reconcile(orders, {K:bar()})
    assert totals[0]["成交股数"] is None
    assert summary(details)[0]["可比"] == 0 and details[0]["原多算"] is None
    with pytest.raises(ValueError, match="未终结"):
        verify_trades(totals, [])
    other = load_orders(fixture(tmp_path/"mirror", [["09:35:11", 10, 100, "FILLED", 100, 1000]]))
    with pytest.raises(ValueError, match="两表"):
        reconcile(orders, {}, other)
    with pytest.raises(ValueError, match="股数或均价"):
        verify_trades(reconcile(other, {})[1], [])


def test_unknown_auction_or_minute_not_a_fill():
    d = bar()
    key = (DAY, "09:20:01", "L", CODE, "BUY")
    assert predict(key, 11., 100, d)["复核估计"] is None
    d["auction"] = [10., 1000, 12000.]
    assert predict(key, 11., 100, d)["复核估计"] is None
    d["m"].pop("09:36")
    assert predict((DAY, "09:35:11", "L", CODE, "BUY"), 10, 100, d)["复核估计"] is None
    assert predict((DAY, "09:26:11", "L", CODE, "BUY"), 10, 100, d)["阶段"] == "旧预挂"


def test_auction_and_minutes_separate():
    d = bar()
    d["m"]["09:30"] = BAR
    assert inventory({K:d})[0]["证据"] == "混合多价不能拆量"
    d["auction"] = dict(price=10., shares=500, yuan=5000, trade_date=DAY, ts_code=CODE,
                        phase="09:25", source="stk_auction")
    assert inventory({K:d})[0]["双项通过"]
    d["m"]["09:36"][5] = 1
    assert not inventory({K:d})[0]["双项通过"]
    d["signal"] = DAY
    with pytest.raises(ValueError):
        inventory({K:d})


def test_pov_price_cage_and_touch():
    rule = EvidencePolicy()
    assert assess(CODE, 10.8, BAR, [BAR], rule)[0] == []
    assert assess(CODE, 10., OP, [OP], rule)[1] == "仅触及限价"
    assert assess(CODE, 10., OP, [OP, BAR], rule) == ([BAR], "")
    assert assess(CODE, 10., OP, [BAR[:4]+[0,0]], rule)[0] == []


def test_boundary_and_legacy_unchanged():
    order = Order(DAY, "L", CODE, 20000., 20000., 9., 0)
    d = bar()
    d["m"]["09:30"] = [10., 10., 10., 10., 100000, 1000000.]
    for i in range(1, 62):
        d["m"][minute_key(i)] = [10.3, 10.4, 10.3, 10.3, 100000, 1030000]
    d["m"]["09:31"][2] = 10.15
    d["m"]["09:35"][2] = 10.15

    def run(**kw):
        return match(order, d, CONFIG, 30000, .0003, 5., .00001, **kw)

    assert run()["qty"] > 0
    assert run(policy=EvidencePolicy())["qty"] == 0
    assert run(policy=EvidencePolicy(inner=False))["qty"] > 0
    with pytest.raises(ValueError):
        run(conservative=True, policy=EvidencePolicy())
    d["m"]["09:32"][2] = 10.18
    assert run(policy=EvidencePolicy())["qty"] > 0


def test_tail_and_closing_windows():
    assert tail(BAR, 500, 9, last_window=True) == (333, 10.)
    assert tail(BAR, 500, 10) == (0, None)
    assert tail(BAR, 500, 9, fraction=.1, use_vwap=True) == (100, 10.)
    with pytest.raises(ValueError):
        vwap(BAR[:4]+[0,0])
    key = (DAY, "14:57:11", "A", CODE, "SELL")
    assert predict(key, 9, 500, {"m":{"15:00":OP}})["复核估计"]
    assert predict(key, 9, 500, {"m":{}})["复核估计"] is None


def test_tick_pair_and_duplicate_snapshot(tmp_path):
    p = tmp_path/DAY
    p.mkdir()
    with gzip.open(p/(CODE+".csv.gz"), "wt") as f:
        f.write("ts,volume,lastPrice\n"+DAY+"092501.000,10,10\n")
    raw = dict(trade_date=DAY, ts_code=CODE, price=10., vol=1000, amount=10000.)
    mixed = dict(raw, open=10., high=10.2, low=9.9, vol=2000)
    cache = {DAY:dict(stk_auction={CODE:raw}, stk_auction_o={CODE:mixed})}
    assert compare([tmp_path], cache)[0]["纯竞价量占比"] == .5
    with pytest.raises(ValueError, match="重复"):
        compare([tmp_path, tmp_path], cache)
    raw["trade_date"] = "20240116"
    with pytest.raises(ValueError, match="不符"):
        compare([tmp_path], cache)


def test_json_duplicates(tmp_path):
    p = tmp_path/"data.json"
    p.write_text('{"09:31":1,"09:31":2}')
    with pytest.raises(ValueError, match="重复"):
        read(p)
