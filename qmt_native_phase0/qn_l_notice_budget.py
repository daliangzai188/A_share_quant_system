# -*- coding: utf-8 -*-
"""Read-only L budget preview for the evening notification outside QMT."""
from __future__ import annotations

import csv
import io
import json
import math
import re

from qn_state_sink import read_committed_snapshot

C_REQ = 'data/processed/c_risk_request.json'
C_CHECK = 'data/state/close_data_check.json'
DECISION = 'data/state/equity_curve_stop_decision.json'
ACCOUNT = 'reports/execution_tracking/account_daily.csv'
TRADES = 'reports/execution_tracking/trade_completion_summary.csv'
POSITIONS = 'data/processed/positions.json'
DATE_LINE = re.compile(r'^┃ 信号日：(\d{8})；操作日：(\d{8})$')
ACE_BUY = re.compile(r'^┃ ★ 开仓计划：策略([ACE]) (\d{6}\.[A-Z]{2}) ')


def close_ace_plan(path, signal_date, buy_date):
    """识别当日正式计划与分仓版本。旧 QMT 没有本段的分仓标记，仍按原版预留。"""
    code, split = None, ''
    matching = final = False
    try:
        with path.open(encoding='utf-8', errors='replace') as handle:
            for line in handle:
                line = line.strip()
                match = DATE_LINE.fullmatch(line)
                if match:
                    matching = match.groups() == (signal_date, buy_date)
                    if matching:
                        code, split = None, ''
                    final = False
                elif matching and line.startswith('┃━━━━━━━━━━━━━━ 最终开仓计划 '):
                    final = True
                elif final and line.startswith('┃ 分仓规则：方案甲正常期，A、L同日异票开仓按L六A四'):
                    split = 'A'
                elif final and line.startswith('┃ 分仓规则：方案甲正常期，C、L同日异票开仓按近三笔亏损平方和分仓'):
                    split = 'C'
                elif final and line.startswith('┃ ★ '):
                    match = ACE_BUY.match(line)
                    if match:
                        code, split = match[2], split if match[1] == split else ''
                    elif line.startswith(('┃ ★ 明日A/C/E均无开仓计划', '┃ ★ 明日A/C均无开仓计划', '┃ ★ 不开新仓：')):
                        code = ''
                    matching = final = False
    except OSError:
        return None, ''
    return code, split if code else ''


def _streak(files, buy_date, config):
    from collections import defaultdict

    import pandas as pd
    from src.live_performance import completed_live_trades
    from src.portfolio_ace_m import ALL_LEGS, loss_streak_multiplier
    from src.strategy_identity import normalize_strategy_record

    raw = pd.read_csv(io.BytesIO(files[TRADES]), dtype=str, keep_default_na=False, encoding='utf-8-sig')
    if raw['trade_key'].duplicated().any() or raw.duplicated(['strategy_leg', 'ts_code', 'entry_date']).any():
        raise ValueError('duplicate trade keys')
    # 使用现有扣费净盈亏。连亏只看净收益正负，与执行按买入总成本作分母同号。
    trades, _ = completed_live_trades(raw, {**config.get('analysis', {}), 'active_legs': ALL_LEGS})
    by_trade = {(row.strategy_leg, row.ts_code, row.entry_date, row.exit_date): row.net_return
                for row in trades.itertuples()}
    positions = json.loads(files[POSITIONS])
    if not isinstance(positions, list):
        raise ValueError('invalid position ledger')
    groups = defaultdict(list)
    for raw_position in positions:
        p = normalize_strategy_record(raw_position)
        if p['strategy_leg'] in ALL_LEGS:
            groups[p['strategy_leg'], p['ts_code'], str(p['buy_date']).replace('-', '')].append(p)
    closed = []
    for (leg, code, entry), parts in groups.items():
        if any(p.get('status', '').lower() != 'closed' for p in parts):
            continue
        exit_day = max(str(p.get('sell_date') or '').replace('-', '')[:8] for p in parts)
        if exit_day and exit_day < buy_date:
            closed.append((exit_day, entry, {'L': 1, 'M': 2}.get(leg, 0), code, leg))
    # 若持仓已平但汇总还没反映最新成交，不拿更早的两笔推算连亏状态。
    recent = sorted(closed)[-2:]
    return loss_streak_multiplier([by_trade[leg, code, entry, exit_day] for exit_day, entry, _, code, leg in recent])


def _pct(number):
    return ('%.2f' % (number * 100)).rstrip('0').rstrip('.') + '%'


def c_review_for_preview(files, signal, buy_date, l_code, ace_code, split):
    """正式 C 核验完成前不用旧终端行估计 L，限仓差额仍不分给 L。"""
    req = json.loads(files.get(C_REQ, b'{}'))
    if not req or req.get('signal_date') != signal:
        return ace_code, split, ''
    state = json.loads(files.get(C_CHECK, b'{}')).get('days', {}).get(signal, {})
    decision = state.get('c_level')
    if (req.get('version') != 'C2' or req.get('planned_buy_date') != buy_date
            or state.get('c_notice') != req or decision not in ('BLOCK', 'LIMIT', 'NORMAL')):
        return None, '', 'C、L分仓待核验，C公告结果尚未确认，暂不预估金额。'
    if decision == 'BLOCK':
        if req['code'].split('.')[0] == l_code.split('.')[0]:
            return None, '', 'C公告风险排除同票，L不开仓、不递补。'
        return '', '', ''
    if not ace_code or ace_code != req['code']:
        return None, '', 'C、L分仓待核验，终端尚未确认本次C计划，暂不预估金额。'
    return ace_code, split, ''


def l_budget_text(plan, signal_date, *, config, state_dir, log_dir, held):
    """Show the applicable ratio and, with enough information, the close-based order budget."""
    from src import portfolio_ace_m as portfolio
    from src.equity_curve_stop import decision_matches_method, load_settings
    from src.portfolio_ace_m import (
        FRAMEWORK_ACE_M_L, GATE_FULL, GATE_REDUCED, ace_limits, l_budget, l_target_pct,
        portfolio_framework,
    )

    buy_date = str(plan['planned_buy_date'])
    if any(p.get('locked') for p in held or ()):
        return '预计开仓比例和金额待盘前核定（账户里有停牌锁住的旧仓，占用的资金要先扣）。'
    saved_at, files = read_committed_snapshot(state_dir / 'live', (DECISION, ACCOUNT, TRADES, POSITIONS, C_REQ, C_CHECK))
    close = signal_date + '1505'
    if not close <= re.sub(r'\D', '', saved_at)[:12] < buy_date + '0920':
        return '预计开仓比例和金额待盘前核定（收盘状态未核实）。'
    settings = load_settings(config, state_dir)
    allowed = True
    if settings.enabled:
        decision = json.loads(files[DECISION])
        allowed = decision.get('allowed')
        if (decision.get('signal_date') != signal_date or decision.get('action_date') != buy_date
                or not decision_matches_method(config, decision) or decision.get('ma_window') != settings.ma_window
                or decision.get('lag_trading_days') != settings.lag_trading_days
                or decision.get('diagnostic_dataset_reused') is True or not isinstance(allowed, bool)):
            return '预计开仓比例和金额待盘前核定（方案甲状态未核实）。'
        producer = decision.get('producer_identity')
        if config['equity_curve_stop'].get('require_producer_identity') and (
            not isinstance(producer, dict) or producer.get('signal_date') != signal_date
            or not producer.get('source_sha256') or not producer.get('raw_inventory_sha256')
        ):
            return '预计开仓比例和金额待盘前核定（方案甲判定来源未核实）。'
    gate = GATE_FULL if allowed else GATE_REDUCED
    own = plan.get('l_allowed')
    if not isinstance(own, bool):
        return '预计开仓比例和金额待盘前核定（L自身状态未核实）。'
    streak = _streak(files, buy_date, config)
    ace_code, split = close_ace_plan(log_dir / f'XtClient_FormulaOutput_{signal_date}.log', signal_date, buy_date)
    if config.get('c_risk_enabled'):
        ace_code, split, note = c_review_for_preview(files, signal_date, buy_date, plan['ts_code'], ace_code, split)
        if note:
            return note
    legs = {p['leg'] for p in held or ()}
    # 转发程序可能已加载旧资金模块，但刚从磁盘首次加载本文件。旧版只调用原参数。
    split_args = {}
    m_codes = {str(p['code']).split('.')[0] for p in held or () if p['leg'] == 'M'}
    split_enabled = (allowed and portfolio_framework(config) == FRAMEWORK_ACE_M_L
                     and (config.get('strategy_l') or {}).get('enabled', True))
    if (split == 'A' and split_enabled and held is not None and legs.issubset({'M'})
            and ace_code.split('.')[0] not in m_codes):
        joint_plan = getattr(portfolio, 'al_joint_plan', None)
        if joint_plan is None:
            return '预计开仓比例和金额待盘前核定（A、L分仓版本未同步）。'
        if joint_plan(ace_leg='A', ace_code=ace_code, l_code=plan['ts_code']):
            split_args = {'al_joint': True}
    if split == 'C' and split_enabled and own and not legs:
        from src.market_rules import is_st_name
        from src.strategy_l import L_VERSION

        if plan.get('l_version') != L_VERSION or is_st_name(plan.get('name')):
            return 'C、L分仓待核验，L计划版本或标的状态不符，暂不预估仓位和金额。'
        if held is None:
            return 'C、L分仓待核验，收盘持仓尚未确认，暂不预估仓位和金额。'
        joint_plan = getattr(portfolio, 'cl_joint_plan', None)
        preference_from_plan = getattr(portfolio, 'cl_preference_from_plan', None)
        if joint_plan is None or preference_from_plan is None:
            return 'C、L分仓待核验，分仓版本未同步，暂不预估仓位和金额。'
        if joint_plan(ace_leg='C', ace_code=ace_code, l_code=plan['ts_code']):
            try:
                preference = preference_from_plan(plan, signal_date, buy_date)
            except ValueError:
                return 'C、L分仓待核验，基准账本数据缺失或无效，暂不预估仓位和金额。'
            if preference:
                split_args = {'cl_preference': preference}
    target = l_target_pct(ace_mode=gate, l_self_allowed=own, streak_mult=streak, **split_args)
    phase = '方案甲正常期' if allowed else '方案甲停手期'
    shrink = '，连亏降仓×%.1f' % streak if streak < 1 else ''
    split_note = f'，{split}、L同日分仓' if split_args else ''
    head = f'本次目标仓位{_pct(target)}（{phase}{split_note}{shrink}）'
    if allowed and own and (ace_code is None or (split and held is None)):
        head = 'A/C计划或持仓未核实，以下按未分仓估算，以盘前核定为准。' + head
    rows = list(csv.DictReader(io.StringIO(files.get(ACCOUNT, b'').decode('utf-8-sig'))))
    daily = [row for row in rows if row['date'] == signal_date]
    if held is None or len(daily) != 1:
        return f'{head}。预估开仓金额待盘前核定（收盘账户或持仓快照未核实）。'
    row = daily[0]
    if not close <= re.sub(r'\D', '', row['recorded_at'])[:12] <= signal_date + '2359':
        return f'{head}。预估开仓金额待盘前核定（收盘账户快照未核实）。'
    total, cash, ace, m, l_value = (float(row[key]) for key in (
        'total_asset', 'available_cash', 'ace_market_value', 'm_market_value', 'l_market_value'))
    buffer = float(config.get('live_trade', {}).get('cash_buffer_amount', 1000))
    if (total <= 0 or cash > total or not all(math.isfinite(x) and x >= 0 for x in (total, cash, ace, m, l_value, buffer))
            or not legs.issubset(portfolio.ALL_LEGS)
            or l_value or bool(m) != ('M' in legs) or bool(ace) != bool(legs & set(portfolio.ACE_LEGS))):
        return f'{head}。预估开仓金额待盘前核定（收盘账户与持仓需核对）。'

    if ace_code and ace_code.split('.')[0] == str(plan['ts_code']).split('.')[0]:
        return f'{head}。按收盘计划与ACE同票，预计开仓0元，盘前复核。'
    args = dict(total_asset=total, available_cash=cash, target_pct=target, ace_value=ace, m_value=m,
                cash_buffer=buffer)
    if split_args:
        split_args['l_self_allowed'] = own
    # 收盘账户市值与未平仓记录已核对。仍持有 ACE 时次日不能新开 ACE，
    # 只扣旧仓市值，不因终端残留计划或计划未知重复预留。
    reserve = 0.0 if ace else ace_limits(gate, total, m, streak_mult=streak, **split_args)['target_amount']
    amount = l_budget(**args, ace_unfilled_target=reserve if ace_code else 0.0)['amount']
    if ace_code is None:
        after_reserve = l_budget(**args, ace_unfilled_target=reserve)['amount']
        if abs(amount - after_reserve) >= 0.01:
            return (f'{head}。若与ACE不同票，按收盘快照预估开仓{after_reserve / 10000:.2f}–{amount / 10000:.2f}万元'
                    '（取决于ACE资金预留，执行前重算）。')
    if amount <= 0:
        return f'{head}。按收盘快照预估可用预算0元，执行前复核。'
    condition = '若与ACE不同票，' if ace_code is None else ''
    return (f'{head}。{condition}预估开仓约{amount / 10000:.2f}万元，占收盘总资产{_pct(amount / total)}'
            f'（总资产{total / 10000:.2f}万元，执行前按现金、ACE预留和总仓位上限重算）。')
