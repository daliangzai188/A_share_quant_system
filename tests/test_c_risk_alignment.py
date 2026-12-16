"""实盘逐日 C 公告凭据只影响逐笔对账，使用真实现金回放和纯内存成交。"""
import json
from unittest.mock import patch

import pandas as pd
import pytest

from src.live_alignment import run_alignment

DAYS = ["20261216", "20261217", "20261218", "20261221", "20261222"]
SIGNAL, DAY, NEXT, EXIT, LAST = DAYS
C, E, A, OTHER = "300123.SZ", "300345.SZ", "600111.SH", "300222.SZ"


def _archive(root, decision="BLOCK", *, code=C, day=DAY):
    signal = DAYS[DAYS.index(day) - 1]
    folder = root / "reports/c_risk"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{signal}_{code}.json"
    flags = dict(unresolved=int(decision == "BLOCK"), warning=0, reorganization=0, adverse=0, financial=0,
                 clean_years=0, former_st=int(decision == "LIMIT"), long_halt=0, unknown=0, announced_halt=0)
    payload = dict(version="C1", signal_date=signal, code=code, planned_buy_date=day, decision=decision,
                   reason="归档测试", checked_at="2026-12-16T19:00:00+08:00",
                   facts={} if decision == "UNKNOWN" else dict(flags=flags, verified_date_limit=signal))
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _order(code, day=DAY, until=EXIT):
    return dict(signal_date=DAYS[DAYS.index(day) - 1], action_date=day, buy_date=day, ts_code=code,
                entry_price=10., exit_price=10., stock_return_before_fees=0., position_opened=True, status="OK",
                outcome_observable=True, exit_date=until, position_open_until=until, position_scale=1.)


def _shadow(*, a=(), c=None, e=()):
    return dict(nav=pd.Series(1., index=DAYS), action_dates=DAYS, execution={"initial_cash": 100000.},
                legs={"A": pd.DataFrame(a), "C": pd.DataFrame([_order(C)] if c is None else c), "E": pd.DataFrame(e)})


def _buy(leg, code, day=DAY):
    return dict(strategy_leg=leg, ts_code=code, entry_date=day, execution_status="持仓中", entry_fill_amount=20000.)


def _reference(code):
    ref = lambda day: dict(status="OK", first=dict(ts_code=code, buy_open=10., buy_limit_up=12.))
    ref.buy_days = lambda start, end: [DAY]
    return ref


def _run(root, shadow, *rows, start=DAY, l_first=None):
    live = pd.DataFrame(rows, columns=["entry_date", "strategy_leg", "ts_code", "execution_status", "entry_fill_amount"])
    m = lambda day: dict(status="OK", candidates=[dict(ts_code=code, buy_open=10., buy_limit_up=12.)
                                                  for code in (C, OTHER)])
    with patch("src.live_alignment._l_reference", return_value=_reference(l_first) if l_first else None), \
            patch("src.live_alignment._m_reference", return_value=m):
        return run_alignment(shadow, live, ma_window=60, lag=6, start=start, end=LAST, project_root=root,
                             ace_m_start="20261113", ace_m_l_start="20261126")


@pytest.mark.parametrize("decision", ["BLOCK", "UNKNOWN"])
def test_c_rejected_before_cash_replay_does_not_substitute_e_or_occupy_next_day(tmp_path, decision):
    _archive(tmp_path, decision)
    before = _shadow(e=[_order(E), _order(OTHER, NEXT, LAST)])
    with patch("src.live_alignment.alignment_triggers", return_value=[]) as final:
        _run(tmp_path, before)
    replay = final.call_args.args[0]
    assert list(replay[replay.position_opened.eq(True)].ts_code) == [OTHER]
    assert final.call_args.kwargs["ace_plan_codes"] == {DAY: {C, E}, NEXT: {OTHER}}
    assert list(before["legs"]["C"].ts_code) == [C]
    assert list(before["legs"]["E"].ts_code) == [E, OTHER]
    assert [t.key for t in _run(tmp_path, before, start=NEXT)] == [f"alignment:missing:{NEXT}:{OTHER}"]
    assert _run(tmp_path, _shadow()) == []  # 整窗只有受阻 C，不应产生空表列错误。


@pytest.mark.parametrize("proof", ["none", "no_root", "unknown_code", "other_day", "LIMIT", "NORMAL", "corrupt"])
def test_without_exact_negative_receipt_c_omission_stays_visible(tmp_path, proof):
    root = tmp_path
    if proof == "no_root":
        root = None
        _archive(tmp_path)
    elif proof == "unknown_code":
        _archive(tmp_path, code=OTHER)
    elif proof == "other_day":
        _archive(tmp_path, day=NEXT)
    elif proof == "corrupt":
        _archive(tmp_path).write_text("{}", encoding="utf-8")
    elif proof in ("LIMIT", "NORMAL"):
        _archive(tmp_path, proof)
    with patch("src.c_risk_history.replay_risks", side_effect=AssertionError("不能使用历史研究标签")):
        found = _run(root, _shadow(e=[_order(E)]))
    assert f"alignment:missing:{DAY}:{C}" in {t.key for t in found}
    assert any(t.key.startswith("check_failed:") for t in found) == (proof == "corrupt")


@pytest.mark.parametrize("leg", ["C", "M", "L"])
@pytest.mark.parametrize("decision", ["BLOCK", "UNKNOWN"])
def test_rejected_code_fill_is_explicit_even_in_other_legs_and_split_commits(tmp_path, leg, decision):
    _archive(tmp_path, decision)
    buy = _buy(leg, C)
    found = _run(tmp_path, _shadow(), buy, buy, l_first=C)
    assert [t.key for t in found] == [f"alignment:c_blocked:{DAY}:{C}:{leg}"]
    assert "C公告风险" in found[0].detail
    assert found[0].requires_review


def test_same_stock_normalization_and_other_date(tmp_path):
    _archive(tmp_path)
    assert any("c_blocked" in t.key for t in _run(tmp_path, _shadow(), _buy("M", C[:6])))
    assert _run(tmp_path, _shadow(), _buy("M", C, day=NEXT)) == []


def test_rejected_c_allows_different_m_keeps_l_code_exclusion_and_preserves_ace_priority(tmp_path):
    _archive(tmp_path)
    assert _run(tmp_path, _shadow(e=[_order(E)]), _buy("M", OTHER), l_first=C) == []
    assert _run(tmp_path, _shadow(e=[_order(E)]), _buy("L", OTHER), l_first=OTHER) == []
    # C受阻且E不能递补，单独可买的L仍要查漏单。
    assert [t.key for t in _run(tmp_path, _shadow(e=[_order(E)]), l_first=E)] == [f"alignment:l_missing:{DAY}:{E}"]
    assert [t.key for t in _run(tmp_path, _shadow(a=[_order(A)]))] == [f"alignment:missing:{DAY}:{A}"]
    assert _run(tmp_path, _shadow(a=[_order(A)]), _buy("A", A)) == []


def test_old_ace_still_blocks_m_and_same_l_is_not_a_missing_trade(tmp_path):
    _archive(tmp_path)
    old = _buy("A", A, day=SIGNAL)
    assert _run(tmp_path, _shadow(), old, l_first=C) == []
    found = _run(tmp_path, _shadow(), old, _buy("M", OTHER), l_first=C)
    assert [t.key for t in found] == [f"alignment:m_beside_ace:{DAY}:{OTHER}"]


def test_risk_cannot_hide_duplicate_plans(tmp_path):
    _archive(tmp_path)
    with pytest.raises(ValueError, match="多个未裁决计划"):
        _run(tmp_path, _shadow(c=[_order(C), _order(OTHER)]))
