from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).absolute().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.fill_model import FillProbabilityEstimator, load_asof_history
from src.utils.config import load_json_config
from src.utils.logger import setup_logger


def default_output_path(fill_config: dict, *, historical_asof: bool) -> str:
    if historical_asof:
        return str(fill_config.get(
            "output_historical_asof_fill_scored_path",
            "data/processed/limit_up_fill_scored_asof.csv",
        ))
    return str(fill_config.get(
        "output_limit_up_fill_scored_path",
        "data/processed/limit_up_fill_scored.csv",
    ))


def shadow_history(directory: str, input_path: str) -> pd.DataFrame | None:
    """实盘窗口首日以前、影子账打分用的那份涨停样本；读不到或缺交易日时返回 None，这一次改用固定换手率表。"""
    try:
        first_day = pd.read_csv(PROJECT_ROOT / input_path, usecols=["trade_date"], dtype=str)["trade_date"].min()
        calendar = pd.read_csv(PROJECT_ROOT / "data" / "raw" / "trade_calendar.csv", dtype={"cal_date": str},
                               low_memory=False)
        is_open = pd.to_numeric(calendar["is_open"], errors="coerce").eq(1)
        return load_asof_history(PROJECT_ROOT / directory, first_day, sorted(calendar[is_open]["cal_date"]))
    except Exception as exc:
        print(f"⚠️ 影子账打分历史不可用，这次用固定换手率表：{type(exc).__name__}: {exc}")
        return None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="批量计算涨停池历史成交概率打标。")
    parser.add_argument("--config", default="config/config.json", help="配置文件路径。")
    parser.add_argument("--planned-buy-amount", type=float, help="计划买入金额，单位元。不填则读取配置。")
    parser.add_argument("--input-path", help="输入涨停表路径。不填则读取配置中的研究表。")
    parser.add_argument("--output-path", help="输出打分表路径。不填则读取配置中的研究表。")
    parser.add_argument("--market-sentiment-path", help="市场情绪表路径。不填则读取配置中的研究表。")
    parser.add_argument(
        "--historical-asof",
        action="store_true",
        help="历史研究必须启用：每个交易日只使用严格早于该日的样本打分。",
    )
    parser.add_argument(
        "--asof-history-dir",
        help="实盘用：第⑬步存影子账打分历史的目录。给了就和影子账、回测用同一份样本打分；历史不全时退回固定换手率表。",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = load_json_config(args.config)
    logging_config = config.get("logging", {})
    fill_config = config.get("fill_model", {})
    setup_logger(
        log_dir=PROJECT_ROOT / logging_config.get("log_dir", "logs"),
        log_file=logging_config.get("log_file", "a_share_quant.log"),
        level=logging_config.get("level", "INFO"),
    )

    planned_buy_amount = args.planned_buy_amount or float(fill_config.get("default_planned_buy_amount", 100000))
    estimator = FillProbabilityEstimator(config_path=args.config)
    scorer = (
        estimator.score_limit_up_table_asof
        if args.historical_asof
        else estimator.score_limit_up_table
    )
    default_output = default_output_path(
        fill_config, historical_asof=args.historical_asof
    )
    request = dict(
        input_path=args.input_path or fill_config.get("input_limit_up_path", "data/processed/limit_up_merged.csv"),
        output_path=args.output_path or default_output,
        planned_buy_amount=planned_buy_amount,
        market_sentiment_path=args.market_sentiment_path,
    )
    history = None
    if args.asof_history_dir and not args.historical_asof:
        history = shadow_history(args.asof_history_dir, request["input_path"])
    if history is not None:
        try:
            output_path = estimator.score_limit_up_table(asof_history=history, **request)
        except Exception as exc:
            print(f"⚠️ 用影子账历史打分出错，这次用固定换手率表：{type(exc).__name__}: {exc}")
            history = None
    if history is None:
        output_path = scorer(**request)

    print(f"涨停池成交概率打标完成: {output_path}")


if __name__ == "__main__":
    main()
