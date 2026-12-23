"""M单独按规则（2026-12-10用户同意，初级=临时复核，只推送）：新框架里M只在ACE空闲时开，组合内的M早期提醒常停住；
另按M自己的规则单独走（不管ACE、L占不占用），连亏超过上线前最长、最近10笔低于上线前最差就提醒。
2026-12-23年度复核起，新框架M的中级警告（最近12个月转负）和日报“策略体检”的M也看这份单独回放。"""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pandas as pd
import pytest

import src.ace_m_replay as replay_module
import src.strategy_m_reference as reference_module
import src.strategy_warnings as warnings_module
from src.daily_report import strategy_health_details, value_lines
from src.review_triggers import REVIEW_ACTION, m_early_triggers, m_solo_early_triggers
from src.strategy_warnings import (
    compute_metrics,
    load_warning_settings,
    m_recent_stats,
    m_solo_trades,
    warning_triggers,
)
from src.trading_fees import stamp_tax_rate_for_date

ROOT = Path(__file__).resolve().parents[1]
SOLO = {"window_trades": 10, "max_loss_streak": 5, "worst_window_return": -0.422}
FEES = {"commission_rate": 0.0003, "transfer_rate": 0.00001, "stamp_schedule": None}
DAYS = ["202611%02d" % d for d in (2, 3, 4, 5, 6, 9, 10, 11, 12, 13, 16, 17, 18)]


def _net(stock_return, exit_date):
    buy = 1 + FEES["commission_rate"] + FEES["transfer_rate"]
    sell = (1 + stock_return) * (1 - FEES["commission_rate"] - FEES["transfer_rate"]
                                 - stamp_tax_rate_for_date(exit_date, None))
    return sell / buy - 1


def _next(day):
    return DAYS[DAYS.index(day) + 1]


def test_takes_first_buyable_candidate_holds_through_exit_day_and_deducts_fees():
    candidates = {DAYS[0]: ["A.SZ", "B.SZ"], DAYS[1]: ["C.SZ"], DAYS[2]: ["D.SZ"], DAYS[4]: ["E.SZ"]}
    outcomes = {("B.SZ", DAYS[0]): (DAYS[2], 10.0, 0.05),   # 持有到DAYS[2]收盘，DAYS[1]、DAYS[2]不开新仓
                ("D.SZ", DAYS[2]): (DAYS[3], 10.0, 0.5),
                ("E.SZ", DAYS[4]): (DAYS[5], 10.0, -0.10)}
    asked = []

    def outcome(code, day):
        asked.append((code, day))
        return outcomes.get((code, day))   # A.SZ 开盘涨停买不进 → 取下一只

    rows = m_solo_trades(DAYS, candidates, outcome, **FEES)
    assert rows == [(DAYS[0], pytest.approx(_net(0.05, DAYS[2]))), (DAYS[4], pytest.approx(_net(-0.10, DAYS[5])))]
    assert asked == [("A.SZ", DAYS[0]), ("B.SZ", DAYS[0]), ("E.SZ", DAYS[4])]


@pytest.mark.parametrize("first", [
    replay_module.UnsettledReplayOutcome("SELL_UNRESOLVED", 10.0),
    (DAYS[6], 10.0, 0.30),                                        # 结果晚于本次回放截止日。
])
def test_m_solo_keeps_unsettled_position_without_pick_fallback(first):
    candidates = {DAYS[0]: ["A.SZ", "B.SZ"], DAYS[1]: ["C.SZ"]}
    asked = []

    def outcome(code, day):
        asked.append((code, day))
        return first if code == "A.SZ" else (DAYS[2], 10.0, 0.20)

    assert m_solo_trades(DAYS[:4], candidates, outcome, **FEES) == []
    assert asked == [("A.SZ", DAYS[0])]


def test_m_solo_does_not_substitute_when_first_candidate_entry_is_unknown():
    candidates = {DAYS[0]: ["A.SZ", "B.SZ"], DAYS[1]: ["C.SZ"]}
    asked = []

    def outcome(code, day):
        asked.append((code, day))
        return (replay_module.UnsettledReplayOutcome("ENTRY_DATA_MISSING") if code == "A.SZ"
                else (DAYS[2], 10.0, 0.20))

    assert m_solo_trades(DAYS[:4], candidates, outcome, **FEES) == [
        (DAYS[1], pytest.approx(_net(0.20, DAYS[2])))
    ]
    assert asked == [("A.SZ", DAYS[0]), ("C.SZ", DAYS[1])]


def test_trigger_keys_are_separate_from_combo_m_and_boundaries_are_strict():
    five = [(d, -0.01) for d in DAYS[:5]]
    assert m_solo_early_triggers(m_recent_stats(five, SOLO, "M单独")) == []
    found = m_solo_early_triggers(m_recent_stats(five + [(DAYS[5], -0.01)], SOLO, "M单独"))
    assert [t.key for t in found] == ["m_solo_early:streak"]
    trigger = found[0]
    assert trigger.tier == 1 and trigger.action == REVIEW_ACTION and trigger.category == "M"
    assert trigger.detail.startswith("M单独按规则（不管ACE、L占不占用，候选里第一只买得进的就买）已连续亏损6笔（%s起，最近一笔%s），"
                                     "超过上线前历史最长5笔" % (DAYS[0], DAYS[5]))
    assert "组合里M只在ACE空闲时开" in trigger.detail and "年度复核" in trigger.detail
    # 同样的近况交给组合内M的提醒，键和写法不变
    combo = m_early_triggers(m_recent_stats(five + [(DAYS[5], -0.01)], SOLO, "ACE+M+L"))
    assert [t.key for t in combo] == ["m_early:streak"]
    assert combo[0].detail.startswith("M按规则（ACE+M+L回放）已连续亏损6笔")


def test_window_line_and_short_history_has_no_window():
    # 最近10笔：9笔0%、1笔-42.19%（高于线）不报；-42.21%（低于线）才报
    above = [(d, 0.0) for d in DAYS[:9]] + [(DAYS[9], -0.4219)]
    assert m_solo_early_triggers(m_recent_stats(above, SOLO, "M单独")) == []
    below = above[:-1] + [(DAYS[9], -0.4221)]
    found = m_solo_early_triggers(m_recent_stats(below, SOLO, "M单独"))
    assert [t.key for t in found] == ["m_solo_early:window"]
    assert "最近10笔连乘-42.2%%（%s~%s买入），低于上线前历史最差-42.2%%" % (DAYS[0], DAYS[9]) in found[0].detail
    assert m_recent_stats(above[:3], SOLO, "M单独")["window_return"] is None


def test_frozen_lines_only_in_new_framework_block():
    config = json.loads((ROOT / "config/config.json").read_text(encoding="utf-8"))
    new = load_warning_settings(dict(config, portfolio_framework="ace_m_l")).m_solo_early
    assert (new["window_trades"], new["max_loss_streak"], new["worst_window_return"]) == (10, 5, -0.4217633769059287)
    assert load_warning_settings(dict(config, portfolio_framework="ace_m")).m_solo_early == {}


def test_daily_report_line_sits_between_combo_m_and_l():
    stats = m_recent_stats([(d, -0.05) for d in DAYS[:4]], SOLO, "M单独")
    lines = value_lines({"alignment": [], "warnings": {"legs": {}, "m_recent": stats, "m_solo_recent": stats,
                                                       "l_recent": stats}})
    solo = "M单独近况（按M规则单独走，不管ACE、L占不占用）：连亏4笔（上线前最长5笔，超过就提醒）；最近10笔不足10笔（上线前最差-42.2%，低于就提醒）"
    assert solo in lines
    index = {line.split("：")[0]: i for i, line in enumerate(lines)}
    assert index["M近况（按规则）"] < index["M单独近况（按M规则单独走，不管ACE、L占不占用）"] < index["L近况（按规则）"]


class _FakeReference:
    def __init__(self, _raw_dir, sort_by=None):
        self.sort_by = sort_by

    def open_days(self):
        return list(DAYS)

    def __call__(self, day):
        return {"status": "OK", "candidates": [{"ts_code": "UP.SZ"}, {"ts_code": "DOWN.SZ"}]}


def test_run_strategy_warnings_reports_solo_m_and_caches_its_outcomes(monkeypatch, tmp_path):
    """组合回放（这里换成不买任何东西的假回放）里M一笔没开，M单独照样算出来、照样提醒；单独走用到的买卖结果进缓存。"""

    def fake_outcome_factory(_prices, _days, **_kwargs):
        def outcome(code, day):
            if code == "UP.SZ" or day == DAYS[-1]:
                return None
            return _next(day), 10.0, -0.02
        return outcome

    def fake_replay(days, *_args, **_kwargs):
        equity = pd.Series([500000.0] * len(days), index=list(days))
        return equity, pd.DataFrame(columns=["action_date", "exit_date", "family", "leg", "ts_code", "ret", "weight"])

    monkeypatch.setattr(reference_module, "MReference", _FakeReference)
    monkeypatch.setattr(replay_module, "RawPrices", lambda _raw: None)
    monkeypatch.setattr(replay_module, "make_m_outcome", fake_outcome_factory)
    monkeypatch.setattr(replay_module, "replay_ace_m_l", fake_replay)
    monkeypatch.setattr(replay_module, "replay_ace_m", fake_replay)
    monkeypatch.setattr(warnings_module, "_l_replay_inputs", lambda *_a, **_k: ({}, lambda *_x: None, {}))
    config = json.loads((ROOT / "config/config.json").read_text(encoding="utf-8"))
    config = dict(deepcopy(config), portfolio_framework="ace_m_l")
    shadow = {"detail": pd.DataFrame(columns=["action_date", "exit_date", "status"]),
              "nav": pd.Series([1.0] * len(DAYS), index=DAYS), "action_dates": list(DAYS),
              "legs": {leg: pd.DataFrame() for leg in ("A", "C", "E")}}
    triggers, metrics = warnings_module.run_strategy_warnings(
        shadow, None, config, raw_dir=tmp_path, cache_path=tmp_path / "warn.json", today=DAYS[-1],
        ma_window=60, lag=6, project_root=tmp_path)
    solo = metrics["m_solo_recent"]
    # DAYS[0]买、DAYS[1]卖，DAYS[2]再买……隔天一笔，最后一天没有结果：共6笔，全亏
    assert solo["trades"] == 6 and solo["streak"] == 6 and solo["replay"] == "M单独"
    assert solo["as_of"] == DAYS[10] and solo["max_loss_streak"] == 5
    assert metrics["m_recent"]["trades"] == 0   # 组合内M一笔没开，原来的M早期提醒看不到
    # M的“最近12个月”也是单独回放的6笔（不足10笔不判断），不是组合内的0笔
    assert metrics["legs"]["M"] == {"value": None, "trades": 6, "as_of": DAYS[10]}
    keys = [t.key for t in triggers]
    assert "m_solo_early:streak" in keys and not any(k.startswith("m_early:") for k in keys)
    cache = json.loads((tmp_path / "warn_ret5.json").read_text(encoding="utf-8"))
    assert cache["outcomes"]["DOWN.SZ|%s" % DAYS[2]] == [DAYS[3], 10.0, -0.02]


def _m_metrics(framework, combo_ret, solo_ret):
    config = json.loads((ROOT / "config/config.json").read_text(encoding="utf-8"))
    settings = load_warning_settings(dict(config, portfolio_framework=framework))
    days = pd.bdate_range("2026-11-02", periods=12).strftime("%Y%m%d").tolist()
    trades = pd.DataFrame({"action_date": days[:10], "family": ["M"] * 10, "ret": [combo_ret] * 10})
    nav = pd.Series([1.0, 1.0], index=[days[0], days[-1]])
    shadow = {"legs": {leg: pd.DataFrame() for leg in ("A", "C")}, "nav": nav}
    metrics = compute_metrics(shadow, None, nav, nav, trades, settings, [(d, solo_ret) for d in days])
    return metrics, [t for t in warning_triggers(metrics, settings) if t.scope == "M"]


def test_new_framework_m_middle_line_follows_solo_replay():
    """组合内M亏、单独赚：不报；组合内M赚、单独亏：照报。组合内的数字停在最后一笔，不能再拿来判断M。"""
    metrics, found = _m_metrics("ace_m_l", -0.02, 0.01)
    assert found == [] and metrics["legs"]["M"]["trades"] == 12
    assert metrics["legs"]["M"]["value"] == pytest.approx(1.01 ** 12 - 1)
    metrics, found = _m_metrics("ace_m_l", 0.02, -0.01)
    assert [t.key for t in found] == ["warn2:leg:M"] and found[0].tier == 2
    assert found[0].detail.startswith("M单独按规则（不管ACE、L占不占用）最近12个月收益-11.4%（12笔")
    assert "低于中级线+0.0%" in found[0].detail
    details = strategy_health_details({"warnings": metrics, "strategy_health_context": {
        "signal_date": metrics["legs"]["M"]["as_of"], "enabled": True, "min_trades": 10, "window_days": 365}})
    assert any(line.startswith("M：规则复利-11.4%，有效收益12笔") for line in details)
    assert "M单独按规则回放（不管ACE、L占不占用），L为ACE+M+L组合内回放" in details[-1]


def test_old_framework_m_middle_line_still_uses_combo_replay():
    metrics, found = _m_metrics("ace_m", -0.02, 0.01)
    assert metrics["legs"]["M"]["trades"] == 10 and [t.key for t in found] == ["warn2:leg:M"]
    assert found[0].detail.startswith("M按规则最近12个月收益")
    metrics, found = _m_metrics("ace_m", 0.02, -0.01)
    assert found == [] and metrics["legs"]["M"]["value"] == pytest.approx(1.02 ** 10 - 1)


def test_new_framework_without_solo_rows_reports_no_sample_instead_of_combo_numbers():
    """没传单独回放时不许悄悄拿组合内的数字顶上：按0笔显示，日报写暂无法评估。"""
    config = json.loads((ROOT / "config/config.json").read_text(encoding="utf-8"))
    settings = load_warning_settings(dict(config, portfolio_framework="ace_m_l"))
    nav = pd.Series([1.0, 1.0], index=DAYS[:2])
    trades = pd.DataFrame({"action_date": DAYS[:10], "family": ["M"] * 10, "ret": [-0.02] * 10})
    shadow = {"legs": {leg: pd.DataFrame() for leg in ("A", "C")}, "nav": nav}
    metrics = compute_metrics(shadow, None, nav, nav, trades, settings)
    assert metrics["legs"]["M"] == {"value": None, "trades": 0, "as_of": ""}
