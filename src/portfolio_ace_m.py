from __future__ import annotations

"""ACE + M 组合的资金规则唯一来源（2026-11-12 用户确认上线版本）。

与研究回测（~/A_System_复核/2026-11-11_M大法研究/scripts/m14_verify.py）逐条一致：

ACE（A > C，选股与退出不变；E 2026-12-18 用户确认删除：没有预测性，判为过拟合）
- 方案甲允许开仓：目标仓位 70%（2026-12-25 单票封顶，原 82.5%）；
- 方案甲停手（判定文件有效且明确停手）：目标仓位 20%，照常执行 A > C 计划；
- 判定缺失、过期、版本不符等 fail-closed 情形：不开新仓（与原来相同）；
- 任何时候 ACE 目标不超过 99.5% − M 当前持仓占比；单票硬顶 = 目标 + 2.5 个百分点，且不超过 70%（同受 99.5% 约束）。

M（20cm 强势涨停接力）
- ACE 当日无交易（无计划或被阻断）且无持仓：M 用总资产 70%（2026-12-25 单票封顶，原 82.5%）；
- ACE 持仓或当日开仓：M 只用闲置资金，最多 17.5%；
- ACE + M 合计不超过 99.5%；M 不设停手；同一时间最多 1 只；不买 ACE 持有/计划买入的股票。

ACE + M + L 新框架（2026-11-26 用户确认落地，配置 portfolio_framework="ace_m_l" 时生效；默认 "ace_m" 即上面的现行规则）
- A 与 L 同日不同票且均有有效计划，方案甲正常时 A 39.8%、L 59.7%（L 自身停手时 25%），先给 L 留额度；
- 无旧仓且双方正常，同日 C/L 按固定基准最近三笔亏损平方和分六四，M/L 同日 M 限 44.775%；
- 其余 ACE 70%，停手期 20%，不超过 99.5% − M − L 当前持仓；
- L：ACE 停手期 60%，ACE 正常期 25%；L 自身停手时统一按 25%；不超过 99.5% − ACE − M；
- M：只在 ACE 当日无计划且无持仓时开仓，min(70%, 99.5% − L 持仓)；ACE 持仓或当日开仓时不开；
- 同日顺序 ACE → L → M；
- 连亏降仓：最近连续 2 笔已平仓交易都亏损时，当天所有新开仓仓位 ×0.3，直到出现 1 笔盈利。
研究依据与规则全文见 docs/strategy_l.md。

单票封顶 70% 与停牌锁住的票不占名额（2026-12-25 用户确认，防停牌、财务造假、高管被抓这类单票黑天鹅）
- 任何一只股票的开仓目标、硬顶都不超过总资产 70%；原来低于 70% 的各档（停手 20%、A 缩量 30%、C 次级风险 10%、
  同日分仓、L 60%/25%）不变。买入后涨价使占比超过 70% 属正常，不减仓；
- 买入后停过牌、过了计划卖出日还没卖掉的票，从下一个交易日起不再占本策略“同时只持一只”的名额，也不挡 M；
  它的市值照旧计入合计 99.5%，同一只股票不再买入，每个交易日照常尝试卖出（判断只写在 src/suspended_holding.py）；
- 影子账、停手判定和 C/L 固定基准账本仍按 82.5%、旧仓占名额计算，不随本次改动变化。
"""

import math
from datetime import date
from typing import Any, Callable, Mapping, Sequence

# ── 策略腿（2026-11-15 起唯一出处，其它模块引用这里的名字，不再自己写字母组合）──────────────
# 固定腿序 A>C（AGENTS.md 第二十五节）：实盘组合状态机按它依次尝试开仓，影子账、停手判定和认证回放按它裁决。
# 2026-12-18 用户确认删除 E（研究判定没有预测性、过拟合），影子账和停手判定也不再含 E。
ACE_LEG_PRIORITY = ("A", "C")
ACE_LEGS = ACE_LEG_PRIORITY                                               # ACE 家族
ACE_STATIC_LEGS = ACE_LEG_PRIORITY                                        # 收盘后冻结计划的腿
AC_LEGS = ACE_STATIC_LEGS                                                 # 收盘流水线⑥出计划、共用“ABC开仓”动作
# 已退役的腿：不再开仓、不进新统计；只保留旧持仓、旧委托的核对、恢复和按原计划退出（D 2026-12-15 移除，E 2026-12-18 删除）。
EXIT_ONLY_LEGS = ("D", "E")
M_LEG = "M"
L_LEG = "L"
CL_LEGS = ("C", L_LEG)
ALL_LEGS = ACE_LEG_PRIORITY + (M_LEG, L_LEG)                              # 系统会开仓的全部策略腿（L 只在新框架下开仓）
REPORT_LEGS = ACE_STATIC_LEGS + (M_LEG,)                                  # 日报、对账、警告按腿列出的顺序（现行框架）
REPORT_LEGS_WITH_L = ACE_STATIC_LEGS + (M_LEG, L_LEG)                     # 新框架下按腿列出的顺序
REMARK_LEG_MATCH_ORDER = ("E", "D", "A", "C")   # 仅用于识别历史委托备注，不授权新开仓

SINGLE_STOCK_CAP_PCT = 0.70           # 单票封顶：任何一只股票的开仓目标和硬顶都不超过总资产的这个比例（2026-12-25）
REFERENCE_POSITION_PCT = 0.825        # 影子账、停手判定与 C/L 固定基准账本的仓位口径；不是实盘仓位，不随单票封顶变化
REFERENCE_HARD_CAP_PCT = 0.85         # 同上，影子账的单票硬顶
ACE_FULL_TARGET_PCT = SINGLE_STOCK_CAP_PCT
ACE_REDUCED_TARGET_PCT = 0.20
A_TURNOVER_LIMIT_PCT = 0.30          # A 相对缩量时只压低本票目标和硬顶，原分仓预留不动
C_RISK_LIMIT_PCT = 0.10               # C 次级风险仅收紧已分配目标、硬顶，不转给同日 L
ACE_HARD_MARGIN_PCT = 0.025
ACE_FULL_HARD_CAP_PCT = SINGLE_STOCK_CAP_PCT   # 方案甲允许时目标已等于单票封顶，硬顶不再上浮 2.5 个百分点
ACE_MIN_ACCEPT_RATIO = 0.80 / 0.825     # 最低验收线 = 本次目标 × 这个比例（原 80% 验收线 / 82.5% 目标）
TOTAL_POSITION_CAP_PCT = 0.995

M_PCT_WHEN_ACE_IDLE = SINGLE_STOCK_CAP_PCT
M_PCT_BESIDE_ACE = 0.175

# ── ACE + M + L 新框架（2026-11-26）───────────────────────────────────────────────
FRAMEWORK_ACE_M = "ace_m"
FRAMEWORK_ACE_M_L = "ace_m_l"
FRAMEWORKS = (FRAMEWORK_ACE_M, FRAMEWORK_ACE_M_L)
L_PCT_WHEN_ACE_HALTED = 0.60          # 方案甲停手期（ACE 只用 20%）L 用 60%
L_PCT_WHEN_ACE_NORMAL = 0.25          # 未触发 A/L 同日分仓的正常期
AL_A_TARGET_PCT = TOTAL_POSITION_CAP_PCT * 0.40
AL_L_TARGET_PCT = TOTAL_POSITION_CAP_PCT * 0.60
CL_HISTORY = 3
# 删除 E 会改变历史占资路径，不能沿用含 E 的 C/L 基准交易。
CL_REFERENCE_VERSION = "ac3_al60_l25_pre_clml_v2"
CL_HIGH_PCT = TOTAL_POSITION_CAP_PCT * 0.60
CL_LOW_PCT = TOTAL_POSITION_CAP_PCT * 0.40
ML_M_TARGET_PCT = TOTAL_POSITION_CAP_PCT * 0.45
L_SELF_STOP_TARGET_PCT = 0.25        # L 自身停手的独立目标，连亏缩放前
# 兼容历史计划的 l_scale 字段，仅表示相对 60% 基数的比例。定仓直接使用目标仓位。
L_SELF_STOP_SCALE = L_SELF_STOP_TARGET_PCT / L_PCT_WHEN_ACE_HALTED
M_PCT_BESIDE_ACE_L_FRAMEWORK = 0.0    # 新框架：ACE 持仓或当日开仓时 M 不开
LOSS_STREAK_TRIGGER = 2               # 连亏降仓：最近连续 2 笔已平仓交易都亏损
LOSS_STREAK_MULTIPLIER = 0.3          # 当天所有新开仓仓位 ×0.3，直到出现 1 笔盈利

GATE_FULL = "FULL"
GATE_REDUCED = "REDUCED"
GATE_BLOCKED = "BLOCKED"


def first_leg_to_open(openers: Mapping[str, Callable[[], bool]]) -> str | None:
    """按固定腿序 A>C 依次调用各腿的开仓函数（返回是否开仓），返回第一条开成的腿；之后的腿不再调用。

    没有给出开仓函数的腿跳过。
    """
    for leg in ACE_LEG_PRIORITY:
        opener = openers.get(leg)
        if opener is not None and opener():
            return leg
    return None


def normalize_leg(value: Any) -> str:
    return str(value or "").strip().upper()


def is_m_leg(value: Any) -> bool:
    return normalize_leg(value) == M_LEG


def is_m_position(position: Mapping[str, Any]) -> bool:
    return is_m_leg(position.get("strategy_leg", ""))


def is_l_leg(value: Any) -> bool:
    return normalize_leg(value) == L_LEG


def is_l_position(position: Mapping[str, Any]) -> bool:
    return is_l_leg(position.get("strategy_leg", ""))


def fund_family(leg: Any) -> str:
    """策略腿所属资金族：M、L 各自一族，其余（A/C 及退役的 E、D 等历史腿）都是 ACE。三族资金分开定仓（L 只在新框架下开仓）。"""

    if is_m_leg(leg):
        return M_LEG
    if is_l_leg(leg):
        return L_LEG
    return "ACE"


def position_in_family(position: Mapping[str, Any], family: str | None) -> bool:
    """family=None 全部；"ACE" 只看 A/C 及历史腿（含退役的 E、D）；"M" 只看 M；"L" 只看 L。"""

    if family is None:
        return True
    fam = str(family).upper()
    if fam == M_LEG:
        return is_m_position(position)
    if fam == L_LEG:
        return is_l_position(position)
    if fam == "ACE":
        return not is_m_position(position) and not is_l_position(position)
    raise ValueError("unknown position family: %s" % family)


def portfolio_framework(config: Mapping[str, Any] | None) -> str:
    """读取组合框架开关；缺省、空或未知值一律按现行 ACE+M（fail-safe：不会意外打开新框架）。"""

    value = str(((config or {}).get("portfolio_framework") or FRAMEWORK_ACE_M)).strip().lower()
    return value if value in FRAMEWORKS else FRAMEWORK_ACE_M


def report_legs(framework: str) -> tuple[str, ...]:
    return REPORT_LEGS_WITH_L if framework == FRAMEWORK_ACE_M_L else REPORT_LEGS


def loss_streak_multiplier(closed_returns_oldest_first: Any) -> float:
    """连亏降仓：最近连续 LOSS_STREAK_TRIGGER 笔已平仓交易都亏损（收益≤0）时返回 0.3，否则 1.0。"""

    values = [float(x) for x in list(closed_returns_oldest_first or [])]
    if len(values) < LOSS_STREAK_TRIGGER:
        return 1.0
    return LOSS_STREAK_MULTIPLIER if all(v <= 0 for v in values[-LOSS_STREAK_TRIGGER:]) else 1.0


def al_joint_plan(*, ace_leg: str, ace_code: str, l_code: str) -> bool:
    """只对同日两份可执行计划判定。调用方先排除旧仓、失效信号，不能用是否成交决定分仓。"""
    return normalize_leg(ace_leg) == "A" and _distinct_codes(ace_code, l_code)


def cl_joint_plan(*, ace_leg: str, ace_code: str, l_code: str) -> bool:
    return normalize_leg(ace_leg) == "C" and _distinct_codes(ace_code, l_code)


def _distinct_codes(ace_code: str, l_code: str) -> bool:
    a = normalize_leg(ace_code).split(".")[0]
    l = normalize_leg(l_code).split(".")[0]
    return (a != l
            and all(len(code) == 6 and code.isdigit() for code in (a, l)))


def _valid_date(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 8 or not value.isdecimal():
        return False
    try:
        date(int(value[:4]), int(value[4:6]), int(value[6:]))
    except ValueError:
        return False
    return True


def ml_joint_plan(*, ace_mode: str, l_self_allowed: bool, m_signal_date: str, l_signal_date: str,
                  l_code: str, m_codes: Sequence[str], has_old_position: bool) -> bool:
    """只看有效计划，不以开盘涨停、成交结果或收口时的余额决定是否联开。"""
    day = str(m_signal_date or "")
    return (ace_mode == GATE_FULL and l_self_allowed is True and not has_old_position
            and _valid_date(day) and day == str(l_signal_date)
            and any(_distinct_codes(code, l_code) for code in m_codes))


def cl_preference(c_returns: Sequence[float], l_returns: Sequence[float]) -> str:
    """以各自在旧基准组合中最近三笔已结算交易的净收益率计算。正收益不抵消亏损。"""
    def score(values):
        losses = []
        for value in values[-CL_HISTORY:]:
            if type(value) not in (int, float) or not math.isfinite(value) or value < -1.0:
                raise ValueError("C/L 基准账本净收益无效")
            losses.append(min(0.0, value) ** 2)
        return math.fsum(losses)

    c_score, l_score = score(c_returns), score(l_returns)
    if min(len(c_returns), len(l_returns)) < CL_HISTORY or c_score == l_score:
        return ""
    return "C" if c_score < l_score else "L"


def cl_preference_from_plan(plan: Mapping[str, Any], signal_date: str, buy_date: str) -> str:
    """验证附在 L 计划内的基准交易。缺失或损坏不能解释为有效平手。"""
    ref = plan.get("cl_reference")
    if (not isinstance(ref, dict) or ref.get("version") != CL_REFERENCE_VERSION
            or not _valid_date(signal_date) or not _valid_date(buy_date)
            or signal_date >= buy_date
            or any(row.get("signal_date") != signal_date or row.get("planned_buy_date") != buy_date
                   for row in (ref, plan))):
        raise ValueError("C/L 固定基准缺失、日期或版本不符")

    def returns(leg):
        rows = ref.get(leg)
        count = ref.get(leg + "_count")
        if (type(count) is not int or count < 0 or not isinstance(rows, list)
                or len(rows) != min(count, CL_HISTORY)):
            raise ValueError("C/L 固定基准逐笔记录不完整")
        previous = ""
        results = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("C/L 基准逐笔格式错误")
            entry, exit_day = row.get("action_date"), row.get("exit_date")
            if (not all(_valid_date(d) for d in (entry, exit_day))
                    or not previous < entry < exit_day <= signal_date):
                raise ValueError("C/L 基准交易日期错误或尚未平仓")
            previous = exit_day
            results.append(row.get("ret"))
        return results

    preference = cl_preference(returns("C"), returns("L"))
    if ref.get("preference") != preference:
        raise ValueError("C/L 方向与固定基准逐笔重算不符")
    return preference


def _cl_pct(preference: str, leg: str, mode: str, allowed: bool, al_joint: bool) -> float:
    if preference not in ("", "C", "L") or (preference and al_joint):
        raise ValueError("C/L 分仓方向或联开组合无效")
    if preference and mode == GATE_FULL and allowed is True:
        return CL_HIGH_PCT if preference == leg else CL_LOW_PCT
    return 0.0


def l_target_pct(*, ace_mode: str, l_self_allowed: bool, streak_mult: float = 1.0,
                 al_joint: bool = False, cl_preference: str = "") -> float:
    """L 自身停手时基础目标为总资产的 25%，再乘组合连亏倍数。

    L 正常时沿用原分仓。仅方案甲明确停手才按 60%，判定无效时仍按 25%。
    """

    cl_pct = _cl_pct(cl_preference, "L", ace_mode, l_self_allowed, al_joint)
    if cl_pct:
        base = cl_pct
    elif not l_self_allowed:
        base = L_SELF_STOP_TARGET_PCT
    elif al_joint and ace_mode == GATE_FULL:
        base = AL_L_TARGET_PCT
    elif ace_mode == GATE_REDUCED:
        base = L_PCT_WHEN_ACE_HALTED
    else:
        base = L_PCT_WHEN_ACE_NORMAL
    return base * float(streak_mult)


def l_budget(
    *,
    total_asset: float,
    available_cash: float,
    target_pct: float,
    ace_value: float,
    m_value: float,
    ace_unfilled_target: float,
    cash_buffer: float,
    ace_frozen_pending: float = 0.0,
) -> dict[str, float]:
    """L 本次可用金额（元）：min(目标比例, 99.5% − ACE − M − ACE 未成交目标, 现金 − 缓冲 − ACE 未冻结的预留)。"""

    ta = max(float(total_asset or 0.0), 0.0)
    by_pct = ta * max(float(target_pct or 0.0), 0.0)
    reserve = max(float(ace_unfilled_target or 0.0), 0.0)
    by_total_cap = ta * TOTAL_POSITION_CAP_PCT - max(float(ace_value or 0.0), 0.0) - max(float(m_value or 0.0), 0.0) - reserve
    cash_reserve = max(reserve - max(float(ace_frozen_pending or 0.0), 0.0), 0.0)
    by_cash = float(available_cash or 0.0) - max(float(cash_buffer or 0.0), 0.0) - cash_reserve
    amount = max(0.0, min(by_pct, by_total_cap, by_cash))
    return {"pct": target_pct, "by_pct": by_pct, "by_total_cap": by_total_cap, "by_cash": by_cash, "amount": amount}


def ace_gate_mode(gate_check: Any) -> str:
    """把方案甲 live_gate 结果映射为 ACE 执行模式。"""

    if bool(getattr(gate_check, "allowed", False)):
        return GATE_FULL
    if bool(getattr(gate_check, "halt_valid", False)):
        return GATE_REDUCED
    return GATE_BLOCKED


def ace_base_target_pct(mode: str) -> float:
    if mode == GATE_FULL:
        return ACE_FULL_TARGET_PCT
    if mode == GATE_REDUCED:
        return ACE_REDUCED_TARGET_PCT
    return 0.0


def a_turnover_budget(target: float, hard: float, equity: float) -> tuple[float, float]:
    """原预算计算完成后才封顶，不重新分配、不重复乘连亏系数。"""
    cap = equity * A_TURNOVER_LIMIT_PCT
    return min(target, cap), min(hard, cap)


def ace_limits(mode: str, total_asset: float, m_value: float, *, l_value: float = 0.0,
               streak_mult: float = 1.0, al_joint: bool = False,
               l_self_allowed: bool = False, cl_preference: str = "",
               c_risk_limited: bool = False, reference: bool = False) -> dict[str, float]:
    """返回 ACE 本次开仓的目标/硬顶/验收比例（相对总资产）与对应金额。

    m_value：M 当前持仓（本系统 M 仓）的市值，加上停牌锁住、不占名额的旧仓；ACE 不得挤占这些已用资金。
    reference：只给 C/L 固定基准账本用，方案甲正常期按原 82.5% 口径，不受单票封顶影响。
    l_value / streak_mult：新框架下 L 当前持仓市值与连亏降仓倍数；现行框架恒为 0 / 1.0（结果与原来逐位相同）。
    """

    # 仅甲正常时改分配。L 自停也不能把空出的额度重新给 A。旧 M 已占用时先留 L。
    cl_pct = _cl_pct(cl_preference, "C", mode, l_self_allowed, al_joint)
    split = (al_joint and mode == GATE_FULL) or bool(cl_pct)
    normal = REFERENCE_POSITION_PCT if reference and mode == GATE_FULL else ace_base_target_pct(mode)
    base = (cl_pct or (AL_A_TARGET_PCT if split else normal)) * float(streak_mult)
    ta = max(float(total_asset or 0.0), 0.0)
    m_pct = (max(float(m_value or 0.0), 0.0) + max(float(l_value or 0.0), 0.0)) / ta if ta > 0 else 0.0
    room = max(0.0, TOTAL_POSITION_CAP_PCT - m_pct)
    hard_room = room
    if (al_joint or cl_pct) and ta > 0:
        # 当日 L 已成交部分与预留取大，避免开盘补仓恢复时重复扣款。
        reserve = l_target_pct(ace_mode=mode, l_self_allowed=l_self_allowed,
                               streak_mult=streak_mult, al_joint=al_joint, cl_preference=cl_preference)
        hard_room = max(0.0, TOTAL_POSITION_CAP_PCT - max(0.0, float(m_value or 0.0)) / ta
                        - max(reserve, float(l_value or 0.0) / ta))
        if split:
            room = hard_room
    target_pct = min(base, room)
    # 甲停手时仍先留 A 的 20% 目标，只收紧可能挤占 L 预算的浮动额度。
    ceiling = max(SINGLE_STOCK_CAP_PCT, base)   # base 只有固定基准账本会高于单票封顶
    hard_pct = min(base + ACE_HARD_MARGIN_PCT, ceiling, max(target_pct, hard_room)) if base > 0 else 0.0
    # 分仓、停手与连亏先按原规则计算。C 风险上限只能减仓，不能把小仓位提高到上限。
    uncapped_target = ta * target_pct
    if c_risk_limited:
        target_pct = min(target_pct, C_RISK_LIMIT_PCT)
        hard_pct = min(hard_pct, C_RISK_LIMIT_PCT)
    min_pct = target_pct * ACE_MIN_ACCEPT_RATIO
    result = {
        "mode_target_pct": base,
        "m_pct": m_pct,
        "target_pct": target_pct,
        "hard_pct": hard_pct,
        "min_pct": min_pct,
        "target_amount": ta * target_pct,
        "hard_amount": ta * hard_pct,
        "min_amount": ta * min_pct,
    }
    if c_risk_limited:
        result["uncapped_target_amount"] = uncapped_target
    return result


def m_position_pct(ace_active_today: bool, framework: str = FRAMEWORK_ACE_M) -> float:
    beside = M_PCT_BESIDE_ACE_L_FRAMEWORK if framework == FRAMEWORK_ACE_M_L else M_PCT_BESIDE_ACE
    return beside if ace_active_today else M_PCT_WHEN_ACE_IDLE


def m_budget(
    *,
    total_asset: float,
    available_cash: float,
    ace_active_today: bool,
    ace_value: float,
    ace_unfilled_target: float,
    cash_buffer: float,
    ace_frozen_pending: float = 0.0,
    framework: str = FRAMEWORK_ACE_M,
    l_value: float = 0.0,
    l_unfilled_target: float = 0.0,
    l_frozen_pending: float = 0.0,
    streak_mult: float = 1.0,
    ml_joint: bool = False,
) -> dict[str, float]:
    """M 本次可用金额（元）。

    total_asset：09:20 开仓前总资产快照（与 ACE 同一基数）；
    ace_value：ACE 当前持仓市值；ace_unfilled_target：ACE 今日目标尚未成交的金额（给 ACE 预留）；
    ace_frozen_pending：ACE 今日已挂、还没成交的买单冻结的钱（2026-11-18）。这部分已经从可用资金里扣掉了，
    按现金算 M 能用多少时不再给 ACE 重复预留；总仓位上限照旧按 ACE 整个目标预留。
    新框架（同日顺序 ACE→L→M）：l_value=L 持仓市值，l_unfilled_target=L 今日目标尚未成交的金额，
    l_frozen_pending=L 今日已挂未成交买单冻结的钱；比例 = min(本次基础上限, 99.5% − L 已用) × 连亏降仓倍数。正常联开基础上限按 ML_M_TARGET_PCT。
    现行框架这些参数恒为 0 / 1.0，结果与原来逐位相同。
    """

    ta = max(float(total_asset or 0.0), 0.0)
    l_reserve = max(float(l_unfilled_target or 0.0), 0.0)
    l_used = max(float(l_value or 0.0), 0.0) + l_reserve
    if framework == FRAMEWORK_ACE_M_L:
        room = max(0.0, TOTAL_POSITION_CAP_PCT - (l_used / ta if ta > 0 else 0.0))
        limit = m_position_pct(ace_active_today, framework)
        if ml_joint:
            limit = min(limit, ML_M_TARGET_PCT)
        pct = min(limit, room) * float(streak_mult)
    else:
        pct = m_position_pct(ace_active_today, framework) * float(streak_mult)
    by_pct = ta * pct
    reserve = max(float(ace_unfilled_target or 0.0), 0.0)
    by_total_cap = ta * TOTAL_POSITION_CAP_PCT - max(float(ace_value or 0.0), 0.0) - l_used - reserve
    cash_reserve = (max(reserve - max(float(ace_frozen_pending or 0.0), 0.0), 0.0)
                    + max(l_reserve - max(float(l_frozen_pending or 0.0), 0.0), 0.0))
    by_cash = float(available_cash or 0.0) - max(float(cash_buffer or 0.0), 0.0) - cash_reserve
    amount = max(0.0, min(by_pct, by_total_cap, by_cash))
    return {"pct": pct, "by_pct": by_pct, "by_total_cap": by_total_cap, "by_cash": by_cash, "amount": amount}
