"""盘后资料对照。只复算候选，不调用计划生成、缓存刷新或交易入口。"""
from __future__ import annotations

import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

from src.market_data_quality import market_scope, numeric, unique_day
from src.strategy_l import A_SHARE_CODE, LInputs, canonical_board, seat_metrics, select_l_candidates


def codes(frame):
    return [] if frame.empty else frame.ts_code.tolist()


def compare_orders(left, right):
    """空候选、首选、顺序和递补均保留，不把缺源当成空表。"""
    if left.keys() != right.keys():
        raise ValueError("两侧复算范围不一致")
    return {leg: [left[leg], right[leg]] for leg in left if left[leg] != right[leg]}


def ac(root, day, limit_data):
    from src.ac_rules import c_selection_config, screen_c_candidates
    from src.data_cleaner import DataCleaner
    from src.fill_model import FillProbabilityEstimator
    from src.market_emotion import MarketEmotionBuilder
    from src.paper_candidate_generator import PaperCandidateGenerator
    from src.strategy_optimizer import StrategyConditionOptimizer

    raw = root / "data/raw"
    cfg = root / "config/config.json"
    strat = root / "config/strategy_config.json"
    with tempfile.TemporaryDirectory(prefix="market_check_") as tmp:
        work = Path(tmp)
        (work / (day + ".csv")).write_bytes(limit_data)
        clean = DataCleaner(cfg)
        clean.daily_dir, clean.daily_basic_dir = raw / "daily", raw / "daily_basic"
        clean.limit_list_dir = work
        dm = clean.clean_daily_by_date(day)
        merged = clean.clean_limit_up_by_date(day, dm)
        if merged.empty:
            raise ValueError("涨停池清洗后为空")
        merged.to_csv(work / "merged.csv", index=False)
        stats = clean.build_market_sentiment_row(day, dm, merged)
        pd.DataFrame([stats]).to_csv(work / "stats.csv", index=False)
        emotion = MarketEmotionBuilder(cfg)
        emotion.add_state_features(emotion.build_base_features(dm, merged)).to_csv(work / "emo.csv", index=False)
        est = FillProbabilityEstimator(cfg)
        if any(path.read_bytes() != (root / "data/processed" / path.name).read_bytes()
               for path in (est.fill_rate_table_path, est.fill_rate_fallback_path)):
            raise ValueError("成交概率表版本不一致")
        est.score_limit_up_table(work / "merged.csv", work / "live_scored.csv",
                                 float(est.config["fill_model"].get("default_planned_buy_amount", 100000)),
                                 work / "stats.csv")
        ga, gc = PaperCandidateGenerator(strat), PaperCandidateGenerator(strat)
        opt = StrategyConditionOptimizer(config_path=cfg, optimization_config_key=ga.optimization_config_key)
        opt.input_trades_path = work / "live_scored.csv"
        opt.raw_daily_dir, opt.raw_daily_basic_dir = clean.daily_dir, clean.daily_basic_dir
        opt.daily_merged_by_date_dir = work / "unused"
        opt.optional_market_emotion_features_path = work / "emo.csv"
        for kind in ("theme_heat", "auction", "open_5m", "sector_moneyflow", "top_list"):
            setattr(opt, "optional_" + kind + "_features_path", work / "unused.csv")
        all_rows = opt.load_trades(require_complete_exit=False)
        if all_rows.empty or set(all_rows.trade_date) != {day}:
            raise ValueError("缺当日筛选输入")
        a = ga.apply_strategy_filters(all_rows)
        if not a.empty:
            a = ga.apply_post_pick_entry_gate(ga.build_output(ga.rank_candidates(a), day, top_n=ga.default_top_n))
        gc.config = c_selection_config(ga.config)
        gc.paper_config = gc.config["paper_candidate"]
        gc.risk_thresholds = gc.paper_config.get("risk_thresholds", {})
        c = gc.apply_strategy_filters(all_rows)
        if not c.empty:
            rank, mask = screen_c_candidates(gc, c, ga.config)
            c = rank[~mask]
        return {"A": codes(a), "C": codes(c), "AC": (codes(a) or codes(c))[:1]}


def m(dates, daily, limits, basic, listed, names, config):
    from src.market_rules import is_st_name
    from src.strategy_m import build_m_candidates, m_sort_for_config
    frame, _ = build_m_candidates(dates[-1], dates, daily, limits, basic, listed,
                                  lambda c, t: is_st_name(names.name_on(c, t)), sort_by=m_sort_for_config(config))
    return codes(frame)


def validate_pair(pair, day, public):
    from scripts.run_strategy_l_signal import lhb_complete, tushare_lhb_complete
    board, seats = pair
    for frame in pair:
        if not frame.trade_date.astype(str).eq(day).all():
            raise ValueError("龙虎榜日期不符")
    stocks = board[board.ts_code.str.fullmatch(A_SHARE_CODE, na=False)]
    unique_day(stocks, day, keys=("ts_code", "reason"))
    fields = ["amount", "l_sell", "l_buy", "l_amount"]
    if (numeric(stocks, fields + ([] if public else ["close"])) < 0).any().any():
        raise ValueError("龙虎榜价格或成交异常")
    if seats.duplicated().any():
        raise ValueError("龙虎榜席位明细完全重复")
    check = lhb_complete if public else tushare_lhb_complete
    ok, why = check(*pair)
    if not ok:
        raise ValueError(why)
    return pair


def board_gap(official, public):
    def normalized(pair):
        return canonical_board(pair[0]).merge(seat_metrics(pair[1]), how="left",
                                             on=["ts_code", "reason"]).set_index("ts_code")
    a, b = normalized(official), normalized(public)
    common = a.index.intersection(b.index)
    result = {"only_official": sorted(a.index.difference(b.index)), "only_public": sorted(b.index.difference(a.index)),
              "possible_rounding": [], "fields": {}}
    for k in ("period", "reason", "l_amount", "l_buy", "l_sell", "amount", "net_amount",
              "buy2_share", "buy_hhi", "named_sell"):
        x, y = a.loc[common, k], b.loc[common, k]
        if k in ("period", "reason"):
            changed = x.ne(y)
        else:
            x, y = pd.to_numeric(x), pd.to_numeric(y)
            tol = 1e-9 if k in ("buy2_share", "buy_hhi", "named_sell") else .010001
            changed = ~np.isclose(x, y, atol=tol, rtol=0, equal_nan=True)
        for code in common[changed]:
            if (k == "amount" and code.endswith(".SH") and abs(x[code] - y[code]) <= 50
                    and y[code] % 100 == 0):
                result["possible_rounding"].append(code)
            else:
                result["fields"].setdefault(k, []).append(code)
    return result


def l_history(inputs, dates, daily, needed):
    bars, history = {}, {}
    if len(dates) < 61:
        raise ValueError("L历史不足60日")
    for d in dates[-61:]:
        if d != dates[-1]:
            board = inputs.frame("top_list", d)
            unique_day(board[board.ts_code.str.fullmatch(A_SHARE_CODE, na=False)], d, keys=("ts_code", "reason"))
            history[d] = set(canonical_board(board).ts_code)
        frame = daily.get(d)
        if frame is None:
            frame = inputs.frame("daily", d)
            unique_day(frame, d)
        if d != dates[-1]:
            frame = frame[frame.ts_code.isin(needed) | frame.ts_code.str.endswith(".BJ")]
        bars[d] = frame.set_index("ts_code").to_dict("index")
    return bars, history


def l(dates, history, pair, basic, listed, names, *, isolate):
    from scripts.run_strategy_l_signal import market_mean_pct
    bars, boards = history
    excluded = {}
    if isolate:
        filtered = {}
        for d, rows in bars.items():
            filtered[d], out = market_scope(d, rows, listed)
            if out:
                excluded[d] = out
        bars = filtered
    day = dates[-1]
    mean = market_mean_pct(bars[day])
    if mean is None or not np.isfinite(mean):
        raise ValueError("市场均值无法核对")
    pick, info = select_l_candidates(LInputs(day, dates[-61:], bars, mean, *pair, boards,
                                            dict(zip(basic.ts_code, basic.total_share)), listed, names.name_on))
    return {"L": codes(pick), "branch": info["branch"]}, excluded
