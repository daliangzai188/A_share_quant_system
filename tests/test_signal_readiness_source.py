import logging
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import pandas as pd

from tools import audit_signal_readiness
from scripts import trading_daemon
from src.daemon import reports
from tests.daemon_testing import patch_daemon


class SignalReadinessSourceTests(unittest.TestCase):
    """QMT 原生涨停池（qmt_native）按 limit_list_d 规则重建并已核对一致，收盘审计应判“通过”；未知来源仍不通过。"""

    def run_summary(self, source):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "live_limit_up_fill_scored.csv"
            pd.DataFrame({
                "trade_date": ["20261104", "20261104"],
                "ts_code": ["000001.SZ", "600000.SH"],
                "limit_data_source": [source, source],
                "limit_data_quality": ["full", "full"],
                "strategy_compatible": [True, True],
                "fd_ratio": [0.5, 0.7],
            }).to_csv(path, index=False)
            configs = {
                "config.json": {},
                "strategy_config.json": {"paper_ab_filtered_strategy": {
                    "data_quality_requirements": {"required_columns": ["fd_ratio"]}}},
            }
            lines = []
            handler = logging.Handler()
            handler.emit = lambda record: lines.append(record.getMessage())
            log = logging.getLogger("signal_readiness_source_test")
            log.addHandler(handler)
            log.setLevel(logging.INFO)
            with patch_daemon("load_json_config", lambda p: configs[Path(p).name]), \
                    patch_daemon("_prefer_live_processed_path", lambda *a: path), \
                    patch_daemon("_log_market_environment", lambda *a: None), \
                    patch_daemon("logger", lambda: log):
                trading_daemon.report_signal_readiness_summary("20261104")
            log.removeHandler(handler)
        return [line for line in lines if "数据口径" in line]

    def test_qmt_native_source_matches_backtest(self):
        verdict = self.run_summary("qmt_native")
        self.assertTrue(verdict and "✅ 通过" in verdict[0], verdict)

    def test_unknown_source_still_fails(self):
        verdict = self.run_summary("kpl_list")
        self.assertTrue(verdict and "❌ 不通过" in verdict[0], verdict)

    def test_audit_script_accepts_the_same_sources(self):
        self.assertEqual(audit_signal_readiness.LIMIT_SOURCES_MATCHING_BACKTEST,
                         trading_daemon.LIMIT_SOURCES_MATCHING_BACKTEST)
        self.assertFalse(trading_daemon._limit_sources_match_backtest([]))
        self.assertFalse(trading_daemon._limit_sources_match_backtest(["limit_list_d", ""]))


class NextTradeFactorReadinessTests(unittest.TestCase):
    OPTIONAL_FILES = {
        "sector_moneyflow_features.csv", "top_list_features.csv",
        "auction_features.csv", "open_5m_features.csv",
    }

    def run_readiness(self, *, embedded=True, missing_critical=False, broken_optional=False, e_ready=True):
        def check_csv(path, _signal_date, columns):
            if path.name == "20261204.csv" and path.parent.name == "daily" and missing_critical:
                return {"ok": False, "exists": False, "rows": 0, "missing_columns": columns}
            if path.name in self.OPTIONAL_FILES:
                if path.name == "auction_features.csv" and broken_optional:
                    return {"ok": False, "exists": True, "rows": 0, "error": "读取失败"}
                return {"ok": False, "exists": False, "rows": 0, "missing_columns": columns}
            return {"ok": True, "exists": True, "rows": 1}

        log = mock.Mock()
        signal = {"ok": e_ready, "status": "NO_CANDIDATE" if e_ready else "ERROR",
                  "icon": "ℹ️" if e_ready else "⚠️", "reason": "候选0只" if e_ready else "计算失败"}
        with mock.patch.multiple(
            reports, create=True, __qn_embedded__=embedded,
            _csv_readiness=mock.Mock(side_effect=check_csv),
            next_n_trade_days=mock.Mock(return_value=date(2026, 12, 7)),
            _has_signal_for_date=mock.Mock(return_value=True),
            _strategy_signal_run_readiness=mock.Mock(return_value=signal),
            logger=mock.Mock(return_value=log), _notify=mock.DEFAULT,
        ) as patched:
            result = reports.report_next_trade_factor_readiness("20261204")
        return result, log, patched["_notify"]

    def test_native_expected_skips_use_two_info_lines(self):
        ready, log, notify = self.run_readiness()
        self.assertTrue(ready)
        log.warning.assert_not_called()
        notify.assert_not_called()
        summary = [args[0] % args[1:] for args, _ in log.info.call_args_list][-3:-1]
        self.assertEqual(summary, [
            "✅ 12月7日开盘关键因子已就绪",
            "ℹ️ QMT 原生模式已按规则跳过 4 项可选数据（资金流增强、龙虎榜增强、集合竞价审计、开盘 5 分钟审计），开仓计划可正常计算。",
        ])

    def test_missing_critical_data_still_blocks_and_alerts(self):
        ready, log, notify = self.run_readiness(missing_critical=True)
        self.assertFalse(ready)
        log.error.assert_called_once()
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[:2], ("system_error", "❌ 明日开盘关键因子未齐"))
        self.assertIn("raw日线", notify.call_args.args[2])
        self.assertEqual(notify.call_args.kwargs, {"level": "critical", "call": True})

    def test_external_missing_optional_data_still_warns(self):
        ready, log, _ = self.run_readiness(embedded=False)
        self.assertTrue(ready)
        self.assertEqual(log.warning.call_count, 5)

    def test_native_real_optional_and_e_errors_still_warn(self):
        ready, log, _ = self.run_readiness(broken_optional=True, e_ready=False)
        self.assertTrue(ready)
        warnings = [args[0] % args[1:] for args, _ in log.warning.call_args_list]
        self.assertTrue(any("集合竞价审计" in line and "读取失败" in line for line in warnings))
        self.assertTrue(any("E信号脚本" in line and "计算失败" in line for line in warnings))


if __name__ == "__main__":
    unittest.main()
