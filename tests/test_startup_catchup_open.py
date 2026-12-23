"""开盘前后重启时的开仓补检（2026-12-23，用户同意）。

以前：任何一族有持仓（例如L隔夜仓），A/C的补检就整个跳过；L、M在09:26~09:35重启又没有今天记录时，当天静默不开；
启动补检耗时会把紧跟着的09:20/09:26节点跳过去；竞价单报出后、存状态前重启，会当成没买再选一遍、买两份。
"""
from __future__ import annotations

import datetime
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src.daemon import buy_l, buy_m, jobs, scheduler
from src.trade_intent_store import TradeIntentSpec, TradeIntentStore
from tests import test_ace_m_l_execution as execution
from tests.daemon_testing import patch_daemon

BJ = ZoneInfo("Asia/Shanghai")
DAY = "20260921"
LEGS = [(buy_l, "l", "L"), (buy_m, "m", "M")]


def at(h, m, s=0):
    return datetime.datetime(2026, 9, 21, h, m, s, tzinfo=BJ)


# ── 各时段补什么 ─────────────────────────────────────────────────────────────
@pytest.fixture
def catchup(monkeypatch):
    calls = []
    state = SimpleNamespace(held=set(), plan=object(), framework="ace_m_l", trade_day=True)

    def record(name, effect=None):
        def run(*args):
            calls.append((name, *args) if args else name)
            if effect:
                effect()
        return run

    premarket = SimpleNamespace(start_auction=record("竞价"))
    monkeypatch.setattr(scheduler, "is_trade_day", lambda _d: state.trade_day)
    monkeypatch.setattr(scheduler, "framework_from_config", lambda: state.framework)
    monkeypatch.setattr(scheduler, "read_cached_combined_decisions", lambda: state.plan)
    monkeypatch.setattr(scheduler, "has_open_local_position",
                        lambda family=None: bool(state.held & {family} if family else state.held))
    monkeypatch.setattr(scheduler, "job_preopen_plan", record("生成计划", lambda: setattr(state, "plan", object())))
    monkeypatch.setattr(scheduler, "startup_catchup_opening_buy", record("A/C"))
    monkeypatch.setattr(scheduler, "startup_catchup_ml", record("L、M"))
    monkeypatch.setattr(scheduler, "notify_ml_not_started", record("漏开提醒"))

    def run(now):
        calls.clear()
        scheduler._startup_catchup(premarket, now, Mock())
        return list(calls)

    return SimpleNamespace(run=run, state=state)


@pytest.mark.parametrize("now, expected", [
    (at(8, 30), ["A/C"]),
    (at(9, 10), ["A/C"]),
    (at(9, 19, 59), ["A/C"]),
    (at(9, 20), ["竞价"]),                                   # 和09:20定时任务同一条路：平仓检查，ACE→L→M
    (at(9, 24, 59), ["竞价"]),
    (at(9, 25), ["A/C"]),                                    # L、M 由09:26定时任务照常处理
    (at(9, 26), ["L、M", "A/C"]),
    (at(9, 34, 59), ["L、M", "A/C"]),
    (at(9, 35), ["A/C", ("漏开提醒", "程序启动")]),            # 09:35起不补开，只提醒
    (at(14, 39, 59), ["A/C", ("漏开提醒", "程序启动")]),
    (at(14, 40), ["A/C"]),
])
def test_each_restart_time_does_the_right_catch_up(catchup, now, expected):
    assert catchup.run(now) == expected


def test_overnight_l_position_no_longer_blocks_a_and_c(catchup):
    catchup.state.held = {"L"}
    assert catchup.run(at(9, 32)) == ["L、M", "A/C"]
    catchup.state.held = {"ACE", "L"}
    assert catchup.run(at(9, 32)) == ["L、M"]                 # ACE自己有仓才跳过A/C；L、M仍各看各的
    catchup.state.framework, catchup.state.held = "ace_m", {"M"}
    assert catchup.run(at(9, 32)) == ["L、M"]                 # 旧框架口径不变：账户有仓就跳过A/C


def test_plan_is_generated_before_l_and_m_are_sized(catchup):
    """没有计划文件时会把ACE当成空闲，M 可能多开，所以先生成计划。"""
    catchup.state.plan = None
    assert catchup.run(at(9, 28)) == ["生成计划", "L、M", "A/C"]
    catchup.state.plan = None
    assert catchup.run(at(9, 25, 30)) == ["生成计划", "A/C"]


def test_non_trade_day_does_nothing(catchup):
    catchup.state.trade_day = False
    assert catchup.run(at(9, 21)) == []


# ── 日程不漏节点 ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("started, now, first", [
    (at(9, 19, 50), at(9, 20, 20), datetime.time(9, 20)),    # 补检用了30秒：09:20照常执行，不跳到09:23
    (at(9, 20, 5), at(9, 20, 40), datetime.time(9, 23)),     # 09:20由补检做过，不重复
    (at(9, 25, 40), at(9, 26, 15), datetime.time(9, 26)),
])
def test_first_scheduled_job_follows_the_start_of_catch_up(monkeypatch, started, now, first):
    seen = []

    def run_job(scheduled_time, *, premarket):
        seen.append((scheduled_time, premarket))
        raise SystemExit

    premarket, clock = object(), SimpleNamespace(now=now)
    monkeypatch.setattr(scheduler, "now_beijing", lambda: clock.now)
    monkeypatch.setattr(scheduler, "_sleep_until_beijing",
                        lambda due, max_wait: setattr(clock, "now", max(clock.now, at(due.hour, due.minute))))
    monkeypatch.setattr(scheduler, "is_trade_day", lambda _d: True)
    monkeypatch.setattr(scheduler, "write_heartbeat", lambda *_a, **_k: None)
    monkeypatch.setattr(scheduler, "has_open_local_position", lambda family=None: False)
    monkeypatch.setattr(scheduler, "run_job", run_job)
    monkeypatch.setattr(scheduler.time, "monotonic", Mock(side_effect=range(0, 10 ** 6, 1000)))
    monkeypatch.setattr(scheduler.time, "sleep", lambda _s: None)
    with patch_daemon("_last_account_has_position", False), pytest.raises(SystemExit):
        scheduler._run_schedule_loop(Mock(), premarket, started)
    assert seen == [(first, premarket)]


# ── 只补没有今天记录的 ───────────────────────────────────────────────────────
def test_only_legs_without_todays_record_are_caught_up(monkeypatch):
    """有今天记录的，补仓线程已在启动时恢复；再跑一遍会两边各拿一份状态互相覆盖。"""
    monkeypatch.setattr(jobs, "today_beijing", lambda: datetime.date(2026, 9, 21))
    states = {"L": {"date": DAY, "items": [{"stage": "auction"}]}, "M": {"date": "20260918", "items": [{"stage": "pov"}]}}
    monkeypatch.setattr(jobs, "_l_load_state", lambda: states["L"])
    monkeypatch.setattr(jobs, "_m_load_state", lambda: states["M"])
    ran = []
    monkeypatch.setattr(jobs, "job_l_after_auction", lambda: ran.append("L"))
    monkeypatch.setattr(jobs, "job_m_after_auction", lambda: ran.append("M"))
    jobs.startup_catchup_ml()
    assert ran == ["M"]
    states["L"] = {}
    ran.clear()
    jobs.startup_catchup_ml()
    assert ran == ["L", "M"]                                   # 先L后M，M定仓时看得到L的预留


# ── 有计划却没有任何执行记录：推送 ───────────────────────────────────────────
class Notice:
    def __init__(self, monkeypatch):
        self.case = execution.LExecutionTests()
        self.case.setUp()
        self.pushes, self.keys = [], []
        self.decisions, self.positions = None, []
        monkeypatch.setattr(jobs, "_notify_once_per",
                            lambda key, _sec, title, body, **k: self.keys.append(key) or self.pushes.append((title, body, k)))

    def run(self):
        self.pushes.clear()
        self.keys.clear()
        self.case._run(lambda: jobs.notify_ml_not_started("09:35核查"), self.case._adapter(), now=at(9, 35),
                       decisions=self.decisions, positions=self.positions)
        return [title for title, _, _ in self.pushes]


@pytest.fixture
def notice(monkeypatch):
    n = Notice(monkeypatch)
    yield n
    n.case.tearDown()


def test_planned_but_never_started_is_pushed(notice):
    assert notice.run() == ["⚠️ L今天错过开仓", "⚠️ M今天错过开仓"]
    title, body, kwargs = notice.pushes[0]
    assert "300100.SZ" in body and "09:35以后不补开" in body and kwargs == {"level": "timeSensitive"}
    assert notice.keys == [f"not_started:L:{DAY}", f"not_started:M:{DAY}"]   # 同一天只推一次


def test_no_push_when_the_leg_has_a_record_holds_a_position_or_has_no_plan(notice):
    notice.case.l_state.write_text(json.dumps({"date": DAY, "items": [{"stage": "pov", "done": True}]}), encoding="utf-8")
    assert notice.run() == ["⚠️ M今天错过开仓"]
    notice.positions = [{"strategy_leg": "M", "ts_code": "300009.SZ", "status": "open", "buy_date": "20260918"}]
    assert notice.run() == []
    notice.positions, notice.case.m_signal = [], None
    assert notice.run() == []


def test_m_is_not_reported_when_ace_is_planned_or_holding(notice):
    notice.case.signal = None
    notice.decisions = pd.DataFrame([{"action": "ALLOW_ABC_BUY_PREVIEW", "strategy_leg": "A", "side": "BUY",
                                      "ts_code": "000001.SZ"}])
    assert notice.run() == []
    notice.decisions = None
    notice.positions = [{"strategy_leg": "C", "ts_code": "000001.SZ", "status": "open", "buy_date": "20260918"}]
    assert notice.run() == []
    notice.positions = []
    assert notice.run() == ["⚠️ M今天错过开仓"]


def test_check_failure_never_breaks_the_schedule(notice):
    with patch.object(jobs, "l_unstarted_signal", side_effect=RuntimeError("读不了")):
        assert notice.run() == []


# ── 竞价单已报出、状态没存下来就重启 ─────────────────────────────────────────
def submitted(store, leg, code="300100.SZ", *, day=DAY, source="", steps=("SUBMITTED",), qty=2100, price=11.36):
    row = store.create_intent(TradeIntentSpec(
        idempotency_key=f"{leg}|{day}|{code}|{source}", account_fingerprint="acct", strategy_leg=leg, side="BUY",
        ts_code=code, business_date=day, signal_date="20260918", planned_exit_date="20260922", purpose="OPEN",
        source_key=source or f"{leg}_AUCTION|{day}|{code}", target_qty=qty, limit_price=price, metadata={"name": "龙一"}))
    for step in ("VALIDATED", "PREPARED", "SUBMITTING"):
        store.transition_intent(row["intent_id"], step)
    for step in steps:
        store.transition_intent(row["intent_id"], step, broker_order_id="oid9",
                                **({"filled_qty": qty, "filled_amount": qty * 11.0} if step == "FILLED" else {}))


class Restart:
    def __init__(self, module, prefix, leg, store):
        self.module, self.prefix, self.leg = module, prefix, leg
        self.case = execution.LExecutionTests()
        self.case.setUp()
        if leg == "M":
            self.case.signal = None
        self.store = store
        self.adapter = self.case._adapter(open_price=11.0, last=11.0)

    def run(self, name, now, **kw):
        with patch_daemon("_trade_intent_store", lambda: self.store), \
                patch_daemon("_exit_account_fingerprint", lambda: "acct"):
            self.case._run(getattr(self.module, name.replace("*", self.prefix)), self.adapter, now=now, **kw)
        path = self.case.l_state if self.leg == "L" else self.case.m_state
        return json.loads(path.read_text(encoding="utf-8"))["items"][0] if path.exists() else None


@pytest.fixture(params=LEGS, ids=["L", "M"])
def restart(request, tmp_path):
    r = Restart(*request.param, TradeIntentStore(tmp_path / "events.sqlite3"))
    yield r
    r.case.tearDown()


@pytest.mark.parametrize("name, now", [("job_*_premarket_buy", at(9, 21)), ("job_*_after_auction", at(9, 26, 10))])
def test_order_sent_before_the_crash_is_taken_over_not_repeated(restart, name, now):
    submitted(restart.store, restart.leg)
    item = restart.run(name, now)
    assert restart.adapter.orders == []                       # 不重报
    assert (item["stage"], item["auction_order_id"], item["auction_qty"], item["auction_price"]) == ("auction", "oid9", 2100, 11.36)
    assert item["target_amount"] == pytest.approx(2100 * 11.36) and item["exit_date"] == "20260922"
    # 竞价全部成交后只记一次账，剩余目标只有原单冻结的差额，不会再买一份
    restart.adapter.fills["oid9"] = [SimpleNamespace(filled_qty=2100, avg_price=11.0, is_terminal=True, status_code=56)]
    state = {"date": DAY, "items": [item]}
    with patch_daemon("_trade_intent_store", lambda: restart.store), \
            patch_daemon("_confirm_fill", side_effect=lambda *a, **k: SimpleNamespace(
                filled_qty=a[2], avg_price=11.0, is_terminal=True, status_code=56)):
        restart.case._run(lambda: getattr(restart.module, f"_{restart.prefix}_pov_round")(state, {}, restart.case.config, DAY),
                          restart.adapter, now=at(9, 30, 10))
    assert [r["shares"] for r in restart.case.recorded] == [2100]
    assert sum(o.quantity * o.price for o in restart.adapter.orders) <= 2100 * (11.36 - 11.0) + 1e-6


@pytest.mark.parametrize("kwargs", [
    {"day": "20260918"},                                      # 上个交易日的单
    {"source": "X_POV|20260921|300100.SZ|1"},                  # 不是竞价单
    {"steps": ("REJECTED",)},                                 # 已是终态：没有在途委托
])
def test_other_intents_are_not_taken_over(restart, kwargs):
    submitted(restart.store, restart.leg, **kwargs)
    item = restart.run("job_*_premarket_buy", at(9, 21))
    assert len(restart.adapter.orders) == 1 and item["auction_order_id"] == "oid1"


def test_filled_auction_order_already_in_positions_is_not_bought_again(restart):
    """竞价已全部成交：启动恢复会把成交补进持仓，本族有持仓就不再开。"""
    submitted(restart.store, restart.leg, steps=("SUBMITTED", "FILLED"))
    held = [{"strategy_leg": restart.leg, "ts_code": "300100.SZ", "status": "open", "buy_date": DAY, "shares": 2100,
             "buy_price": 11.0}]
    assert restart.run("job_*_after_auction", at(9, 26, 10), positions=held) is None
    assert restart.adapter.orders == []
