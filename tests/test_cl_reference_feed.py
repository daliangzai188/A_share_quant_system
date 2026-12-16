"""晚间固定组合回放到次日 L 计划。全程用临时文件和模拟注册表。"""
from datetime import datetime
import json

import pytest

from scripts import run_strategy_l_signal as signals
from src.ace_m_replay import cl_reference_payload
from src.portfolio_ace_m import cl_preference_from_plan

SIG, BUY = "20261214", "20261215"


def reference():
    def rows(r):
        return [dict(action_date="202612" + a, exit_date="202612" + b, ret=r)
                for a, b in (("01", "02"), ("03", "04"), ("11", "14"))]
    return cl_reference_payload({"C": rows(-0.04), "L": rows(-0.01)}, SIG, BUY)


@pytest.fixture
def feed(tmp_path, monkeypatch):
    store = []
    monkeypatch.setattr(signals, "ROLLING_SIGNAL_PATH", tmp_path / "l_signals_recent.json")
    monkeypatch.setattr(signals, "PICKS_CACHE_PATH", tmp_path / "picks.json")
    monkeypatch.setattr(signals, "RUN_STATUS_PATH", tmp_path / "status.json")
    monkeypatch.setattr(signals, "now_beijing", lambda: datetime(2026, 12, 14, 19))
    monkeypatch.setattr(signals, "open_days", lambda: [SIG, BUY])
    monkeypatch.setattr(signals, "write_registry", lambda v: store.append(json.loads(v.split("|")[3])))
    monkeypatch.setattr(signals, "_read_registry_plan", lambda: store[-1])
    plan = dict(signal_date=SIG, planned_buy_date=BUY, l_version=signals.L_VERSION, strategy_leg="L",
                status=signals.SIGNAL_READY, ts_code="300001.SZ", name="test", branch=1, generated_at="16:35",
                l_allowed=True, l_scale=1.0)
    return plan, store, tmp_path / "cl_reference.json"


def publish(plan):
    assert signals._publish_plan(plan, [dict(ts_code=plan["ts_code"])], {"branch": 1}, "eastmoney", registry=True)


@pytest.mark.parametrize("late", [True, False])
def test_cl_feed_preserves_source_and_tushare_correction(feed, late):
    plan, store, path = feed
    if not late:
        path.write_text(json.dumps(reference()))
    publish(plan)
    if late:
        assert "cl_reference" not in store[0]
        path.write_text(json.dumps(reference()))
    for _ in range(2):
        assert signals.attach_cl_reference(SIG) == signals.EXIT_DONE
    assert len(store) == 1 + int(late)
    disk = signals.signal_by_signal_date(signals.ROLLING_SIGNAL_PATH, SIG)
    for row in (disk, store[-1]):
        assert cl_preference_from_plan(row, SIG, BUY) == "L"
        assert row["lhb_source"] == "eastmoney" and row["generated_at"] == "16:35"
    assert disk["candidates"] == [dict(ts_code=plan["ts_code"])]
    corrected = [dict(ts_code="300003.SZ", name="修正")]
    assert signals._apply_tushare_plan(disk, corrected, {"branch": 2}, registry=True)
    assert store[-1]["lhb_source"] == "tushare" and store[-1]["ts_code"] == "300003.SZ"
    assert cl_preference_from_plan(store[-1], SIG, BUY) == "L"


@pytest.mark.parametrize("case", ["stale", "missing", "corrupt", "changed", "after_cutoff", "invalid_date"])
def test_never_replaces_registry_with_invalid_reference_or_older_plan(feed, monkeypatch, case):
    plan, store, path = feed
    publish(plan)
    ref = reference()
    if case == "stale":
        ref["signal_date"] = "20261211"
    if case == "invalid_date":
        ref["L"][0]["action_date"] = "20261131"
    if case == "changed":
        store[-1]["ts_code"] = "300002.SZ"
    if case == "after_cutoff":
        monkeypatch.setattr(signals, "now_beijing", lambda: datetime(2026, 12, 15, 9, 10))
    if case != "missing":
        path.write_text("{" if case == "corrupt" else json.dumps(ref))
    assert signals.attach_cl_reference(SIG) == signals.EXIT_NOT_READY
    assert len(store) == 1 and "cl_reference" not in store[-1]
    assert "cl_reference" not in signals.signal_by_signal_date(signals.ROLLING_SIGNAL_PATH, SIG)


@pytest.mark.parametrize("issue", ["", "missing_l", "missing_m", "calendar", "no_next", "truncated"])
def test_daily_checks_publish_complete_reference_only(monkeypatch, tmp_path, issue):
    import pandas as pd
    from pathlib import Path
    from src import strategy_warnings as warn, strategy_m_reference as mref, ace_m_replay as replay

    days = ["20191202", "20191203", "20191204", "20191205", "20191206", "20191209"]
    next_day = "20191210"
    class Reference:
        def __init__(self, *a, **kw):
            pass

        def open_days(self):
            return days + ([] if issue == "no_next" else [next_day])

        def __call__(self, day):
            if issue == "missing_m" and day == days[2]:
                return {"status": "ERROR", "error": "缺数据"}
            return {"status": "OK", "candidates": []}

    monkeypatch.setattr(mref, "MReference", Reference)
    monkeypatch.setattr(replay, "make_m_outcome", lambda *a: lambda *x: None)
    picks = {d: ["300001.SZ"] if i % 2 == 0 else [] for i, d in enumerate(days)}
    if issue == "missing_l":
        del picks[days[2]]
    monkeypatch.setattr(warn, "_l_replay_inputs", lambda *a: (
        picks, lambda c, d: (days[days.index(d) + 1], 10.0, -.05), dict.fromkeys(days, True)))
    config = json.loads((Path(__file__).parents[1] / "config/config.json").read_text())
    shadow = {"detail": pd.DataFrame(columns=["action_date", "exit_date", "status"]),
              "nav": pd.Series(1.0, index=days), "action_dates": list(days),
              "legs": {k: pd.DataFrame() for k in "ACE"}}
    if issue == "calendar":
        shadow["action_dates"].pop(2)
    if issue == "truncated":
        shadow["action_dates"].pop(0)
    out = {"stale": 1}
    _, metrics = warn.run_strategy_warnings(shadow, None, config, raw_dir=tmp_path, today=days[-1],
                                            cache_path=None, ma_window=60, lag=6, cl_reference_out=out)
    assert "stale" not in out and "replay" in metrics
    if issue:
        assert out.get("error") and "preference" not in out
    else:
        assert out["C_count"] == 0 and out["L_count"] == 3 and out["preference"] == ""
        assert out["L"][-1]["exit_date"] == days[-1]
        assert out["planned_buy_date"] == next_day
