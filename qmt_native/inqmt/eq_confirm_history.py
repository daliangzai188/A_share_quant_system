# coding: utf-8
"""Portable step 13 checkpoint. Pure Python, also embedded in the QMT 3.6 bundle.

The NAV alone cannot distinguish a flat trade from a day without a trade or
reveal the actual exit date. Keep exact execution dates up to (not including)
the restart. The short replay owns the entire suffix, including corrected bars.
"""
import hashlib
import json
import math

# The former ace_confirmed_3_v1 prefix includes E. Its dates, cash and NAV can
# agree with each other even though they belong to the wrong strategy universe.
SCHEMA = 'ac_confirmed_3_v2'


def _chain(events, dates):
    known = set(dates)
    prev = ''
    history = []
    for item in events:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError('Invalid shadow execution record')
        start, end = item
        if (not isinstance(start, str) or not isinstance(end, str)
                or start not in known or end not in known or not prev < start < end):
            raise ValueError('Invalid, overlapping or unclosed shadow execution: %r' % (item,))
        history.append((start, end))
        prev = end
    return history


def _digest(state):
    fields = ('seed_until', 'replay_start', 'initial_cash', 'replay_cash',
              'confirmation_schema', 'execution_prefix')
    body = json.dumps([state[k] for k in fields], separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(body.encode('ascii')).hexdigest()


def checkpoint(state, events):
    """Only call at a NO_PLAN boundary, after a complete replay."""
    if 'confirmation_schema' in state and state['confirmation_schema'] != SCHEMA:
        raise ValueError('Cannot migrate a legacy shadow prefix without a full A/C replay')
    result = dict(state)
    restart = result['replay_start']
    prefix = [(start, end) for start, end in events if start < restart]
    if any(end >= restart for start, end in prefix):
        raise ValueError('Shadow position crosses the restart date')
    result.update(confirmation_schema=SCHEMA, execution_prefix=prefix)
    result['confirmation_sha256'] = _digest(result)
    return result


def combined_executions(state, dates, nav, tail):
    """Validate restored dates, flat restart capital and every NAV move."""
    if (state.get('confirmation_schema') != SCHEMA
            or not isinstance(state.get('execution_prefix'), (list, tuple))
            or state.get('confirmation_sha256') != _digest(state)):
        raise ValueError('Legacy, missing or corrupt A/C confirmation checkpoint; full replay seed required')
    restart = state['replay_start']
    if (not dates or dates != sorted(set(dates)) or len(nav) != len(dates)
            or restart not in dates or not all(math.isfinite(v) and v > 0 for v in nav)):
        raise ValueError('Inconsistent shadow NAV dates or values')
    i = dates.index(restart)
    before = float(nav[i - 1]) if i else 1.
    if not math.isclose(state['replay_cash'] / state['initial_cash'], before, rel_tol=1.e-11):
        raise ValueError('Shadow restart cash disagrees with NAV')
    history = _chain(state['execution_prefix'], dates[:i])
    history.extend(_chain(tail, dates[i:]))
    starts = set(start for start, end in history)
    prev = 1.
    for day, value in zip(dates, nav):
        if day not in starts and not math.isclose(prev, value, rel_tol=1.e-11):
            raise ValueError('Missing execution for shadow NAV move on %s' % day)
        prev = value
    return history
