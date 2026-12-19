from __future__ import annotations

from pathlib import Path

import pandas as pd

from src.factors import FactorAnalyzer
from src.utils.config import get_project_root, load_json_config, mkdir_p
from src.utils.logger import get_logger


class ThemeHeatBuilder:
    """从涨停池中按可用题材字段动态聚合题材热度。"""

    THEME_COLUMN_PRIORITY = ["lu_desc", "theme_name", "concept_name", "industry"]

    def __init__(self, config_path: str | Path = "config/config.json") -> None:
        self.project_root = get_project_root()
        self.config = load_json_config(config_path)
        self.logger = get_logger("theme_heat")
        feature_config = self.config.get("dynamic_features", {})
        cleaning_config = self.config.get("cleaning", {})
        self.limit_up_merged_path = self.project_root / cleaning_config.get(
            "limit_up_merged_path",
            "data/processed/limit_up_merged.csv",
        )
        self.output_path = self.project_root / feature_config.get(
            "theme_heat_features_path",
            "data/processed/theme_heat_features.csv",
        )
        self.theme_reference_path = self.project_root / feature_config.get(
            "stock_theme_reference_path",
            "data/processed/stock_theme_reference.csv",
        )

    def build(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        input_path: str | Path | None = None,
        output_path: str | Path | None = None,
    ) -> Path:
        source_path = self.project_root / input_path if input_path and not Path(input_path).is_absolute() else Path(input_path or self.limit_up_merged_path)
        target_path = self.project_root / output_path if output_path and not Path(output_path).is_absolute() else Path(output_path or self.output_path)
        limit_up = pd.read_csv(
            source_path,
            dtype={"trade_date": str, "ts_code": str},
            low_memory=False,
        )
        if start_date or end_date:
            limit_up["trade_date"] = limit_up["trade_date"].astype(str).str.replace(r"\.0$", "", regex=True)
            if start_date:
                limit_up = limit_up[limit_up["trade_date"] >= str(start_date)].copy()
            if end_date:
                limit_up = limit_up[limit_up["trade_date"] <= str(end_date)].copy()
        theme_column = self.resolve_theme_column(limit_up)
        if theme_column is None:
            limit_up, theme_column = self.attach_theme_reference(limit_up)
        if theme_column is None:
            features = self.build_unavailable_features(limit_up)
            self.logger.warning("没有可用题材字段或行业参考，题材热度输出为 unavailable。")
        else:
            features = self.build_theme_features(limit_up, theme_column)
            self.logger.info("使用题材字段构建热度: %s", theme_column)

        mkdir_p(target_path.parent)
        features.to_csv(target_path, index=False, encoding="utf-8-sig")
        self.logger.info("题材热度特征已生成: %s, 行数: %s", target_path, len(features))
        return target_path

    def resolve_theme_column(self, data: pd.DataFrame) -> str | None:
        for column in self.THEME_COLUMN_PRIORITY:
            if column in data.columns and data[column].notna().any():
                non_empty = data[column].fillna("").astype(str).str.strip()
                if (non_empty != "").any():
                    return column
        return None

    def attach_theme_reference(self, limit_up: pd.DataFrame) -> tuple[pd.DataFrame, str | None]:
        """当涨停池没有 lu_desc/concept 字段时，用 stock_basic.industry 作为行业主线代理。"""
        if not self.theme_reference_path.exists():
            self.logger.warning("题材参考表不存在: %s", self.theme_reference_path)
            return limit_up, None
        ref = pd.read_csv(self.theme_reference_path, dtype={"ts_code": str}, low_memory=False)
        if ref.empty or "ts_code" not in ref.columns or "theme_name" not in ref.columns:
            self.logger.warning("题材参考表为空或缺少必要字段: %s", self.theme_reference_path)
            return limit_up, None
        ref = ref[["ts_code", "theme_name"]].copy()
        ref["theme_name"] = ref["theme_name"].fillna("").astype(str).str.strip()
        ref = ref[ref["theme_name"].ne("") & ref["theme_name"].str.lower().ne("unknown")]
        if ref.empty:
            self.logger.warning("题材参考表没有可用 theme_name: %s", self.theme_reference_path)
            return limit_up, None
        merged = limit_up.merge(ref.drop_duplicates("ts_code"), on="ts_code", how="left")
        if merged["theme_name"].fillna("").astype(str).str.strip().eq("").all():
            self.logger.warning("题材参考表无法匹配涨停池股票。")
            return limit_up, None
        merged["theme_name"] = merged["theme_name"].fillna("unknown")
        return merged, "theme_name"

    @staticmethod
    def build_unavailable_features(limit_up: pd.DataFrame) -> pd.DataFrame:
        base = limit_up[["trade_date", "ts_code"]].copy()
        base["theme_data_available"] = False
        base["theme_source_column"] = "none"
        base["theme_name"] = "unknown"
        base["theme_limit_count"] = pd.NA
        base["theme_limit_height"] = pd.NA
        base["theme_chain_count"] = pd.NA
        base["theme_fd_amount_sum"] = pd.NA
        base["theme_open_times_sum"] = pd.NA
        base["theme_open_rate"] = pd.NA
        base["theme_heat_score"] = pd.NA
        base["theme_heat_rank"] = pd.NA
        base["theme_leader_rank"] = pd.NA
        base["theme_height_rank"] = pd.NA
        base["theme_is_mainline"] = False
        base["same_theme_limit_count"] = pd.NA
        return base

    def build_theme_features(self, limit_up: pd.DataFrame, theme_column: str) -> pd.DataFrame:
        data = limit_up.copy()
        data["theme_name"] = data[theme_column].fillna("unknown").astype(str).str.strip()
        data.loc[data["theme_name"] == "", "theme_name"] = "unknown"
        data["first_time_minutes_for_rank"] = data["first_time"].apply(FactorAnalyzer.parse_time_to_minutes)
        data["limit_times_numeric"] = pd.to_numeric(data.get("limit_times"), errors="coerce").fillna(0)
        data["fd_amount_numeric"] = pd.to_numeric(data.get("fd_amount"), errors="coerce").fillna(0)
        data["open_times_numeric"] = pd.to_numeric(data.get("open_times"), errors="coerce").fillna(0)

        grouped = data.groupby(["trade_date", "theme_name"], dropna=False)
        theme_stats = grouped.agg(
            theme_limit_count=("ts_code", "count"),
            theme_limit_height=("limit_times_numeric", "max"),
            theme_chain_count=("limit_times_numeric", lambda series: int((series >= 2).sum())),
            theme_fd_amount_sum=("fd_amount_numeric", "sum"),
            theme_open_times_sum=("open_times_numeric", "sum"),
            theme_opened_count=("open_times_numeric", lambda series: int((series > 0).sum())),
        ).reset_index()
        theme_stats["theme_open_rate"] = theme_stats["theme_opened_count"] / theme_stats["theme_limit_count"].replace(0, pd.NA)
        theme_stats["theme_heat_score"] = (
            theme_stats["theme_limit_count"] * 3
            + theme_stats["theme_limit_height"] * 2
            + theme_stats["theme_chain_count"] * 2
            + theme_stats.groupby("trade_date")["theme_fd_amount_sum"].rank(pct=True) * 2
            - theme_stats["theme_open_rate"].fillna(0) * 2
        )
        theme_stats["theme_heat_rank"] = theme_stats.groupby("trade_date")["theme_heat_score"].rank(
            method="dense",
            ascending=False,
        )
        theme_stats["theme_is_mainline"] = theme_stats["theme_heat_rank"] <= 3

        data = data.merge(theme_stats, on=["trade_date", "theme_name"], how="left", validate="many_to_one")
        data["theme_leader_rank"] = (
            data.sort_values(
                ["trade_date", "theme_name", "limit_times_numeric", "first_time_minutes_for_rank", "open_times_numeric", "amount"],
                ascending=[True, True, False, True, False, False],
            )
            .groupby(["trade_date", "theme_name"], dropna=False)
            .cumcount()
            + 1
        )
        data["theme_height_rank"] = data.groupby(["trade_date", "theme_name"], dropna=False)["limit_times_numeric"].rank(
            method="dense",
            ascending=False,
        )
        data["same_theme_limit_count"] = data["theme_limit_count"]
        output_columns = [
            "trade_date",
            "ts_code",
            "theme_name",
            "theme_limit_count",
            "theme_limit_height",
            "theme_chain_count",
            "theme_fd_amount_sum",
            "theme_open_times_sum",
            "theme_open_rate",
            "theme_heat_score",
            "theme_heat_rank",
            "theme_leader_rank",
            "theme_height_rank",
            "theme_is_mainline",
            "same_theme_limit_count",
        ]
        result = data[output_columns].copy()
        result["theme_data_available"] = True
        result["theme_source_column"] = theme_column
        return result[
            [
                "trade_date",
                "ts_code",
                "theme_data_available",
                "theme_source_column",
                "theme_name",
                "theme_limit_count",
                "theme_limit_height",
                "theme_chain_count",
                "theme_fd_amount_sum",
                "theme_open_times_sum",
                "theme_open_rate",
                "theme_heat_score",
                "theme_heat_rank",
                "theme_leader_rank",
                "theme_height_rank",
                "theme_is_mainline",
                "same_theme_limit_count",
            ]
        ]
