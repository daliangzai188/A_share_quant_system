from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.utils.config import get_project_root, load_json_config, mkdir_p
from src.utils.logger import get_logger


def fill_probability_from_amounts(
    *,
    estimated_turnover_amount: float,
    current_queue_amount: float,
    planned_buy_amount: float,
) -> float:
    """用统一金额口径计算涨停排队成交空间比例。

    ``planned_buy_amount``
    必须是本次真实目标股数乘委托价得到的金额，不能再用固定41.25万元代替
    当前账户规模下的实际委托金额。
    """

    estimated = float(estimated_turnover_amount)
    queue = float(current_queue_amount)
    planned = float(planned_buy_amount)
    if not np.isfinite(estimated) or estimated < 0:
        raise ValueError("estimated_turnover_amount必须是非负有限数")
    if not np.isfinite(queue) or queue < 0:
        raise ValueError("current_queue_amount必须是非负有限数")
    if not np.isfinite(planned) or planned <= 0:
        raise ValueError("planned_buy_amount必须是正有限数")
    available_fill_amount = max(estimated - queue, 0.0)
    return min(max(available_fill_amount / planned, 0.0), 1.0)


def load_asof_history(directory: str | Path, first_day: str, open_days: list[str]) -> pd.DataFrame:
    """影子账打分用的涨停样本（分组键和换手率）里，``first_day`` 以前的部分。

    第⑬步维护这份历史：``asof_base.csv`` 是种子，之后每个交易日一个 ``asof_delta_日期.csv``。
    中间缺任何一个交易日就报错，不拿不完整的历史打分。
    """

    def read(path: Path) -> pd.DataFrame:
        return pd.read_csv(path, dtype={"trade_date": str, "ts_code": str}, low_memory=False)

    directory = Path(directory)
    base = read(directory / "asof_base.csv")
    deltas = [read(path) for path in sorted(directory.glob("asof_delta_*.csv"))]
    history = pd.concat([base] + deltas, ignore_index=True, sort=False)
    history = history[history["trade_date"] < str(first_day)].copy()
    seed_end, have = str(base["trade_date"].max()), set(history["trade_date"])
    missing = [day for day in open_days if seed_end < day < str(first_day) and day not in have]
    if missing:
        raise RuntimeError(f"影子账打分历史缺{len(missing)}个交易日：{'、'.join(missing[:5])}")
    return history


class FillRateTableBuilder:
    """构建涨停板成交概率模型所需的历史换手率查询表。"""

    GROUP_COLUMNS = [
        "market_segment",
        "limit_times_bucket",
        "board_type",
        "first_time_bucket",
        "segment_market_sentiment_level",
    ]
    FALLBACK_COLUMNS = ["market_segment", "limit_times_bucket", "board_type", "first_time_bucket"]

    def __init__(self, config_path: str | Path = "config/config.json") -> None:
        self.project_root = get_project_root()
        self.config = load_json_config(config_path)
        self.logger = get_logger("fill_model")

        fill_config = self.config.get("fill_model", {})
        self.input_limit_up_path = self.project_root / fill_config.get(
            "input_limit_up_path", "data/processed/limit_up_merged.csv"
        )
        self.input_market_sentiment_path = self.project_root / fill_config.get(
            "input_market_sentiment_path", "data/processed/market_sentiment.csv"
        )
        self.output_fill_rate_table_path = self.project_root / fill_config.get(
            "output_fill_rate_table_path", "data/processed/fill_rate_table.csv"
        )
        self.output_fill_rate_fallback_path = self.project_root / fill_config.get(
            "output_fill_rate_fallback_path", "data/processed/fill_rate_fallback.csv"
        )
        self.min_group_samples = int(fill_config.get("min_group_samples", 30))
        self.default_fill_quantile = float(fill_config.get("default_fill_quantile", 0.25))

    def build(self, *, as_of_date: str | None = None) -> dict[str, Path]:
        data = self.load_model_data()
        if as_of_date:
            cutoff = str(as_of_date).replace("-", "")[:8]
            data = data[data["trade_date"].astype(str) < cutoff].copy()
        if data.empty:
            raise RuntimeError("成交概率模型输入为空，请先运行 clean_collected_data.py。")

        fill_rate_table = self.build_group_table(data=data, group_columns=self.GROUP_COLUMNS)
        fallback_table = self.build_group_table(data=data, group_columns=self.FALLBACK_COLUMNS)

        fill_rate_table["is_sample_enough"] = fill_rate_table["sample_count"] >= self.min_group_samples
        fill_rate_table["suggested_turnover_rate"] = fill_rate_table["turnover_rate_q25"]
        fill_rate_table["suggested_quantile"] = self.default_fill_quantile

        fallback_table["is_sample_enough"] = fallback_table["sample_count"] >= self.min_group_samples
        fallback_table["suggested_turnover_rate"] = fallback_table["turnover_rate_q25"]
        fallback_table["suggested_quantile"] = self.default_fill_quantile

        mkdir_p(self.output_fill_rate_table_path.parent)
        fill_rate_table.to_csv(self.output_fill_rate_table_path, index=False, encoding="utf-8-sig")
        fallback_table.to_csv(self.output_fill_rate_fallback_path, index=False, encoding="utf-8-sig")

        self.logger.info("换手率查询表已生成: %s, 行数: %s", self.output_fill_rate_table_path, len(fill_rate_table))
        self.logger.info("换手率回退表已生成: %s, 行数: %s", self.output_fill_rate_fallback_path, len(fallback_table))
        return {
            "fill_rate_table": self.output_fill_rate_table_path,
            "fill_rate_fallback": self.output_fill_rate_fallback_path,
        }

    def load_model_data(self) -> pd.DataFrame:
        if not self.input_limit_up_path.exists():
            raise FileNotFoundError(f"涨停合并表不存在: {self.input_limit_up_path}")
        if not self.input_market_sentiment_path.exists():
            raise FileNotFoundError(f"市场情绪表不存在: {self.input_market_sentiment_path}")

        limit_up = pd.read_csv(
            self.input_limit_up_path,
            dtype={"trade_date": str, "ts_code": str},
            low_memory=False,
        )
        market = pd.read_csv(self.input_market_sentiment_path, dtype={"trade_date": str})
        market_columns = [column for column in market.columns if column != "trade_date"]
        data = limit_up.merge(
            market[["trade_date", *market_columns]],
            on="trade_date",
            how="left",
            validate="many_to_one",
        )
        data = self.add_segment_market_fields(data)
        data = data[data["turnover_rate"].notna()].copy()
        data = data[data["turnover_rate"] >= 0].copy()
        data["limit_times_bucket"] = data["limit_times"].apply(self.classify_limit_times_bucket)
        return data

    def build_group_table(self, data: pd.DataFrame, group_columns: list[str]) -> pd.DataFrame:
        rows = []
        for keys, group in data.groupby(group_columns, dropna=False):
            if not isinstance(keys, tuple):
                keys = (keys,)
            turnover = group["turnover_rate"].dropna()
            fd_ratio = group["fd_amount_to_circ_mv"].dropna()
            row = {column: value for column, value in zip(group_columns, keys)}
            row.update(
                {
                    "sample_count": int(len(group)),
                    "turnover_rate_mean": float(turnover.mean()),
                    "turnover_rate_median": float(turnover.median()),
                    "turnover_rate_q25": float(turnover.quantile(0.25)),
                    "turnover_rate_q30": float(turnover.quantile(0.30)),
                    "turnover_rate_q75": float(turnover.quantile(0.75)),
                    "turnover_rate_min": float(turnover.min()),
                    "turnover_rate_max": float(turnover.max()),
                    "open_times_mean": float(group["open_times"].fillna(0).mean()),
                    "fd_amount_mean": float(group["fd_amount"].fillna(0).mean()),
                    "fd_amount_median": float(group["fd_amount"].fillna(0).median()),
                    "fd_amount_to_circ_mv_median": float(fd_ratio.median()) if not fd_ratio.empty else 0.0,
                    "limit_up_count_mean": float(group["limit_up_count"].fillna(0).mean()),
                    "segment_limit_up_count_mean": float(group["segment_limit_up_count"].fillna(0).mean()),
                    "segment_limit_up_ratio_mean": float(group["segment_limit_up_ratio"].fillna(0).mean()),
                }
            )
            rows.append(row)

        result = pd.DataFrame(rows)
        return result.sort_values(group_columns).reset_index(drop=True)

    @staticmethod
    def add_segment_market_fields(data: pd.DataFrame) -> pd.DataFrame:
        data = data.copy()
        if "market_segment" not in data.columns:
            data["market_segment"] = "unknown"
        if "limit_up_count" not in data.columns:
            data["limit_up_count"] = 0
        if "market_sentiment_level" not in data.columns:
            data["market_sentiment_level"] = "unknown"

        def get_segment_value(row: pd.Series, suffix: str, default_column: str, default_value: object) -> object:
            segment = str(row.get("market_segment", "unknown"))
            column = f"{segment}_{suffix}"
            if column in row.index and not pd.isna(row.get(column)):
                return row.get(column)
            if default_column in row.index and not pd.isna(row.get(default_column)):
                return row.get(default_column)
            return default_value

        data["segment_limit_up_count"] = data.apply(
            lambda row: get_segment_value(row, "limit_up_count", "limit_up_count", 0),
            axis=1,
        )
        data["segment_stock_count"] = data.apply(
            lambda row: get_segment_value(row, "stock_count", "stock_count", 0),
            axis=1,
        )
        data["segment_limit_up_ratio"] = data.apply(
            lambda row: get_segment_value(row, "limit_up_ratio", "limit_up_ratio", 0.0),
            axis=1,
        )
        data["segment_market_sentiment_level"] = data.apply(
            lambda row: get_segment_value(row, "market_sentiment_level", "market_sentiment_level", "unknown"),
            axis=1,
        )
        return data

    @staticmethod
    def classify_limit_times_bucket(value: object) -> str:
        if pd.isna(value):
            return "unknown"
        try:
            limit_times = int(value)
        except (TypeError, ValueError):
            return "unknown"
        if limit_times <= 1:
            return "1"
        if limit_times == 2:
            return "2"
        if limit_times == 3:
            return "3"
        if limit_times == 4:
            return "4"
        return "5_plus"


class FillProbabilityEstimator:
    """基于历史换手率查询表估算涨停板排队成交概率。"""

    SCORE_COLUMNS = (
        "matched_source", "sample_count", "is_sample_enough", "suggested_turnover_rate", "current_queue_amount",
        "planned_buy_amount", "estimated_turnover_amount", "available_fill_amount", "fill_probability",
        "position_scale", "allow_buy", "min_fill_probability", "score_error", "is_fill_score_reliable",
        "allow_buy_reliable",
    )

    def __init__(self, config_path: str | Path = "config/config.json") -> None:
        self.project_root = get_project_root()
        self.config = load_json_config(config_path)
        self.logger = get_logger("fill_probability")

        fill_config = self.config.get("fill_model", {})
        risk_config = self.config.get("risk", {})
        self.fill_rate_table_path = self.project_root / fill_config.get(
            "output_fill_rate_table_path", "data/processed/fill_rate_table.csv"
        )
        self.fill_rate_fallback_path = self.project_root / fill_config.get(
            "output_fill_rate_fallback_path", "data/processed/fill_rate_fallback.csv"
        )
        self.min_group_samples = int(fill_config.get("min_group_samples", 30))
        self.min_fill_probability = float(risk_config.get("min_fill_probability", 0.6))
        self.fd_amount_abnormal_ratio_threshold = float(fill_config.get("fd_amount_abnormal_ratio_threshold", 1.0))
        self.ignore_abnormal_fd_amount = bool(fill_config.get("ignore_abnormal_fd_amount", True))

        self.fill_rate_table = self._read_table(self.fill_rate_table_path)
        self.fill_rate_fallback = self._read_table(self.fill_rate_fallback_path)

    def score_limit_up_table(
        self,
        input_path: str | Path,
        output_path: str | Path,
        planned_buy_amount: float,
        market_sentiment_path: str | Path | None = None,
        asof_history: pd.DataFrame | None = None,
    ) -> Path:
        """用固定换手率表给涨停表打分；给了 ``asof_history`` 时打分列换成影子账的算法，其余列不变。"""

        input_path = self.project_root / input_path if not Path(input_path).is_absolute() else Path(input_path)
        output_path = self.project_root / output_path if not Path(output_path).is_absolute() else Path(output_path)
        limit_up = pd.read_csv(input_path, dtype={"trade_date": str, "ts_code": str}, low_memory=False)
        if limit_up.empty:
            raise RuntimeError(f"涨停合并表为空: {input_path}")
        required_market_columns = {"market_sentiment_level", "limit_up_count", "segment_market_sentiment_level"}
        if not required_market_columns.issubset(set(limit_up.columns)):
            sentiment_config_path = market_sentiment_path or self.config.get("fill_model", {}).get(
                "input_market_sentiment_path", "data/processed/market_sentiment.csv"
            )
            sentiment_path = (
                self.project_root / sentiment_config_path
                if not Path(sentiment_config_path).is_absolute()
                else Path(sentiment_config_path)
            )
            market = pd.read_csv(
                sentiment_path,
                dtype={"trade_date": str},
            )
            market_columns = [column for column in market.columns if column != "trade_date" and column not in limit_up.columns]
            limit_up = limit_up.merge(
                market[["trade_date", *market_columns]],
                on="trade_date",
                how="left",
                validate="many_to_one",
            )
        limit_up = FillRateTableBuilder.add_segment_market_fields(limit_up)

        scored = []
        for _, row in limit_up.iterrows():
            circ_mv = row.get("circ_mv")
            fd_amount = self.resolve_queue_amount(row)
            if pd.isna(circ_mv) or pd.isna(row.get("fd_amount")):
                scored.append(self._empty_score(row=row, planned_buy_amount=planned_buy_amount, reason="missing_amount"))
                continue
            try:
                result = self.estimate(
                    ts_code=str(row["ts_code"]),
                    trade_date=str(row["trade_date"]),
                    limit_times=int(row["limit_times"]),
                    board_type=str(row["board_type"]),
                    first_time_bucket=str(row["first_time_bucket"]),
                    market_sentiment_level=str(row["market_sentiment_level"]),
                    market_segment=str(row.get("market_segment", "unknown")),
                    segment_market_sentiment_level=str(row.get("segment_market_sentiment_level", "unknown")),
                    circ_mv=float(circ_mv),
                    current_queue_amount=float(fd_amount),
                    planned_buy_amount=planned_buy_amount,
                )
            except (ValueError, TypeError) as exc:
                scored.append(self._empty_score(row=row, planned_buy_amount=planned_buy_amount, reason=str(exc)))
                continue
            scored.append(result)

        scored_frame = pd.DataFrame(scored)
        output = limit_up.merge(
            scored_frame,
            on=["trade_date", "ts_code"],
            how="left",
            suffixes=("", "_fill_model"),
            validate="one_to_one",
        )
        output["is_fill_score_reliable"] = self.build_reliability_flag(output)
        output["allow_buy_reliable"] = output["allow_buy"].fillna(False) & output["is_fill_score_reliable"]
        if asof_history is not None:
            output = self.replace_with_asof_scores(output, asof_history, planned_buy_amount)
        mkdir_p(output_path.parent)
        output.to_csv(output_path, index=False, encoding="utf-8-sig")
        self.logger.info("涨停池成交概率打标表已生成: %s, 行数: %s", output_path, len(output))
        return output_path

    def replace_with_asof_scores(
        self, output: pd.DataFrame, history: pd.DataFrame, planned_buy_amount: float,
    ) -> pd.DataFrame:
        """把打分列换成影子账和回测的算法：每个交易日只用更早的涨停样本（2026-12-24，用户要求实盘和回测同一张表）。

        ``history`` 是这张表首日以前的样本（见 ``load_asof_history``）；表内靠前的日子也进入后面日子的样本。
        """

        exact_history: dict[tuple[str, ...], list[float]] = {}
        fallback_history: dict[tuple[str, ...], list[float]] = {}
        past = history.assign(
            limit_times_bucket=history["limit_times"].map(FillRateTableBuilder.classify_limit_times_bucket),
            turnover_rate=pd.to_numeric(history["turnover_rate"], errors="coerce"),
        )
        past = past[past["turnover_rate"] >= 0].copy()
        for columns, target in ((FillRateTableBuilder.GROUP_COLUMNS, exact_history),
                                (FillRateTableBuilder.FALLBACK_COLUMNS, fallback_history)):
            keys = [past[column].map(str) for column in columns]
            for key, values in past["turnover_rate"].groupby(keys):
                target[tuple(key)] = values.tolist()

        window = output.assign(
            limit_times_bucket=output["limit_times"].map(FillRateTableBuilder.classify_limit_times_bucket)
        ).sort_values(["trade_date", "ts_code"])
        scores = pd.DataFrame(self._asof_score_rows(
            window, exact_history, fallback_history, planned_buy_amount, str(history["trade_date"].max())))
        scores = output[["trade_date", "ts_code"]].merge(
            scores, on=["trade_date", "ts_code"], how="left", validate="one_to_one")
        return output.assign(**{column: scores[column].values for column in self.SCORE_COLUMNS})

    def score_limit_up_table_asof(
        self,
        input_path: str | Path,
        output_path: str | Path,
        planned_buy_amount: float,
        market_sentiment_path: str | Path | None = None,
    ) -> Path:
        """用严格早于每个信号日的历史样本给整张历史表打分。

        同一交易日的所有股票先打分、后进入历史窗口，因此不会发生同日互相泄露；
        在文件尾部追加未来数据也不会改变任何既有日期的分数。
        """

        input_path = self.project_root / input_path if not Path(input_path).is_absolute() else Path(input_path)
        output_path = self.project_root / output_path if not Path(output_path).is_absolute() else Path(output_path)
        data = pd.read_csv(input_path, dtype={"trade_date": str, "ts_code": str}, low_memory=False)
        if data.empty:
            raise RuntimeError(f"涨停合并表为空: {input_path}")
        required_market_columns = {
            "market_sentiment_level", "limit_up_count", "segment_market_sentiment_level"
        }
        if not required_market_columns.issubset(data.columns):
            sentiment_config_path = market_sentiment_path or self.config.get("fill_model", {}).get(
                "input_market_sentiment_path", "data/processed/market_sentiment.csv"
            )
            sentiment_path = (
                self.project_root / sentiment_config_path
                if not Path(sentiment_config_path).is_absolute()
                else Path(sentiment_config_path)
            )
            market = pd.read_csv(sentiment_path, dtype={"trade_date": str})
            columns = [
                column for column in market.columns
                if column != "trade_date" and column not in data.columns
            ]
            data = data.merge(
                market[["trade_date", *columns]],
                on="trade_date",
                how="left",
                validate="many_to_one",
            )
        data = FillRateTableBuilder.add_segment_market_fields(data)
        data["trade_date"] = data["trade_date"].astype(str).str.replace(r"\.0$", "", regex=True)
        data["limit_times_bucket"] = data["limit_times"].map(
            FillRateTableBuilder.classify_limit_times_bucket
        )
        data = data.sort_values(["trade_date", "ts_code"]).reset_index(drop=True)

        scores = pd.DataFrame(self._asof_score_rows(data, {}, {}, planned_buy_amount))
        overlapping = [
            column for column in scores.columns
            if column in data.columns and column not in {"trade_date", "ts_code"}
        ]
        base = data.drop(columns=overlapping, errors="ignore")
        output = base.merge(
            scores,
            on=["trade_date", "ts_code"],
            how="left",
            validate="one_to_one",
        )
        mkdir_p(output_path.parent)
        output.to_csv(output_path, index=False, encoding="utf-8-sig")
        self.logger.info("严格时序成交空间打分表已生成: %s, 行数: %s", output_path, len(output))
        return output_path

    def _asof_score_rows(
        self,
        data: pd.DataFrame,
        exact_history: dict[tuple[str, ...], list[float]],
        fallback_history: dict[tuple[str, ...], list[float]],
        planned_buy_amount: float,
        latest_training_date: str = "",
    ) -> list[dict[str, Any]]:
        """按交易日从早到晚打分：当天全部打完，才把当天的换手率加进两份历史（会改动传进来的字典）。"""

        score_rows: list[dict[str, Any]] = []
        for trade_date, day_rows in data.groupby("trade_date", sort=True):
            for _, row in day_rows.iterrows():
                exact_key = tuple(str(row.get(column, "unknown")) for column in FillRateTableBuilder.GROUP_COLUMNS)
                fallback_key = tuple(str(row.get(column, "unknown")) for column in FillRateTableBuilder.FALLBACK_COLUMNS)
                exact_values = exact_history.get(exact_key, [])
                fallback_values = fallback_history.get(fallback_key, [])

                if len(exact_values) >= self.min_group_samples:
                    history = exact_values
                    source = "exact_asof"
                elif fallback_values:
                    history = fallback_values
                    source = "fallback_asof" if not exact_values else "fallback_due_to_low_sample_asof"
                elif exact_values:
                    history = exact_values
                    source = "exact_low_sample_asof"
                else:
                    history = []
                    source = "none"

                sample_count = len(history)
                suggested = float(np.quantile(history, 0.25)) if history else 0.0
                circ_mv = pd.to_numeric(row.get("circ_mv"), errors="coerce")
                queue_amount = self.resolve_queue_amount(row)
                planned = pd.to_numeric(row.get("planned_buy_amount"), errors="coerce")
                if pd.isna(planned) or float(planned) <= 0:
                    planned = float(planned_buy_amount)
                score_error = None
                if pd.isna(circ_mv) or float(circ_mv) <= 0:
                    score_error = "missing_circ_mv"
                elif pd.isna(queue_amount):
                    score_error = "missing_queue_amount"
                elif float(planned) <= 0:
                    score_error = "invalid_planned_buy_amount"

                estimated = (
                    self.estimate_turnover_amount(float(circ_mv), suggested)
                    if score_error is None else 0.0
                )
                available = max(estimated - float(queue_amount), 0.0) if score_error is None else 0.0
                fill_space_ratio = available / float(planned) if score_error is None else 0.0
                proxy = min(max(fill_space_ratio, 0.0), 1.0)
                abnormal_raw = row.get("is_fd_amount_abnormal", False)
                abnormal = str(abnormal_raw).strip().lower() in {"1", "true", "yes"}
                reliable = bool(
                    score_error is None
                    and source != "none"
                    and sample_count >= self.min_group_samples
                    and not abnormal
                )
                score_rows.append({
                    "trade_date": str(trade_date),
                    "ts_code": str(row.get("ts_code", "")),
                    "limit_times_fill_model": row.get("limit_times"),
                    "limit_times_bucket_fill_model": row.get("limit_times_bucket"),
                    "matched_source": source,
                    "sample_count": sample_count,
                    "is_sample_enough": sample_count >= self.min_group_samples,
                    "suggested_turnover_rate": suggested,
                    "current_queue_amount": queue_amount,
                    "planned_buy_amount": float(planned),
                    "estimated_turnover_amount": estimated,
                    "available_fill_amount": available,
                    "fill_space_ratio": fill_space_ratio,
                    # 兼容现有策略字段；明确标注为成交空间代理而非校准概率。
                    "fill_probability": proxy,
                    "fill_probability_method": "asof_turnover_space_proxy_v2",
                    "position_scale": self.suggest_position_scale(proxy),
                    "allow_buy": proxy >= self.min_fill_probability,
                    "min_fill_probability": self.min_fill_probability,
                    "score_error": score_error,
                    "is_fill_score_reliable": reliable,
                    "allow_buy_reliable": reliable and proxy >= self.min_fill_probability,
                    "model_training_end_date": latest_training_date,
                    "as_of_date": str(trade_date),
                })

            # 当日全部打分完成后，才允许把当日换手率加入后续日期训练集。
            for _, row in day_rows.iterrows():
                turnover = pd.to_numeric(row.get("turnover_rate"), errors="coerce")
                if pd.isna(turnover) or float(turnover) < 0:
                    continue
                exact_key = tuple(str(row.get(column, "unknown")) for column in FillRateTableBuilder.GROUP_COLUMNS)
                fallback_key = tuple(str(row.get(column, "unknown")) for column in FillRateTableBuilder.FALLBACK_COLUMNS)
                exact_history.setdefault(exact_key, []).append(float(turnover))
                fallback_history.setdefault(fallback_key, []).append(float(turnover))
            latest_training_date = str(trade_date)
        return score_rows

    def estimate(
        self,
        ts_code: str,
        trade_date: str,
        limit_times: int,
        board_type: str,
        first_time_bucket: str,
        market_sentiment_level: str,
        market_segment: str,
        segment_market_sentiment_level: str,
        circ_mv: float,
        current_queue_amount: float,
        planned_buy_amount: float,
    ) -> dict[str, Any]:
        if planned_buy_amount <= 0:
            raise ValueError("planned_buy_amount 必须大于 0。")
        if circ_mv <= 0:
            raise ValueError("circ_mv 必须大于 0。")

        limit_times_bucket = FillRateTableBuilder.classify_limit_times_bucket(limit_times)
        matched_row, source = self.match_turnover_row(
            limit_times_bucket=limit_times_bucket,
            board_type=board_type,
            first_time_bucket=first_time_bucket,
            market_sentiment_level=market_sentiment_level,
            market_segment=market_segment,
            segment_market_sentiment_level=segment_market_sentiment_level,
        )

        if matched_row is None:
            suggested_turnover_rate = 0.0
            sample_count = 0
            is_sample_enough = False
            source = "none"
        else:
            suggested_turnover_rate = float(matched_row["suggested_turnover_rate"])
            sample_count = int(matched_row["sample_count"])
            is_sample_enough = bool(matched_row["is_sample_enough"])

        estimated_turnover_amount = self.estimate_turnover_amount(
            circ_mv=circ_mv,
            turnover_rate=suggested_turnover_rate,
        )
        available_fill_amount = max(estimated_turnover_amount - current_queue_amount, 0.0)
        fill_probability = fill_probability_from_amounts(
            estimated_turnover_amount=estimated_turnover_amount,
            current_queue_amount=current_queue_amount,
            planned_buy_amount=planned_buy_amount,
        )
        position_scale = self.suggest_position_scale(fill_probability)

        return {
            "ts_code": ts_code,
            "trade_date": trade_date,
            "limit_times": limit_times,
            "limit_times_bucket": limit_times_bucket,
            "board_type": board_type,
            "first_time_bucket": first_time_bucket,
            "market_sentiment_level": market_sentiment_level,
            "market_segment": market_segment,
            "segment_market_sentiment_level": segment_market_sentiment_level,
            "matched_source": source,
            "sample_count": sample_count,
            "is_sample_enough": is_sample_enough,
            "suggested_turnover_rate": suggested_turnover_rate,
            "circ_mv": circ_mv,
            "current_queue_amount": current_queue_amount,
            "planned_buy_amount": planned_buy_amount,
            "estimated_turnover_amount": estimated_turnover_amount,
            "available_fill_amount": available_fill_amount,
            "fill_probability": fill_probability,
            "position_scale": position_scale,
            "allow_buy": fill_probability >= self.min_fill_probability,
            "min_fill_probability": self.min_fill_probability,
        }

    def match_turnover_row(
        self,
        limit_times_bucket: str,
        board_type: str,
        first_time_bucket: str,
        market_sentiment_level: str,
        market_segment: str,
        segment_market_sentiment_level: str,
    ) -> tuple[pd.Series | None, str]:
        exact = pd.DataFrame()
        if {"market_segment", "segment_market_sentiment_level"}.issubset(self.fill_rate_table.columns):
            exact = self.fill_rate_table[
                (self.fill_rate_table["market_segment"] == market_segment)
                & (self.fill_rate_table["limit_times_bucket"].astype(str) == str(limit_times_bucket))
                & (self.fill_rate_table["board_type"] == board_type)
                & (self.fill_rate_table["first_time_bucket"] == first_time_bucket)
                & (self.fill_rate_table["segment_market_sentiment_level"] == segment_market_sentiment_level)
            ]
        elif "market_sentiment_level" in self.fill_rate_table.columns:
            exact = self.fill_rate_table[
                (self.fill_rate_table["limit_times_bucket"].astype(str) == str(limit_times_bucket))
                & (self.fill_rate_table["board_type"] == board_type)
                & (self.fill_rate_table["first_time_bucket"] == first_time_bucket)
                & (self.fill_rate_table["market_sentiment_level"] == market_sentiment_level)
            ]
        if not exact.empty:
            row = exact.iloc[0]
            if bool(row["is_sample_enough"]):
                return row, "exact"

        fallback = pd.DataFrame()
        if "market_segment" in self.fill_rate_fallback.columns:
            fallback = self.fill_rate_fallback[
                (self.fill_rate_fallback["market_segment"] == market_segment)
                & (self.fill_rate_fallback["limit_times_bucket"].astype(str) == str(limit_times_bucket))
                & (self.fill_rate_fallback["board_type"] == board_type)
                & (self.fill_rate_fallback["first_time_bucket"] == first_time_bucket)
            ]
        else:
            fallback = self.fill_rate_fallback[
                (self.fill_rate_fallback["limit_times_bucket"].astype(str) == str(limit_times_bucket))
                & (self.fill_rate_fallback["board_type"] == board_type)
                & (self.fill_rate_fallback["first_time_bucket"] == first_time_bucket)
            ]
        if not fallback.empty:
            row = fallback.iloc[0]
            source = "fallback" if exact.empty else "fallback_due_to_low_sample"
            return row, source

        if not exact.empty:
            return exact.iloc[0], "exact_low_sample"
        return None, "none"

    @staticmethod
    def estimate_turnover_amount(circ_mv: float, turnover_rate: float) -> float:
        """根据流通市值和换手率估算可成交总金额。

        Tushare circ_mv 单位为万元，turnover_rate 单位为百分比。
        输出单位为元。
        """
        return circ_mv * 10000 * turnover_rate / 100

    @staticmethod
    def suggest_position_scale(fill_probability: float) -> float:
        if fill_probability >= 0.8:
            return 1.0
        if fill_probability >= 0.5:
            return 0.5
        return 0.0

    @staticmethod
    def _read_table(path: Path) -> pd.DataFrame:
        if not path.exists():
            raise FileNotFoundError(f"换手率表不存在，请先运行 research/build_fill_rate_table.py: {path}")
        return pd.read_csv(path, dtype={"limit_times_bucket": str})

    def resolve_queue_amount(self, row: pd.Series) -> float:
        fd_amount = row.get("fd_amount")
        fd_ratio = row.get("fd_amount_to_circ_mv")
        if pd.isna(fd_amount):
            return float("nan")
        is_abnormal = False
        if not pd.isna(fd_ratio):
            is_abnormal = float(fd_ratio) > self.fd_amount_abnormal_ratio_threshold
        if self.ignore_abnormal_fd_amount and is_abnormal:
            return 0.0
        return float(fd_amount)

    @staticmethod
    def build_reliability_flag(data: pd.DataFrame) -> pd.Series:
        """生成成交评分可靠性标记。

        历史批量评分和盘中实时评分必须同时满足：无计算错误、找到历史分组、
        实际采用的分组样本数达到配置下限、封单金额正常。过去这里只检查了
        ``matched_source``，会把``exact_low_sample``或小样本fallback误标为可靠。
        """

        no_score_error = data.get("score_error", pd.Series(index=data.index, dtype=object)).isna()
        has_match = data.get("matched_source", pd.Series(index=data.index, dtype=object)).fillna("none") != "none"
        sample_enough = (
            data.get("is_sample_enough", pd.Series(False, index=data.index))
            .fillna(False)
            .astype(str)
            .str.strip()
            .str.lower()
            .isin({"true", "1", "yes"})
        )
        fd_amount_ok = ~data.get("is_fd_amount_abnormal", pd.Series(False, index=data.index)).fillna(False)
        return no_score_error & has_match & sample_enough & fd_amount_ok

    @staticmethod
    def result_is_reliable(result: dict[str, Any]) -> bool:
        """判断单次实时成交评分是否可用于放行委托。"""

        source = str(result.get("matched_source", "none") or "none")
        sample_enough = str(result.get("is_sample_enough", False)).strip().lower()
        score_error = result.get("score_error")
        abnormal = str(result.get("is_fd_amount_abnormal", False)).strip().lower()
        return bool(
            source != "none"
            and sample_enough in {"true", "1", "yes"}
            and (score_error is None or str(score_error).strip() == "")
            and abnormal not in {"true", "1", "yes"}
        )

    def _empty_score(self, row: pd.Series, planned_buy_amount: float, reason: str) -> dict[str, Any]:
        return {
            "ts_code": str(row.get("ts_code", "")),
            "trade_date": str(row.get("trade_date", "")),
            "limit_times": row.get("limit_times"),
            "limit_times_bucket": FillRateTableBuilder.classify_limit_times_bucket(row.get("limit_times")),
            "board_type": row.get("board_type"),
            "first_time_bucket": row.get("first_time_bucket"),
            "market_sentiment_level": row.get("market_sentiment_level"),
            "market_segment": row.get("market_segment", "unknown"),
            "segment_market_sentiment_level": row.get("segment_market_sentiment_level", "unknown"),
            "matched_source": "none",
            "sample_count": 0,
            "is_sample_enough": False,
            "suggested_turnover_rate": 0.0,
            "circ_mv": row.get("circ_mv"),
            "current_queue_amount": row.get("fd_amount"),
            "planned_buy_amount": planned_buy_amount,
            "estimated_turnover_amount": 0.0,
            "available_fill_amount": 0.0,
            "fill_probability": 0.0,
            "position_scale": 0.0,
            "allow_buy": False,
            "min_fill_probability": self.min_fill_probability,
            "score_error": reason,
        }
