"""按文件名列交易日：同步冲突副本不能算成多出来的一天（2026-12-24）。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.utils.time_utils import csv_dates, is_date_text

NAMES = ["20261222.csv", "20261223.csv", "20261223.sync-conflict-20261223-151530-ABCDEFG.csv", "20261223 2.csv",
         "20261399.csv", "说明.csv"]


@pytest.fixture
def folder(tmp_path):
    for name in NAMES:
        (tmp_path / name).write_text("trade_date,ts_code,close,pct_chg,circ_mv\n20261223,300056.SZ,10,1,2\n", encoding="utf-8")
    return tmp_path


def test_only_real_dates_count(folder):
    assert csv_dates(folder) == {"20261222", "20261223"}
    assert csv_dates(folder / "没有这个目录") == set()
    assert is_date_text("20261223") and not any(map(is_date_text, ["2026122", "20261399", "２０２６１２２３", "2026-1-2", ""]))


def test_every_reader_of_dated_files_ignores_conflict_copies(folder, monkeypatch):
    from src.daemon import reports
    from src.data_cleaner import DataCleaner
    from src.data_collector import DataCollector
    from src.five_year_research import FiveYearResearchDatasetBuilder
    from src.market_emotion import MarketEmotionBuilder

    dates = ["20261222", "20261223"]
    source = SimpleNamespace(daily_dir=folder, daily_basic_dir=folder, daily_merged_by_date_dir=folder, raw_daily_dir=folder)
    assert DataCleaner.discover_trade_dates(source) == dates
    assert MarketEmotionBuilder.discover_partition_dates(source) == dates
    assert DataCollector.existing_dates(None, folder) == dates
    assert FiveYearResearchDatasetBuilder.discover_complete_dates(SimpleNamespace(cleaner=source), "20260101", None) == dates
    part = folder / "data" / "processed" / "daily_merged_by_date"
    part.mkdir(parents=True)
    for name in NAMES[:3]:
        (part / name).write_text("trade_date,ts_code,close,pct_chg,circ_mv\n%s,300056.SZ,%d,1,2\n" % (name[:8], len(name)), encoding="utf-8")
    monkeypatch.setattr(reports, "PROJECT_ROOT", folder)
    latest, rows = reports._load_daily_for_codes(["300056.SZ"])
    assert latest == "20261223" and rows["300056.SZ"]["close"] == len("20261223.csv")     # 读正式文件，不读冲突副本
