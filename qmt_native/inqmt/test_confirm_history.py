# coding: utf-8
"""Run under the native Python runtime, with no QMT account or network."""
import json
import math


def checkpoint_cases(mod):
    dates = ['202611%02d' % k for k in range(1, 17)]
    nav = [1., 1.1, 1.1, 1.1, 1.1, 1.1, 1.1, .99, .99, .99, .99, .99, 1.12, 1.12, 1.12, 1.12]
    events = [(dates[i], dates[i+1]) for i in (1, 4, 7, 12)]
    old = dict(seed_until=dates[9], replay_start=dates[6], replay_cash=550., initial_cash=500.)
    start = mod.checkpoint(old, events)
    assert start['execution_prefix'] == events[:2]  # Breakeven is still a trade.
    def read(state, tail):
        restored = json.loads(json.dumps(state))
        return mod.combined_executions(restored, dates, nav, tail)
    first = read(start, events[2:])
    assert first == events and read(start, events[2:]) == first
    advanced = mod.checkpoint(dict(start, replay_start=dates[10], replay_cash=495.), first)
    assert read(advanced, events[3:]) == first
    assert read(advanced, [(dates[12], dates[14])])[-1] == (dates[12], dates[14])
    def reject(fn):
        try:
            fn()
        except ValueError:
            return
        raise AssertionError('bad confirmation state accepted')
    reject(lambda: read(old, events[2:]))
    # The old E-inclusive checkpoint is internally consistent. Its schema
    # must be rejected even when selected under the new directory name.
    legacy = dict(start, confirmation_schema='ace_confirmed_3_v1')
    legacy['confirmation_sha256'] = mod._digest(legacy)
    reject(lambda: read(legacy, events[2:]))
    reject(lambda: mod.checkpoint(legacy, events))
    reject(lambda: read(dict(start, execution_prefix=events[:1]), events[2:]))
    reject(lambda: read(advanced, events[2:]))
    reject(lambda: read(advanced, []))
    reject(lambda: read(start, [(dates[7], dates[8]), (dates[8], dates[9])]))
    reject(lambda: mod.checkpoint(dict(start, replay_start=dates[8]), events))
    reject(lambda: read(mod.checkpoint(dict(old, replay_cash=400.), events), events[2:]))


def reference(rows, trades, next_day, window, lag):
    """Independent chronological settlement using only closed trades on each morning."""
    index = {row[0]: i for i, row in enumerate(rows)}
    # A zero P&L trade remains in the rolling window.
    settlements = [(index[e], index[s], rows[index[s]][1] / (rows[index[s]-1][1] if index[s] else 1.))
                   for s, e in trades]
    count = 0
    allowed = True
    visible = [1.] * len(rows)
    prior = 1.
    for i, day in enumerate([x[0] for x in rows] + [next_day]):
        if count < len(trades) and settlements[count][0] < i:
            end, start, _ = settlements[count]
            prior = rows[start][1]
            visible[start:end+1] = [prior] * (end+1-start)
            count += 1
        if i < len(visible):
            visible[i] = prior
        slow = True
        j = i - lag
        if j >= window:
            slow = visible[j] >= math.fsum(visible[j+1-window:j+1]) / window
        net = 0.
        if count >= 3:
            net = settlements[count-3][2] * settlements[count-2][2] * settlements[count-1][2] - 1.
        previous = allowed
        if slow and net > 0:
            allowed = True
        if not slow and net <= 0:
            allowed = False
    assert count == len(trades)
    return previous, allowed, net


if __name__ == '__main__':
    import eq_confirm_history
    checkpoint_cases(eq_confirm_history)
    print('RESULT PASS')


def l_allocation_cases(mod):
    """Check sizing in the compiled source actually executed by QMT."""
    full = .70 if hasattr(mod, 'SINGLE_STOCK_CAP_PCT') else .825   # 2026-12-25 起单票封顶 70%；更早的版本是 82.5%
    for mode, joint, normal, expected_a in (
            (mod.GATE_FULL, True, .597, .398), (mod.GATE_REDUCED, True, .60, .20),
            (mod.GATE_FULL, False, .25, full), (mod.GATE_REDUCED, False, .60, .20)):
        for self_allowed, base in ((False, .25), (True, normal)):
            for pnl, factor in (([-.02], 1.), ([-.03, -.02], .30), ([-.03, -.02, .01], 1.)):
                mult = mod.loss_streak_multiplier(pnl)
                assert mult == factor
                args = dict(al_joint=joint, l_self_allowed=self_allowed, streak_mult=mult)
                target = mod.l_target_pct(ace_mode=mode, **args)
                assert math.isclose(target, base * factor)
                ace = mod.ace_limits(mode, 100000., 0., **args)
                assert math.isclose(ace['target_amount'], expected_a * factor * 100000.)
                reserved = ace['target_amount'] if joint else 0.
                result = mod.l_budget(total_asset=100000., target_pct=target, available_cash=100000.,
                                      ace_value=0., m_value=0., ace_unfilled_target=reserved, cash_buffer=0.)
                assert math.isclose(result['amount'], target * 100000.)
    args = dict(total_asset=100000., target_pct=.25, ace_value=65000., m_value=10000.,
                ace_unfilled_target=5000., cash_buffer=200.)
    # Occupied positions and unfrozen ACE reserve constrain both total cap and cash.
    assert mod.l_budget(available_cash=25000., **args)['amount'] == 19500.
    assert mod.l_budget(available_cash=15000., **args)['amount'] == 9800.
    assert mod.l_budget(available_cash=15000., ace_frozen_pending=5000., **args)['amount'] == 14800.
