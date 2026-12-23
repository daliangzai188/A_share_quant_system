"""实盘第④步打分和影子账、回测用同一份涨停样本（2026-12-24，用户要求）。

以前实盘用 git 里一张不再更新的换手率表，影子账和回测每天只用更早的涨停样本，同一只票两边分数可能不同。
现在实盘读第⑬步存下的那份样本；样本缺交易日或读不出来时，这一次退回原来的固定表，流水线不停。
"""
from __future__ import annotations

import random

import pandas as pd
import pytest

from scripts import score_limit_up_fill_probability as step4
from src.fill_model import FillProbabilityEstimator, FillRateTableBuilder, load_asof_history

SEGMENTS = ("sh_main", "sz_main", "chi_next")
LEVELS = ("weak", "neutral", "strong")
KEYS = ["trade_date", "ts_code"]
COMPACT = ["market_segment", "limit_times", "board_type", "first_time_bucket", "market_sentiment_level", "limit_up_count",
           "segment_market_sentiment_level", "turnover_rate"]


def open_days() -> list[str]:
    calendar = pd.read_csv("data/raw/trade_calendar.csv", dtype={"cal_date": str})
    return sorted(calendar[calendar["is_open"].astype(int).eq(1)]["cal_date"])


@pytest.fixture
def case(tmp_path):
    rng, days = random.Random(20261224), open_days()
    days = days[days.index("20240102"):][:43]
    rows, sentiment = [], []
    for day in days:
        sentiment.append(dict({"trade_date": day, "limit_up_count": rng.randint(30, 120),
                               "market_sentiment_level": rng.choice(LEVELS)},
                              **{f"{s}_{k}": v for s in SEGMENTS for k, v in (
                                  ("limit_up_count", rng.randint(1, 60)), ("stock_count", 1500), ("limit_up_ratio", 0.01),
                                  ("market_sentiment_level", rng.choice(LEVELS)))}))
        for i in range(rng.randint(60, 90)):
            circ_mv = rng.uniform(2e5, 5e6)
            fd_amount = rng.choice([0.0, circ_mv * 10000 * rng.uniform(0.0005, 0.03)])
            rows.append({"trade_date": day, "ts_code": f"{i:06d}.SZ", "name": f"票{i}", "limit_times": rng.choice([1, 1, 1, 2, 3, 6]),
                         "board_type": rng.choice(["one_word", "opened", "multi_open"]), "open_times": rng.randint(0, 5),
                         "first_time_bucket": rng.choice(["early_morning", "morning", "afternoon"]),
                         "market_segment": rng.choice(SEGMENTS), "turnover_rate": rng.choice([None, rng.uniform(0.5, 40)]),
                         "circ_mv": rng.choice([None] + [circ_mv] * 30), "fd_amount": fd_amount,
                         "fd_amount_to_circ_mv": rng.choice([fd_amount / circ_mv / 10000] * 30 + [1.5]),
                         "is_fd_amount_abnormal": rng.random() < 0.03})
    full, market = pd.DataFrame(rows), pd.DataFrame(sentiment)
    window = days[-3:]
    paths = {"full": tmp_path / "full.csv", "live": tmp_path / "live.csv", "sentiment": tmp_path / "sentiment.csv"}
    full.to_csv(paths["full"], index=False)
    full[full["trade_date"].isin(window)].to_csv(paths["live"], index=False)
    market.to_csv(paths["sentiment"], index=False)
    keyed = FillRateTableBuilder.add_segment_market_fields(full.merge(market, on="trade_date"))
    keyed["market_sentiment_level"] = keyed["segment_market_sentiment_level"]                  # 和⑬存的一样
    history = tmp_path / "history"
    history.mkdir()
    keyed[keyed["trade_date"] <= days[29]][KEYS + COMPACT].to_csv(history / "asof_base.csv", index=False)
    for day in days[30:-1]:                                                                    # 窗口前两天的也在，不能重复算
        keyed[keyed["trade_date"] == day][KEYS + COMPACT].to_csv(history / f"asof_delta_{day}.csv", index=False)
    return tmp_path, paths, history, days


def run_step4(monkeypatch, tmp_path, paths, name, history=None):
    out = tmp_path / name
    args = ["score", "--input-path", str(paths["live"]), "--output-path", str(out), "--market-sentiment-path", str(paths["sentiment"])]
    monkeypatch.setattr(step4, "setup_logger", lambda **_k: None)
    monkeypatch.setattr("sys.argv", args + (["--asof-history-dir", str(history)] if history else []))
    step4.main()
    return out


def read(path):
    return pd.read_csv(path, dtype={"trade_date": str, "model_training_end_date": str}, low_memory=False).sort_values(KEYS).reset_index(drop=True)


def test_live_scores_equal_the_shadow_scores(case, monkeypatch):
    tmp_path, paths, history, days = case
    estimator = FillProbabilityEstimator("config/config.json")
    shadow = read(estimator.score_limit_up_table_asof(paths["full"], tmp_path / "shadow.csv", 412500.0, paths["sentiment"]))
    shadow = shadow[shadow["trade_date"].isin(days[-3:])].reset_index(drop=True)
    live, fixed = read(run_step4(monkeypatch, tmp_path, paths, "live_scored.csv", history)), read(run_step4(monkeypatch, tmp_path, paths, "fixed.csv"))
    scores = list(estimator.SCORE_COLUMNS)
    pd.testing.assert_frame_equal(live[KEYS + scores], shadow[KEYS + scores], check_exact=True)
    assert live["matched_source"].isin(["exact_asof", "fallback_asof", "fallback_due_to_low_sample_asof", "exact_low_sample_asof", "none"]).all()
    assert live["allow_buy_reliable"].nunique() == 2 and not live["fill_probability"].equals(fixed["fill_probability"])
    others = [c for c in fixed.columns if c not in scores]
    pd.testing.assert_frame_equal(live[others], fixed[others], check_exact=True)                  # 只换打分列


@pytest.mark.parametrize("damage", ["缺一天", "没有目录", "坏文件"])
def test_incomplete_history_falls_back_to_the_fixed_table(case, monkeypatch, capsys, damage):
    tmp_path, paths, history, days = case
    fixed = run_step4(monkeypatch, tmp_path, paths, "fixed.csv").read_bytes()
    if damage == "缺一天":
        (history / f"asof_delta_{days[35]}.csv").unlink()
        with pytest.raises(RuntimeError, match=days[35]):
            load_asof_history(history, days[-3], open_days())
    elif damage == "没有目录":
        history = tmp_path / "不存在"
    else:
        (history / "asof_base.csv").write_text("trade_date,ts_code\n20240102,000001.SZ\n", encoding="utf-8")
    assert run_step4(monkeypatch, tmp_path, paths, "live_scored.csv", history).read_bytes() == fixed
    assert "这次用固定换手率表" in capsys.readouterr().out


def test_pipeline_passes_the_shadow_history_and_logs_which_one_was_used(tmp_path, monkeypatch):
    import datetime as dt
    from unittest.mock import Mock

    from src.daemon import pipeline, reports

    calls = {}
    monkeypatch.setattr(pipeline, "run_script", lambda name, *args, timeout: calls.setdefault(name, args) or True)
    for name in ("snapshot_realized_strategy_equity", "_log_post_market_step_brief", "_post_market_finish"):
        monkeypatch.setattr(pipeline, name, lambda *_a, **_k: True)
    monkeypatch.setattr(pipeline, "load_json_config", lambda _p: {})
    monkeypatch.setattr(pipeline, "prev_n_trade_days", lambda _d, _n: dt.date(2026, 12, 21))
    pipeline.job_post_market("20261223")
    args = calls["score_limit_up_fill_probability.py"]
    assert args[args.index("--asof-history-dir") + 1] == "qn_state/equity_stop_ace_m_l_ac"
    log = Mock()
    monkeypatch.setattr(reports, "logger", lambda: log)
    path = tmp_path / "scored.csv"
    monkeypatch.setattr(reports, "_prefer_live_processed_path", lambda *_a: path)
    for source, used, text in (("exact_asof", log.info, "和影子账相同"), ("exact", log.warning, "固定换手率表")):
        path.write_text(f"trade_date,ts_code,fill_probability,matched_source\n20261223,000001.SZ,0.5,{source}\n", encoding="utf-8")
        reports._log_fill_score_brief("20261223")
        assert text in str(used.call_args)
