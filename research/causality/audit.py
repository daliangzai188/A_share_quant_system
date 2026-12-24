"""离线研究验收。时序差异抛错，参数风险只提示。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from research.causality.auction import AuctionReplay
from src.ace_m_replay import _replay_ace_m_l, replay_ace_m_l


class CheckedAuction(AuctionReplay):
    """每天从同样的盘前状态开始。探针对照的持仓、成本不得带入下一天。"""

    def open_day(self, *args, **kwargs):
        super().open_day(*args, **kwargs)
        self.probe = AuctionReplay({}, self.cfg, self.nominal, self.start, self.end,
                                   commission_rate=self.commission_rate,
                                   minimum_commission=self.minimum, transfer_rate=self.transfer_rate)
        self.probe.open_day(*args, **kwargs)

    def fill(self, leg, code):
        key = self.day + "|" + code
        bar = self.bars[key]
        altered = {k: v if k == "09:30" else [*v[:4], 0, 0] for k, v in bar["m"].items()}
        self.probe.bars[key] = dict(bar, m=altered)
        self.probe.fill(leg, code)
        result = super().fill(leg, code)
        if self.probe.orders[-1] != self.orders[-1]:
            raise ValueError(f"{key} 竞价指令受连续竞价影响")
        return result


def checked_replay(days, ace_plans, ace_allowed, m_candidates, m_outcome, l_picks, l_outcome, l_allowed,
                   *, c_risks, bars, live_config, nominal, start, end, fees, conservative=False, a_turnover=None,
                   suspended=None):
    """按组合回放，返回成本权益、已结算交易、分钟账本。成本权益不能直接计算持仓期最大回撤。"""
    if not days or list(days) != sorted(set(days)) or not (days[0] <= start <= end <= days[-1]):
        raise ValueError("交易日历或回放区间不完整")
    for d in days:
        if start <= d <= end and any(d not in data for data in (ace_allowed, l_allowed, m_candidates, l_picks)):
            raise ValueError(f"{d} 缺少停手或候选状态，空列表与未计算不能混用")
    args = (days, ace_plans, ace_allowed, m_candidates, m_outcome, l_picks, l_outcome, l_allowed)
    book = {}
    replay_ace_m_l(*args, reference_out=book, c_risks=c_risks, **fees)
    execution = CheckedAuction(bars, live_config, nominal, start, end,
                               **{k: fees[k] for k in ("commission_rate", "minimum_commission", "transfer_rate")})
    execution.conservative = conservative
    equity, trades = _replay_ace_m_l(*args, book=book, c_risks=c_risks, execution=execution,
                                      a_turnover=a_turnover, suspended=suspended, **fees)
    if len(execution.orders) != len(execution.fills):
        raise ValueError("存在同一股票同一天重复开仓的记录")
    if not execution.orders:
        raise ValueError("没有可检查的竞价委托")
    return equity, trades, execution


def check_prefix(full, sliced, cutoff):
    """只比较截至截断日的成本账与已结算逐笔，允许未平仓的未来结算信息消失。"""
    def settled(t):
        return t.loc[t.exit_date <= cutoff].reset_index(drop=True)
    eq, trades = full[:2]
    cut_eq, cut_trades = sliced[:2]
    pd.testing.assert_series_equal(eq.loc[:cutoff], cut_eq, check_exact=True)
    pd.testing.assert_frame_equal(settled(trades), settled(cut_trades), check_dtype=False, check_exact=True)
    if len(full) > 2:
        if [o for o in full[2].orders if o.day <= cutoff] != sliced[2].orders:
            raise ValueError(f"截断至 {cutoff} 改变历史竞价")


def sensitivity(nav: pd.DataFrame, *, baseline: str, candidate: str, split: str):
    """首行必须是期初净值，split 为样本内首月 YYYYMM。表中各列须为同口径的账户净值。"""
    dates = pd.to_datetime(nav.index, format="%Y%m%d", errors="raise")
    if (not dates.is_monotonic_increasing or dates.has_duplicates or not nav.columns.is_unique
            or not np.isfinite(nav.to_numpy()).all() or (nav <= 0).any().any()):
        raise ValueError("净值日期重复、错序或数值无效")
    if baseline == candidate or len(nav.columns) < 3 or not {candidate, baseline} <= set(nav):
        raise ValueError("至少提供基准、当前参数和一组邻近参数")
    monthly = nav.groupby(dates.to_period("M")).last()
    if (len(monthly) < 3 or not monthly.index.equals(pd.period_range(monthly.index[0], monthly.index[-1], freq="M"))
            or dates[0].to_period("M") == dates[1].to_period("M")):
        raise ValueError("期初必须为前月末且月份连续")
    changes = np.log(monthly).diff().iloc[1:]
    changes.index = changes.index.strftime("%Y%m")
    if split not in changes.index:
        raise ValueError("没有分界月")
    result = {}
    for name, sub in [("早期", changes[changes.index < split]), ("后期", changes[changes.index >= split]),
                      ("整体", changes)]:
        if len(sub) < 2:
            raise ValueError("每段至少需要两个月")
        diff = sub[candidate] - sub[baseline]
        multiples = np.exp(sub.sum())
        neighbors = multiples.drop([baseline, candidate])
        gain = float(np.expm1(diff.sum()))
        removed = float(np.expm1(diff.sum() - diff.max()))
        result[name] = dict(months=len(sub), wins=int((diff > 1e-10).sum()), multiples=multiples.to_dict(),
                            relative_gain=gain, best_month=diff.idxmax(), without_best=removed,
                            reversal=gain > 0 and removed <= 0,
                            neighbor_min=float(neighbors.min()), neighbor_max=float(neighbors.max()),
                            worse_than_baseline=int((neighbors <= multiples[baseline]).sum()))
    return result


def main():
    p = argparse.ArgumentParser(description="诊断同口径净值的参数敏感性与单月依赖")
    p.add_argument("csv", type=Path)
    p.add_argument("--baseline", required=True)
    p.add_argument("--candidate", required=True)
    p.add_argument("--split", required=True)
    args = p.parse_args()
    table = pd.read_csv(args.csv, index_col=0, float_precision="round_trip")
    table.index = table.index.astype(str)
    print(json.dumps(sensitivity(table, baseline=args.baseline, candidate=args.candidate,
                                 split=args.split), ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
