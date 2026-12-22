"""收盘数据核对的参考数据（QMT 外运行，2026-12-10 起；说明见 src/close_data_check.py、docs/close_data_check.md）。

QMT 里的 Python 不能联网，QMT 原生版的日线和涨停池全靠 QMT 行情；12-07~12-09 行情线路落后，涨停池连续少了
2/8/21 只，A 因此漏选。本脚本由虚拟机上的推送转发程序在收盘后调起：从 Tushare（回测和研究用的同一个数据源）
取信号日的全市场日线和最近 reference_days 个交易日的涨停池，**前后两次取到的内容一样**才认为 Tushare 已经出全，
写进注册表 HKCU\\Software\\A_System\\QmtNative 的 CloseRef（QMT 宿主每分钟看一次 CloseRefAt，变了就读进来）。

不碰 data/raw（那是 18:40 以后外部检查采集的事），只写注册表和 reports/close_reference/ 下的留档。
排查用的 --no-registry 只把取数结果留档到 reports/close_reference/no_registry/，不写注册表，也不碰正式的
发布记录（2026-12-10 起；以前写同一个目录，手动连跑两次会留下“已发布”记录，之后转发程序以为发过了就不写注册表）。

退出码：0 已发布（或和已发布的完全相同）；3 Tushare 还没出全或前后两次不一样（稍后再试）；1 出错。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).absolute().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.close_data_check import (  # noqa: E402
    DAILY_COLUMNS,
    REGISTRY_VALUE,
    build_reference,
    encode_feed,
    reference_digest,
    reference_problem,
    settings_from_config,
)
from src.limit_source_quality import (  # noqa: E402
    MIN_DAILY_ROWS, PRICE_FIELDS, STOP_FIELDS, checked_day_codes, confirmed_placeholders, possible_placeholder,
)
from src.utils.time_utils import now_beijing  # noqa: E402

OUTPUT_DIR = PROJECT_ROOT / "reports" / "close_reference"
NO_REGISTRY_DIR = OUTPUT_DIR / "no_registry"   # --no-registry 的留档，和正式发布记录分开
REGISTRY_KEY = r"Software\A_System\QmtNative"
EXIT_DONE, EXIT_ERROR, EXIT_NOT_READY = 0, 1, 3
MIN_DAILY_PERCENT = 98        # 信号日日线行数不少于前一交易日的98%
MIN_LIMIT_PERCENT = 85        # 信号日涨停池至少占“非ST、收盘价=涨停价”股票的85%（2026-11-26~12-09实测96%~100%）


def open_days() -> list[str]:
    path = PROJECT_ROOT / "data" / "raw" / "trade_calendar.csv"
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    head = lines[0].split(",")
    i_date, i_open = head.index("cal_date"), head.index("is_open")
    return sorted(r.split(",")[i_date] for r in lines[1:] if r.split(",")[i_open].strip() in ("1", "1.0"))


def window(signal_date: str, days: list[str], count: int) -> list[str]:
    if signal_date not in days:
        raise ValueError("%s 不是交易日" % signal_date)
    idx = days.index(signal_date)
    return days[max(0, idx - count + 1): idx + 1]


def fetch(source, signal_date: str, limit_days: list[str], limit_fields: str | None) -> tuple[list, dict]:
    daily = source.get_daily(trade_date=signal_date, fields="trade_date," + ",".join(DAILY_COLUMNS))
    daily = daily[daily["ts_code"].astype(str).str.len() > 0] if not daily.empty else daily
    daily_rows = daily.to_dict("records") if not daily.empty else []
    limits = {}
    for day in limit_days:
        frame = source.get_limit_list(trade_date=day, limit_type="U", fields=limit_fields)
        if not frame.empty and "trade_date" in frame.columns:
            frame = frame[frame["trade_date"].astype(str) == day]
        limits[day] = frame.to_dict("records") if not frame.empty else []
    return daily_rows, limits


def clean_limit_window(source, signal_date, daily_rows, limits, prices):
    """原始记录留在源端，清理仅作用于本轮对照副本。后续窗口仍按异常发生日的证据核实。"""
    cleaned, proof = {}, []
    for day, rows in limits.items():
        if not any(map(possible_placeholder, rows)):
            cleaned[day] = rows
            continue
        daily, bands = daily_rows, prices
        if day != signal_date:
            daily = source.get_daily(trade_date=day, fields="ts_code,trade_date").to_dict("records")
            bands = source._call("stk_limit", trade_date=day, fields=PRICE_FIELDS)
        traded = checked_day_codes(daily, day)
        if len(traded) < MIN_DAILY_ROWS:
            raise ValueError(f"{day} 日线过少")
        basic = source.get_daily_basic(trade_date=day, fields="ts_code,trade_date")
        # 只取按交易日发布的行情表，不对非候选逐股查询或运行公告风控。
        stops = source._call("suspend_d", trade_date=day, fields=STOP_FIELDS)
        verified = confirmed_placeholders(day, rows, traded, basic, bands, stops)
        cleaned[day] = [r for r in rows if r["ts_code"] not in verified]
        if not cleaned[day]:
            raise ValueError(f"{day} 排除占位后涨停池为空")
        proof.extend(verified.values())
    return cleaned, proof


def completeness_problem(source, signal_date: str, prev_day: str, daily_rows: list, limit_rows: list,
                         *, prices=None) -> str:
    """用Tushare自己的数据查信号日是否出全（防止只出了一部分就被当成参考数据，反过来把QMT的对数据改错）：
    日线行数和前一交易日比；涨停池必须都是收盘价=涨停价的股票，且至少占非ST收盘价=涨停价股票的 MIN_LIMIT_PERCENT%。"""
    prev = source.get_daily(trade_date=prev_day, fields="ts_code")
    if len(prev) and len(daily_rows) * 100 < MIN_DAILY_PERCENT * len(prev):
        return "日线 %d 行，前一交易日 %d 行" % (len(daily_rows), len(prev))
    limits = prices if prices is not None else source._call("stk_limit", trade_date=signal_date)
    up = dict(zip(limits["ts_code"].astype(str), limits["up_limit"])) if not limits.empty else {}
    if not up:
        return "取不到涨停价表"
    at_limit = {str(r["ts_code"]) for r in daily_rows
                if str(r["ts_code"]) in up and abs(float(r["close"]) - float(up[str(r["ts_code"])])) < 0.005}
    pool = {str(r["ts_code"]) for r in limit_rows}
    outside = sorted(pool - at_limit)
    if outside:
        return "涨停池里有%d只收盘价不等于涨停价：%s" % (len(outside), ",".join(outside[:5]))
    basic = source.get_stock_basic()
    names = dict(zip(basic["ts_code"].astype(str), basic["name"].astype(str))) if not basic.empty else {}
    eligible = {c for c in at_limit if "ST" not in names.get(c, "").upper() and "退" not in names.get(c, "")}
    if eligible and len(pool) * 100 < MIN_LIMIT_PERCENT * len(eligible):
        return "涨停池 %d 只，非ST收盘价=涨停价 %d 只，像是没出全" % (len(pool), len(eligible))
    return ""


def write_registry(value: str, stamp: str) -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REGISTRY_KEY) as key:
        winreg.SetValueEx(key, REGISTRY_VALUE, 0, winreg.REG_SZ, value)
        winreg.SetValueEx(key, REGISTRY_VALUE + "At", 0, winreg.REG_SZ, stamp)


def read_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def verified_receipt(published, signal_date, output_dir):
    """重发行情不能复用已丢失、冲突或损坏的 C 凭据，也不能被它妨碍。"""
    receipt = published.get("c_risk")
    if not isinstance(receipt, dict) or receipt.get("signal_date") != signal_date:
        return None
    try:
        from qmt_native_phase0.qn_c_risk_task import receipt_for
        req = {k: receipt[k] for k in ("version", "code", "signal_date", "planned_buy_date")}
        checked = receipt_for(output_dir.parent.parent, req)
        if checked and checked == receipt:
            return checked
    except (ImportError, ValueError, OSError, KeyError, TypeError, AttributeError):
        print("C公告凭据未通过复查，仅更新收盘行情。")
    return None


def run(signal_date: str, *, source, settings: dict, limit_fields: str | None, days: list[str],
        registry_writer=write_registry, output_dir: Path = OUTPUT_DIR, now=now_beijing) -> int:
    limit_days = window(signal_date, days, int(settings["reference_days"]))
    daily_rows, limits = fetch(source, signal_date, limit_days, limit_fields)
    stamp = now().strftime("%Y-%m-%d %H:%M:%S")
    if len(daily_rows) < MIN_DAILY_ROWS or not limits.get(signal_date):
        print("Tushare %s 还没出全：日线 %d 行，涨停池 %d 只" % (signal_date, len(daily_rows),
                                                          len(limits.get(signal_date) or [])))
        return EXIT_NOT_READY
    empty = [d for d in limit_days if not limits.get(d)]
    if empty:
        print("Tushare 这几天的涨停池是空的：%s，稍后再试" % ",".join(empty))
        return EXIT_NOT_READY
    prev_day = days[days.index(signal_date) - 1]
    prices = source._call("stk_limit", trade_date=signal_date, fields=PRICE_FIELDS)
    try:
        limits, proof = clean_limit_window(source, signal_date, daily_rows, limits, prices)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        # 接口异常可能含凭据，只记异常类别和待核日期，不记录请求内容。
        dates = [day for day, rows in limits.items() if any(map(possible_placeholder, rows))]
        print("Tushare %s 涨停池占位证据待核，稍后再试（%s，涉及 %s）" %
              (signal_date, type(exc).__name__, ",".join(dates)))
        return EXIT_NOT_READY
    problem = completeness_problem(source, signal_date, prev_day, daily_rows, limits[signal_date], prices=prices)
    if problem:
        print("Tushare %s 还没出全：%s，稍后再试" % (signal_date, problem))
        return EXIT_NOT_READY
    payload = build_reference(signal_date, daily_rows, limits, generated_at=stamp)
    if proof:
        # 证据也参与两次取数的摘要比对。只供留档，不进入涨停统计或候选凭据。
        payload["suspended_placeholders"] = proof
        print("已核实全天停牌占位，仅从参考涨停池剔除：" +
              "、".join(r["trade_date"] + "/" + r["ts_code"] for r in proof))
    problem = reference_problem(payload)
    if problem:
        print("参考数据不合格：%s" % problem)
        return EXIT_NOT_READY
    digest = reference_digest(payload)
    probe_path = output_dir / ("probe_%s.json" % signal_date)
    published_path = output_dir / ("published_%s.json" % signal_date)
    published = read_json(published_path)
    receipt = verified_receipt(published, signal_date, output_dir)
    if published.get("digest") == digest and published.get("c_risk") == receipt:
        print("%s 的参考数据和已发布的相同（%s），不重发" % (signal_date, published.get("at")))
        return EXIT_DONE
    probe = read_json(probe_path)
    if probe.get("digest") != digest:
        write_json(probe_path, {"signal_date": signal_date, "digest": digest, "at": stamp,
                                "daily_rows": len(daily_rows), "limit_counts": {d: len(limits[d]) for d in limit_days}})
        print("%s 第一次取到（日线 %d 行，涨停池 %s），等下一次取到相同内容再发布" % (
            signal_date, len(daily_rows), ",".join("%s:%d" % (d[4:], len(limits[d])) for d in limit_days)))
        return EXIT_NOT_READY
    # 同一信号日市场数据再次稳定发布时，保留已经核对的 C 凭据。市场摘要只比较行情。
    if receipt:
        payload["c_risk"] = receipt
    feed = encode_feed(payload)
    registry_writer(feed, stamp)
    write_json(output_dir / ("close_reference_%s.json" % signal_date), payload)
    write_json(published_path, {"signal_date": signal_date, "digest": digest, "at": stamp, "bytes": len(feed),
                                "replaced": published.get("digest") is not None,
                                **({"c_risk": payload["c_risk"]} if "c_risk" in payload else {})})
    print("%s 的参考数据已发布：日线 %d 行，涨停池 %s，注册表 %d 字节%s" % (
        signal_date, len(daily_rows), ",".join("%s:%d" % (d[4:], len(limits[d])) for d in limit_days), len(feed),
        "（内容和上次发布的不同，已更新）" if published.get("digest") else ""))
    for old in sorted(output_dir.glob("close_reference_*.json"))[:-15]:
        old.unlink()
    return EXIT_DONE


def main() -> int:
    parser = argparse.ArgumentParser(description="收盘后从 Tushare 取核对用的参考数据，写进注册表给 QMT")
    parser.add_argument("--signal-date", required=True)
    parser.add_argument("--no-registry", action="store_true",
                        help="只取数并留档到 reports/close_reference/no_registry/，不写注册表、不影响正式发布（排查用）")
    args = parser.parse_args()
    config_path = PROJECT_ROOT / "config" / "config.json"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        settings = settings_from_config(config)
        from src.data_source import TushareDataSource

        source = TushareDataSource(config_path)
        writer = (lambda value, stamp: None) if args.no_registry else write_registry
        return run(args.signal_date, source=source, settings=settings,
                   limit_fields=(config.get("collection") or {}).get("limit_list_fields"), days=open_days(),
                   registry_writer=writer, output_dir=NO_REGISTRY_DIR if args.no_registry else OUTPUT_DIR)
    except Exception as exc:  # noqa: BLE001 - 转发程序按退出码重试，这里把原因打进日志
        print("取参考数据出错：%s: %s" % (type(exc).__name__, exc))
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
