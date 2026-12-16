"""策略 L 晚间信号（QMT 外运行；ACE+M+L 新框架，2026-11-26）。

L 在 QMT 外计算。16:30 起由现有转发程序重试：东方财富完整时先生成计划，公开源不完整时用 Tushare。
公开源计划发布后，转发程序另调本脚本复核 Tushare，同一结果不重复推送。规则见 docs/strategy_l.md。

步骤：①补齐 T 日日线/每日指标（同生产第①步采集脚本）；②取 T 日龙虎榜与席位，每条公告都能对上席位才算取全；
③更新名称变更记录（判断历史时点 ST）；④按 src/strategy_l.py 算 T 日候选，首选即 T+1 计划；
⑤按历史首选与买卖结果更新 L 影子净值，得出 T+1 是否处于 L 自身停手；⑥写 reports/strategy_l/ 留档，
带 --write-registry 时把计划写进注册表 HKCU\\Software\\A_System\\QmtNative 的 LPlan（QMT 宿主开盘前读入）。

退出码：0 完成（有首选或无候选）；3 数据还没出全（稍后再试）；1 出错（L 次日不开仓）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
from collections import Counter, OrderedDict
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).absolute().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd

from scripts.strategy_l_eastmoney import EastmoneyLhbError, fetch_lhb
from src.ace_m_replay import RawPrices, make_l_outcome
from src.equity_curve_stop import allowed_flags
from src.portfolio_ace_m import L_SELF_STOP_SCALE, L_SELF_STOP_TARGET_PCT
from src.rolling_signal_store import (ERROR, NO_CANDIDATE, SIGNAL_READY, save_recent_signal, save_recent_signal_run,
                                      signal_by_signal_date)
from src.strategy_l import (
    A_SHARE_CODE,
    L_SHADOW_START,
    L_STOP_LAG,
    L_STOP_MA_WINDOW,
    L_STOP_MIN_DAYS,
    L_VERSION,
    STRATEGY_L_LEG,
    LInputs,
    NameHistory,
    canonical_board,
    l_shadow_nav,
    select_l_candidates,
)
from src.utils.time_utils import now_beijing

RAW = PROJECT_ROOT / "data" / "raw"
CALENDAR_PATH = RAW / "trade_calendar.csv"
STOCK_BASIC_PATH = RAW / "stock_basic" / "stock_basic_all.csv"
TOP_LIST_DIR = RAW / "top_list"
TOP_INST_DIR = RAW / "top_inst"
NAMECHANGE_PATH = RAW / "namechange" / "namechange_all.csv"
OUTPUT_DIR = PROJECT_ROOT / "reports" / "strategy_l"
ROLLING_SIGNAL_PATH = OUTPUT_DIR / "l_signals_recent.json"
RUN_STATUS_PATH = OUTPUT_DIR / "l_signal_runs_recent.json"
PICKS_CACHE_PATH = OUTPUT_DIR / "l_picks_cache.json"
SHADOW_NAV_PATH = OUTPUT_DIR / "l_shadow_nav_latest.csv"
DAILY_COLUMNS = ["ts_code", "open", "high", "low", "close", "pre_close", "pct_chg", "amount", "vol"]
REGISTRY_KEY = r"Software\A_System\QmtNative"
REGISTRY_VALUE = "LPlan"
EXIT_DONE, EXIT_ERROR, EXIT_NOT_READY = 0, 1, 3
MIN_SHADOW_DAYS = L_STOP_MIN_DAYS   # L 影子净值至少要这么多交易日才给出停手判定（60日均线+滞后6日+余量）
NAMECHANGE_MAX_AGE_HOURS = 20
SIGNAL_READY_HOUR = 16         # 16:00 以前跑，信号日取上一个交易日（08:20 兜底即属此类）


class NotReady(Exception):
    """数据还没出全，稍后再试。"""


def open_days() -> list[str]:
    cal = pd.read_csv(CALENDAR_PATH, dtype=str, encoding="utf-8-sig")
    if "exchange" in cal.columns:
        cal = cal[cal["exchange"].astype(str).str.upper().isin(["SSE", ""])]
    return sorted(set(cal.loc[pd.to_numeric(cal["is_open"], errors="coerce").eq(1), "cal_date"].astype(str)))


def read_csv(path: Path, **kw) -> pd.DataFrame:
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    return pd.read_csv(path, encoding="utf-8-sig", **kw)


def default_signal_date(days: list[str], now: datetime) -> str:
    today = now.strftime("%Y%m%d")
    past = [d for d in days if d < today]
    if today in days and now.hour >= SIGNAL_READY_HOUR:
        return today
    if not past:
        raise ValueError("交易日历里没有早于今天的交易日")
    return past[-1]


class BarCache:
    """按交易日读日线（只读、带缓存），给 L 选股和影子净值用。"""

    def __init__(self, keep: int = 120) -> None:
        self._data: OrderedDict = OrderedDict()
        self._keep = keep

    def day(self, day: str) -> dict:
        if day in self._data:
            self._data.move_to_end(day)
            return self._data[day]
        frame = read_csv(RAW / "daily" / ("%s.csv" % day), dtype={"ts_code": str})
        rows = {}
        if not frame.empty:
            for rec in frame[[c for c in DAILY_COLUMNS if c in frame.columns]].to_dict("records"):
                rows[str(rec["ts_code"])] = rec
        self._data[day] = rows
        while len(self._data) > self._keep:
            self._data.popitem(last=False)
        return rows


class BarsView(dict):
    """LInputs.bars 需要 {交易日: {代码: 行情}}；按需从缓存读。"""

    def __init__(self, cache: BarCache) -> None:
        super().__init__()
        self._cache = cache

    def get(self, day, default=None):  # noqa: D401 - 与 dict 同名
        return self._cache.day(str(day))

    def __getitem__(self, day):
        return self._cache.day(str(day))


def market_mean_pct(bars_today: dict) -> float | None:
    values = [float(r["pct_chg"]) for code, r in bars_today.items()
              if A_SHARE_CODE.match(code) and r.get("pct_chg") is not None and math.isfinite(float(r["pct_chg"]))]
    return sum(values) / len(values) if values else None


def lhb_complete(top_list: pd.DataFrame, top_inst: pd.DataFrame) -> tuple[bool, str]:
    """每条按规则入选的公告均须有可用的买榜和卖榜席位。"""

    if top_list is None or top_list.empty:
        return False, "龙虎榜为空"
    if not {"ts_code", "reason", "amount", "l_amount", "l_sell"}.issubset(top_list.columns):
        return False, "龙虎榜缺少公告或成交额字段"
    board = canonical_board(top_list)
    if board.empty:
        return False, "龙虎榜没有可用的单日/三日公告"
    if top_inst is None or top_inst.empty:
        return False, "席位明细为空"
    if not {"ts_code", "reason", "side", "buy", "sell"}.issubset(top_inst.columns):
        return False, "席位明细缺少买卖方向或金额字段"
    sides = {}
    for side, field in (("0", "buy"), ("1", "sell")):
        amount = pd.to_numeric(top_inst[field], errors="coerce")
        usable = top_inst.loc[top_inst["side"].astype(str).eq(side) & amount.ge(0) & amount.lt(math.inf)]
        sides[side] = set(zip(usable["ts_code"].astype(str), usable["reason"].astype(str)))
    seats = sides["0"] & sides["1"]
    missing = [(c, r) for c, r in zip(board["ts_code"].astype(str), board["reason"].astype(str)) if (c, r) not in seats]
    if missing:
        return False, "%d 条公告缺少有效的买榜或卖榜明细（如 %s）" % (len(missing), missing[0][0])
    return True, ""


def tushare_lhb_complete(top_list: pd.DataFrame, top_inst: pd.DataFrame) -> tuple[bool, str]:
    """正式源的入选公告逐条对账。两侧有交集，同一席位的同笔金额只累计一次。"""
    ok, reason = lhb_complete(top_list, top_inst)
    if not ok:
        return ok, reason
    if "l_buy" not in top_list.columns or "exalter" not in top_inst.columns:
        return False, "Tushare 缺少龙虎榜买入合计或营业部字段"
    identities = ["ts_code", "reason"]
    board = canonical_board(top_list)
    totals = board.set_index(identities)[["l_buy", "l_sell"]]
    seats = top_inst.merge(board[identities], on=identities)
    seats["exalter"] = seats["exalter"].fillna("").astype(str).str.strip()
    seats["side"] = seats["side"].astype(str)
    shanghai = seats["ts_code"].astype(str).str.endswith(".SH")
    for side, field in (("0", "buy"), ("1", "sell")):
        raw = seats[field]
        # 沪市只披露席位在该方向的金额，另一方向留空。该方向的金额缺失仍必须拒绝。
        blank = raw.isna() | raw.astype(str).str.strip().eq("")
        seats[field] = pd.to_numeric(raw, errors="coerce").mask(shanghai & seats["side"].ne(side) & blank, 0.0)
    for key, group in seats.groupby(identities, sort=False):
        code, _ = key
        if (group["exalter"].eq("").any() or not group["side"].isin(("0", "1")).all()
                or not group[["buy", "sell"]].ge(0).all().all()
                or not group[["buy", "sell"]].lt(math.inf).all().all()
                or group.duplicated(["side", "exalter", "buy", "sell"]).any()):
            return False, "%s 的 Tushare 席位含无效或重复记录" % code
        unique_seats = group.drop_duplicates(["exalter", "buy", "sell"])
        for side, field in (("0", "buy"), ("1", "sell")):
            try:
                expected = float(totals.at[key, "l_" + field])
            except (TypeError, ValueError):
                return False, "%s 的 Tushare 公告买卖合计无效" % code
            observed = math.fsum(unique_seats[field])
            side_count = int(group["side"].eq(side).sum())
            disclosed_count = int(unique_seats[field].gt(0).sum())
            if (not math.isfinite(expected) or expected < 0
                    or not math.isclose(observed, expected, rel_tol=1e-12, abs_tol=0.05)
                    or not min(5, disclosed_count) <= side_count <= 5):
                return False, "%s 的 Tushare %s席位与公告合计尚未对齐" % (code, "买榜" if side == "0" else "卖榜")
    return True, ""


def ensure_market_data(day: str) -> None:
    """T 日日线与每日指标不全就调生产第①步采集脚本补；仍不全则 NotReady。"""

    need = [RAW / "daily" / ("%s.csv" % day), RAW / "daily_basic" / ("%s.csv" % day)]
    if all(p.exists() and p.stat().st_size > 0 for p in need):
        return
    subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts" / "collect_all_data.py"), "--start-date", day,
                    "--end-date", day, "--skip-limit"], cwd=str(PROJECT_ROOT), check=False,
                   timeout=900)
    if not all(p.exists() and p.stat().st_size > 0 for p in need):
        raise NotReady("T 日日线或每日指标还没有")


def _atomic_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    try:
        temp.write_text(content, encoding=encoding)
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink()


def _save_json(path: Path, payload: dict) -> None:
    _atomic_text(path, json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))


def _public_path(day: str) -> Path:
    return RAW / "strategy_l_eastmoney" / ("%s.json" % day)


def _public_snapshot(day: str) -> tuple[pd.DataFrame, pd.DataFrame] | None:
    path = _public_path(day)
    if not path.is_file():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("signal_date") != day:
        raise ValueError("东方财富龙虎榜快照日期不一致")
    return pd.DataFrame(payload["top_list"]), pd.DataFrame(payload["top_inst"])


def _save_public_snapshot(day: str, pair: tuple[pd.DataFrame, pd.DataFrame]) -> None:
    top_list, top_inst = pair
    _save_json(_public_path(day), {"signal_date": day,
                                  "top_list": json.loads(top_list.to_json(orient="records", double_precision=15)),
                                  "top_inst": json.loads(top_inst.to_json(orient="records", double_precision=15))})


def _lhb_paths(day: str) -> tuple[Path, Path]:
    return TOP_LIST_DIR / ("%s.csv" % day), TOP_INST_DIR / ("%s.csv" % day)


def _read_tushare(day: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    tl_path, ti_path = _lhb_paths(day)
    return (read_csv(tl_path, dtype={"trade_date": str}),
            read_csv(ti_path, dtype={"trade_date": str, "side": str}))


def _matches_date(day: str, *tables: pd.DataFrame) -> bool:
    return all("trade_date" in table and table["trade_date"].astype(str).eq(day).all() for table in tables)


def _tushare_source():
    from src.data_source import TushareDataSource

    return TushareDataSource(PROJECT_ROOT / "config" / "config.json")


def _tushare_lhb(day: str, source_factory) -> tuple[pd.DataFrame, pd.DataFrame]:
    top_list, top_inst = _read_tushare(day)
    ok, why = tushare_lhb_complete(top_list, top_inst)
    if ok and _matches_date(day, top_list, top_inst):
        return top_list, top_inst
    if ok:
        why = "公告或席位的交易日不符"
    if source_factory is None:
        raise NotReady("本地 Tushare 龙虎榜不完整：%s" % why)
    source = source_factory()
    top_list = source.get_top_list(day)
    top_inst = source.get_top_inst(day)
    ok, why = tushare_lhb_complete(top_list, top_inst)
    if not ok or not _matches_date(day, top_list, top_inst):
        raise NotReady("Tushare 龙虎榜还没出全：%s" % (why or "公告或席位的交易日不符"))
    for path, table in zip(_lhb_paths(day), (top_list, top_inst)):
        _atomic_text(path, table.to_csv(index=False), encoding="utf-8-sig")
    return top_list, top_inst


def ensure_lhb(day: str, source_factory) -> tuple[str, tuple[pd.DataFrame, pd.DataFrame]]:
    """选定同一数据源的一组完整（榜单、席位）；失败保留 Tushare 原入口。"""

    # 本地已有正式源时直接用，包括对账后重新补算的情况。
    existing = _read_tushare(day)
    ok, _ = tushare_lhb_complete(*existing)
    if ok and _matches_date(day, *existing):
        return "tushare", existing
    try:
        public_pair = _public_snapshot(day)
    except (OSError, ValueError, KeyError) as exc:
        print("东方财富龙虎榜快照读不了，重新取数：%s" % exc)
    else:
        if public_pair is not None:
            ok, why = lhb_complete(*public_pair)
            if ok and _matches_date(day, *public_pair):
                return "eastmoney", public_pair
            print("东方财富龙虎榜快照未通过校验：%s" % (why or "公告或席位的交易日不符"))
    if source_factory is not None:
        try:
            public_pair = fetch_lhb(day)
        except EastmoneyLhbError as exc:
            print("东方财富龙虎榜尚不可用，尝试 Tushare：%s" % exc)
        else:
            ok, why = lhb_complete(*public_pair)
            if ok and _matches_date(day, *public_pair):
                _save_public_snapshot(day, public_pair)
                return "eastmoney", public_pair
            print("东方财富龙虎榜不完整，尝试 Tushare：%s" % (why or "公告或席位的交易日不符"))
    return "tushare", _tushare_lhb(day, source_factory)


def refresh_namechange(source_factory) -> None:
    if NAMECHANGE_PATH.exists():
        age = datetime.now() - datetime.fromtimestamp(NAMECHANGE_PATH.stat().st_mtime)
        if age < timedelta(hours=NAMECHANGE_MAX_AGE_HOURS) or source_factory is None:
            return
    if source_factory is None:
        raise RuntimeError("缺少名称变更记录 %s" % NAMECHANGE_PATH)
    frame = source_factory().get_namechange_all()
    if frame is None or frame.empty or len(frame) < 1000:
        if NAMECHANGE_PATH.exists():
            return            # 取失败就沿用旧的（判断 ST 只依赖已生效的历史名称）
        raise RuntimeError("名称变更记录取不到")
    NAMECHANGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = NAMECHANGE_PATH.with_suffix(".tmp")
    frame.to_csv(tmp, index=False, encoding="utf-8-sig")
    tmp.replace(NAMECHANGE_PATH)


def load_names() -> tuple[NameHistory, dict[str, str]]:
    from src.strategy_l_reference import load_name_history

    return load_name_history(STOCK_BASIC_PATH, NAMECHANGE_PATH)


def _historical_lhb(day: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    official = _read_tushare(day)
    if _public_path(day).is_file() and not (tushare_lhb_complete(*official)[0] and _matches_date(day, *official)):
        public = _public_snapshot(day)
        if public is not None:
            return public
    return official


def board_history(days: list[str]) -> dict[str, set]:
    out = {}
    for d in days:
        if _public_path(d).is_file():
            tl, _ = _historical_lhb(d)
        else:
            tl = read_csv(_lhb_paths(d)[0], dtype={"trade_date": str})
        out[d] = set(canonical_board(tl)["ts_code"]) if not tl.empty else set()
    return out


def candidates_for(day: str, days: list[str], cache: BarCache, names: NameHistory, list_dates: dict,
                   hist: dict, lhb: tuple[pd.DataFrame, pd.DataFrame] | None = None) -> tuple[pd.DataFrame, dict]:
    i = days.index(day)
    window = days[max(0, i - 60):i + 1]
    tl, ti = lhb if lhb is not None else _historical_lhb(day)
    basic = read_csv(RAW / "daily_basic" / ("%s.csv" % day), dtype={"ts_code": str})
    total_share = {}
    if not basic.empty and "total_share" in basic.columns:
        for code, v in zip(basic["ts_code"], basic["total_share"]):
            if v == v:
                total_share[str(code)] = float(v)
    inp = LInputs(signal_date=day, days=window, bars=BarsView(cache), pct_chg_mean=market_mean_pct(cache.day(day)),
                  top_list=tl, top_inst=ti, board_history=hist, total_share=total_share, list_dates=list_dates,
                  name_on=names.name_on)
    return select_l_candidates(inp)


def update_picks_cache(days: list[str], signal_date: str, cache: BarCache, names: NameHistory, list_dates: dict,
                       *, current_picks: list[str]) -> dict:
    """生成待公布的首选缓存，补齐有龙虎榜材料却没记过的历史日期。"""

    picks = _load_picks()
    start = max(L_SHADOW_START, days[0])
    todo = [d for d in days if start <= d < signal_date and days.index(d) >= 60
            and (_public_path(d).is_file() or all(p.is_file() for p in _lhb_paths(d)))]
    hist = board_history([d for d in days if d <= signal_date and d >= days[max(0, days.index(todo[0]) - 60)]]) if todo else {}
    for d in todo:
        nxt = days[days.index(d) + 1] if days.index(d) + 1 < len(days) else ""
        if not nxt or nxt in picks:
            continue
        out, _ = candidates_for(d, days, cache, names, list_dates, hist)
        picks[nxt] = list(out["ts_code"][:3]) if not out.empty else []
    picks[days[days.index(signal_date) + 1]] = current_picks
    return picks


def _load_picks() -> dict:
    if PICKS_CACHE_PATH.exists():
        payload = json.loads(PICKS_CACHE_PATH.read_text(encoding="utf-8"))
        if payload.get("l_version") == L_VERSION:
            return dict(payload.get("picks", {}))
    return {}


def _save_picks(picks: dict) -> None:
    _save_json(PICKS_CACHE_PATH, {"l_version": L_VERSION, "picks": dict(sorted(picks.items()))})


def l_allowed_for(buy_date: str, days: list[str], picks: dict, names: NameHistory, list_dates: dict) -> tuple[bool | None, int]:
    """T+1 的 L 自身停手判定：影子净值滞后 6 日不低于 60 日均线 → 允许（满仓位）；历史不够返回 None。"""

    upto = [d for d in days if d < buy_date]
    outcome = make_l_outcome(RawPrices(RAW), upto, name_on=names.name_on, list_dates=list_dates)
    nav = l_shadow_nav(upto, picks, outcome)
    if len(nav) < MIN_SHADOW_DAYS:
        return None, len(nav)
    nav.to_frame("l_shadow_nav").to_csv(SHADOW_NAV_PATH, encoding="utf-8-sig")
    extended = list(nav.to_numpy()) + [float(nav.iloc[-1])]     # 买入日本身的净值不影响它自己的判定（滞后 6 日）
    flags = allowed_flags(extended, ma_window=L_STOP_MA_WINDOW, lag=L_STOP_LAG)
    return bool(flags[-1]), len(nav)


def registry_value(plan: dict) -> str:
    body = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:8]
    return "v1|%s|%s|%s|%s" % (plan["signal_date"], plan["planned_buy_date"], body, digest)


def write_registry(value: str) -> None:
    import winreg  # 只在虚拟机（Windows）上可用

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REGISTRY_KEY) as key:
        winreg.SetValueEx(key, REGISTRY_VALUE, 0, winreg.REG_SZ, value)
        winreg.SetValueEx(key, REGISTRY_VALUE + "At", 0, winreg.REG_SZ, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


def _read_registry_plan() -> dict | None:
    """恢复中断的更正时只读 LPlan；即使开盘截止已过也能核对之前是否写成功。"""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_KEY) as key:
            value, _ = winreg.QueryValueEx(key, REGISTRY_VALUE)
    except FileNotFoundError:
        return None
    if not isinstance(value, str):
        return None
    parts = value.split("|", 3)
    if len(parts) != 4:
        return None
    body, separator, _ = parts[-1].rpartition("|")
    if not separator:
        return None
    try:
        plan = json.loads(body)
        return plan if isinstance(plan, dict) and registry_value(plan) == value else None
    except (ValueError, KeyError):
        return None  # 已有条目不能通过原校验，不作为已更正的证据。


def _candidate_rows(candidates: pd.DataFrame) -> list[dict]:
    keys = ("ts_code", "name", "branch", "rank", "amplitude", "limit_up_count_60", "board_count_60",
            "turnover_multiple_20")
    return [{k: (None if isinstance(v, float) and not math.isfinite(v) else v)
             for k, v in row.items() if k in keys} for row in candidates.head(3).to_dict("records")]


def _rank_day(day, days, cache, names, list_dates, lhb):
    i = days.index(day)
    hist = board_history(days[max(0, i - 60):i])
    return candidates_for(day, days, cache, names, list_dates, hist, lhb)


def _can_publish(day: str, buy_date: str) -> bool:
    now = now_beijing()
    return day <= now.strftime("%Y%m%d") and now.strftime("%Y%m%d%H%M") < buy_date + "0910"


def _with_cl_reference(plan: dict) -> dict:
    """基准由晚间全量回放生成。先到的 L 计划照常发布，C/L 联开前在执行端再次校验。"""
    if plan.get("status") != SIGNAL_READY or plan.get("l_allowed") is not True:
        return plan
    from src.portfolio_ace_m import cl_preference_from_plan

    try:
        ref = json.loads((ROLLING_SIGNAL_PATH.parent / "cl_reference.json").read_text(encoding="utf-8-sig"))
        enriched = dict(plan, cl_reference=ref)
        cl_preference_from_plan(enriched, plan["signal_date"], plan["planned_buy_date"])
        return enriched
    except (OSError, TypeError, KeyError, ValueError):
        return plan


def attach_cl_reference(day: str) -> int:
    """共用 L 发布进程槽和 09:10 截止。绝不拿旧候选覆盖较新的对账更正。"""
    signal = signal_by_signal_date(ROLLING_SIGNAL_PATH, day)
    current = _read_registry_plan()
    if not signal or not current or current.get("signal_date") != day:
        return EXIT_NOT_READY
    buy = current.get("planned_buy_date", "")
    days = open_days()
    if not _can_publish(day, buy) or dict(zip(days, days[1:])).get(day) != buy:
        return EXIT_NOT_READY
    keys = ("signal_date", "planned_buy_date", "strategy_leg", "l_version", "status", "ts_code",
            "name", "branch", "generated_at", "lhb_source", "l_allowed", "l_scale")
    if (current.get("strategy_leg") != STRATEGY_L_LEG or current.get("l_version") != L_VERSION
            or not current.get("ts_code") or not current.get("lhb_source")
            or any(current.get(k) != signal.get(k) for k in keys)):
        return EXIT_NOT_READY
    plan = _with_cl_reference({k: current[k] for k in current if k != "cl_reference"})
    if "cl_reference" not in plan:
        return EXIT_NOT_READY
    if plan == current and signal.get("cl_reference") == plan["cl_reference"]:
        return EXIT_DONE
    if _read_registry_plan() != current:
        return EXIT_NOT_READY
    ok = _publish_plan(plan, signal.get("candidates", []), signal.get("diagnostics", {}),
                       current["lhb_source"], initial_source=signal.get("lhb_initial_source"),
                       registry=plan != current)
    return EXIT_DONE if ok else EXIT_NOT_READY


def _publish_plan(plan, candidates, diag, source, *, registry, initial_source=None, picks=None) -> bool:
    plan = _with_cl_reference(plan)
    signal = {**plan, "lhb_source": source, "candidates": candidates,
              "diagnostics": {k: v for k, v in diag.items() if k != "signal_date"}}
    if initial_source is not None:
        signal["lhb_initial_source"] = initial_source
    ROLLING_SIGNAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    draft = ROLLING_SIGNAL_PATH.with_name(".%s.%d.tmp" % (ROLLING_SIGNAL_PATH.name, os.getpid()))
    try:
        if ROLLING_SIGNAL_PATH.exists():
            draft.write_bytes(ROLLING_SIGNAL_PATH.read_bytes())
        save_recent_signal(draft, signal, strategy_leg=STRATEGY_L_LEG)
        if registry:
            value = registry_value({**plan, "lhb_source": source})
            if not _can_publish(plan["signal_date"], plan["planned_buy_date"]):
                return False
            write_registry(value)
        if picks is not None:
            _save_picks(picks)
        draft.replace(ROLLING_SIGNAL_PATH)
        return True
    finally:
        if draft.exists():
            draft.unlink()


def run(signal_date: str | None, *, fetch: bool = True, registry: bool = False) -> int:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    days = open_days()
    if signal_date is None:
        signal_date = default_signal_date(days, now_beijing())
    if signal_date not in days or days.index(signal_date) + 1 >= len(days):
        print("L 信号：%s 不是交易日或日历不足" % signal_date)
        return EXIT_ERROR
    buy_date = days[days.index(signal_date) + 1]
    if registry and not _can_publish(signal_date, buy_date):
        print("L 信号 %s：当前不在允许写入该日计划的时间窗" % signal_date)
        return EXIT_NOT_READY
    source = None

    def get_tushare():
        nonlocal source
        if source is None:
            source = _tushare_source()
        return source

    source_factory = get_tushare if fetch else None
    try:
        if fetch:
            ensure_market_data(signal_date)
        lhb_source, lhb = ensure_lhb(signal_date, source_factory)
        refresh_namechange(source_factory)
        names, list_dates = load_names()
        cache = BarCache()
        candidates, diag = _rank_day(signal_date, days, cache, names, list_dates, lhb)
        picks = update_picks_cache(days, signal_date, cache, names, list_dates, current_picks=list(candidates.get("ts_code", [])[:3]))
        allowed, shadow_days = l_allowed_for(buy_date, days, picks, names, list_dates)
        if allowed is None:
            raise RuntimeError("L 影子净值只有 %d 个交易日，不足 %d 个，无法给出停手判定" % (shadow_days, MIN_SHADOW_DAYS))
    except NotReady as exc:
        print("L 信号 %s：数据还没出全，稍后再试（%s）" % (signal_date, exc))
        return EXIT_NOT_READY
    except Exception as exc:  # fail-closed：L 次日不开仓
        save_recent_signal_run(RUN_STATUS_PATH, {"signal_date": signal_date, "status": ERROR, "error": str(exc),
                                                 "l_version": L_VERSION, "started_at": started}, strategy_leg=STRATEGY_L_LEG)
        print("L 信号生成失败（L 次日不开仓）：%s" % exc)
        return EXIT_ERROR
    rows = _candidate_rows(candidates)
    status = SIGNAL_READY if rows else NO_CANDIDATE
    plan = {"signal_date": signal_date, "planned_buy_date": buy_date, "strategy_leg": STRATEGY_L_LEG, "l_version": L_VERSION,
            "status": status, "ts_code": rows[0]["ts_code"] if rows else "", "name": rows[0]["name"] if rows else "",
            "branch": diag.get("branch"), "l_allowed": bool(allowed), "l_scale": 1.0 if allowed else L_SELF_STOP_SCALE,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    if not _publish_plan(plan, rows, diag, lhb_source, registry=registry, picks=picks):
        print("L 信号 %s：已过 %s 09:10，未发布开仓计划" % (signal_date, buy_date))
        return EXIT_NOT_READY
    save_recent_signal_run(RUN_STATUS_PATH, {"signal_date": signal_date, "status": status, "candidates": len(rows),
                                             "l_version": L_VERSION, "started_at": started, "branch": diag.get("branch"),
                                             "l_allowed": bool(allowed), "lhb_source": lhb_source}, strategy_leg=STRATEGY_L_LEG)
    print("L 信号 %s（%s 买入，%s）：分支%s，%s；L%s" % (
        signal_date, buy_date, "东方财富" if lhb_source == "eastmoney" else "Tushare", diag.get("branch"),
        ("首选 %s(%s)" % (plan["name"], plan["ts_code"])) if rows else "无合格股票",
        "正常仓位" if allowed else f"自身停手（基础目标{L_SELF_STOP_TARGET_PCT:.0%}，连亏降仓及实际预算另计）"))
    return EXIT_DONE


def _number_key(value):
    """两源的龙虎榜成交金额统一比较到分，空值单独保留。"""
    if value is None or pd.isna(value):
        return None
    return round(float(value), 2)


def _board_signatures(board):
    amounts = ("amount", "l_amount", "l_buy", "l_sell", "net_amount")
    keys = {}
    for row in canonical_board(board).itertuples(index=False):
        keys[row.ts_code] = (row.reason, int(row.period), *(_number_key(getattr(row, col, None)) for col in amounts))
    return keys


def _seat_signatures(seats, boards):
    selected = {(code, attrs[0]) for code, attrs in boards.items()}
    signatures = {}
    for row in seats.itertuples(index=False):
        if (row.ts_code, row.reason) not in selected:
            continue
        key = (row.reason, str(row.side), str(row.exalter).strip(), _number_key(row.buy), _number_key(row.sell))
        signatures.setdefault(row.ts_code, Counter())[key] += 1
    return signatures


def _different_codes(left, right) -> list[str]:
    return sorted(code for code in left.keys() | right.keys() if left.get(code) != right.get(code))


def _audit_path(day: str) -> Path:
    return OUTPUT_DIR / "l_reconciliation" / ("%s.json" % day)


def _log_tushare_candidates(day: str, rows: list[dict], replaced: bool) -> None:
    label = "计划已更新" if replaced else "已过计划更新时限，仅记录复核"
    candidates = "、".join("%s(%s)" % (row["name"], row["ts_code"]) for row in rows) or "无候选"
    print("L 龙虎榜 %s：以 Tushare 为准，%s；%s" % (day, candidates, label))


def _matching_replacement(audit) -> dict | None:
    plan = _read_registry_plan()
    if (plan and plan.get("lhb_source") == "tushare" and plan.get("l_version") == L_VERSION
            and plan.get("signal_date") == audit["signal_date"]
            and plan.get("planned_buy_date") == audit["planned_buy_date"]
            and plan.get("ts_code") == audit["tushare_first"]):
        return plan
    return None


def _apply_tushare_plan(signal, rows, diag, *, registry, recovered=None) -> bool:
    buy_date = signal["planned_buy_date"]
    picks = _load_picks()
    picks[buy_date] = [row["ts_code"] for row in rows]
    # 该买入日的停手由六个交易日前决定，更正当日首选不会改变当日停手状态。
    if not isinstance(signal.get("l_allowed"), bool):
        raise ValueError("更正前缺少有效的 L 自身停手判定")
    status = SIGNAL_READY if rows else NO_CANDIDATE
    plan_keys = ("signal_date", "planned_buy_date", "strategy_leg", "l_version", "l_allowed")
    plan = {key: signal[key] for key in plan_keys}
    plan["l_scale"] = 1.0 if plan["l_allowed"] else L_SELF_STOP_SCALE
    plan.update(status=status, ts_code=rows[0]["ts_code"] if rows else "", name=rows[0]["name"] if rows else "",
                branch=diag.get("branch"), generated_at=now_beijing().strftime("%Y-%m-%d %H:%M:%S"))
    if not recovered and (not registry or not _can_publish(signal["signal_date"], buy_date)):
        return False
    if recovered:
        plan["generated_at"] = recovered["generated_at"]
    if not _publish_plan(plan, rows, diag, "tushare", registry=not recovered, initial_source="eastmoney", picks=picks):
        return False
    save_recent_signal_run(RUN_STATUS_PATH, {"signal_date": signal["signal_date"], "status": status, "candidates": len(rows),
                                             "l_version": L_VERSION, "branch": diag.get("branch"),
                                             "l_allowed": plan["l_allowed"], "lhb_source": "tushare"},
                           strategy_leg=STRATEGY_L_LEG)
    return True


def reconcile(day: str, *, fetch: bool = True, registry: bool = False) -> int:
    """Tushare 后补对账。开盘更新时限前候选不同时，覆盖原计划；超时只保存差异。"""
    days = open_days()
    if day not in days or days.index(day) + 1 >= len(days):
        print("L 对账日期不在交易日历或没有下个交易日：%s" % day)
        return EXIT_ERROR
    path = _audit_path(day)
    previous = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if previous.get("status") in {"MATCHED", "MISMATCH"}:
        return EXIT_DONE
    signal = signal_by_signal_date(ROLLING_SIGNAL_PATH, day)
    if (not signal or signal.get("planned_buy_date") != days[days.index(day) + 1]
            or signal.get("l_version") != L_VERSION
            or (signal.get("lhb_initial_source") or signal.get("lhb_source")) != "eastmoney"):
        print("L 对账 %s：未找到已生成的东方财富计划" % day)
        return EXIT_ERROR
    try:
        public = _public_snapshot(day)
        if public is None or not lhb_complete(*public)[0] or not _matches_date(day, *public):
            raise ValueError("原东方财富计划的龙虎榜快照不完整")
        official = _tushare_lhb(day, _tushare_source if fetch else None)
        names, list_dates = load_names()
        cache = BarCache()
        pc, _ = _rank_day(day, days, cache, names, list_dates, public)
        tc, td = _rank_day(day, days, cache, names, list_dates, official)
        public_codes, official_codes = list(pc.get("ts_code", [])), list(tc.get("ts_code", []))
        original_rows = previous.get("public_candidates", [row["ts_code"] for row in signal.get("candidates", [])])
        old_first = original_rows[0] if original_rows else ""
        changed = public_codes != official_codes or original_rows != official_codes[:3]
        public_boards, official_boards = _board_signatures(public[0]), _board_signatures(official[0])
        board_diff = _different_codes(public_boards, official_boards)
        seat_diff = _different_codes(_seat_signatures(public[1], public_boards), _seat_signatures(official[1], official_boards))
        audit = {"signal_date": day, "planned_buy_date": signal["planned_buy_date"], "status": "APPLYING",
                 "changed_candidates": changed, "public_first": old_first, "public_candidates": original_rows,
                 "tushare_first": official_codes[0] if official_codes else "", "tushare_candidates": _candidate_rows(tc),
                 "tushare_count": len(official_codes),
                 "board_differences": board_diff, "seat_differences": seat_diff, "plan_replaced": False}
        # 审计先记准备状态。进程在改过计划后中断，下一轮还能找回原候选并正常推更正。
        if changed:
            _save_json(path, audit)
            if signal.get("lhb_source") == "tushare":
                # 更正已发布，之前中断在审计/通知之前，不再写第二次。
                audit["plan_replaced"] = True
            else:
                recovered = _matching_replacement(audit) if previous.get("status") == "APPLYING" else None
                audit["plan_replaced"] = _apply_tushare_plan(signal, audit["tushare_candidates"], td,
                                                            registry=registry, recovered=recovered)
                if not audit["plan_replaced"] and _can_publish(day, signal["planned_buy_date"]):
                    print("L 对账 %s：候选不同，仍在可更新窗口，等待转发程序写入更正计划" % day)
                    return EXIT_NOT_READY
        audit["status"] = "MISMATCH" if changed or board_diff or seat_diff else "MATCHED"
        audit["reconciled_at"] = now_beijing().isoformat(timespec="seconds")
        _save_json(path, audit)
        if changed:
            _log_tushare_candidates(day, audit["tushare_candidates"], audit["plan_replaced"])
        else:
            print("L 龙虎榜 %s：Tushare 对账完成，候选和排序一致" % day)
        return EXIT_DONE
    except NotReady as exc:
        print("L 对账 %s：%s" % (day, exc))
        return EXIT_NOT_READY
    except Exception as exc:
        print("L 对账 %s 失败：%s" % (day, exc))
        return EXIT_ERROR


def main() -> int:
    parser = argparse.ArgumentParser(description="策略 L 晚间信号（QMT 外）")
    parser.add_argument("--signal-date", default=None, help="信号日 YYYYMMDD；缺省按当前北京时间推算")
    parser.add_argument("--no-fetch", action="store_true", help="不联网，只用本地已有数据")
    parser.add_argument("--write-registry", action="store_true", help="把计划写进注册表（只在虚拟机上用）")
    parser.add_argument("--reconcile-only", action="store_true", help="对已发布的东方财富计划补做 Tushare 对账")
    parser.add_argument("--attach-cl-only", action="store_true", help="补齐已发布计划的 C/L 固定基准")
    args = parser.parse_args()
    if args.attach_cl_only:
        if not args.signal_date or not args.write_registry or args.reconcile_only:
            parser.error("--attach-cl-only 需要独立执行并指定 --signal-date 和 --write-registry")
        return attach_cl_reference(args.signal_date)
    if args.reconcile_only:
        if args.signal_date is None:
            parser.error("--reconcile-only 需要 --signal-date")
        return reconcile(args.signal_date, fetch=not args.no_fetch, registry=args.write_registry)
    return run(args.signal_date, fetch=not args.no_fetch, registry=args.write_registry)


if __name__ == "__main__":
    sys.exit(main())
