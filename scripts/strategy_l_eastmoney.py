"""读取东方财富公开龙虎榜并转换为策略 L 使用的两个数据表。"""
from __future__ import annotations

import math
import re
import time
from collections import defaultdict
from datetime import datetime
from typing import Any

import pandas as pd
import requests

from src.strategy_l import A_SHARE_CODE, board_period, canonical_board

_API_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_BOARD_REPORT = "RPT_DAILYBILLBOARD_DETAILSNEW"
_BUY_REPORT = "RPT_BILLBOARD_DAILYDETAILSBUY"
_SELL_REPORT = "RPT_BILLBOARD_DAILYDETAILSSELL"
_PAGE_SIZE = 500
_MAX_PAGES = 20
_FETCH_BUDGET_SECONDS = 55.0
_EXPECTED_MARKETS = frozenset({"SH", "SZ", "BJ"})
# 历史公告汇总的舍入精度可比席位明细低，两者在重叠席位去重后才可对账。
_TOTAL_AMOUNT_REL_TOLERANCE = 0.00005
_TOTAL_AMOUNT_ABS_TOLERANCE = 0.1


class EastmoneyLhbError(RuntimeError):
    """网页接口不可用，或无法证明当日龙虎榜表内数据完整。"""


def _fetch_report(report: str, iso_day: str, sort_columns: str, deadline: float) -> list[dict]:
    params = {
        "reportName": report,
        "columns": "ALL",
        "pageSize": _PAGE_SIZE,
        "source": "WEB",
        "client": "WEB",
        "filter": f"(TRADE_DATE='{iso_day}')",
        "sortColumns": sort_columns,
        "sortTypes": ",".join(["1"] * len(sort_columns.split(","))),
    }
    rows = []
    expected_count = None
    for page in range(1, _MAX_PAGES + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise EastmoneyLhbError("东方财富龙虎榜请求超过总时限")
        try:
            response = requests.get(
                _API_URL,
                params={**params, "pageNumber": page},
                headers={"Referer": "https://data.eastmoney.com/", "Accept": "application/json"},
                timeout=(min(3.0, remaining), min(8.0, remaining)),
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise EastmoneyLhbError(f"东方财富 {report} 第{page}页请求失败（{type(exc).__name__}）") from exc
        if time.monotonic() > deadline:
            raise EastmoneyLhbError("东方财富龙虎榜请求超过总时限")
        result = payload.get("result") if isinstance(payload, dict) and payload.get("success") is True else None
        if not isinstance(result, dict):
            raise EastmoneyLhbError(f"东方财富 {report} 尚未发布有效数据")
        count, pages, items = result.get("count"), result.get("pages"), result.get("data")
        if (type(count) is not int or type(pages) is not int or count <= 0
                or pages != (count + _PAGE_SIZE - 1) // _PAGE_SIZE or pages > _MAX_PAGES):
            raise EastmoneyLhbError(f"东方财富 {report} 页数或记录总数无效")
        if expected_count is None:
            expected_count = count
        if count != expected_count or page > pages:
            raise EastmoneyLhbError(f"东方财富 {report} 采集期间分页总数发生变化")
        expected_length = min(_PAGE_SIZE, count - (page - 1) * _PAGE_SIZE)
        if not isinstance(items, list) or len(items) != expected_length or not all(isinstance(row, dict) for row in items):
            raise EastmoneyLhbError(f"东方财富 {report} 第{page}页记录不完整")
        rows.extend(items)
        if page == pages:
            return rows
    raise EastmoneyLhbError(f"东方财富 {report} 分页超过上限")


def _identity(row: dict, iso_day: str) -> tuple[str, str, str]:
    date_values = (iso_day, iso_day + " 00:00:00", iso_day + "T00:00:00")
    if row.get("TRADE_DATE") not in date_values:
        raise EastmoneyLhbError("东方财富龙虎榜存在非目标交易日记录")
    report_id, code, reason = str(row.get("TRADE_ID", "")), row.get("SECUCODE"), row.get("EXPLANATION")
    if (not re.fullmatch(r"[1-9][0-9]*", report_id) or not isinstance(code, str) or not code
            or not isinstance(reason, str) or not reason.strip()):
        raise EastmoneyLhbError("东方财富龙虎榜记录缺少有效的公告编号、股票代码或上榜原因")
    return report_id, code, reason


def _amount(row: dict, field: str, *, nullable: bool = False, signed: bool = False) -> float | None:
    raw = row.get(field)
    if raw is None and nullable:
        return None
    try:
        value = float(raw) if type(raw) in (int, float) else math.nan
    except OverflowError:
        value = math.nan
    if not math.isfinite(value) or (not signed and value < 0):
        raise EastmoneyLhbError(f"东方财富龙虎榜缺少有效金额字段 {field}")
    return value


def _published_seat_count(row: dict, field: str) -> int:
    mask = row.get(field)
    if not isinstance(mask, str) or not re.fullmatch(r"[0-9*]{5}", mask):
        raise EastmoneyLhbError(f"东方财富龙虎榜缺少席位数量校验字段 {field}")
    # 概览以星号填充空位；席位明细至少应覆盖概览中非空的位置。
    return max(1, sum(char != "*" for char in mask))


def _normalize_board(rows: list[dict], trade_date: str, iso_day: str) -> tuple[pd.DataFrame, dict]:
    identities = {}
    eligible_keys = set()
    normalized = []
    for row in rows:
        report_id, code, reason = _identity(row, iso_day)
        if report_id in identities:
            raise EastmoneyLhbError(f"东方财富龙虎榜有重复公告编号 {report_id}")
        identities[report_id] = (code, reason)
        if not A_SHARE_CODE.fullmatch(code) or not board_period(reason):
            continue
        key = (code, reason)
        if key in eligible_keys:
            raise EastmoneyLhbError(f"东方财富龙虎榜 {code} 同一上榜原因关联多条公告")
        eligible_keys.add(key)
        name = row.get("SECURITY_NAME_ABBR")
        if not isinstance(name, str) or not name.strip():
            raise EastmoneyLhbError(f"东方财富龙虎榜缺少 {code} 的证券名称")
        bought = _amount(row, "BILLBOARD_BUY_AMT")
        sold = _amount(row, "BILLBOARD_SELL_AMT")
        net = _amount(row, "BILLBOARD_NET_AMT", nullable=True, signed=True)
        normalized.append({
            "trade_date": trade_date,
            "ts_code": code,
            "name": name,
            "amount": _amount(row, "ACCUM_AMOUNT"),
            "l_sell": sold,
            "l_buy": bought,
            "net_amount": bought - sold if net is None else net,
            "l_amount": _amount(row, "BILLBOARD_DEAL_AMT"),
            "reason": reason,
            "_report_id": report_id,
            "_min_buy_seats": _published_seat_count(row, "BUY_SEAT_NEW"),
            "_min_sell_seats": _published_seat_count(row, "SELL_SEAT_NEW"),
        })
    if not normalized:
        raise EastmoneyLhbError("东方财富龙虎榜没有策略 L 使用的单日或三日公告")
    return pd.DataFrame(normalized), identities


def _normalize_seats(
    sides: tuple[list[dict], list[dict]],
    board: pd.DataFrame,
    identities: dict,
    trade_date: str,
    iso_day: str,
) -> pd.DataFrame:
    normalized = []
    board_ids = set(board["_report_id"])
    seats_by_report = [defaultdict(set), defaultdict(set)]
    for side, rows in enumerate(sides):
        for row in rows:
            report_id, code, reason = _identity(row, iso_day)
            declared = identities.get(report_id)
            if declared is not None and declared != (code, reason):
                raise EastmoneyLhbError(f"东方财富龙虎榜 {code} 席位与公告的证券代码或原因不一致")
            if not A_SHARE_CODE.fullmatch(code) or not board_period(reason):
                continue
            if report_id not in board_ids:
                raise EastmoneyLhbError(f"东方财富龙虎榜 {code} 有席位但缺少对应的单日或三日公告")
            department, name = row.get("OPERATEDEPT_CODE"), row.get("OPERATEDEPT_NAME")
            if not isinstance(department, str) or not department.strip() or not isinstance(name, str) or not name.strip():
                raise EastmoneyLhbError(f"东方财富龙虎榜 {code} 席位缺少营业部编号或名称")
            buy = _amount(row, "BUY", nullable=side != 0)
            sell = _amount(row, "SELL", nullable=side != 1)
            key = (department.strip(), name.strip(), buy or 0.0, sell or 0.0)
            records = seats_by_report[side][report_id]
            if key in records:
                raise EastmoneyLhbError(f"东方财富龙虎榜 {code} 的同侧席位有重复记录")
            records.add(key)
            normalized.append({"trade_date": trade_date, "ts_code": code, "reason": reason, "side": str(side),
                               "exalter": name, "buy": buy, "sell": sell})
    canonical = canonical_board(board)
    columns = ["_report_id", "ts_code", "l_buy", "l_sell", "_min_buy_seats", "_min_sell_seats"]
    for index, code, bought, sold, min_buy, min_sell in canonical[columns].itertuples(index=False, name=None):
        buyers, sellers = (side.get(index, set()) for side in seats_by_report)
        if not min_buy <= len(buyers) <= 5 or not min_sell <= len(sellers) <= 5:
            raise EastmoneyLhbError(f"东方财富龙虎榜 {code} 的买卖席位记录不完整或超过五条")
        # 同一营业部可能同时上买榜和卖榜，概览把这条席位成交额只加一次。
        union = buyers | sellers
        amounts = (math.fsum(row[2] for row in union), math.fsum(row[3] for row in union))
        if not all(math.isclose(amount, total, rel_tol=_TOTAL_AMOUNT_REL_TOLERANCE,
                                abs_tol=_TOTAL_AMOUNT_ABS_TOLERANCE) for amount, total in zip(amounts, (bought, sold))):
            raise EastmoneyLhbError(f"东方财富龙虎榜 {code} 的席位金额与公告汇总不符")
    markets = {code.rsplit(".", 1)[-1] for code in canonical["ts_code"]}
    missing = _EXPECTED_MARKETS - markets
    if missing:
        # 快速路径无法区分某交易所当日实际零记录与该市场尚未发布。
        raise EastmoneyLhbError(f"东方财富龙虎榜缺少可核验的市场覆盖：{','.join(sorted(missing))}")
    return pd.DataFrame(normalized)


def fetch_lhb(trade_date: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """查询 YYYYMMDD 的龙虎榜，验证沪深北覆盖与席位，再返回策略 L 使用的列。"""
    if not isinstance(trade_date, str) or not re.fullmatch(r"[0-9]{8}", trade_date):
        raise EastmoneyLhbError("东方财富龙虎榜交易日期须为 YYYYMMDD")
    try:
        iso_day = datetime.strptime(trade_date, "%Y%m%d").date().isoformat()
    except ValueError as exc:
        raise EastmoneyLhbError("东方财富龙虎榜交易日期无效") from exc
    deadline = time.monotonic() + _FETCH_BUDGET_SECONDS
    raw_board = _fetch_report(_BOARD_REPORT, iso_day, "TRADE_ID", deadline)
    board, identities = _normalize_board(raw_board, trade_date, iso_day)
    buy_rows = _fetch_report(_BUY_REPORT, iso_day, "TRADE_ID,BUY,OPERATEDEPT_CODE", deadline)
    sell_rows = _fetch_report(_SELL_REPORT, iso_day, "TRADE_ID,SELL,OPERATEDEPT_CODE", deadline)
    seats = _normalize_seats((buy_rows, sell_rows), board, identities, trade_date, iso_day)
    return board.drop(columns=["_report_id", "_min_buy_seats", "_min_sell_seats"]), seats
