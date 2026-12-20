"""离线交叉核对 QMT 快照与两种竞价表，绝不从混合量反推每笔实盘成交。"""
import csv
import gzip
import re
from types import SimpleNamespace

from src.daemon.sell import _pick_sell_limit_price
from src.market_data_quality import trading_date
from .orders import number


def extract(path, day):
    rows = []
    with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        names = next(reader)
        if names[0] != "ts" or len(set(names)) != len(names):
            raise ValueError("快照时间或字段错误")
        for fields in reader:
            if not fields or fields[0][:8] != day:
                raise ValueError("快照日期错位")
            t = fields[0][8:14]
            if "092500" <= t <= "093010" or "145457" <= t <= "145507":
                if len(fields) != len(names):
                    raise ValueError("快照列数异常")
                row = dict(zip(names, fields))
                rows.append(dict(row, ts=t))
    return sorted(rows, key=lambda x: x["ts"])


def pair(path, cache):
    day = trading_date(path.parent.name)
    code = path.name.removesuffix(".csv.gz")
    if not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", code):
        raise ValueError("快照股票代码异常")
    data = cache.get(day, {})
    auction = data.get("stk_auction", {}).get(code)
    mix = data.get("stk_auction_o", {}).get(code)
    for record in (auction, mix):
        if record and (record["ts_code"] != code or record["trade_date"] != day):
            raise ValueError("竞价资料日期或股票不符")
    rows = extract(path, day)
    result = dict(日期=day, 股票=code, 竞价一致=None)
    opening = [r for r in rows if r["ts"] < "093000" and number(r["volume"]) and number(r["lastPrice"])]
    if auction and number(auction["vol"]) and opening:
        q = opening[-1]
        p, v = number(q["lastPrice"]), number(q["volume"], shares=True)
        if not (code.endswith(".BJ") and abs(number(q["amount"])-v*p) < 1):
            v *= 100
        av = number(auction["vol"], shares=True)
        ap = number(auction["price"])
        result.update(快照价=p, 快照股数=v, 独立股数=av, 独立价格=ap,
                      竞价一致=abs(p-ap) < .005 and av == v and abs(number(auction["amount"])-ap*av) < .011)
        if result["竞价一致"] and mix and number(mix["vol"]) and abs(number(mix["open"])-ap) < .005:
            result.update(开盘行类别="混合" if mix["high"] != mix["low"] else "单价",
                          开盘行量=mix["vol"], 纯竞价量占比=av/number(mix["vol"]))
    buy = [r for r in rows if "093005" <= r["ts"] <= "093010"]
    if buy and number(buy[-1]["askPrice1"]) and number(buy[-1]["lastPrice"]):
        result["买时卖一相对最新价bp"] = (number(buy[-1]["askPrice1"])/number(buy[-1]["lastPrice"])-1)*1e4
    sell = [r for r in rows if "145457" <= r["ts"] <= "145502"]
    if sell and number(sell[-1]["bidPrice1"]) and number(sell[-1]["lastPrice"]):
        r = sell[-1]
        quote = SimpleNamespace(ts_code=code, bid_prices=[number(r[f"bidPrice{i}"]) for i in range(1, 6)],
                                ask_prices=[number(r["askPrice1"])], last_price=number(r["lastPrice"]),
                                pre_close=number(r["lastClose"]))
        limit, _ = _pick_sell_limit_price(quote, continuous_auction=True)
        result.update(观察时间=r["ts"], 卖出限价=limit, 买一=quote.bid_prices[0], 卖一=quote.ask_prices[0],
                      最新相对买一bp=1e4*(quote.last_price/quote.bid_prices[0]-1))
        after = [s for s in rows if "145502" < s["ts"] <= "145507"]
        if after:
            result["次快照仍可即时卖"] = number(after[0]["bidPrice1"]) >= limit > 0
    return result


def compare(roots, cache):
    found = {}
    for root in roots:
        for path in sorted(root.glob("*/*.csv.gz")):
            key = path.parent.name, path.name
            if key in found:
                raise ValueError(f"重复快照 {key}")
            found[key] = pair(path, cache)
    if not found:
        raise ValueError("没有快照")
    return list(found.values())
