"""ACE 和 M 同一天早上开仓（2026-11-18 实盘问题）。

回测里 ACE 和 M 资金分开，同一天各自在开盘买入。11-18 实盘：M 09:20 先挂竞价单，E 09:24 的竞价单被统一执行通道
“已有一笔未成交买单”拒绝（ACTIVE_BUY_INTENT_EXISTS:M），E 全部改由 09:35 的 POV 买入。修复后：
- 执行通道只在同一资金族（ACE / M）内互斥（tests/test_broker_execution_service.py）；
- E 09:24 竞价单按可用资金挂单的处理已随 E 于2026-12-18删除；
- M 按现金定仓时，ACE 今天已挂单冻结的钱不再重复预留（否则方案甲允许开仓、A/C 09:20 竞价单冻结后 M 一分钱也分不到）。
"""
from __future__ import annotations

import unittest

from src import portfolio_ace_m as PM

class MBudgetTests(unittest.TestCase):
    def test_frozen_ace_auction_money_is_not_reserved_twice(self) -> None:
        # 方案甲允许开仓：A/C 09:20 竞价单按涨停价冻结了 85%，可用资金只剩 15%
        args = dict(total_asset=100_000, available_cash=15_000, ace_active_today=True, ace_value=0.0,
                    ace_unfilled_target=82_500, cash_buffer=1_000)
        self.assertEqual(PM.m_budget(**args)["amount"], 0.0)                      # 旧算法：M 分不到钱
        fixed = PM.m_budget(**args, ace_frozen_pending=85_000)
        self.assertEqual(fixed["amount"], 14_000)                                  # 可用 15% 扣掉缓冲
        self.assertEqual(fixed["by_total_cap"], 17_000)                            # 总仓位上限照旧给 ACE 留足 82.5%

    def test_nothing_changes_when_ace_has_no_pending_order(self) -> None:
        args = dict(total_asset=68_127, available_cash=68_127, ace_active_today=True, ace_value=0.0,
                    ace_unfilled_target=13_625.49, cash_buffer=1_000)
        self.assertEqual(PM.m_budget(**args), PM.m_budget(**args, ace_frozen_pending=0.0))


if __name__ == "__main__":
    unittest.main()
