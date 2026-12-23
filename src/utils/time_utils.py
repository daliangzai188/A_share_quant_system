"""北京时间工具函数，项目内所有时间计算统一使用此模块。"""
from __future__ import annotations

import datetime
import re
from zoneinfo import ZoneInfo

BEIJING_TZ = ZoneInfo("Asia/Shanghai")
_DATE_TEXT = re.compile(r"[0-9]{8}")


def now_beijing() -> datetime.datetime:
    return datetime.datetime.now(tz=BEIJING_TZ)


def today_beijing() -> datetime.date:
    return datetime.datetime.now(tz=BEIJING_TZ).date()


def yesterday_beijing() -> datetime.date:
    return today_beijing() - datetime.timedelta(days=1)


def is_date_text(value: str) -> bool:
    """是不是有效的 YYYYMMDD 日期。按文件名列交易日时用它过滤：同步冲突副本
    （20261223.sync-conflict-….csv）不是交易日文件，不能当成多出来的一天。"""
    if not _DATE_TEXT.fullmatch(value):
        return False
    try:
        datetime.datetime.strptime(value, "%Y%m%d")
    except ValueError:
        return False
    return True


def csv_dates(directory) -> set[str]:
    """目录里按交易日命名的 csv 有哪些日期（YYYYMMDD）。"""
    return {path.stem for path in directory.glob("*.csv") if is_date_text(path.stem)}


def beijing_date_str(date: datetime.date | None = None) -> str:
    """返回 YYYYMMDD 格式的北京日期字符串，默认今天。"""
    return (date or today_beijing()).strftime("%Y%m%d")
