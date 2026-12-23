"""收盘数据核对（2026-12-10，src/close_data_check.py、src/daemon/close_check.py、scripts/build_close_reference.py、
推送转发程序的调度）。起因：12-07~12-09 行情线路落后，QMT 15:10 的涨停池少了 2/8/21 只，A 漏了同星科技。"""
from __future__ import annotations

import csv
import datetime as dt
import importlib.util
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from src import close_data_check as C
from src.equity_curve_stop import LiveGateCheck
from src.portfolio_ace_m import GATE_BLOCKED, GATE_FULL, ace_gate_mode

BJ = dt.timezone(dt.timedelta(hours=8))
S, A = "20261209", "20261210"
PREV = "20261208"
ON = {"close_data_check": {"enabled": True}}


def bj(day: str, hhmm: str) -> dt.datetime:
    return dt.datetime.strptime(day + hhmm, "%Y%m%d%H%M").replace(tzinfo=BJ)


def daily_rows(n: int = 4100) -> list[dict]:
    rows = [{"ts_code": "%06d.SH" % (600000 + i), "open": 10.0, "high": 11.0, "low": 9.9, "close": 11.0,
             "pre_close": 10.0, "vol": 1000.0 + i, "amount": 1100.0 + i} for i in range(n)]
    rows.append({"ts_code": "830001.BJ", "open": 5.0, "high": 6.0, "low": 5.0, "close": 6.0, "pre_close": 5.0,
                 "vol": 100.0, "amount": 60.0})
    return rows


def limit_row(code: str, name: str, times: int = 1, fd: float = 1e8, close: float = 11.0) -> dict:
    return {"ts_code": code, "name": name, "close": close, "pct_chg": 10.0, "fd_amount": fd, "first_time": "093000",
            "last_time": "093000", "open_times": 0, "limit": "U", "limit_amount": None, "limit_times": times}


LIMITS = {PREV: [limit_row("600001.SH", "一号")],
          S: [limit_row("600001.SH", "一号", 2), limit_row("600002.SH", "同星科技"), limit_row("600003.SH", "三号")]}


def reference(generated: str = "2026-12-09 17:00:00") -> dict:
    return C.build_reference(S, daily_rows(), LIMITS, generated_at=generated)


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_qmt(root: Path, limits: dict | None = None, daily: list | None = None) -> None:
    for day, rows in (limits if limits is not None else LIMITS).items():
        write_csv(root / ("data/raw/limit_list/%s.csv" % day), C.LIMIT_COLUMNS,
                  [dict(r, trade_date=day, limit_data_source="qmt_native") for r in rows])
    write_csv(root / ("data/raw/daily/%s.csv" % S), C.DAILY_COLUMNS, daily if daily is not None else daily_rows())


def put_plan_generation(root: Path, m: dict | None = None) -> str:
    from src.rolling_signal_store import NO_CANDIDATE, SIGNAL_READY, save_recent_signal, save_recent_signal_run

    raw = root / "data/raw"
    write_csv(raw / "trade_calendar.csv", ["exchange", "cal_date", "is_open"],
              [{"exchange": "SSE", "cal_date": d, "is_open": 1} for d in (PREV, S, A)])
    write_csv(raw / ("daily_basic/%s.csv" % S), ["trade_date", "ts_code"], [{"trade_date": S}])
    ac = ac_plan_path(root)
    ac.parent.mkdir(parents=True, exist_ok=True)
    ac.write_bytes(b"\xef\xbb\xbf\n")  # pandas 的正常无开仓计划
    reports = root / "reports"
    save_recent_signal_run(reports / "strategy_m/m_signal_runs_recent.json",
                           {"signal_date": S, "status": SIGNAL_READY if m else NO_CANDIDATE}, strategy_leg="M")
    if m:
        save_recent_signal(reports / "strategy_m/m_signals_recent.json", m, strategy_leg="M")
    settings = C.settings_from_config(ON)
    inputs = C.close_plan_input_signature(root, S, settings)
    assert C.mark_close_plan_generation(root, S, A, settings, inputs)
    return C.verified_plan_generation(root, S, A, settings)


def ac_plan_path(root: Path) -> Path:
    return root / ("reports/paper_trade/ab_filtered_daily_ops/a_strict_plus_c_hold3_%s_planned_orders.csv" % S)


def put_reference(root: Path, payload: dict) -> None:
    path = root / C.REFERENCE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


# ── 参考数据编码 ─────────────────────────────────────────────────────────────


def test_feed_round_trip_and_rejects_tampering():
    payload = reference()
    text = C.encode_feed(payload)
    decoded, problem = C.decode_feed(text)
    assert problem == "" and decoded == json.loads(json.dumps(payload))
    version, sig, digest, body = text.split("|")
    assert C.decode_feed("|".join((version, sig, "0" * 16, body)))[1] == "校验码不对"
    assert C.decode_feed("v2|" + text.split("|", 1)[1])[1] == "格式不认识"
    small = C.build_reference(S, daily_rows(100), LIMITS, generated_at="x")
    assert "只有" in C.decode_feed(C.encode_feed(small))[1]          # 日线不到4000行不用


# ── 逐只比对 ─────────────────────────────────────────────────────────────────


def test_limit_compare_names_missing_stock_and_field_differences():
    ref = LIMITS[S]
    qmt = [dict(limit_row("600001.SH", "一号", 1)), limit_row("600003.SH", "三号", fd=1.015e8),
           limit_row("600009.SH", "九号")]
    result = C.compare_limit_rows(qmt, ref, fd_tolerance=0.02)
    assert not result["ok"]
    assert result["missing"] == ["600002.SH"] and result["extra"] == ["600009.SH"]
    assert result["diffs"] == [["600001.SH", "limit_times", 1, 2]]          # 封单差1.5%在容差内
    text = C.describe_mismatch({S: {"limit": result}})
    assert "12-09" in text and "涨停池少1只：同星科技(600002.SH)" in text and "多1只：九号(600009.SH)" in text
    assert "连板天数不同1只" in text
    assert C.compare_limit_rows(None, ref, fd_tolerance=0.02)["file_missing"]
    assert C.compare_limit_rows([dict(r) for r in ref], ref, fd_tolerance=0.02)["ok"]


@pytest.mark.parametrize("invalid", [None, "", "nan", "inf", -1, 0])
def test_limit_compare_rejects_unavailable_or_zero_seal_amount(invalid):
    valid = LIMITS[S][0]
    bad = dict(valid, fd_amount=invalid)
    assert not C.compare_limit_rows([bad], [valid], fd_tolerance=0.02)["ok"]
    assert not C.compare_limit_rows([valid], [bad], fd_tolerance=0.02)["ok"]
    if invalid != 0:
        assert not C.compare_limit_rows([bad], [bad], fd_tolerance=0.02)["ok"]


def test_limit_compare_accepts_two_known_zero_seal_amounts():
    zero = dict(LIMITS[S][0], fd_amount=0)
    assert C.compare_limit_rows([zero], [zero], fd_tolerance=0.02)["ok"]


def test_daily_compare_prices_exact_volume_tolerance_and_beijing_volume_skipped():
    ref = daily_rows(10)
    qmt = [dict(r) for r in ref]
    qmt[0]["close"] = 10.99                                     # 价格差一分钱就算不同
    qmt[1]["vol"] = qmt[1]["vol"] * 1.005                       # 量差0.5%在容差内
    qmt[2]["amount"] = qmt[2]["amount"] * 1.02                  # 额差2%超出
    qmt[-1]["vol"] = 500.0                                      # 北交所不比量额
    del qmt[3]
    result = C.compare_daily_rows(qmt, ref, volume_tolerance=0.01)
    assert result["missing"] == [ref[3]["ts_code"]]
    assert [d[0] for d in result["price_diffs"]] == [ref[0]["ts_code"]]
    assert [d[0] for d in result["volume_diffs"]] == [ref[2]["ts_code"]]
    assert not result["ok"]


def test_check_against_reference_reads_qmt_files(tmp_path):
    write_qmt(tmp_path)
    settings = C.settings_from_config(ON)
    assert C.check_against_reference(tmp_path, reference(), settings)["ok"]
    write_qmt(tmp_path, limits={PREV: LIMITS[PREV], S: [LIMITS[S][0], LIMITS[S][2]]})
    result = C.check_against_reference(tmp_path, reference(), settings)
    assert not result["ok"] and "同星科技" in result["summary"]


# ── 开仓门禁 ─────────────────────────────────────────────────────────────────


def test_gate_disabled_by_default_keeps_old_behavior(tmp_path):
    gate = C.close_data_gate({}, tmp_path, A, now=bj(A, "0920"))
    assert gate["allowed"] and not gate["enabled"]
    base = LiveGateCheck(True, "", "x", {})
    assert C.live_open_gate({}, tmp_path, A, base, now=bj(A, "0920")) is base


def test_gate_waits_then_blocks_until_verified(tmp_path):
    pending = C.close_data_gate(ON, tmp_path, A, now=bj(S, "1600"))
    assert not pending["allowed"] and not pending["decided"]            # 收盘后等核对：播报写“待核对”
    late = C.close_data_gate(ON, tmp_path, A, now=bj(A, "0831"))
    assert not late["allowed"] and late["decided"] and C.is_close_data_reason(late["reason"])
    C.write_status(tmp_path, S, {"signal_date": S, "action_date": A, "status": "failed", "summary": "12-09：少21只"})
    failed = C.close_data_gate(ON, tmp_path, A, now=bj(S, "2000"))
    assert failed["decided"] and "少21只" in failed["reason"] and "ACE、M不开新仓" in failed["reason"]
    check = C.live_open_gate(ON, tmp_path, A, LiveGateCheck(True, "", "x", {}, halt_valid=True), now=bj(A, "0920"))
    assert not check.allowed and ace_gate_mode(check) == GATE_BLOCKED
    write_qmt(tmp_path)
    generation = put_plan_generation(tmp_path)
    for status in C.VERIFIED:
        C.write_status(tmp_path, S, {"signal_date": S, "action_date": A, "status": status,
                                     "plan_generation": generation})
        assert C.close_data_gate(ON, tmp_path, A, now=bj(A, "0920"))["allowed"]
    base = LiveGateCheck(True, "", "x", {})
    assert C.live_open_gate(ON, tmp_path, A, base, now=bj(A, "0920")) is base


@pytest.mark.parametrize("changed", ["raw", "plan", "receipt", "newest"])
def test_gate_revokes_approval_when_data_or_live_plan_changes(tmp_path, changed):
    from src.rolling_signal_store import save_recent_signal

    write_qmt(tmp_path)
    generation = put_plan_generation(tmp_path)
    C.write_status(tmp_path, S, {"signal_date": S, "action_date": A, "status": "confirmed",
                                 "plan_generation": generation})
    assert C.close_data_gate(ON, tmp_path, A)["allowed"]
    if changed == "raw":
        raw = tmp_path / ("data/raw/daily/%s.csv" % S)
        raw.write_bytes(raw.read_bytes() + b"\n")
    elif changed == "plan":
        ac_plan_path(tmp_path).write_text("altered", encoding="utf-8")
    elif changed == "receipt":
        C.invalidate_close_plan_generation(tmp_path, S)
    elif changed == "newest":
        other = ac_plan_path(tmp_path).with_name("noncanonical_%s_planned_orders.csv" % S)
        other.touch()
        import os
        os.utime(other, (time.time() + 60, time.time() + 60))
    assert not C.close_data_gate(ON, tmp_path, A)["allowed"]


def test_retired_e_signal_files_no_longer_change_the_gate(tmp_path):
    """E 2026-12-18 删除：计划签名只含A/C和M，旧E信号文件变动不撤销核对通过。"""
    from src.rolling_signal_store import save_recent_signal

    write_qmt(tmp_path)
    generation = put_plan_generation(tmp_path)
    C.write_status(tmp_path, S, {"signal_date": S, "action_date": A, "status": "confirmed",
                                 "plan_generation": generation})
    save_recent_signal(tmp_path / "reports/strategy_e/e_signals_recent.json",
                       {"signal_date": S, "planned_buy_date": A, "ts_code": "300100.SZ"}, strategy_leg="E")
    assert C.close_data_gate(ON, tmp_path, A)["allowed"]


def test_status_store_keeps_recent_days(tmp_path):
    for i in range(20):
        C.write_status(tmp_path, "202611%02d" % (i + 1), {"status": "confirmed", "action_date": "x"})
    assert len(C.read_status(tmp_path)) == C.STATUS_KEEP_DAYS


def test_combined_engine_blocks_ace_when_close_data_not_verified(tmp_path, monkeypatch):
    from src import combined_live_engine as E

    engine = object.__new__(E.CombinedLiveEngine)
    engine.config, engine.project_root = dict(ON), tmp_path
    monkeypatch.setattr(E, "live_gate", lambda *_a: LiveGateCheck(True, "", "x", {}))
    assert ace_gate_mode(engine.equity_curve_stop_check(A)) == GATE_BLOCKED
    write_qmt(tmp_path)
    generation = put_plan_generation(tmp_path)
    C.write_status(tmp_path, S, {"signal_date": S, "action_date": A, "status": "confirmed",
                                 "plan_generation": generation})
    assert ace_gate_mode(engine.equity_curve_stop_check(A)) == GATE_FULL
    engine.config = {}
    (tmp_path / C.STATUS_PATH).unlink()
    assert ace_gate_mode(engine.equity_curve_stop_check(A)) == GATE_FULL        # 没打开配置：和原来一样


def test_m_signal_blocked_until_verified(tmp_path):
    from scripts import trading_daemon as td
    from src import strategy_m as SM
    from tests.daemon_testing import patch_daemon

    path = tmp_path / "reports/strategy_m/m_signals_recent.json"
    write_qmt(tmp_path)
    generation = put_plan_generation(tmp_path, {"signal_date": S, "planned_buy_date": A, "status": "SIGNAL_READY",
                                                "m_version": SM.M_VERSION,
                                                "candidates": [{"rank": 1, "ts_code": "300100.SZ"}]})
    with patch_daemon("M_SIGNAL_RECENT_PATH", path), patch_daemon("load_json_config", lambda _p: dict(ON)), \
            patch_daemon("PROJECT_ROOT", tmp_path):
        assert td._m_signal_for_today(A) is None
        C.write_status(tmp_path, S, {"signal_date": S, "action_date": A, "status": "corrected",
                                     "plan_generation": generation})
        assert td._m_signal_for_today(A) is not None
    with patch_daemon("M_SIGNAL_RECENT_PATH", path), patch_daemon("load_json_config", lambda _p: {}), \
            patch_daemon("PROJECT_ROOT", tmp_path / "empty"):
        assert td._m_signal_for_today(A) is not None                          # 没打开配置：和原来一样


# ── 守护进程的核对与自动重算 ─────────────────────────────────────────────────


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    from src.daemon import close_check as CC
    from src.daemon import pipeline, reports

    env = SimpleNamespace(root=tmp_path, config=dict(ON), started=[], pushes=[], repushed=[], recovered=[],
                          start_ok=True, recovery_ok=True, running=False)
    monkeypatch.setattr(CC, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(CC, "load_json_config", lambda _p: env.config)
    monkeypatch.setattr(CC, "_expected_signal_date", lambda: dt.date(2026, 12, 9))
    monkeypatch.setattr(CC, "next_n_trade_days", lambda _d, _n: dt.date(2026, 12, 10))
    monkeypatch.setattr(CC, "now_beijing", lambda: bj(S, "1800"))
    monkeypatch.setattr(CC, "_pipeline_running", lambda: env.running)
    monkeypatch.setattr(CC, "_STALE_PUSHED", set())
    monkeypatch.setattr(CC, "_STALE_FOLLOWUP_PUSHED", set())
    monkeypatch.setattr(pipeline, "post_market_marker_path",
                        lambda d: tmp_path / "logs" / ("post_market_done_%s.marker" % d.strftime("%Y%m%d")))
    monkeypatch.setattr(CC, "_plan_brief", lambda _a: "A 计划%d" % len(env.started))
    monkeypatch.setattr(CC, "_notify", lambda _e, title, body, **_k: env.pushes.append((title, body)) or True)
    monkeypatch.setattr(CC, "_notify_once_per",
                        lambda _key, _i, title, body, **_k: env.pushes.append((title, body)) or True)
    monkeypatch.setattr(reports, "push_open_plan_notification",
                        lambda occasion, force=False: env.repushed.append((occasion, force)))
    monkeypatch.setattr(reports, "report_next_day_candidates", lambda: env.repushed.append(("重算", None)))

    def push_recovered_plan(signal_date, action_date, generation, data_summary):
        status = C.read_status(tmp_path)[signal_date]
        assert status["status"] in C.VERIFIED
        assert status["plan_generation"] == generation
        env.recovered.append((signal_date, action_date, generation, data_summary))
        if env.recovery_ok:
            env.pushes.append(("收盘数据已补齐", data_summary))
        return env.recovery_ok

    monkeypatch.setattr(reports, "push_recovered_close_plan", push_recovered_plan)

    def start(end_date, *, reason="", retry_until=None, **_k):
        env.started.append((end_date, reason, retry_until))
        return env.start_ok

    monkeypatch.setattr(pipeline, "_start_post_market_pipeline", start)
    env.tick = lambda hhmm="1800", day=S: CC.close_data_check_tick(bj(day, hhmm))
    env.status = lambda: C.read_status(tmp_path).get(S, {})
    return env


def test_daemon_disabled_or_pipeline_running_does_nothing(daemon):
    daemon.config = {}
    assert daemon.tick() == "disabled"
    daemon.config = dict(ON)
    daemon.running = True
    assert daemon.tick() == "pipeline_running" and not daemon.status()


def test_daemon_waits_for_reference_then_blocks_at_cutoff(daemon):
    write_qmt(daemon.root)
    assert daemon.tick() == "pending" and daemon.status()["status"] == "pending" and not daemon.pushes
    assert daemon.tick("0829", A) == "pending"
    assert daemon.tick("0830", A) == "unavailable"
    assert "没取到Tushare核对数据" in daemon.pushes[-1][0]
    put_reference(daemon.root, reference())
    assert daemon.tick("0835", A) == "unavailable"                       # 截止后不翻案，和推送一致


def test_daemon_confirms_matching_data_without_push(daemon):
    write_qmt(daemon.root)
    put_plan_generation(daemon.root)
    put_reference(daemon.root, reference())
    assert daemon.tick() == "confirmed" and not daemon.pushes and not daemon.started
    assert daemon.tick() == "confirmed" and not daemon.started


def test_daemon_requires_new_plan_even_if_raw_data_are_already_correct(daemon):
    write_qmt(daemon.root)
    put_reference(daemon.root, reference())
    assert daemon.tick() == "repairing"
    assert "原始数据核对一致" in daemon.status()["summary"]
    assert not C.close_data_gate(ON, daemon.root, A)["allowed"]
    put_plan_generation(daemon.root)
    assert daemon.tick() == "corrected"
    assert "收盘计划已重算" in daemon.pushes[-1][0]
    assert C.close_data_gate(ON, daemon.root, A)["allowed"]


def test_previously_verified_qmt_restart_waits_for_rebuilt_plans_after_cutoff(daemon):
    write_qmt(daemon.root)
    put_plan_generation(daemon.root)
    put_reference(daemon.root, reference())
    assert daemon.tick() == "confirmed"
    C.invalidate_close_plan_generation(daemon.root, S)
    old_plan = ac_plan_path(daemon.root)
    old_plan.unlink()
    assert daemon.tick("0835", A) == "plan_pending"
    assert daemon.status()["status"] == "confirmed" and not daemon.started and not daemon.pushes
    assert not C.close_data_gate(ON, daemon.root, A)["allowed"]
    put_plan_generation(daemon.root)
    assert daemon.tick("0840", A) == "confirmed"
    assert C.close_data_gate(ON, daemon.root, A)["allowed"]


def test_daemon_repairs_mismatch_and_reports_corrected_plan(daemon):
    write_qmt(daemon.root, limits={PREV: LIMITS[PREV], S: [LIMITS[S][0], LIMITS[S][2]]})
    put_reference(daemon.root, reference())
    assert daemon.tick() == "repairing"
    end_date, reason, retry_until = daemon.started[0]
    assert end_date == S and "自动重算" in reason and retry_until == bj(A, "0800")
    assert "正在自动重算" in daemon.pushes[-1][0] and "同星科技" in daemon.pushes[-1][1]
    assert daemon.status()["plan_before"] == "A 计划0"
    write_qmt(daemon.root)                                               # 重算后的文件和Tushare一致
    put_plan_generation(daemon.root)
    (daemon.root / C.REPAIR_NOTE_PATH).write_text(json.dumps(
        {"signal_date": S, "rebuilt_days": [PREV], "reference_days": [S], "daily_patched": {S: 3}}), encoding="utf-8")
    assert daemon.tick() == "corrected"
    title, body = daemon.pushes[-1]
    assert "已改正" in title and "12-09改用Tushare涨停池" in body and "A 计划0 → A 计划1" in body
    assert daemon.repushed == [("重算", None), ("收盘", True)]                 # 先重算计划再强制重推
    assert daemon.tick() == "corrected" and len(daemon.pushes) == 2           # 不重复推送


def test_daemon_failed_then_matching_new_reference_refreshes_plan(daemon):
    write_qmt(daemon.root, limits={PREV: LIMITS[PREV], S: LIMITS[S][:1]})
    put_plan_generation(daemon.root)
    put_reference(daemon.root, reference())
    daemon.start_ok = True
    assert daemon.tick("0805", A) == "failed" and not daemon.repushed
    fixed = C.build_reference(S, daily_rows(), {PREV: LIMITS[PREV], S: LIMITS[S][:1]},
                              generated_at="2026-12-10 08:10:00")
    put_reference(daemon.root, fixed)                                    # Tushare更正后和QMT一致：截止前翻案
    assert daemon.tick("0812", A) == "corrected"
    assert "已改正" in daemon.pushes[-1][0]
    assert daemon.repushed == []                                         # 执行日08:50前：交给08:50早盘推送重算
    assert daemon.tick("0835", A) == "corrected"


def test_daemon_gives_up_after_max_repairs(daemon):
    write_qmt(daemon.root, limits={PREV: LIMITS[PREV], S: LIMITS[S][:1]})
    put_reference(daemon.root, reference())
    assert daemon.tick() == "repairing"
    assert daemon.tick() == "repairing"
    assert daemon.tick() == "failed" and len(daemon.started) == 2
    assert "核对未通过" in daemon.pushes[-1][0] and "重算2次" in daemon.pushes[-1][1]
    assert daemon.tick() == "failed" and len(daemon.started) == 2
    put_reference(daemon.root, reference("2026-12-09 19:00:00"))           # Tushare数据更新：重新给重算机会
    assert daemon.tick() == "repairing" and len(daemon.started) == 3


def test_daemon_no_repair_started_close_to_cutoff_and_deferred_when_busy(daemon):
    write_qmt(daemon.root, limits={PREV: LIMITS[PREV], S: LIMITS[S][:1]})
    put_reference(daemon.root, reference())
    daemon.start_ok = False
    assert daemon.tick() == "repair_deferred" and daemon.status()["attempts"] == 0
    daemon.start_ok = True
    assert daemon.tick("0805", A) == "failed" and len(daemon.started) == 1     # 截止前30分钟内不再发起重算


def test_daemon_pushes_stale_snapshot_note_once(daemon):
    (daemon.root / C.STALE_NOTE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (daemon.root / C.STALE_NOTE_PATH).write_text(json.dumps(
        {"trade_date": S, "count": 5300, "earliest": "13:29:58", "latest": "13:31:02", "min_clock": "15:00:00"}),
        encoding="utf-8")
    daemon.tick("1515")
    daemon.tick("1520")
    stale = [p for p in daemon.pushes if "行情快照落后" in p[0]]
    assert len(stale) == 1 and "5300只" in stale[0][1]


def _write_stale_note(root):
    (root / C.STALE_NOTE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / C.STALE_NOTE_PATH).write_text(json.dumps(
        {"trade_date": S, "count": 5580, "earliest": "14:25:56", "latest": "14:31:34", "min_clock": "15:00:00"}),
        encoding="utf-8")


def _mark_done(root):
    (root / "logs").mkdir(parents=True, exist_ok=True)
    (root / "logs" / ("post_market_done_%s.marker" % S)).write_text("done", encoding="utf-8")


def test_stale_day_reports_waiting_at_1730_then_result_when_pipeline_finishes(daemon):
    """2026-12-10用户：兜底成没成功、最终结果怎样都要说，不能只推一句“不用处理”。"""
    _write_stale_note(daemon.root)
    daemon.tick("1515")
    daemon.tick("1729")
    titles = [p[0] for p in daemon.pushes]
    assert sum("行情快照落后" in x for x in titles) == 1 and not any("仍在等" in x for x in titles)
    assert "走完会再推送结果" in daemon.pushes[0][1]
    daemon.tick("1730")
    daemon.tick("1732")
    waiting = [p for p in daemon.pushes if "仍在等数据" in p[0]]
    assert len(waiting) == 1, "到17:30推一次进展，不重复"
    assert "14:31:34" in waiting[0][1] and "还没发布" in waiting[0][1] and "08:30" in waiting[0][1]
    _mark_done(daemon.root)
    daemon.running = True
    daemon.tick("1810")
    assert not any("已补齐" in p[0] for p in daemon.pushes), "流水线还在跑（例如核对重算）不算走完"
    daemon.running = False
    daemon.tick("1812")
    assert not any("已补齐" in p[0] for p in daemon.pushes), "旧完成标记不能单独证明已经补齐"
    write_qmt(daemon.root)
    generation = put_plan_generation(daemon.root)
    assert daemon.tick("1814") == "pending"
    daemon.tick("1816")
    assert not daemon.recovered, "已生成计划但仍缺Tushare参考数据，不能发最终计划"
    put_reference(daemon.root, reference())
    assert daemon.tick("1818") == "confirmed"
    daemon.tick("1820")
    daemon.tick("1822")
    done = [p for p in daemon.pushes if "已补齐" in p[0]]
    assert len(done) == 1 and "QMT" in done[0][1]
    assert [entry[:3] for entry in daemon.recovered] == [(S, A, generation)]
    assert not daemon.started and not daemon.repushed


def test_stale_result_reports_tushare_patch_and_skips_old_warning_after_restart(daemon):
    _write_stale_note(daemon.root)
    _mark_done(daemon.root)            # 流水线已经走完后重启（换版）：旧的“快照落后”警告不再推
    write_qmt(daemon.root)
    put_plan_generation(daemon.root)
    (daemon.root / C.REPAIR_NOTE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (daemon.root / C.REPAIR_NOTE_PATH).write_text(json.dumps(
        {"signal_date": S, "daily_patched": {S: 5580}}), encoding="utf-8")
    put_reference(daemon.root, reference())
    assert daemon.tick("1820") == "confirmed"
    daemon.tick("1822")
    titles = [p[0] for p in daemon.pushes]
    assert not any("行情快照落后" in x for x in titles)
    done = [p for p in daemon.pushes if "已补齐" in p[0]]
    assert len(done) == 1 and "5580" in done[0][1] and "Tushare" in done[0][1]


def test_stale_repair_sends_one_verified_plan_without_legacy_repush(daemon):
    _write_stale_note(daemon.root)
    _mark_done(daemon.root)
    write_qmt(daemon.root, limits={PREV: LIMITS[PREV], S: LIMITS[S][:1]})
    put_plan_generation(daemon.root)
    put_reference(daemon.root, reference())
    assert daemon.tick("1820") == "repairing"
    assert not daemon.recovered

    write_qmt(daemon.root)
    generation = put_plan_generation(daemon.root)
    assert daemon.tick("1822") == "corrected"
    daemon.tick("1824")
    daemon.tick("1826")
    assert [entry[:3] for entry in daemon.recovered] == [(S, A, generation)]
    assert not daemon.repushed


def test_verified_stale_plan_retries_when_notification_fails(daemon):
    _write_stale_note(daemon.root)
    _mark_done(daemon.root)
    write_qmt(daemon.root)
    put_plan_generation(daemon.root)
    put_reference(daemon.root, reference())
    daemon.recovery_ok = False
    assert daemon.tick("1820") == "confirmed"
    daemon.tick("1822")
    failed_attempts = len(daemon.recovered)
    assert failed_attempts and not any("已补齐" in title for title, _ in daemon.pushes)

    daemon.recovery_ok = True
    assert daemon.tick("1824") == "confirmed"
    daemon.tick("1826")
    assert len(daemon.recovered) == failed_attempts + 1
    assert sum("已补齐" in title for title, _ in daemon.pushes) == 1


def test_stale_plan_can_be_confirmed_and_sent_after_midnight(daemon):
    _write_stale_note(daemon.root)
    _mark_done(daemon.root)
    write_qmt(daemon.root)
    generation = put_plan_generation(daemon.root)
    assert daemon.tick("2358") == "pending"
    assert not daemon.recovered

    put_reference(daemon.root, reference())
    assert daemon.tick("0002", A) == "confirmed"
    daemon.tick("0004", A)
    assert [entry[:3] for entry in daemon.recovered] == [(S, A, generation)]
    assert not daemon.repushed


def test_no_stale_note_means_no_followup_pushes(daemon):
    _mark_done(daemon.root)
    daemon.tick("1530")
    daemon.tick("1800")
    assert not any("已补齐" in p[0] or "仍在等" in p[0] for p in daemon.pushes)


# ── 计划推送 ─────────────────────────────────────────────────────────────────


def test_push_shows_close_data_line_and_blocked_title(tmp_path, monkeypatch):
    from src.daemon import plans, reports

    sent = []
    monkeypatch.setattr(plans, "PROJECT_ROOT", tmp_path)
    for name, value in {
        "PROJECT_ROOT": tmp_path,
        "_PLAN_PUSH_STATE": tmp_path / "data/state/open_plan_push.json",
        "load_json_config": lambda *_a, **_k: dict(ON),
        "_notify": lambda _e, title, body, **_k: sent.append((title, body)) or True,
        "_ace_gate_mode_for": lambda *_a, **_k: GATE_FULL,
        "_m_plan_line": lambda *_a, **_k: ("", ""),
        "l_plan_line": lambda *_a, **_k: ("", "", {}),
        "now_beijing": lambda: bj(S, "1600"),
        "_last_final_plan": {"action_date": A, "final_buy": {"strategy": "A", "ts_code": "002164.SZ",
                                                              "name": "宁波东力"},
                             "live_sizing": {"shares": 100}, "equity_curve_stop_reason": ""},
        "_format_live_plan_line": lambda *_a, **_k: "A策略 宁波东力",
    }.items():
        monkeypatch.setattr(reports, name, value)
    import src.close_data_check as core

    monkeypatch.setattr(core, "_cutoff_passed", lambda *_a: False)
    reports.push_open_plan_notification("收盘")
    title, body = sent[-1]
    assert title.startswith("📋 明日开仓计划") and "待Tushare" not in body and "核对通过才开仓" in body
    reports.push_open_plan_notification("收盘")
    assert len(sent) == 1                                                   # 去重照旧
    C.write_status(tmp_path, S, {"signal_date": S, "action_date": A, "status": "failed", "summary": "少21只"})
    reports.push_open_plan_notification("收盘", force=True)
    title, body = sent[-1]
    assert title.startswith("⛔ 明日收盘数据核对未通过:ACE、M不开新仓") and "少21只" in body
    plan = dict(reports._last_final_plan, live_sizing={"shares": 100, "ace_gate_mode": "REDUCED"})
    monkeypatch.setattr(reports, "_last_final_plan", plan)                 # 方案甲模式也变了：仍以核对未通过为准
    reports.push_open_plan_notification("收盘", force=True)
    title, body = sent[-1]
    assert title.startswith("⛔ 明日收盘数据核对未通过") and "原定仓预估已失效" not in body and "宁波东力" in body


# ── 参考数据脚本与转发程序调度 ───────────────────────────────────────────────


class FakeSource:
    def __init__(self, limits=None, daily=None, prev_rows=4101):
        self.limits = LIMITS if limits is None else limits
        self.daily = daily_rows() if daily is None else daily
        self.prev_rows = prev_rows

    def get_daily(self, trade_date, fields=None):
        if trade_date == S:
            return pd.DataFrame(self.daily)
        return pd.DataFrame({"ts_code": ["x"] * self.prev_rows})

    def get_limit_list(self, trade_date, limit_type="U", fields=None):
        return pd.DataFrame([dict(r, trade_date=trade_date) for r in self.limits.get(trade_date, [])])

    def _call(self, api, **_k):
        assert api == "stk_limit"
        return pd.DataFrame([{"ts_code": r["ts_code"], "up_limit": 11.0} for r in self.daily])

    def get_stock_basic(self):
        return pd.DataFrame([{"ts_code": r["ts_code"], "name": "正常"} for r in self.daily])


def test_reference_script_publishes_after_two_identical_fetches(tmp_path):
    from scripts import build_close_reference as B

    settings = dict(C.settings_from_config(ON), reference_days=2)
    written = []
    run = lambda source: B.run(S, source=source, settings=settings, limit_fields=None, days=[PREV, S],
                               registry_writer=lambda v, s: written.append(v), output_dir=tmp_path,
                               now=lambda: bj(S, "1700"))
    # 每只收盘价都等于涨停价时，涨停池3只远少于85%：判为没出全
    assert run(FakeSource()) == B.EXIT_NOT_READY and not written
    daily = daily_rows()
    for i, row in enumerate(daily):
        if i not in (1, 2, 3):                                              # 只有涨停池里的3只收在涨停价
            row["close"] = 10.5
    source = FakeSource(daily=daily)
    assert run(source) == B.EXIT_NOT_READY and not written                 # 第一次取到
    assert run(source) == B.EXIT_DONE and len(written) == 1                # 第二次相同才发布
    assert C.decode_feed(written[0])[0]["signal_date"] == S
    assert run(source) == B.EXIT_DONE and len(written) == 1                # 和已发布的相同不重发
    assert run(FakeSource(daily=daily, prev_rows=5000)) == B.EXIT_NOT_READY   # 日线比前一天少太多
    assert run(FakeSource(daily=daily, limits={PREV: [], S: LIMITS[S]})) == B.EXIT_NOT_READY


def test_no_registry_run_never_blocks_formal_publish(tmp_path, monkeypatch):
    """排查用的 --no-registry 连跑两次以后，转发程序正式跑仍要写注册表（以前会被误记成“已发布”而不写）。"""
    import src.data_source as data_source
    from scripts import build_close_reference as B

    daily = daily_rows()
    for i, row in enumerate(daily):
        if i not in (1, 2, 3):
            row["close"] = 10.5
    monkeypatch.setattr(data_source, "TushareDataSource", lambda _path: FakeSource(daily=daily))
    monkeypatch.setattr(B, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(B, "NO_REGISTRY_DIR", tmp_path / "no_registry")
    monkeypatch.setattr(B, "open_days", lambda: [PREV, S])
    monkeypatch.setattr(B, "settings_from_config", lambda _c: dict(C.settings_from_config(ON), reference_days=2))
    written = []
    monkeypatch.setattr(B, "write_registry", lambda value, stamp: written.append(value))
    main = lambda *extra: (monkeypatch.setattr("sys.argv", ["build_close_reference.py", "--signal-date", S, *extra]),
                           B.main())[1]
    assert main("--no-registry") == B.EXIT_NOT_READY
    assert main("--no-registry") == B.EXIT_DONE and not written           # 排查跑只留档
    assert (tmp_path / "no_registry" / ("published_%s.json" % S)).is_file()
    assert not list(tmp_path.glob("*.json"))                              # 正式目录没有任何记录
    assert main() == B.EXIT_NOT_READY and not written                     # 正式跑照常两次相同才发布
    assert main() == B.EXIT_DONE and len(written) == 1
    assert (tmp_path / ("published_%s.json" % S)).is_file()


FORWARDER = Path(__file__).resolve().parents[1] / "qmt_native_phase0" / "qmt_notify_forwarder.py"
_spec = importlib.util.spec_from_file_location("qmt_notify_forwarder_close_ref_test", FORWARDER)
F = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(F)
DAYS = ["20261208", "20261209", "20261210", "20261211"]


def test_forwarder_reference_window():
    at = lambda day, hhmm: dt.datetime.strptime(day + hhmm, "%Y%m%d%H%M").replace(tzinfo=F.BJ)
    assert F.close_ref_window(at(S, "1539"), DAYS) == ""                     # 前一天的取到当天08:40，当天的15:40起
    assert F.close_ref_window(at(S, "0839"), DAYS) == PREV
    assert F.close_ref_window(at(S, "0840"), DAYS) == ""
    assert F.close_ref_window(at(S, "1540"), DAYS) == S
    assert F.close_ref_window(at(A, "0200"), DAYS) == S
    assert F.close_ref_window(at("20261212", "1000"), DAYS) == "20261211"    # 周末补最近交易日


class _Proc:
    def __init__(self, code):
        self.returncode = code

    def poll(self):
        return self.returncode


def test_forwarder_runs_until_published_then_hourly_until_23(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "CHECKS_DIR", tmp_path)
    monkeypatch.setattr(F, "CLOSE_REF", FORWARDER)
    monkeypatch.setattr(F, "close_check_on", lambda: True)
    launched = []

    def popen(cmd, **_k):
        launched.append(cmd)
        return _Proc(3 if len(launched) == 1 else 0)

    runner, now = {}, dt.datetime(2026, 12, 9, 16, 0, tzinfo=F.BJ)
    clock = Mock(wraps=time)
    clock.time.return_value = now.timestamp()
    monkeypatch.setattr(F, "time", clock)
    F.maybe_run_close_reference("live", runner, now=now, days=DAYS, popen=popen)
    assert launched[0][-2:] == ["--signal-date", S]
    clock.time.return_value += 299
    F.maybe_run_close_reference("live", runner, now=now, days=DAYS, popen=popen)    # 未满5分钟不重查
    assert len(launched) == 1 and not (tmp_path / ("close_ref_done_%s.json" % S)).exists()
    clock.time.return_value += 1
    F.maybe_run_close_reference("live", runner, now=now, days=DAYS, popen=popen)
    F.maybe_run_close_reference("live", runner, now=now, days=DAYS, popen=popen)    # 返回0 → 发布标记
    assert len(launched) == 2 and (tmp_path / ("close_ref_done_%s.json" % S)).exists()
    clock.time.return_value += 3599
    F.maybe_run_close_reference("live", runner, now=now, days=DAYS, popen=popen)
    assert len(launched) == 2                                                      # 发布后改成每小时
    clock.time.return_value += 1
    F.maybe_run_close_reference("live", runner, now=now, days=DAYS, popen=popen)
    assert len(launched) == 3
    runner["ref_proc"], runner["ref_started"] = None, 0
    F.maybe_run_close_reference("live", runner, now=dt.datetime(2026, 12, 9, 23, 5, tzinfo=F.BJ), days=DAYS,
                                popen=popen)
    assert len(launched) == 3                                                      # 发布后23:00以后不再取
    monkeypatch.setattr(F, "close_check_on", lambda: False)
    F.maybe_run_close_reference("live", {}, now=dt.datetime(2026, 12, 10, 16, 0, tzinfo=F.BJ), days=DAYS,
                                popen=popen)
    assert len(launched) == 3                                                      # 配置没打开不跑


def test_forwarder_reference_failure_never_stops_other_duties(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "CHECKS_DIR", tmp_path)
    monkeypatch.setattr(F, "CLOSE_REF", FORWARDER)
    monkeypatch.setattr(F, "close_check_on", lambda: True)
    logged = []
    monkeypatch.setattr(F, "log", logged.append)

    def popen(cmd, **_k):
        raise OSError("磁盘满")

    runner, now = {}, dt.datetime(2026, 12, 9, 16, 0, tzinfo=F.BJ)
    for _ in range(3):                                                    # 不抛出，主循环照常往下走
        F.run_close_reference_safely("live", runner, now=now, days=DAYS, popen=popen)
    failures = [line for line in logged if "scheduling failed" in line]
    assert len(failures) == 1 and "磁盘满" in failures[0]                  # 同一个错误只记一次
    F.run_close_reference_safely("live", runner, now=dt.datetime(2026, 12, 9, 10, 0, tzinfo=F.BJ), days=DAYS,
                                 popen=popen)
    assert "ref_error" not in runner                                      # 恢复正常后清掉，下次出错再记


class _HungFetch:
    """一直不结束的取数程序；dies=False 表示连结束都结束不了。"""

    def __init__(self, dies=True):
        self.returncode, self.killed, self.dies = None, 0, dies

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed += 1
        if self.dies:
            self.returncode = -9

    def wait(self, timeout):
        if self.returncode is None:
            raise F.subprocess.TimeoutExpired("ref", timeout)
        return self.returncode


@pytest.fixture
def ref_clock(monkeypatch, tmp_path):
    """给定北京时间调用一次取数调度；时间、启动的进程、推送和日志都可以查。"""
    monkeypatch.setattr(F, "CHECKS_DIR", tmp_path)
    monkeypatch.setattr(F, "CLOSE_REF", FORWARDER)
    monkeypatch.setattr(F, "close_check_on", lambda: True)
    logged, procs, pushed, runner = [], [], [], {}
    monkeypatch.setattr(F, "log", logged.append)
    clock = Mock(wraps=time)
    monkeypatch.setattr(F, "time", clock)

    def at(hh, mm, ss=0, day=9, *, dies=True):
        now = dt.datetime(2026, 12, day, hh, mm, ss, tzinfo=F.BJ)
        clock.time.return_value = now.timestamp()
        F.run_close_reference_safely(
            "live", runner, now=now, days=DAYS, popen=lambda cmd, **kw: procs.append(_HungFetch(dies)) or procs[-1],
            push=lambda title, body, alert: pushed.append((title, body)) or True)

    at.procs, at.pushed, at.runner, at.logged, at.dir = procs, pushed, runner, logged, tmp_path
    return at


def test_stuck_reference_fetch_is_stopped_and_restarted(ref_clock):
    ref_clock(16, 0)
    ref_clock(16, 19, 59)                                                 # 平时 9～77 秒：20 分钟内不动它
    assert len(ref_clock.procs) == 1 and not ref_clock.procs[0].killed and ref_clock.pushed == []
    ref_clock(16, 20)
    assert ref_clock.procs[0].killed == 1 and len(ref_clock.procs) == 2   # 结束后同一轮就重来
    (title, body), = ref_clock.pushed
    assert title == "⚠️ 收盘数据核对取数卡住，已自动重来" and S in body and "20分钟" in body
    ref_clock(16, 40)
    assert len(ref_clock.procs) == 3 and len(ref_clock.pushed) == 1       # 又卡住：再重来，同一个信号日只推一次


def test_stuck_reference_fetch_at_night_waits_until_morning_to_push(ref_clock):
    ref_clock(23, 10)
    ref_clock(23, 30)
    ref_clock(6, 40, day=10)
    assert len(ref_clock.procs) == 3 and ref_clock.pushed == []           # 夜里照样重来，只记日志
    assert sum("still running" in line for line in ref_clock.logged) == 2
    ref_clock(7, 0, day=10)
    assert len(ref_clock.procs) == 4 and len(ref_clock.pushed) == 1
    ref_clock(8, 45, day=10)                                              # 08:40 以后只结束，不再启动
    assert ref_clock.procs[-1].killed == 1 and len(ref_clock.procs) == 4


def test_stuck_hourly_recheck_after_publish_waits_for_the_next_hour(ref_clock):
    (ref_clock.dir / ("close_ref_done_%s.json" % S)).write_text("{}", encoding="utf-8")
    ref_clock(18, 0)
    ref_clock(18, 20)
    assert ref_clock.procs[0].killed == 1 and len(ref_clock.procs) == 1   # 已发布过，按原来每小时一次再取
    ref_clock(19, 0)
    assert len(ref_clock.procs) == 2


def test_reference_fetch_that_cannot_be_stopped_keeps_its_slot(ref_clock):
    ref_clock(16, 0, dies=False)
    ref_clock(16, 20)
    ref_clock(16, 30)
    assert len(ref_clock.procs) == 1 and ref_clock.pushed == []           # 结束不了就不另开第二个，下一轮再试
    assert sum("scheduling failed" in line for line in ref_clock.logged) == 1


def test_stale_note_wording_follows_how_the_collector_got_todays_bars(daemon):
    """采集从QMT服务器下载补齐了：警告和结果都写明；服务器还没有：17:30的进展写明。"""
    note = {"trade_date": S, "count": 5580, "first_count": 5580, "earliest": "14:25:56", "latest": "14:31:34",
            "min_clock": "15:00:00", "resolved": True, "downloaded": 5580}
    (daemon.root / C.STALE_NOTE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (daemon.root / C.STALE_NOTE_PATH).write_text(json.dumps(note), encoding="utf-8")
    daemon.tick("1530")
    assert "改从QMT服务器下载当天日线" in daemon.pushes[0][0] and "已从QMT服务器取到当天日线" in daemon.pushes[0][1]
    _mark_done(daemon.root)
    write_qmt(daemon.root)
    put_plan_generation(daemon.root)
    put_reference(daemon.root, reference())
    assert daemon.tick("1545") == "confirmed"
    daemon.tick("1547")
    done = [p for p in daemon.pushes if "已补齐" in p[0]]
    assert len(done) == 1 and "5580" in done[0][1] and "QMT" in done[0][1]


def test_waiting_note_says_how_many_bars_are_still_missing(daemon):
    note = {"trade_date": S, "count": 1200, "first_count": 5580, "earliest": "14:25:56", "latest": "14:31:34",
            "min_clock": "15:00:00"}
    (daemon.root / C.STALE_NOTE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (daemon.root / C.STALE_NOTE_PATH).write_text(json.dumps(note), encoding="utf-8")
    daemon.tick("1515")
    assert "5580只股票的行情快照停在15:00:00以前" in daemon.pushes[0][1] and "15:35起从QMT服务器逐只下载" in daemon.pushes[0][1]
    daemon.tick("1731")
    waiting = [p for p in daemon.pushes if "仍在等数据" in p[0]]
    assert len(waiting) == 1 and "还差1200只没取到" in waiting[0][1]



@pytest.mark.parametrize("stale", [False, True])
def test_pipeline_hands_only_stale_days_to_verified_plan_notice(daemon, monkeypatch, stale):
    from src.daemon import pipeline

    if stale:
        _write_stale_note(daemon.root)
    day = dt.date(2026, 12, 9)
    for name in ("_date_in_scored", "_has_signal_for_date", "report_next_trade_factor_readiness",
                 "mark_close_plan_generation"):
        monkeypatch.setattr(pipeline, name, lambda *_args: True)
    for name in ("_alert_if_stop_decision_stale", "_log_close_pipeline_candidate_summary",
                 "report_next_day_candidates", "report_signal_readiness_summary", "_log_decision_chain_summary",
                 "mark_post_market_done", "_notify"):
        monkeypatch.setattr(pipeline, name, lambda *_a, **_kw: None)
    monkeypatch.setattr(pipeline, "PROJECT_ROOT", daemon.root)
    monkeypatch.setattr(pipeline, "_checklist_data_quality_blocked", lambda _day: False)
    monkeypatch.setattr(pipeline, "_equity_curve_stop_decision_fresh", lambda _day: (True, A))
    monkeypatch.setattr(pipeline, "next_n_trade_days", lambda _day, _n: dt.date(2026, 12, 10))
    monkeypatch.setattr(pipeline, "load_positions", list)
    monkeypatch.setattr(pipeline, "load_json_config", lambda _path: {})
    sent = []
    monkeypatch.setattr(pipeline, "push_open_plan_notification", sent.append)
    assert pipeline._post_market_finish(False, S, [], day, None, close_settings={"enabled": True})
    assert sent == ([] if stale else ["收盘"])
