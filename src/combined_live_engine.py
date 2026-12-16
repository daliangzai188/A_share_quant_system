"""组合状态机按 A > C > E 生成每日互斥计划。

只读取上一交易日冻结的计划，旧仓实际清空前不衔接开仓。
M 和 L 分别由独立执行路径处理，所有新委托仍需通过 LiveOrderGateway 风控。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pandas as pd
from pandas.errors import EmptyDataError

from src.e_signal_inputs import e_position_block_reason, load_position_records
from src.equity_curve_stop import LiveGateCheck, live_gate
from src.live_order_gateway import LiveOrderGateway
from src.portfolio_ace_m import (
    AC_LEGS,
    first_leg_to_open,
    ACE_FULL_TARGET_PCT,
    C_RISK_LIMIT_PCT,
    GATE_BLOCKED,
    GATE_REDUCED,
    ace_base_target_pct,
    ace_gate_mode,
    is_l_position,
    is_m_position,
)
from src.rolling_signal_store import SIGNAL_READY, latest_signal_for_buy_date, signal_by_signal_date, signal_run_by_signal_date
from src.strategy_identity import (
    ACTIVE_E_VARIANT,
    STRATEGY_E_LEG,
    normalize_strategy_leg,
    normalize_strategy_record,
)
from src.utils.config import get_project_root, load_json_config, mkdir_p
from src.utils.time_utils import today_beijing

_E_POSITION_PCT = ACE_FULL_TARGET_PCT
_E_LOT_SIZE = 100


def round_lot_shares_below_amount(amount: float, price: float, lot_size: int = _E_LOT_SIZE) -> int:
    if amount <= 0 or price <= 0:
        return 0
    max_qty = int((amount - 0.01) / price)
    if lot_size > 0:
        max_qty -= max_qty % lot_size
    return max(max_qty, 0)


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
    """仅负责 A/C/E 顺序和阻断，不直接提交真实委托。"""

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
        上一交易日的涨停池、日线没和Tushare核对通过，按判定无效处理，A/C/E今日都不开新仓。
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
        return str(modes.get(str(self.active_strategy_mode()), profile.get("mode_name", "A_C_E")))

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
    def is_e_position(position: dict[str, Any]) -> bool:
        return normalize_strategy_leg(position.get("strategy_leg")) == STRATEGY_E_LEG

    @staticmethod
    def as_int(value: Any, default: int = 0) -> int:
        try:
            if value in {None, ""}:
                return default
            return int(float(value))
        except (TypeError, ValueError):
            return default

    def _confirmed_e_signal(self, signal):
        """同日重算撤销后不能从历史兼容文件复活旧计划。无运行账本的历史记录仍可读。"""
        run = signal_run_by_signal_date(
            self.project_root / "reports" / "strategy_e" / "e_signal_runs_recent.json",
            str(signal.get("signal_date", "")),
        )
        if run and (run.get("status") != SIGNAL_READY
                    or (run.get("ts_code") and run["ts_code"] != signal.get("ts_code"))):
            return None
        return normalize_strategy_record(signal)

    def load_yesterday_e_signal(self, today: str) -> dict[str, Any] | None:
        """找 today 之前最近的 E 信号，且其 planned_buy_date == today。"""
        signal_dirs = (
            (self.project_root / "reports" / "strategy_e", "e_signals_recent.json", "e_signal_????????.json"),
            (self.project_root / "reports" / "strategy_e2", "e2_signals_recent.json", "e2_signal_????????.json"),
        )
        for signal_dir, rolling_name, _pattern in signal_dirs:
            rolling = latest_signal_for_buy_date(signal_dir / rolling_name, today)
            if rolling is not None:
                return self._confirmed_e_signal(rolling)
        files = [
            path
            for signal_dir, _rolling_name, pattern in signal_dirs
            for path in signal_dir.glob(pattern)
        ]
        files.sort()
        for f in reversed(files):
            date_part = f.stem.replace("e_signal_", "").replace("e2_signal_", "")
            if date_part >= today:
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if str(data.get("planned_buy_date", "")) == today:
                    data.setdefault("signal_date", date_part)
                    return self._confirmed_e_signal(data)
            except Exception:
                continue
        return None

    def load_today_e_signal(self, today: str) -> dict[str, Any] | None:
        """加载今日收盘流水线已生成的 E 信号（signal_date == today），用于盘中状态展示。"""
        paths = (
            self.project_root / "reports" / "strategy_e" / "e_signals_recent.json",
            self.project_root / "reports" / "strategy_e2" / "e2_signals_recent.json",
        )
        for path in paths:
            rolling = signal_by_signal_date(path, today)
            if rolling is not None:
                return self._confirmed_e_signal(rolling)
        return None

    def compute_e_preview(self, today: str) -> dict[str, Any]:
        """盘中实时预判 E 信号，用当前可用数据尽量多给信息。

        返回 dict 含 keys:
          data_date, segment_states, neutral_segs,
          has_scored_data, has_candidate,
          ts_code, name, circ_mv, fill_probability, limit_close (有候选时)
          reason (无候选时说明原因)
        """
        result: dict[str, Any] = {"data_date": today}
        try:
            from src.e_signal_inputs import (
                compute_segment_retreat_states,
                load_e_candidates,
                SCORED_PATH,
            )
            # ── 1. 板块状态（只需 raw/limit_list/*.csv，盘中即可用）─────────────
            segment_states = compute_segment_retreat_states(today)
            neutral_segs = [s for s, st in segment_states.items() if st == "neutral"]
            result["segment_states"] = segment_states
            result["neutral_segs"] = neutral_segs

            if not segment_states:
                result["reason"] = f"raw/limit_list/{today}.csv 尚未采集，板块状态未知"
                return result
            # 此处的板块状态只用于盘中预览。正式E neutral必须由统一R1特征链计算，
            # 不能再用旧“连续自然交易日”算法提前阻断，否则实盘会与回测漂移。

            # ── 2. 候选（需要 limit_up_fill_scored.csv 含今日记录）────────────
            has_scored = False
            if SCORED_PATH.exists():
                try:
                    tmp = pd.read_csv(SCORED_PATH, usecols=["trade_date"], nrows=500)
                    has_scored = tmp["trade_date"].astype(str).str.replace(r"\.0$", "", regex=True).eq(today).any()
                except Exception:
                    pass  # 可以忽略：只用于盘中E预览显示，读不了按没有打分数据
            result["has_scored_data"] = has_scored

            if not has_scored:
                result["reason"] = (
                    f"板块状态已判定：neutral板块={neutral_segs}，E前提满足。"
                    f"候选股待15:10收盘流水线⑦步采集scored数据后确定。"
                )
                return result

            candidates = load_e_candidates(today)
            if candidates.empty:
                result["has_candidate"] = False
                result["reason"] = (
                    "统一R1每日第一名未通过neutral/成交可靠性/"
                    "13:30~14:30入场门禁；当日不回补第二名。"
                )
                return result

            top = candidates.iloc[0]
            result["has_candidate"] = True
            result["candidate_count"] = len(candidates)
            result["ts_code"] = str(top.get("ts_code", ""))
            result["name"] = str(top.get("name", ""))
            result["circ_mv"] = float(top.get("circ_mv", 0) or 0)
            result["fill_probability"] = float(top.get("fill_probability", 0) or 0)
            result["limit_close"] = float(top.get("limit_close", 0) or 0)
            result["r1_scenario_rank"] = int(top.get("scenario_rank", 0) or 0)
            result["exit_rule"] = str(top.get("exit_rule", ""))
        except Exception as exc:
            result["reason"] = f"预判异常：{exc}"
        return result

    def build_e_buy_order(self, signal: dict[str, Any], today: str) -> dict[str, Any]:
        signal = normalize_strategy_record(signal, default_e_variant=ACTIVE_E_VARIANT)
        limit_close = float(signal.get("limit_close", 0.0))
        initial_equity = float(self.config.get("position", {}).get("initial_cash", 500_000.0))
        planned_amount = initial_equity * float(getattr(self, "_ace_target_pct", _E_POSITION_PCT) or _E_POSITION_PCT)
        if str(self.config.get("trade_mode", "")).lower() == "live":
            # 0=不限额（82.5%目标仓位接管），>0=单笔限额。
            max_single_order_amount = float(
                self.config.get("live_trade", {}).get("max_single_order_amount", 0) or 0
            )
            if max_single_order_amount > 0:
                planned_amount = min(planned_amount, max_single_order_amount)
        round_lot = round_lot_shares_below_amount(planned_amount, limit_close)
        estimated_shares = round_lot
        planned_amount = round_lot * limit_close
        planned_position_pct = planned_amount / initial_equity if initial_equity > 0 else _E_POSITION_PCT
        return {
            "paper_order_id": f"E-BUY-{today}-{signal.get('ts_code','')}",
            "signal_date": signal.get("signal_date", ""),
            "strategy_leg": STRATEGY_E_LEG,
            "strategy_family": STRATEGY_E_LEG,
            "strategy_variant": ACTIVE_E_VARIANT,
            "planned_order_date": today,
            "side": "BUY",
            "ts_code": str(signal.get("ts_code", "")),
            "name": str(signal.get("name", "")),
            "planned_action": "PLAN_BUY_T1_OPEN",
            "order_status": "PLAN_ONLY",
            "planned_position_pct": planned_position_pct,
            "planned_equity": initial_equity,
            "planned_amount_by_equity": planned_amount,
            "reference_price": limit_close,
            "estimated_shares": estimated_shares,
            "round_lot_shares": round_lot,
            "risk_flags": "",
            "live_order_enabled": True,
            # R1规则允许T+2或T+3退出。exit_offset相对信号日，买入发生在T+1，
            # 因此持仓登记使用exit_offset-1；信号缺字段时沿用T+2旧安全默认值。
            "exit_n_days": max(int(signal.get("exit_offset", 2) or 2) - 1, 1),
        }

    def build_e_sell_order(self, position: dict[str, Any], today: str) -> dict[str, Any]:
        shares = self.as_int(position.get("shares", 0))
        return {
            "paper_order_id": f"E-SELL-{today}-{position.get('ts_code','')}",
            "signal_date": str(position.get("signal_date", "")),
            "strategy_leg": "E",
            "planned_order_date": today,
            "side": "SELL",
            "ts_code": str(position.get("ts_code", "")),
            "name": str(position.get("name", "")),
            "planned_action": "PLAN_SELL_T2_CLOSE",
            "order_status": "PLAN_ONLY",
            "planned_position_pct": 0.0,
            "planned_equity": 0.0,
            "planned_amount_by_equity": 0.0,
            "reference_price": float(position.get("buy_price", 0.0)),
            "estimated_shares": shares,
            "round_lot_shares": shares,
            "risk_flags": "E_SELL_T2_CLOSE",
            "live_order_enabled": True,
        }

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

    def _open_e_leg(
        self,
        today: str,
        positions: list[dict[str, Any]],
        decisions: list[CombinedLiveDecision],
        planned_orders: list[dict[str, Any]],
    ) -> bool:
        """E正式计划仍须按次日持仓重查，禁止与未平仓标的重合。"""
        yesterday_signal = self.load_yesterday_e_signal(today)
        buy_code = str((yesterday_signal or {}).get("ts_code", ""))
        blocker = e_position_block_reason(positions, self.config, buy_code)
        if blocker:
            decisions.append(CombinedLiveDecision(
                action="BLOCK_E_BUY", strategy_leg="E", ts_code=buy_code,
                reason=blocker, source="positions.json",
            ))
            return False
        if not yesterday_signal:
            return False
        e_order = self.build_e_buy_order(yesterday_signal, today)
        if not (e_order and e_order.get("round_lot_shares", 0) > 0):
            return False
        planned_orders.append(e_order)
        decisions.append(CombinedLiveDecision(
            action="ALLOW_E_BUY",
            strategy_leg="E",
            ts_code=str(yesterday_signal.get("ts_code", "")),  # type: ignore[union-attr]
            name=str(yesterday_signal.get("name", "")),  # type: ignore[union-attr]
            side="BUY",
            quantity=e_order.get("round_lot_shares", 0),
            reason=(
                f"E昨日信号今日开仓：{yesterday_signal.get('ts_code')} "  # type: ignore[union-attr]
                f"{yesterday_signal.get('name')}，"  # type: ignore[union-attr]
                f"T+1开盘买入{e_order.get('round_lot_shares', 0)}股，"
                f"计划金额约{float(e_order.get('planned_amount_by_equity', 0.0)):.0f}元，"
                f"按R1信号在T+{int(yesterday_signal.get('exit_offset', 2) or 2)}收盘卖出。"  # type: ignore[union-attr]
            ),
            source=str(self.project_root / "reports" / "strategy_e"),
        ))
        return True

    def _mode1_e_status_and_tables(
        self, today, state_rows, planned_orders, open_positions, decisions, ace_mode, stop_gate, opened_leg, positions,
    ):
        """写E盘中状态播报，汇总成状态、决策、计划单三张表（从 build_mode1_plan 拆出，语句原样）。"""
        # ── E 盘中状态显示（摘要用） ─────────────────────────────────────────
        has_e_buy = any(d.action == "ALLOW_E_BUY" for d in decisions)
        has_e_sell = any(d.action == "PLAN_SELL_E" for d in decisions)
        has_abc_buy = any(d.action == "ALLOW_ABC_BUY_PREVIEW" for d in decisions)
        e_blocker = next((d.reason for d in decisions if d.action == "BLOCK_E_BUY"), "")
        if any(d.action == "BLOCK_ABC_BUY" and d.strategy_leg == "C" for d in decisions):
            e_blocker = "C正式候选受风控阻断，E不递补。"
        if has_e_sell:
            e_status_action = "PLAN_SELL_E_TODAY"
            e_status_reason = f"E持仓今日到期，收盘前平仓（14:53 job_afternoon 执行）。"
        elif has_e_buy:
            e_status_action = "ALLOW_E_BUY_TODAY"
            e_status_reason = "E今日T+1开仓，已加入组合计划单。"
        elif open_positions:
            e_status_action = "BLOCK_E"
            e_status_reason = f"账户有 {len(open_positions)} 个未平仓头寸，E 不触发。"
        elif ace_mode == GATE_BLOCKED:
            e_status_action = "BLOCK_E"
            e_status_reason = f"方案甲停手门禁：{stop_gate.reason}"
        elif has_abc_buy:
            e_status_action = "BLOCK_E"
            e_status_reason = (
                "今日 C 已按A>C>E腿序生成开仓计划，E不触发（资金冲突）。"
                if opened_leg == "C"
                else "今日 A 已生成买入计划，E 不触发（资金冲突）。"
            )
        elif e_blocker:
            e_status_action = "BLOCK_E"
            e_status_reason = e_blocker
        else:
            e_status_action = "ALLOW_E_SIGNAL"
            today_signal = self.load_today_e_signal(today)
            preview = {} if today_signal else self.compute_e_preview(today)
            blocker = e_position_block_reason(positions, self.config, (today_signal or preview).get("ts_code", ""))
            if blocker:
                e_status_action = "BLOCK_E"
                e_status_reason = blocker
            elif today_signal:
                ts = today_signal.get("ts_code", "")
                nm = today_signal.get("name", "")
                buy_dt = today_signal.get("planned_buy_date", "")
                lc = float(today_signal.get("limit_close", 0) or 0)
                fp = float(today_signal.get("fill_probability", 0) or 0)
                circ = float(today_signal.get("circ_mv", 0) or 0)
                e_status_reason = (
                    f"今日已扫描到E候选：{ts} {nm}，"
                    f"计划买入日={buy_dt}，"
                    f"涨停参考价={lc:.2f}元，"
                    f"流通市值={circ/10000:.1f}亿，"
                    f"成交概率={fp:.1%}。"
                    f"（明日09:20组合状态机将生成ALLOW_E_BUY开仓计划）"
                )
            else:
                neutral_segs = preview.get("neutral_segs", [])
                if preview.get("has_candidate"):
                    ts = preview["ts_code"]
                    nm = preview["name"]
                    circ = preview["circ_mv"]
                    fp = preview["fill_probability"]
                    lc = preview["limit_close"]
                    e_status_reason = (
                        f"E预判可触发：候选 {ts} {nm}，"
                        f"流通市值={circ/10000:.1f}亿，成交概率={fp:.1%}，参考价={lc:.2f}元，"
                        f"neutral板块={neutral_segs}。"
                        f"（15:10流水线⑦步生成正式信号文件和明日买入计划）"
                    )
                elif neutral_segs and not preview.get("has_scored_data", True):
                    e_status_reason = (
                        f"板块状态已判定：neutral板块={neutral_segs}，E前提满足。"
                        f"候选股待15:10流水线⑦步采集scored数据后确定。"
                    )
                elif preview.get("has_candidate") is False:
                    e_status_reason = preview.get("reason", "E今日不触发。")
                else:
                    e_status_reason = preview.get(
                        "reason",
                        "今日raw数据尚未采集，等待15:10收盘流水线⑦步自动扫描。"
                    )
        decisions.append(CombinedLiveDecision(
            action=e_status_action,
            strategy_leg="E_STATUS",
            reason=e_status_reason,
            source="combined_state_machine",
        ))

        decision_df = pd.DataFrame([decision.__dict__ for decision in decisions])
        state_df = pd.DataFrame(state_rows)
        planned_orders_df = pd.DataFrame(planned_orders)
        return state_df, decision_df, planned_orders_df

    def _mode1_open_decisions(
        self, today, open_positions, decisions, ace_mode, due_selling_codes,
        planned_orders, abc_orders, abc_path, stop_gate, positions,
    ):
        """旧仓未清或判定失效时阻断新买，空仓按 A>C>E 只开一条腿。"""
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
            for action, leg in (
                ("BLOCK_ABC_BUY", "A+C"),
                ("BLOCK_E_BUY", "E"),
            ):
                decisions.append(CombinedLiveDecision(
                    action=action,
                    strategy_leg=leg,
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

            # ── A 与 C 拆开：保留A→C补位依赖，并把C提升到E之前 ───────────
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
                    # 与回放相同，C 排除后不使用旧 E 信号递补，也不在状态表显示可以开 E。
                    decisions.append(CombinedLiveDecision(
                        action="BLOCK_E_BUY", strategy_leg="E", reason="C候选风控未通过，E不递补。",
                        source="combined_state_machine"))
                    return None
                if decision == "LIMIT":
                    c_limited = True
                    # 计划单仅为种子。执行端独立核对凭据，不依赖 CSV 中可过期的风险标签。
                    c_decisions[0] = replace(
                        c_decisions[0], reason=f"C候选风控限仓，目标和硬顶均不超过{C_RISK_LIMIT_PCT:.0%}。{reason}")

            # 各腿按固定腿序 A>C>E 依次尝试（腿序唯一出处 src.portfolio_ace_m.ACE_LEG_PRIORITY，影子账回放同用）：
            # 第一条有正式计划的腿开仓，后面的腿不再取信号。A无正式计划时C补位，A/C都没有时才读E信号；
            opened_leg = first_leg_to_open({
                "A": lambda: self._open_static_leg(a_decisions, a_orders_buy, decisions, planned_orders),
                "C": lambda: self._open_static_leg(c_decisions, c_orders_buy, decisions, planned_orders),
                "E": lambda: self._open_e_leg(today, positions, decisions, planned_orders),
            })

            # ── 统一写各腿的结论/阻断决策 ────────────────────────────────────
            if opened_leg == "E":
                decisions.append(CombinedLiveDecision(
                    action="NO_ABC_BUY", strategy_leg="A+C",
                    reason="今日A/C均无买入计划，E补位开仓。",
                    source=str(abc_path or ""),
                ))
            elif opened_leg is None:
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
        open_positions = [p for p in all_open_positions if not is_m_position(p) and not is_l_position(p)]
        open_e_positions = [p for p in open_positions if self.is_e_position(p)]
        due_e_positions = [
            p for p in open_e_positions
            if str(p.get("planned_exit_date", "99991231")) <= today
            or str(p.get("status", "")).lower() == "sell_pending"
        ]
        # 今日到期集合只用于生成退出计划和T+0同票保护，绝不能再从开仓占用中排除。
        # 新口径（2026-08-03）：旧仓实际清空前一律不买新仓，取消尾盘旧仓与早盘新仓并存。
        # ABC 到期卖出仍由 daemon check_and_close_positions 执行，不需要额外计划单行。
        due_positions = [
            p for p in open_positions
            if not self.is_manual_exit_only_position(p)
            and (
                str(p.get("planned_exit_date", "99991231")) <= today
                or str(p.get("status", "")).lower() == "sell_pending"
            )
        ]
        # 今日到期卖出的标的代码（T+0限制：当日不可再买入同一标的）
        due_selling_codes: set[str] = {str(p.get("ts_code", "")) for p in due_positions}
        abc_path, abc_orders = self.load_latest_abc_orders()
        # ABC 计划单日期校验（E planned_buy_date==today 的同款保护）：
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
                "open_position_count": len(open_positions),
                "open_m_position_count": len(open_m_positions),
                "open_e_position_count": len(open_e_positions),
                "due_e_count": len(due_e_positions),
                "abc_planned_orders_path": str(abc_path or ""),
                "abc_planned_order_count": int(len(abc_orders)) if not abc_orders.empty else 0,
            }
        ]

        # ── E 到期卖出（R1可能T+2/T+3，以planned_exit_date为唯一依据） ───────
        for pos in due_e_positions:
            decisions.append(
                CombinedLiveDecision(
                    action="PLAN_SELL_E",
                    strategy_leg="E",
                    ts_code=str(pos.get("ts_code", "")),
                    name=str(pos.get("name", "")),
                    side="SELL",
                    quantity=self.as_int(pos.get("shares", 0)),
                    reason=(
                        f"E持仓到期平仓，planned_exit_date={pos.get('planned_exit_date','')}，"
                        f"今日={today}，按R1信号锁定的到期日收盘卖出。"
                    ),
                    source="positions.json",
                )
            )
            planned_orders.append(self.build_e_sell_order(pos, today))

        stop_gate = self.equity_curve_stop_check(today)
        # FULL=正常 82.5%；REDUCED=方案甲停手期，ACE 仍按 A>C>E 开仓但目标仓位 20%；
        # BLOCKED=判定缺失/过期等 fail-closed，不开新仓（与原规则相同）。
        ace_mode = ace_gate_mode(stop_gate)
        self._ace_target_pct = ace_base_target_pct(ace_mode)
        state_rows[0]["ace_gate_mode"] = ace_mode
        state_rows[0]["ace_mode_target_pct"] = self._ace_target_pct
        opened_leg = self._mode1_open_decisions(
            today, open_positions, decisions, ace_mode, due_selling_codes,
            planned_orders, abc_orders, abc_path, stop_gate, positions,
        )
        return self._mode1_e_status_and_tables(
            today, state_rows, planned_orders, open_positions, decisions, ace_mode, stop_gate, opened_leg, positions,
        )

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

        # 打印 E 状态
        print()
        print("─" * 60)
        print("  策略 E 状态（无前视单账户R1 · T+1买/T+2或T+3卖）")
        print("─" * 60)
        if not decisions.empty and "strategy_leg" in decisions.columns:
            # 当日买卖动作行（PLAN_SELL_E / ALLOW_E_BUY）
            e_act_rows = decisions[
                decisions["strategy_leg"].astype(str).eq("E")
                & decisions["action"].astype(str).isin({"PLAN_SELL_E", "ALLOW_E_BUY"})
            ]
            for _, row in e_act_rows.iterrows():
                action = str(row.get("action", ""))
                code = str(row.get("ts_code", ""))
                nm = str(row.get("name", ""))
                qty = row.get("quantity", 0)
                try:
                    qty_str = f"{int(float(qty))}股" if qty and str(qty) not in {"", "nan", "0"} else ""
                except Exception:
                    qty_str = ""
                if action == "PLAN_SELL_E":
                    print(f"  ⏳ 今日 T+2 平仓 → {code} {nm}  {qty_str}  14:53收盘前卖出")
                elif action == "ALLOW_E_BUY":
                    amount_text = ""
                    if not planned_orders.empty and "ts_code" in planned_orders.columns:
                        order_rows = planned_orders[
                            planned_orders["ts_code"].astype(str).eq(code)
                            & planned_orders["side"].astype(str).str.upper().eq("BUY")
                        ]
                        if not order_rows.empty:
                            amount = float(order_rows.iloc[0].get("planned_amount_by_equity", 0.0) or 0.0)
                            amount_text = f"  计划金额约{amount:.0f}元"
                    print(f"  ✅ 今日 T+1 开仓 → {code} {nm}  {qty_str}{amount_text}  开盘买入")

            # 汇总状态行
            e_status_rows = decisions[decisions["strategy_leg"].astype(str).eq("E_STATUS")]
            if not e_status_rows.empty:
                e = e_status_rows.iloc[0]
                action = str(e.get("action", ""))
                reason = str(e.get("reason", ""))
                if action == "ALLOW_E_SIGNAL":
                    today_sig = self.load_today_e_signal(today)
                    if today_sig:
                        code = today_sig.get("ts_code", "")
                        nm = today_sig.get("name", "")
                        buy_dt = today_sig.get("planned_buy_date", "")
                        lc = float(today_sig.get("limit_close", 0) or 0)
                        fp = float(today_sig.get("fill_probability", 0) or 0)
                        circ = float(today_sig.get("circ_mv", 0) or 0)
                        print(f"  ✔ 今日已扫描到E候选：{code} {nm}")
                        print(f"     计划买入日：{buy_dt}  涨停参考价：{lc:.2f}元")
                        print(f"     流通市值：{circ/10000:.1f}亿  成交概率：{fp:.1%}")
                        print(f"     → 明日09:20组合状态机自动生成开仓计划")
                    else:
                        preview = self.compute_e_preview(today)
                        neutral_segs = preview.get("neutral_segs", [])
                        if preview.get("has_candidate"):
                            print(f"  ✔ E预判可触发：{preview['ts_code']} {preview['name']}")
                            print(f"     neutral板块={neutral_segs}")
                            print(f"     流通市值={preview['circ_mv']/10000:.1f}亿  成交概率={preview['fill_probability']:.1%}  参考价={preview['limit_close']:.2f}元")
                            print(f"     → 15:10流水线⑦步生成正式信号文件和明日买入计划")
                        elif neutral_segs and not preview.get("has_scored_data", True):
                            print(f"  ✔ 板块状态已判定：neutral板块={neutral_segs}，E前提满足")
                            print(f"     → 候选股待15:10流水线⑦步采集scored数据后确定")
                        elif preview.get("has_candidate") is False:
                            print(f"  ✘ E今日不触发：{preview.get('reason', '')}")
                        else:
                            print(f"  ？ {preview.get('reason', 'raw数据尚未采集，等待15:10流水线')}")
                elif action in {"ALLOW_E_BUY_TODAY", "PLAN_SELL_E_TODAY"}:
                    print(f"  ✔ {reason}")
                elif action == "BLOCK_E":
                    print(f"  ✘ E不触发：{reason}")
                else:
                    print(f"  {action}：{reason}")
            elif e_act_rows.empty:
                print("  — E 无决策")
        print("─" * 60)

        return {"state": state_path, "decisions": decisions_path, "planned_orders": orders_path, "markdown": md_path}

    @staticmethod
    def write_markdown(path: Path, state: pd.DataFrame, decisions: pd.DataFrame, planned_orders: pd.DataFrame) -> None:
        active_mode = "1"
        active_name = "A_C_E"
        if not state.empty:
            active_mode = str(state.iloc[0].get("active_strategy_mode", "1"))
            active_name = str(state.iloc[0].get("active_strategy_name", "A_C_E"))
        title = "A/C/E 互斥组合实盘计划"
        status_leg = "E"
        status_title = "策略 E 状态"
        status_rows = (
            decisions[decisions["strategy_leg"] == status_leg]
            if not decisions.empty and "strategy_leg" in decisions.columns
            else pd.DataFrame()
        )
        strategy_status = ""
        if not status_rows.empty:
            status = status_rows.iloc[0]
            strategy_status = f"\n## {status_title}\n\n{status['reason']}\n"

        content = f"""# {title}

本报告只做组合状态机判断，不提交真实委托。

当前总策略模式：{active_mode}（{active_name}）

## 状态

{state.to_markdown(index=False)}

## 决策

{decisions.to_markdown(index=False) if not decisions.empty else "无决策。"}

## 组合计划单

{planned_orders.to_markdown(index=False) if not planned_orders.empty else "无组合计划单。"}
{strategy_status}
## 执行原则

- ACE实际目标及单票硬顶按当日方案甲状态、M/L持仓占用和账户资金规则核定；ACE旧策略仓未实际清空前取消衔接开仓。
- E 条件：40条R1规则的当日第一名并集 → neutral + 非ST + 成交可靠 → 流通市值最小1只；T+1按当日ACE目标及硬顶开仓，按命中规则在T+2或T+3到期日卖出。
- 按 A > C > E 读取上一交易日的收盘计划，均无计划时不新开 ACE 仓。
- 真实下单仍必须经过 LiveOrderGateway 的交易时间、涨跌停、持仓、资金和重复委托校验。
"""
        path.write_text(content, encoding="utf-8")
