"""用当前生产链的冻结输出交叉核对预警值。仅测试，不连接交易终端。"""
import json
from copy import deepcopy
from pathlib import Path

import pandas as pd
import pytest

from research.ace_m_l_benchmark.build_warning_thresholds import (
    check_baselines, pct, require_complete, trailing_series,
)
from src.strategy_warnings import leg_trades


ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests/golden/expected_ace_m_l"
CONFIG = json.loads((ROOT / "config/config.json").read_text(encoding="utf-8"))


@pytest.fixture
def reference():
    path = ROOT / "research/ace_m_l_benchmark/warning_baselines.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_missing_history_is_not_an_empty_candidate_list():
    dates = ["20261109", "20261110"]
    complete = {d: [] for d in dates}
    require_complete(dates, {}, complete)
    with pytest.raises(ValueError, match="L 首选缓存缺少.*20261110"):
        require_complete(dates, {}, {"20261109": []})
    with pytest.raises(ValueError, match="M 候选重算失败.*20261109"):
        require_complete(dates, {"20261109": "缺少行情"}, complete)


def test_thresholds_match_frozen_production_replay(reference):
    check_baselines(CONFIG, reference)
    metrics = json.loads((GOLDEN / "warnings_metrics.json").read_text(encoding="utf-8"))
    replay = metrics["replay"]
    assert metrics["framework"] == reference["framework"]
    assert [replay["start"], replay["end"]] == reference["window"]
    assert replay["m_reference_error_days"] == 0
    assert float(replay["ace_m_multiple"]) == reference["combo_multiple"]
    assert float(replay["ace_only_multiple"]) == reference["ace_only_multiple"]
    for key, stats in [("m_recent", reference["family_M"]["early"]),
                       ("l_recent", reference["family_L"]["early"]), ("m_solo_recent", reference["m_solo"])]:
        assert metrics[key]["trades"] == stats["trades"]
        assert metrics[key]["max_loss_streak"] == stats["max_loss_streak"]
    # 删除 E 后组合 M 最差窗口止于 4 月 17 日，最近窗口止于 8 月 19 日。分别锁定，不能用其一代替另一项。
    assert reference["family_M"]["early"]["worst_window_return"] == ["20260417", -0.07842926654584614]
    assert float(metrics["m_recent"]["worst_window_return"]) == reference["family_M"]["early"]["worst_window_return"][1]
    assert float(metrics["m_recent"]["window_return"]) == -0.074115092026596385
    assert metrics["m_recent"]["as_of"] == "20260819"
    flags = pd.read_csv(GOLDEN / "stop_decisions.csv", dtype={"date": str})
    assert (~flags.loc[flags.date.between(*reference["window"]), "allowed"]).sum() == reference["stop_days"]


def test_m_middle_reference_describes_the_solo_replay(reference):
    """2026-12-23 起新框架 M 的中级线看单独回放：历史上从没转负，配置里的说明要和冻结结果是同一组数字。"""
    solo, combo = reference["m_solo"], reference["family_M"]
    day, lowest = solo["min_12m"]
    assert solo["negative_windows"] == 0 and lowest > 0 and solo["windows"] > combo["windows"]
    text = CONFIG["strategy_warnings"]["ace_m_l"]["reference"]["middle_M"]
    assert "M 单独按规则历史 %d 个有效窗口没有一个为负" % solo["windows"] in text
    assert "最低 %+.2f%%（%s-%s-%s）" % (lowest * 100, day[:4], day[4:6], day[6:]) in text


def test_individual_legs_reproduce_frozen_extremes_from_plan_files(reference):
    assert "leg_E" not in reference
    assert not (GOLDEN / "plans_E.csv").exists()
    frames = {leg: pd.read_csv(GOLDEN / f"plans_{leg}.csv", dtype=str, keep_default_na=False) for leg in "AC"}
    trades = leg_trades(frames, cost=CONFIG["strategy_warnings"]["trade_cost"])
    start, end = reference["window"]
    for leg in "AC":
        data = [(day, ret) for day, ret in trades[leg] if start <= day <= end]
        series = trailing_series(data)
        baseline = reference["leg_" + leg]
        assert (len(data), len(series)) == (baseline["trades"], baseline["windows"])
        assert list(min(series, key=lambda row: row[1])) == baseline["worst_12m"]
        assert pct(series, .05) == pytest.approx(baseline["p05_12m"], abs=1e-12)


@pytest.mark.parametrize("path,changed", [
    ("strategy_warnings.ace_m_l.m_early.worst_window_return", -.212),
    ("strategy_warnings.ace_m_l.middle.L", -.146),
    ("strategy_warnings.ace_m_l.relative_days", 27),
    ("strategy_warnings.ace_m_l.final.combo_drawdown", -.51),
    ("drawdown_alert.threshold", -.31),
    ("review_triggers.enabled", False),
    ("factor_health.lines.C", -.00474),
    ("factor_health.expanded_lines.A", -.01),
    ("factor_health.expanded_lines.C", -.03),
    ("equity_curve_stop.weekly_report.shadow_6m_fail", -.194),
])
def test_old_or_relaxed_lines_fail_audit(reference, path, changed):
    config = deepcopy(CONFIG)
    node = config
    keys = path.split(".")
    for key in keys[:-1]:
        node = node[key]
    node[keys[-1]] = changed
    with pytest.raises(ValueError, match=path):
        check_baselines(config, reference)


def test_reference_cannot_be_extended_to_the_alert_day_or_use_incomplete_m(reference):
    reference["m_reference_error_days"] = 1
    with pytest.raises(ValueError, match="重算存在缺口"):
        check_baselines(CONFIG, reference)
    reference["window"][1] = "20261215"
    with pytest.raises(ValueError, match="正式冻结窗口"):
        check_baselines(CONFIG, reference)
