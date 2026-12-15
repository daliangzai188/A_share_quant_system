"""L 晚间信号脚本（scripts/run_strategy_l_signal.py）的纯逻辑：取全判断、注册表格式、信号日推算、影子净值。"""
import hashlib
import json
from datetime import datetime

import pandas as pd

import scripts.run_strategy_l_signal as S
from src.strategy_l import l_shadow_nav


def _tl(rows):
    return pd.DataFrame([{"ts_code": c, "name": "x", "amount": 1.0, "l_amount": 1.0, "l_sell": 1.0, "reason": r} for c, r in rows])


def test_lhb_complete_requires_seats_for_every_board_row():
    keys = [("300001.SZ", "日振幅值达到15%的前5只证券"), ("300002.SZ", "日换手率达到20%的前5只证券")]
    tl = _tl(keys)
    ti = pd.DataFrame([{"ts_code": code, "reason": reason, "side": side, "buy": 1.0, "sell": 1.0}
                       for code, reason in keys for side in ("0", "1")])
    ok, why = S.lhb_complete(tl, ti.iloc[:3])
    assert not ok and "1 条公告" in why
    assert S.lhb_complete(tl, ti) == (True, "")
    ti.loc[3, "sell"] = float("nan")
    assert S.lhb_complete(tl, ti)[0] is False
    assert S.lhb_complete(pd.DataFrame(), ti)[0] is False


def test_registry_value_carries_dates_payload_and_checksum():
    plan = {"signal_date": "20261126", "planned_buy_date": "20261127", "ts_code": "300001.SZ", "l_allowed": True}
    value = S.registry_value(plan)
    head, sig, buy, body, digest = value.split("|")
    assert (head, sig, buy) == ("v1", "20261126", "20261127")
    assert json.loads(body) == plan
    assert digest == hashlib.sha256(body.encode("utf-8")).hexdigest()[:8]


def test_default_signal_date_switches_at_16():
    days = ["20261125", "20261126", "20261127"]
    assert S.default_signal_date(days, datetime(2026, 11, 26, 15, 59)) == "20261125"
    assert S.default_signal_date(days, datetime(2026, 11, 26, 16, 30)) == "20261126"
    assert S.default_signal_date(days, datetime(2026, 11, 27, 8, 20)) == "20261126"


def test_l_shadow_nav_blocks_sell_day_and_compounds_90_percent():
    days = ["d1", "d2", "d3", "d4"]
    picks = {"d1": ["A"], "d2": ["B"], "d3": ["C"]}
    out = {("A", "d1"): ("d2", 10.0, 0.10), ("C", "d3"): ("d4", 10.0, -0.10)}
    nav = l_shadow_nav(days, picks, lambda c, d: out.get((c, d)), start="d1")
    # d1 买 A，d2 卖出入账（卖出当天不再买 B），d3 买 C，d4 卖出
    assert abs(nav["d2"] - (1 + 0.9 * 0.10 - 0.9 * 0.0007)) < 1e-12
    assert abs(nav["d4"] - nav["d2"] * (1 + 0.9 * -0.10 - 0.9 * 0.0007)) < 1e-12


def _pair(code, *, amount=100.0):
    day, reason = "20261126", "日振幅达到15%的前5只证券"
    top_list = pd.DataFrame([{"trade_date": day, "ts_code": code, "name": code, "amount": amount,
                              "l_amount": 10.0, "l_buy": 6.0, "l_sell": 4.0, "net_amount": 2.0, "reason": reason}])
    top_inst = pd.DataFrame([{"trade_date": day, "ts_code": code, "side": side, "reason": reason,
                              "buy": 6.0, "sell": 4.0, "exalter": "测试营业部"} for side in ("0", "1")])
    return top_list, top_inst


def test_tushare_needs_full_seats_and_totals_allowing_cross_side_overlap():
    board, seats = _pair("300001.SZ")
    extra = seats.iloc[:1].assign(exalter="另一营业部", buy=3.0, sell=5.0)
    full = pd.concat([seats, extra, extra.assign(side="1")], ignore_index=True)
    board[["l_buy", "l_sell"]] = [9.0, 9.0]

    assert S.tushare_lhb_complete(board, full) == (True, "")
    assert S.lhb_complete(board, seats) == (True, "")
    assert S.tushare_lhb_complete(board, seats)[0] is False
    assert S.tushare_lhb_complete(board, full.iloc[:-1])[0] is False
    assert S.tushare_lhb_complete(board, pd.concat([full, extra]))[0] is False


def test_tushare_allows_shanghai_seats_to_omit_opposite_amount():
    board, seats = _pair("603398.SH")
    buys = pd.concat([seats.iloc[:1].assign(exalter=f"买榜席位{i}", buy=float(i), sell=float("nan")) for i in (1, 2, 3)])
    sells = seats.iloc[1:].assign(exalter="卖榜席位", buy=float("nan"))
    complete = pd.concat([buys, sells], ignore_index=True)
    assert S.tushare_lhb_complete(board, complete) == (True, "")
    complete.loc[0, "buy"] = None
    assert S.tushare_lhb_complete(board, complete)[0] is False


def _paths(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "RAW", tmp_path / "raw")
    monkeypatch.setattr(S, "OUTPUT_DIR", tmp_path / "report")
    monkeypatch.setattr(S, "TOP_LIST_DIR", S.RAW / "top_list")
    monkeypatch.setattr(S, "TOP_INST_DIR", S.RAW / "top_inst")
    monkeypatch.setattr(S, "ROLLING_SIGNAL_PATH", S.OUTPUT_DIR / "l_signals_recent.json")
    monkeypatch.setattr(S, "RUN_STATUS_PATH", S.OUTPUT_DIR / "l_signal_runs_recent.json")
    monkeypatch.setattr(S, "PICKS_CACHE_PATH", S.OUTPUT_DIR / "l_picks_cache.json")


class _Tushare:
    def __init__(self, pair):
        self.pair = pair

    def get_top_list(self, _day):
        return self.pair[0]

    def get_top_inst(self, _day):
        return self.pair[1]


def test_eastmoney_publishes_without_tushare_board(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    expected = _pair("300001.SZ")
    monkeypatch.setattr(S, "fetch_lhb", lambda _day: expected)

    def unused():
        raise AssertionError("公网数据通过验证后无须访问 Tushare 龙虎榜")

    source, _ = S.ensure_lhb("20261126", unused)
    assert source == "eastmoney"
    loaded = S._public_snapshot("20261126")
    for a, b in zip(loaded, expected):
        pd.testing.assert_frame_equal(a, b, check_dtype=False)
    assert not any(p.exists() for p in S._lhb_paths("20261126"))


def test_eastmoney_failure_falls_back_to_tushare(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)

    def unavailable(_day):
        raise S.EastmoneyLhbError("模拟缺少席位")

    monkeypatch.setattr(S, "fetch_lhb", unavailable)
    source, pair = S.ensure_lhb("20261126", lambda: _Tushare(_pair("300002.SZ")))
    assert source == "tushare"
    assert pair[0].iloc[0].ts_code == "300002.SZ"
    assert all(p.exists() for p in S._lhb_paths("20261126"))
    assert S._public_snapshot("20261126") is None


def test_mixed_dates_and_incomplete_seats_are_rejected(monkeypatch, tmp_path):
    import pytest

    _paths(monkeypatch, tmp_path)
    top, seats = _pair("300001.SZ")
    monkeypatch.setattr(S, "fetch_lhb", lambda _day: (top, seats.iloc[:1]))
    wrong = _pair("300002.SZ")
    wrong[1]["trade_date"] = "20261125"
    with pytest.raises(S.NotReady, match="交易日不符"):
        S.ensure_lhb("20261126", lambda: _Tushare(wrong))
    assert not any(p.exists() for p in S._lhb_paths("20261126"))


def _reconciliation_fixture(monkeypatch, tmp_path, official):
    _paths(monkeypatch, tmp_path)
    day, buy_day, public_code = "20261126", "20261127", "300001.SZ"
    monkeypatch.setattr(S, "open_days", lambda: [day, buy_day])
    monkeypatch.setattr(S, "load_names", lambda: (None, {}))
    monkeypatch.setattr(S, "_tushare_source", lambda: _Tushare(official))
    # 核对真实汇总流程、缓存和注册表载荷；选股函数只替换输入对应的排名，便于控制各异常情形。
    monkeypatch.setattr(S, "_rank_day", lambda *args: (args[-1][0][["ts_code", "name"]], {"branch": 1}))
    public = _pair(public_code)
    S._save_public_snapshot(day, public)
    S._save_picks({buy_day: [public_code], "20261124": ["300006.SZ"]})
    plan = {"signal_date": day, "planned_buy_date": buy_day, "strategy_leg": "L", "l_version": S.L_VERSION,
            "status": S.SIGNAL_READY, "ts_code": public_code, "name": public_code, "branch": 1,
            "l_allowed": False, "l_scale": 20 / 82.5, "generated_at": "2026-11-26 16:50:00"}
    S._publish_plan(plan, [{"ts_code": public_code, "name": public_code}], {"branch": 1}, "eastmoney", registry=False)
    registry = []
    monkeypatch.setattr(S, "write_registry", registry.append)
    monkeypatch.setattr(S, "now_beijing", lambda: datetime(2026, 11, 26, 19))
    return day, buy_day, public_code, registry


def test_partial_tushare_does_not_publish_or_finish_reconciliation(monkeypatch, tmp_path):
    board, seats = _pair("300002.SZ")
    board["l_buy"] = 9.0
    day, _, public, registry = _reconciliation_fixture(monkeypatch, tmp_path, (board, seats))
    assert S.reconcile(day, registry=True) == S.EXIT_NOT_READY
    assert registry == []
    assert S.signal_by_signal_date(S.ROLLING_SIGNAL_PATH, day)["ts_code"] == public
    assert not S._audit_path(day).exists()


def test_reconciliation_match_is_read_only_for_plan(monkeypatch, tmp_path):
    day, _, _, registry = _reconciliation_fixture(monkeypatch, tmp_path, _pair("300001.SZ"))
    before = S.ROLLING_SIGNAL_PATH.read_bytes(), S.PICKS_CACHE_PATH.read_bytes()
    assert S.reconcile(day, registry=True) == S.EXIT_DONE
    assert json.loads(S._audit_path(day).read_text())["status"] == "MATCHED"
    assert before == (S.ROLLING_SIGNAL_PATH.read_bytes(), S.PICKS_CACHE_PATH.read_bytes())
    assert not registry


def test_reconciliation_corrects_to_tushare_once_and_preserves_stop(monkeypatch, tmp_path, capsys):
    day, buy_day, _, registry = _reconciliation_fixture(monkeypatch, tmp_path, _pair("300002.SZ"))
    assert S.reconcile(day, registry=True) == S.EXIT_DONE
    row = S.signal_by_signal_date(S.ROLLING_SIGNAL_PATH, day)
    assert row["ts_code"] == "300002.SZ" and row["lhb_source"] == "tushare" and row["lhb_initial_source"] == "eastmoney"
    assert not row["l_allowed"] and row["l_scale"] == S.L_SELF_STOP_SCALE
    assert abs(row["l_scale"] * 0.60 - 0.25) < 1e-12  # 旧计划更正时也按新规则导出
    assert S._load_picks() == {buy_day: ["300002.SZ"], "20261124": ["300006.SZ"]}
    assert json.loads(registry[0].split("|")[3])["ts_code"] == "300002.SZ"
    audit = json.loads(S._audit_path(day).read_text())
    assert audit["changed_candidates"] and audit["plan_replaced"]
    assert (audit["public_first"], audit["tushare_first"]) == ("300001.SZ", "300002.SZ")
    assert "以 Tushare 为准，300002.SZ" in capsys.readouterr().out
    assert S.reconcile(day, registry=True) == S.EXIT_DONE and len(registry) == 1


def test_reconciliation_after_cutoff_leaves_registry_and_plan_alone(monkeypatch, tmp_path):
    day, _, _, registry = _reconciliation_fixture(monkeypatch, tmp_path, _pair("300002.SZ"))
    monkeypatch.setattr(S, "now_beijing", lambda: datetime(2026, 11, 27, 9, 10))
    before = S.ROLLING_SIGNAL_PATH.read_bytes(), S.PICKS_CACHE_PATH.read_bytes()
    assert S.reconcile(day, registry=True) == S.EXIT_DONE
    audit = json.loads(S._audit_path(day).read_text())
    assert audit["changed_candidates"] and not audit["plan_replaced"]
    assert audit["tushare_candidates"][0]["ts_code"] == "300002.SZ"
    assert before == (S.ROLLING_SIGNAL_PATH.read_bytes(), S.PICKS_CACHE_PATH.read_bytes())
    assert not registry


def test_reconciliation_retries_registry_error_with_original_candidate(monkeypatch, tmp_path):
    day, _, public, registry = _reconciliation_fixture(monkeypatch, tmp_path, _pair("300002.SZ"))

    def bad_write(_value):
        raise OSError("模拟注册表瞬时错误")

    before = S.PICKS_CACHE_PATH.read_bytes()
    monkeypatch.setattr(S, "write_registry", bad_write)
    assert S.reconcile(day, registry=True) == S.EXIT_ERROR
    assert S.PICKS_CACHE_PATH.read_bytes() == before
    preparing = json.loads(S._audit_path(day).read_text())
    assert preparing["status"] == "APPLYING" and preparing["public_candidates"] == [public]
    monkeypatch.setattr(S, "write_registry", registry.append)
    assert S.reconcile(day, registry=True) == S.EXIT_DONE
    assert len(registry) == 1
    done = json.loads(S._audit_path(day).read_text())
    assert done["status"] == "MISMATCH" and done["public_first"] == public


def test_raw_difference_with_identical_candidates_does_not_replace(monkeypatch, tmp_path):
    day, _, public, registry = _reconciliation_fixture(monkeypatch, tmp_path, _pair("300001.SZ", amount=200))
    assert S.reconcile(day, registry=True) == S.EXIT_DONE
    audit = json.loads(S._audit_path(day).read_text())
    assert audit["status"] == "MISMATCH" and not audit["changed_candidates"]
    assert audit["board_differences"] == [public] and not registry


def test_readonly_reconcile_leaves_open_correction_pending(monkeypatch, tmp_path):
    day, _, _, registry = _reconciliation_fixture(monkeypatch, tmp_path, _pair("300002.SZ"))
    assert S.reconcile(day, registry=False) == S.EXIT_NOT_READY
    audit = json.loads(S._audit_path(day).read_text())
    assert audit["status"] == "APPLYING" and not registry
    assert S.reconcile(day, registry=True) == S.EXIT_DONE
    assert len(registry) == 1


def test_recover_prior_registry_write_after_cutoff_without_second_write(monkeypatch, tmp_path):
    day, _, _, registry = _reconciliation_fixture(monkeypatch, tmp_path, _pair("300002.SZ"))
    save_picks = S._save_picks

    def break_after_registry(_picks):
        raise OSError("模拟注册表写入后中断")

    monkeypatch.setattr(S, "_save_picks", break_after_registry)
    assert S.reconcile(day, registry=True) == S.EXIT_ERROR
    assert len(registry) == 1
    assert S.signal_by_signal_date(S.ROLLING_SIGNAL_PATH, day)["lhb_source"] == "eastmoney"
    published = json.loads(registry[0].split("|")[3])
    monkeypatch.setattr(S, "_read_registry_plan", lambda: published)
    monkeypatch.setattr(S, "_save_picks", save_picks)
    monkeypatch.setattr(S, "now_beijing", lambda: datetime(2026, 11, 27, 9, 10))
    assert S.reconcile(day, registry=False) == S.EXIT_DONE
    assert len(registry) == 1
    assert S.signal_by_signal_date(S.ROLLING_SIGNAL_PATH, day)["lhb_source"] == "tushare"
    assert json.loads(S._audit_path(day).read_text())["plan_replaced"]


def test_history_keeps_public_board_until_both_tushare_tables_are_ready(monkeypatch, tmp_path):
    _paths(monkeypatch, tmp_path)
    day = "20261126"
    S._save_public_snapshot(day, _pair("300001.SZ"))
    top, seats = _pair("300002.SZ")
    tl_path, ti_path = S._lhb_paths(day)
    tl_path.parent.mkdir(parents=True)
    top.to_csv(tl_path, index=False)
    assert S.board_history([day]) == {day: {"300001.SZ"}}
    ti_path.parent.mkdir(parents=True)
    seats.to_csv(ti_path, index=False)
    assert S.board_history([day]) == {day: {"300002.SZ"}}


def test_reconciliation_deadline_checked_again_after_preparing_file(monkeypatch, tmp_path):
    day, _, _, registry = _reconciliation_fixture(monkeypatch, tmp_path, _pair("300002.SZ"))
    remaining = iter([True, False, False])
    monkeypatch.setattr(S, "_can_publish", lambda *_: next(remaining))
    before = S.ROLLING_SIGNAL_PATH.read_bytes(), S.PICKS_CACHE_PATH.read_bytes()
    assert S.reconcile(day, registry=True) == S.EXIT_DONE
    assert before == (S.ROLLING_SIGNAL_PATH.read_bytes(), S.PICKS_CACHE_PATH.read_bytes())
    assert not registry and not json.loads(S._audit_path(day).read_text())["plan_replaced"]
