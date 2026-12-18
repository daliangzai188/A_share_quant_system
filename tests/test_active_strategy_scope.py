"""退役的计划、缓存与历史备注不应再拥有新开仓权限。"""
import ast
import json
from pathlib import Path

import pytest

from src.broker_adapter import OrderRequest
from src.broker_execution_service import IntentBrokerExecutionService
from src.portfolio_ace_m import ACE_LEG_PRIORITY, ALL_LEGS, EXIT_ONLY_LEGS

ROOT = Path(__file__).resolve().parents[1]


def test_production_and_replay_use_the_same_active_legs():
    cfg = json.loads((ROOT / "config/config.json").read_text(encoding="utf-8"))
    assert ACE_LEG_PRIORITY == ("A", "C")
    assert ALL_LEGS == ("A", "C", "M", "L")
    assert set(EXIT_ONLY_LEGS) == {"D", "E"}
    assert tuple(cfg["portfolio_certification"]["strategy_priority_order"]) == ACE_LEG_PRIORITY
    assert tuple(cfg["live_performance_report"]["active_legs"]) == ALL_LEGS
    assert "strategy_d" not in cfg
    assert not any(k.startswith("d_relay_") for k in cfg["live_trade"])
    assert not (ROOT / "scripts/monitor_strategy_d_intraday.py").exists()
    assert not list((ROOT / "src").glob("strategy_d*.py"))
    # E 2026-12-18 删除：规则、信号脚本、迁移工具都不再保留，只留旧持仓旧委托的识别与退出。
    assert "strategy_e" not in cfg
    assert not (ROOT / "src/strategy_e.py").exists() and not (ROOT / "src/e_signal_inputs.py").exists()
    assert not (ROOT / "scripts/run_strategy_e_signal.py").exists()
    assert "E" in cfg["live_trade"]["exit_pov_strategy_legs"]


def _intent(leg, side, remark="", name="A_SYSTEM", source="test-1"):
    service = object.__new__(IntentBrokerExecutionService)
    service.account_fingerprint_provider = lambda: "TEST"
    request = OrderRequest(ts_code="000001.SZ", broker_code="000001.SZ", side=side,
                           quantity=100, price_type="LIMIT", price=10, strategy_leg=leg,
                           remark=remark, business_date="20261215", source_key=source, strategy_name=name)
    return service._intent_spec(request)


@pytest.mark.parametrize("leg,remark", [("D", ""), (" d ", ""), ("", "A_SYSTEM_D"), ("", "D策略")])
def test_stale_buy_fails_before_submission_while_historical_exit_survives(leg, remark):
    with pytest.raises(RuntimeError, match="拒绝新买入"):
        _intent(leg, "BUY", remark)
    assert _intent(leg, "SELL", remark).strategy_leg == "D"


@pytest.mark.parametrize("leg", ALL_LEGS)
def test_active_legs_retain_order_identity(leg):
    assert _intent(leg, "BUY").strategy_leg == leg


@pytest.mark.parametrize("old", [
    {"name": "A_SYSTEM_D_RELAY_PAIR"}, {"remark": "D接力买-20261009-01"},
    {"source": "D_FIRST_BOARD|20261009|000001.SZ"}, {"name": "STRATEGY_D"},
])
def test_old_funding_channel_cannot_buy_under_an_active_leg(old):
    with pytest.raises(RuntimeError, match="拒绝新买入"):
        _intent("A", "BUY", **old)

def test_no_retired_monitor_or_intraday_feed_in_daemon():
    """禁止从守护进程订阅旧策略分钟行情，独立验收工具仍可按需读取。"""
    from src.daemon import LAYERS

    assert "strategy_d" not in LAYERS
    paths = [ROOT / "scripts/trading_daemon.py", *sorted((ROOT / "src/daemon").glob("*.py"))]
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls = {node.func.attr for node in ast.walk(tree)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
        assert "get_minute_bars" not in calls, path
        assert all("strategy_d_monitor" not in node.name and "d_relay_pair" not in node.name
                   for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))), path
    for path in ("start_windows.py", "stop_windows.py", "qmt_native/build_inqmt.py",
                 "qmt_native/inqmt/qn_host.py", "config/tools/runtime_state_backup.json"):
        source = (ROOT / path).read_text(encoding="utf-8")
        assert "monitor_strategy_d_intraday" not in source and "strategy_d_monitor" not in source
        assert "d_relay_pair_state" not in source and "strategy_d/intraday_signals" not in source


def test_archived_s_replay_requires_recomputed_e2_inputs(tmp_path, monkeypatch):
    import pandas as pd

    from research import research_strategy_s_chinext20 as replay
    from research import search_abcd_expansion_strategy as generator

    assert replay.CURRENT_COMBO_CURVE_PATH.name == "abc_expansion_selected_e2_equity_curve.csv"
    curve = tmp_path / replay.CURRENT_COMBO_CURVE_PATH.name
    trades = tmp_path / replay.CURRENT_E2_TRADES_PATH.name
    monkeypatch.setattr(replay, "CURRENT_COMBO_CURVE_PATH", curve)
    monkeypatch.setattr(replay, "CURRENT_E2_TRADES_PATH", trades)
    monkeypatch.setattr(generator, "OUTPUT_DIR", tmp_path)
    dates = ["20250106", "20250107", "20250108", "20250109"]
    baseline = pd.DataFrame({"date": dates, "abc_return": 0.0, "base_return": 0.0,
                             "operation_status": "FREE"})
    fills = pd.DataFrame({"trade_date": dates[:1], "exit_trade_date": dates[2:3],
                          "expansion_account_return": [0.0]})
    generator.write_expansion_outputs(baseline.assign(d_return=0), fills, "abcd_expansion_selected_e2")
    with pytest.raises(FileNotFoundError, match="按 ABC 重算"):
        replay.load_current_combo_and_free_dates(dates)
    generator.write_expansion_outputs(baseline, fills, "abc_expansion_selected_e2")
    # 收益为零的成交也要占资到实际卖出日。
    assert replay.load_current_combo_and_free_dates(dates)[1] == {dates[3]}
    curve.write_bytes((tmp_path / "abcd_expansion_selected_e2_equity_curve.csv").read_bytes())
    with pytest.raises(ValueError, match="旧组合"):
        replay.load_current_combo_and_free_dates(dates)
    trades.unlink()
    with pytest.raises(FileNotFoundError, match="成交明细"):
        replay.load_current_combo_and_free_dates(dates)
