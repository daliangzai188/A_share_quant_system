import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from research.causality.audit import CheckedAuction, check_prefix, checked_replay, sensitivity
from research.causality.auction import minute_key, minute_rows
from research.causality.names import HistoricalNames
from research.causality.signals import require_same
from src.portfolio_ace_m import ace_limits, GATE_FULL
from src.strategy_l import select_l_candidates
from src.strategy_m_reference import MReference
from src.theme_heat import ThemeHeatBuilder
from tests.test_live_alignment_ace_m import _write_m_raw
from tests.test_strategy_l import _inputs, _board_row, _bar, _seats

CFG = json.loads((Path(__file__).resolve().parents[1] / "config/config.json").read_text())["live_trade"]
FEES = dict(commission_rate=.0003, minimum_commission=5., transfer_rate=.00001)
DAY = "20240115"
A, L, M = "300197.SZ", "920802.BJ", "300002.SZ"


def changes(raw, rows):
    (raw / "namechange").mkdir()
    pd.DataFrame(rows, columns=["ts_code", "name", "start_date", "end_date", "ann_date"]).to_csv(
        raw / "namechange/namechange_all.csv", index=False)


def test_history_has_no_current_fallback_and_checks_publication(tmp_path):
    changes(tmp_path, [(A, "普通", "20230101", "20240112", "20221230"),
                       (A, "ST后改", "20240113", "", "20240116"), (L, "未知公告", "20230101", "", "")])
    names = HistoricalNames(tmp_path)
    assert names.name_on(A, "20240112") == "普通"
    assert names.name_on(A, DAY) is None and names.name_on(A, "20240116") == "ST后改"
    with pytest.raises(ValueError):
        names.require(L, DAY)
    (tmp_path / "stock_names").mkdir()
    (tmp_path / "stock_names" / (DAY+".csv")).write_text("ts_code,name\n300197.SZ,当日快照\n")
    assert HistoricalNames(tmp_path).name_on(A, DAY) == "当日快照"


def test_l_unknown_does_not_reuse_retroactively_renamed_board():
    board = [_board_row(A)]
    seats = _seats(A, board[0]["reason"], [34, 33, 33], ["甲", "乙", "丙"])
    inp = _inputs(.5, board=board, seats=seats, bars_t={A: _bar()}, name=None)
    out, diag = select_l_candidates(inp)
    assert out.empty and diag["rejects"] == {"missing_asof_name": 1}


def test_m_yesterday_and_signal_day_use_separate_names(tmp_path):
    raw, signal, buy = _write_m_raw(tmp_path)
    for kind in ["daily", "daily_basic", "limit_list"]:
        for f in (raw/kind).glob("*.csv"):
            pd.read_csv(f).assign(trade_date=f.stem).to_csv(f, index=False)
    # 昨日唯一涨停股当天已摘帽，不得用今天的状态将它加入昨日情绪。
    code = "000900.SZ"
    ref = MReference(raw)
    days = ref.open_days()
    prev = days[days.index(signal)-1]
    changes(raw, [(code, "ST测试", "20200101", prev, "20200101"),
                  (code, "测试", signal, "", signal), ("300100.SZ", "普通", "20200101", "", "20200101")])
    assert ref(buy)["candidates"][0]["ts_code"] == "300100.SZ"
    result = HistoricalNames(raw).m_reference()(buy)
    assert result["status"] == "OK" and not result["candidates"]
    f = raw/"daily"/(signal+".csv")
    pd.read_csv(f).assign(trade_date=buy).to_csv(f, index=False)
    assert HistoricalNames(raw).m_reference()(buy)["status"] == "ERROR"


def test_theme_append_tomorrow_cannot_modify_yesterday():
    t = pd.DataFrame([dict(trade_date=DAY, ts_code=str(i), theme_name=s, limit_times=n,
                           fd_amount=f, open_times=0, first_time="093100", amount=1)
                      for i, (s, n, f) in enumerate([("X", 2, 10), ("Y", 1, 200), ("Y", 1, 200),
                                                     ("Z", 4, 30), ("W", 4, 50)])])
    builder = ThemeHeatBuilder()
    def one(df):
        features = builder.build_theme_features(df, "theme_name")
        return features[features.trade_date == DAY].reset_index(drop=True)
    pd.testing.assert_frame_equal(one(t), one(pd.concat([t, t.assign(trade_date="20240116", fd_amount=500)],
                                                        ignore_index=True)), check_exact=True)


def bar(post=100000, base=10., up=12.):
    return dict(signal="20240112", first_row_phase="09:25", base=base, up=up, op=base, prev_close=base, prev_amt=1e9,
                m={minute_key(i): [base, base, base, base, post if i else 1e5, (post if i else 1e5)*base]
                   for i in range(62)})


def engine(bars):
    return CheckedAuction(bars, CFG, 178029.32, DAY, "20240118", **FEES)


@pytest.mark.parametrize("first,second", [("A", "L"), ("C", "L"), ("L", "M")])
def test_later_cash_cannot_change_auction(first, second):
    def run(vol):
        e = engine({DAY+"|"+A: bar(vol), DAY+"|"+M: bar()})
        e.open_day(DAY, 178029.32, 178029.32, limits=ace_limits(GATE_FULL, 1., 0., al_joint=True),
                   ace_reserve=.398 if second == "L" else 0., prior_l=0., prior_m=0., prior_ace=0.,
                   l_target=.597 if second == "L" else .6, ml_joint=False, multiplier=1.)
        e.fill(first, A)
        e.fill(second, M)
        assert sum(o.frozen for o in e.orders) <= e.open_cash-e.buffer+1e-6
        assert e.orders[1].qty > 0
        return e.orders, e.fills[DAY, A]["qty"]
    base, q = run(100000)
    probe, q2 = run(0)
    assert probe == base and q != q2


def test_minute_input_errors_do_not_become_missing_fills():
    b = bar()
    b["m"]["09:30"][0] = 9.9
    with pytest.raises(ValueError):
        minute_rows(b, DAY)
    with pytest.raises(ValueError):
        minute_rows(dict(bar(), signal=DAY), DAY)
    with pytest.raises(KeyError):
        minute_rows(dict(bar(), m={}), DAY)


def test_daily_cutoff_and_auction_together():
    days = [DAY, "20240116", "20240117"]
    plans = {DAY: [dict(strategy_leg="A", ts_code=A, entry_price=10.01, status="OK",
                        stock_return_before_fees=.1, exit_date=days[1], outcome_observable=True, position_opened=True)]}
    flags = dict.fromkeys(days, True)
    no_m = dict.fromkeys(days, ())
    picks = dict(no_m, **{DAY: [L]})
    def run(dates):
        return checked_replay(dates, plans, flags, no_m, lambda *_: None, picks,
                              lambda *_: (days[1], 10.01, -.05), flags, c_risks={},
                              bars={DAY+"|"+A: bar(), DAY+"|"+L: bar(up=13.)}, live_config=CFG,
                              nominal=178029.32, start=DAY, end=dates[-1], fees=FEES)
    full, cut = run(days), run(days[:1])
    assert len(full[1]) == 2 and cut[1].empty
    check_prefix(full, cut, DAY)
    cut[0].iloc[0] += 100
    with pytest.raises(AssertionError):
        check_prefix(full, cut, DAY)
    with pytest.raises(ValueError):
        require_same("注入次日", [A], [L])


def test_sensitivity_warns_for_one_month_and_rejects_misalignment():
    idx = ["20231229", "20240131", "20240228", "20240329", "20240430"]
    nav = pd.DataFrame({"base": 1., "selected": [1., .9, 1.2, 1.1, 1.1], "neighbor": 1.1}, index=idx)
    def audit(frame):
        return sensitivity(frame, baseline="base", candidate="selected", split="202403")
    r = audit(nav)
    assert r["整体"]["reversal"] and r["整体"]["best_month"] == "202402"
    assert np.isclose(r["整体"]["relative_gain"], .10)
    for bad in (nav.iloc[::-1], nav.drop(index=idx[1]), nav.assign(neighbor=np.nan)):
        with pytest.raises(ValueError):
            audit(bad)


def test_conservative_does_not_credit_an_early_dip_or_a_queue_touch():
    from research.causality.auction import match, Order
    order = Order(DAY, "L", L, 20000., 20000., 9., 0)
    sample = bar()
    high = [10.3, 10.4, 10.3, 10.3, 100000, 1030000]
    for i in range(1, 62):
        sample['m'][minute_key(i)] = list(high)
    # 模拟开盘第一分钟短暂触及，此后都高于开盘价+2%。
    sample['m']['09:31'][2] = 10.15

    def run(strict):
        return match(order, sample, CFG, 30000., .0003, 5., .00001, conservative=strict)

    assert run(False)['qty'] > 0 and run(False)['evidence'][0]['first_open_above']
    assert run(True)['qty'] == 0
    sample['m']['09:32'][2] = 10.20
    assert run(True)['qty'] == 0 and run(True)['evidence'][0]['touch_only']
    sample['m']['09:32'][2] = 10.19
    assert run(True)['qty'] > 0 and run(True)['cost'] <= 30000


def test_auction_queue_touch_is_not_a_guaranteed_fill():
    from research.causality.auction import match, Order
    order = Order(DAY, 'A', A, 10000., 10000., 10., 1000)
    def run(strict):
        return match(order, bar(post=0, up=10.), CFG, 20000, .0003, 5., .00001, conservative=strict)
    assert run(False)['auction'] == 1000
    assert run(True)['qty'] == 0 and run(True)['evidence'][0]['touch_only']
