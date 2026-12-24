"""组合状态机按 A > C 生成每日互斥计划（E 2026-12-18 删除；E 旧持仓只按原计划退出，由14:55平仓流程执行）。

只读取上一交易日冻结的计划，旧仓实际清空前不衔接开仓（停牌锁住、过了计划卖出日的旧仓除外，见 src/suspended_holding.py）。
M 和 L 分别由独立执行路径处理，所有新委托仍需通过 LiveOrderGateway 风控。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pandas as pd
from pandas.errors import EmptyDataError

from src.equity_curve_stop import LiveGateCheck, live_gate
from src.live_order_gateway import LiveOrderGateway
from src.portfolio_ace_m import (
    AC_LEGS,
    first_leg_to_open,
    C_RISK_LIMIT_PCT,
    GATE_BLOCKED,
    GATE_REDUCED,
    ace_base_target_pct,
    ace_gate_mode,
    is_l_position,
    is_m_position,
)
from src.strategy_identity import (
    normalize_strategy_leg,
    normalize_strategy_record,
)
from src.suspended_holding import DailySuspensions, slot_released
from src.utils.config import get_project_root, load_json_config, mkdir_p
from src.utils.time_utils import today_beijing


def load_position_records(path: Path) -> list[dict]:
    """与守护进程一致，首次尚无账本可按空仓，已有账本损坏不得当成空仓。

    2026-12-18 删除 E 时从 src/e_signal_inputs.py 原样搬来。
    """
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("positions.json 必须是持仓记录列表")
    return [normalize_strategy_record(row) for row in rows]


@dataclass(frozen=True)
class CombinedLiveDecision:
    action: str
    strategy_leg: str
    ts_code: str = ""
    name: str = ""
    side: str = ""
    quantity: int = 0
    reason: str = ""
    source: str = ""


class CombinedLiveEngine:
    """仅负责 A/C 顺序和阻断，不直接提交真实委托。"""

    def __init__(self, config_path: str | Path = "config/config.json") -> None:
        self.project_root = get_project_root()
        self.config_path = config_path
        self.config = load_json_config(config_path)
        self.gateway = LiveOrderGateway(config_path)
        self.positions_path = self.project_root / "data" / "processed" / "positions.json"
        self.output_dir = self.project_root / "reports" / "live_trade" / "combined"
        mkdir_p(self.output_dir)

    def equity_curve_stop_check(self, today: str) -> LiveGateCheck:
        """方案甲停手门禁；判定定义只在 src.equity_curve_stop，这里不做任何二次计算。

        2026-12-10 起再叠加收盘数据核对（src.close_data_check，配置 close_data_check.enabled 打开才生效）：
        上一交易日的涨停池、日线没和Tushare核对通过，按判定无效处理，A/C今日都不开新仓。
        """
        from src.close_data_check import live_open_gate

        return live_open_gate(self.config, self.project_root, today, live_gate(self.config, self.project_root, today))

    def is_b_new_entry_enabled(self) -> bool:
        """读取退役标记；当前配置必须返回False，阻断全部B新增买入。"""
        strategy_path = self.project_root / "config" / "strategy_config.json"
        try:
            strategy_config = load_json_config(strategy_path)
        except Exception:
            return False
        b_config = strategy_config.get("paper_ab_filtered_strategy", {}).get("b_strategy", {})
        return bool(b_config.get("enabled", False)) and not bool(
            b_config.get("new_entries_disabled", False)
        )

    def is_b_strategy_removed(self) -> bool:
        """B彻底删除后，组合计划不得再接收B的买单或卖单。"""
        strategy_path = self.project_root / "config" / "strategy_config.json"
        try:
            strategy_config = load_json_config(strategy_path)
        except Exception:
            return True
        b_config = strategy_config.get("paper_ab_filtered_strategy", {}).get("b_strategy", {})
        return bool(b_config.get("removed", False)) or bool(b_config.get("manual_exit_only", False))

    def is_manual_exit_only_position(self, position: dict[str, Any]) -> bool:
        if bool(position.get("manual_exit_only", False)) or bool(position.get("auto_exit_disabled", False)):
            return True
        return str(position.get("strategy_leg", "")).upper() == "B" and self.is_b_strategy_removed()

    def active_strategy_mode(self) -> int:
        profile = self.config.get("active_strategy_profile", {})
        try:
            return int(profile.get("mode", 1))
        except (TypeError, ValueError):
            return 1

    def active_strategy_name(self) -> str:
        profile = self.config.get("active_strategy_profile", {})
        modes = profile.get("available_modes", {})
        return str(modes.get(str(self.active_strategy_mode()), profile.get("mode_name", "A_C")))

    def load_positions(self) -> list[dict[str, Any]]:
        return load_position_records(self.positions_path)

    def load_latest_abc_orders(self) -> tuple[Path | None, pd.DataFrame]:
        try:
            path, orders = self.gateway.load_planned_orders("latest")
        except RuntimeError:
            return None, pd.DataFrame()
        except EmptyDataError:
            return None, pd.DataFrame()
        if not orders.empty and {"strategy_leg", "side"}.issubset(orders.columns):
            is_b = orders["strategy_leg"].astype(str).str.upper().eq("B")
            if self.is_b_strategy_removed():
                orders = orders[~is_b].copy()
            elif not self.is_b_new_entry_enabled():
                disabled_b_buy = is_b & orders["side"].astype(str).str.upper().eq("BUY")
                orders = orders[~disabled_b_buy].copy()
        return path, orders

    @staticmethod
    def is_open_position(position: dict[str, Any]) -> bool:
        return str(position.get("status", "open")).lower() in {"open", "sell_pending"}

    @staticmethod
    def as_int(value: Any, default: int = 0) -> int:
        try:
            if value in {None, ""}:
                return default
            return int(float(value))
        except (TypeError, ValueError):
            return default

    def build_abc_buy_decisions(self, orders: pd.DataFrame, source: str) -> list[CombinedLiveDecision]:
        if orders.empty or not {"side", "strategy_leg"}.issubset(orders.columns):
            return []
        rows = orders[
            orders["side"].astype(str).str.upper().eq("BUY")
            & orders["strategy_leg"].astype(str).str.strip().str.upper().isin(AC_LEGS)
        ].copy()
        if rows.empty:
            return []
        qty = rows.apply(
            lambda row: self.as_int(row.get("round_lot_shares", row.get("estimated_shares", 0))),
            axis=1,
        )
        ref_price = pd.to_numeric(rows.get("reference_price", 0.0), errors="coerce").fillna(0.0)
        rows = rows[(qty > 0) & (ref_price > 0)].copy()
        decisions = []
        for _, row in rows.iterrows():
            decisions.append(
                CombinedLiveDecision(
                    action="ALLOW_ABC_BUY_PREVIEW",
                    strategy_leg=str(row.get("strategy_leg", "")),
                    ts_code=str(row.get("ts_code", "")),
                    name=str(row.get("name", "")),
                    side="BUY",
                    quantity=self.as_int(row.get("round_lot_shares", row.get("estimated_shares", 0))),
                    reason="无旧仓占用，允许进入A/C买入预览；真实下单仍需LiveOrderGateway二次校验。",
                    source=source,
                )
            )
        return decisions

    @staticmethod
    def _open_static_leg(
        leg_decisions: list[CombinedLiveDecision],
        leg_orders: pd.DataFrame,
        decisions: list[CombinedLiveDecision],
        planned_orders: list[dict[str, Any]],
    ) -> bool:
        """A/C：有正式计划就开仓，写入决策和计划单（从 build_mode1_plan 的 ①A ②C 搬来）。"""
        if not leg_decisions:
            return False
        decisions.extend(leg_decisions)
        planned_orders.extend(leg_orders.to_dict("records"))
        return True

    @staticmethod
    def _mode1_tables(state_rows, planned_orders, decisions):
        """汇总成状态、决策、计划单三张表。"""
        decision_df = pd.DataFrame([decision.__dict__ for decision in decisions])
        state_df = pd.DataFrame(state_rows)
        planned_orders_df = pd.DataFrame(planned_orders)
        return state_df, decision_df, planned_orders_df

    def _mode1_open_decisions(
        self, today, open_positions, decisions, ace_mode, due_selling_codes,
        planned_orders, abc_orders, abc_path, stop_gate,
    ):
        """旧仓未清或判定失效时阻断新买，空仓按 A>C 只开一条腿。"""
        opened_leg: str | None = None
        if open_positions:
            decisions.append(CombinedLiveDecision(
                action="BLOCK_ABC_BUY", strategy_leg="A+C",
                reason="存在尚未实际清空的旧策略仓，取消衔接开仓；券商确认清仓前不允许新买入。",
                source="positions.json",
            ))
        elif ace_mode == GATE_BLOCKED:
            # ── 方案甲判定缺失/过期/版本不符（fail-closed）──
            # （2026-11-12 起，判定有效且明确停手时走下方正常分支，按20%目标仓位开仓。）
            decisions.append(CombinedLiveDecision(
                action="BLOCK_ABC_BUY",
                strategy_leg="A+C",
                reason=stop_gate.reason,
                source=stop_gate.source,
            ))

        else:
            abc_decisions = self.build_abc_buy_decisions(abc_orders, str(abc_path or ""))
            # T+0限制：过滤今日集合竞价已卖出的标的（同日不可再买入）
            if due_selling_codes:
                abc_decisions = [d for d in abc_decisions if d.ts_code not in due_selling_codes]
                abc_orders_buy = abc_orders[
                    ~abc_orders["ts_code"].astype(str).isin(due_selling_codes)
                ] if not abc_orders.empty else abc_orders
            else:
                abc_orders_buy = abc_orders

            # ── A 与 C 拆开：保留A→C补位依赖 ───────────────────────────────
            # 收盘流水线分别落地A/C候选用于审计，但正式计划仍保留A优先、
            # A无候选才由C补位。即使兼容文件意外同时带有A/C，本段也只会
            # 选择一条腿，不会重复占用资金。
            # 只导出当前腿的计划，不能将旧文件中其他策略的委托误当成 A。
            a_decisions = [d for d in abc_decisions if normalize_strategy_leg(d.strategy_leg) == "A"]
            c_decisions = [d for d in abc_decisions if normalize_strategy_leg(d.strategy_leg) == "C"]
            if abc_decisions:
                leg_names = abc_orders_buy["strategy_leg"].astype(str).str.strip().str.upper()
                a_orders_buy = abc_orders_buy[leg_names.eq("A")]
                c_orders_buy = abc_orders_buy[leg_names.eq("C")]
            else:
                a_orders_buy = c_orders_buy = abc_orders_buy.iloc[0:0]

            from src.candidate_risk import candidate_reason

            # 只审已按 A>C 选出的原计划。排除后不改选未经过同一计划核验的另一腿。
            selected = a_orders_buy if a_decisions else c_orders_buy
            if a_decisions or c_decisions:
                for _, row in selected.iterrows():
                    reason = candidate_reason(row["strategy_leg"], row["ts_code"], row.get("signal_date"), today)
                    if reason:
                        decisions.append(CombinedLiveDecision(
                            action="BLOCK_ABC_BUY", strategy_leg=row["strategy_leg"], ts_code=row["ts_code"],
                            reason=reason, source=str(abc_path or "")))
                        return None

            c_limited = False
            if not a_decisions and c_decisions and self.config.get("c_risk_enabled", self.config.get("trade_mode") == "live") is not False:
                from src.c_risk import c_risk_detail

                if len(c_orders_buy) != 1 or len(c_decisions) != 1:
                    decision, reason = "UNKNOWN", "C候选计划不唯一"
                else:
                    row = c_orders_buy.iloc[0].to_dict()
                    row["strategy_leg"] = "C"
                    decision, reason = c_risk_detail(row, today, self.config, self.project_root)
                if decision not in ("LIMIT", "NORMAL"):
                    # 多张 C 买单冲突时保留每个受阻代码，确保 L/M 无法绕过同票排除。
                    for code in dict.fromkeys(d.ts_code for d in c_decisions):
                        decisions.append(CombinedLiveDecision(
                            action="BLOCK_ABC_BUY", strategy_leg="C", ts_code=code,
                            reason="C候选风控：" + reason, source=str(abc_path or "")))
                    return None
                if decision == "LIMIT":
                    c_limited = True
                    # 计划单仅为种子。执行端独立核对凭据，不依赖 CSV 中可过期的风险标签。
                    c_decisions[0] = replace(
                        c_decisions[0], reason=f"C候选风控限仓，目标和硬顶均不超过{C_RISK_LIMIT_PCT:.0%}。{reason}")

            # 各腿按固定腿序 A>C 依次尝试（腿序唯一出处 src.portfolio_ace_m.ACE_LEG_PRIORITY，影子账回放同用）：
            # 第一条有正式计划的腿开仓，后面的腿不再取信号。A无正式计划时C补位。
            opened_leg = first_leg_to_open({
                "A": lambda: self._open_static_leg(a_decisions, a_orders_buy, decisions, planned_orders),
                "C": lambda: self._open_static_leg(c_decisions, c_orders_buy, decisions, planned_orders),
            })

            # ── 统一写各腿的结论/阻断决策 ────────────────────────────────────
            if opened_leg is None:
                decisions.append(CombinedLiveDecision(
                    action="NO_ABC_BUY", strategy_leg="A+C",
                    reason="今日没有A/C买入计划。",
                    source=str(abc_path or ""),
                ))
            if opened_leg is not None and ace_mode == GATE_REDUCED:
                decisions.append(CombinedLiveDecision(
                    action="ACE_REDUCED_POSITION", strategy_leg=opened_leg,
                    reason=(
                        f"方案甲停手期，C 风险限仓不超过{C_RISK_LIMIT_PCT:.0%}，原目标更低时按原目标。"
                        if c_limited else
                        f"方案甲停手期（均线与三笔确认）：{opened_leg}按停手期目标仓位"
                        f"{self._ace_target_pct:.1%}开仓（2026-11-12 ACE+M规则）。"
                    ),
                    source=stop_gate.source,
                ))
        return opened_leg

    def build_mode1_plan(self, today: str) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
        positions = self.load_positions()
        # M、L 独立执行，其他历史持仓仍占用 ACE 额度，按已记录的到期日处理。
        all_open_positions = [p for p in positions if self.is_open_position(p)]
        open_m_positions = [p for p in all_open_positions if is_m_position(p)]
        ace_positions = [p for p in all_open_positions if not is_m_position(p) and not is_l_position(p)]
        # 停牌锁住、过了计划卖出日还没卖掉的旧仓不再占名额（2026-12-25）；仍留在下面的到期集合里，每天照常卖、同票不买。
        suspended = DailySuspensions(self.project_root / "data" / "raw")
        open_positions = [p for p in ace_positions if not slot_released(p, today, suspended)]
        # 今日到期集合只用于生成退出计划和T+0同票保护，绝不能再从开仓占用中排除。
        # 新口径（2026-08-03）：旧仓实际清空前一律不买新仓，取消尾盘旧仓与早盘新仓并存。
        # 到期卖出（含 E 等退役腿的旧仓）由 daemon check_and_close_positions 按持仓执行，不需要额外计划单行。
        due_positions = [
            p for p in ace_positions
            if not self.is_manual_exit_only_position(p)
            and (
                str(p.get("planned_exit_date", "99991231")) <= today
                or str(p.get("status", "")).lower() == "sell_pending"
            )
        ]
        # 今日到期卖出的标的代码（T+0限制：当日不可再买入同一标的）
        due_selling_codes: set[str] = {str(p.get("ts_code", "")) for p in due_positions}
        abc_path, abc_orders = self.load_latest_abc_orders()
        # ABC 计划单日期校验：
        # load_latest_abc_orders 只按文件时间取最新，若某晚收盘流水线失败，
        # 第二天会读到前一天的计划——只执行 planned_order_date==today 的行，陈旧计划一律丢弃。
        if not abc_orders.empty and "planned_order_date" in abc_orders.columns:
            date_ok = abc_orders["planned_order_date"].astype(str).str.strip() == str(today)
            stale = abc_orders[~date_ok]
            if not stale.empty:
                import logging as _logging
                for _, srow in stale.iterrows():
                    _logging.getLogger(__name__).warning(
                        "ABC计划单 %s %s planned_order_date=%s ≠ today=%s，视为陈旧计划跳过。",
                        srow.get("ts_code", ""), srow.get("name", ""),
                        srow.get("planned_order_date", ""), today,
                    )
            abc_orders = abc_orders[date_ok].copy()

        decisions: list[CombinedLiveDecision] = []
        planned_orders: list[dict[str, Any]] = []
        state_rows: list[dict[str, Any]] = [
            {
                "today": today,
                "active_strategy_mode": self.active_strategy_mode(),
                "active_strategy_name": self.active_strategy_name(),
                "open_position_count": len(ace_positions),
                "open_m_position_count": len(open_m_positions),
                "abc_planned_orders_path": str(abc_path or ""),
                "abc_planned_order_count": int(len(abc_orders)) if not abc_orders.empty else 0,
            }
        ]

        stop_gate = self.equity_curve_stop_check(today)
        # FULL=正常 70%；REDUCED=方案甲停手期，ACE 仍按 A>C 开仓但目标仓位 20%；
        # BLOCKED=判定缺失/过期等 fail-closed，不开新仓（与原规则相同）。
        ace_mode = ace_gate_mode(stop_gate)
        self._ace_target_pct = ace_base_target_pct(ace_mode)
        state_rows[0]["ace_gate_mode"] = ace_mode
        state_rows[0]["ace_mode_target_pct"] = self._ace_target_pct
        self._mode1_open_decisions(
            today, open_positions, decisions, ace_mode, due_selling_codes,
            planned_orders, abc_orders, abc_path, stop_gate,
        )
        return self._mode1_tables(state_rows, planned_orders, decisions)

    def build_plan(self) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
        today = today_beijing().strftime("%Y%m%d")
        return self.build_mode1_plan(today)

    def write_plan(self) -> dict[str, Path]:
        today = today_beijing().strftime("%Y%m%d")
        state, decisions, planned_orders = self.build_plan()
        state_path = self.output_dir / f"combined_state_{today}.csv"
        decisions_path = self.output_dir / f"combined_decisions_{today}.csv"
        orders_path = self.output_dir / f"combined_planned_orders_{today}.csv"
        md_path = self.output_dir / f"combined_plan_{today}.md"
        state.to_csv(state_path, index=False, encoding="utf-8-sig")
        decisions.to_csv(decisions_path, index=False, encoding="utf-8-sig")
        planned_orders.to_csv(orders_path, index=False, encoding="utf-8-sig")
        self.write_markdown(md_path, state, decisions, planned_orders)

        return {"state": state_path, "decisions": decisions_path, "planned_orders": orders_path, "markdown": md_path}

    @staticmethod
    def write_markdown(path: Path, state: pd.DataFrame, decisions: pd.DataFrame, planned_orders: pd.DataFrame) -> None:
        active_mode = "1"
        active_name = "A_C"
        if not state.empty:
            active_mode = str(state.iloc[0].get("active_strategy_mode", "1"))
            active_name = str(state.iloc[0].get("active_strategy_name", "A_C"))
        title = "A/C 互斥组合实盘计划"

        content = f"""# {title}

本报告只做组合状态机判断，不提交真实委托。

当前总策略模式：{active_mode}（{active_name}）

## 状态

{state.to_markdown(index=False)}

## 决策

{decisions.to_markdown(index=False) if not decisions.empty else "无决策。"}

## 组合计划单

{planned_orders.to_markdown(index=False) if not planned_orders.empty else "无组合计划单。"}

## 执行原则

- ACE实际目标及单票硬顶按当日方案甲状态、M/L持仓占用和账户资金规则核定；ACE旧策略仓未实际清空前取消衔接开仓（停牌锁住、过了计划卖出日的除外）。
- 按 A > C 读取上一交易日的收盘计划，均无计划时不新开 ACE 仓（E 2026-12-18 删除）。
- 真实下单仍必须经过 LiveOrderGateway 的交易时间、涨跌停、持仓、资金和重复委托校验。
"""
        path.write_text(content, encoding="utf-8")
