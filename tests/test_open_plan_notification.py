"""开仓计划展示回归：使用真实推送拼装，所有账户/配置/持仓输入均隔离。"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.daemon import plan_notice, reports
from src.open_plan_notification import _m_budget_preview
from src.strategy_l import L_VERSION
from src.strategy_m import M_VERSION, M_VERSION_RET5


@pytest.fixture
def notice(tmp_path, monkeypatch):
    equity = 68126.44
    env = SimpleNamespace(
        mode="REDUCED", positions=[], now=datetime(2026, 11, 17, 16, 0), streak=1.0, l_signal=None,
        config={"portfolio_framework": "ace_m", "strategy_m": {"enabled": True},
                "live_trade": {"cash_buffer_amount": 1000}},
        signal={"m_version": M_VERSION, "status": "SIGNAL_READY", "signal_date": "20261117",
                "planned_buy_date": "20261118", "candidates": [
                    {"ts_code": "301288.SZ", "name": "清研环境", "rank": 1}]},
        plan={"action_date": "20261118", "signal_date": "20261117",
              "final_buy": {"strategy": "E", "ts_code": "002652.SZ", "name": "扬子新材", "shares": 3000},
              "live_sizing": {"shares": 3000, "order_price": 4.84, "target_amount": equity * .20,
                              "min_acceptable_amount": equity * .20 * .80 / .825,
                              "hard_cap_amount": equity * .225, "available_cash": equity,
                              "total_asset": equity, "ace_market_value": 0,
                              "risk_flags": "", "ace_gate_mode": "REDUCED"}},
    )
    env.notify = Mock(return_value=False)
    env.broker = Mock(side_effect=AssertionError("通知展示不得新增券商查询"))
    env.state = tmp_path / "data/state/open_plan_push.json"
    monkeypatch.setattr(reports, "_PLAN_PUSH_STATE", env.state)
    monkeypatch.setattr(reports, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(reports, "_qmt_get", env.broker)
    monkeypatch.setattr(reports, "_notify", env.notify)
    monkeypatch.setattr(reports, "logger", Mock(return_value=Mock()))
    monkeypatch.setattr(reports, "_ace_gate_mode_for", lambda _day: env.mode)
    monkeypatch.setattr(reports, "now_beijing", lambda: env.now)
    monkeypatch.setattr(reports, "load_positions", lambda: deepcopy(env.positions))
    monkeypatch.setattr(reports, "load_json_config", lambda *_args, **_kwargs: deepcopy(env.config))
    def has_open(family, day=""):
        return any(p.get("status") in {"open", "sell_pending"}
                   and (p.get("strategy_leg") in {"A", "C", "E"} if family == "ACE"
                        else p.get("strategy_leg") == family) for p in env.positions)

    monkeypatch.setattr(reports, "has_open_local_position", has_open)
    monkeypatch.setattr(reports, "M_SIGNAL_RECENT_PATH", tmp_path / "reports/strategy_m/m_signals_recent.json")
    monkeypatch.setattr(plan_notice, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(plan_notice, "L_SIGNAL_RECENT_PATH", tmp_path / "reports/strategy_l/l_signals_recent.json")
    monkeypatch.setattr(plan_notice, "load_json_config", lambda *_args, **_kwargs: deepcopy(env.config))
    monkeypatch.setattr(plan_notice, "now_beijing", lambda: env.now)
    monkeypatch.setattr(plan_notice, "load_positions", lambda: deepcopy(env.positions))
    monkeypatch.setattr(plan_notice, "has_open_local_position", has_open)
    monkeypatch.setattr(plan_notice, "loss_streak_multiplier_for", lambda *_args: env.streak)
    monkeypatch.setattr(plan_notice, "logger", Mock(return_value=Mock()))

    def signal_for_path(path, _action):
        name = Path(path).name
        if name == "m_signals_recent.json":
            return deepcopy(env.signal)
        if name == "l_signals_recent.json":
            return deepcopy(env.l_signal)
        raise AssertionError("测试未隔离的信号路径：%s" % path)

    monkeypatch.setattr("src.rolling_signal_store.latest_signal_for_buy_date", signal_for_path)

    def push(occasion="收盘"):
        before = deepcopy((env.plan, env.signal, env.l_signal, env.positions, env.config))
        monkeypatch.setattr(reports, "_last_final_plan", env.plan)
        env.notify.reset_mock()
        reports.push_open_plan_notification(occasion)
        assert env.notify.call_count == 1
        assert (env.plan, env.signal, env.l_signal, env.positions, env.config) == before
        env.broker.assert_not_called()
        assert not env.state.exists()
        return env.notify.call_args.args[1:3]

    env.push = push
    yield env
    env.broker.assert_not_called()
    assert not env.state.exists()


@pytest.mark.parametrize("occasion,label", [("收盘", "明日"), ("早盘", "今日")])
def test_combined_plan_displays_two_stocks_and_m_amount_from_same_snapshot(notice, occasion, label):
    title, body = notice.push(occasion)
    assert f"{label}开仓计划（预计2只）" in title
    assert "E 扬子新材＋M 清研环境" in title
    assert "方案甲停手期" in title
    assert "预估开仓约1.19万（占总资产17.5%，执行前重算）" in body
    assert "09:20限价预挂（最高为涨停价减0.01元）" in body and "开盘涨停则换下一只" in body
    assert "计划实际开仓1.36万（目标20%" in body
    assert body.startswith("【方案甲停手期·ACE缩仓执行】")


def test_full_ace_plan_leaves_m_its_full_rule_share(notice):
    notice.mode = "FULL"
    notice.config["live_trade"]["cash_buffer_amount"] = 0  # ACE 70% + M 17.5% 不到 99.5%，M 拿满规则比例。
    live = notice.plan["live_sizing"]
    live.update(ace_gate_mode="FULL", target_amount=live["total_asset"] * .70,
                min_acceptable_amount=live["total_asset"] * .70 * .80 / .825, hard_cap_amount=live["total_asset"] * .70)
    title, body = notice.push()
    assert "预计2只" in title
    assert "预估开仓约1.19万（占总资产17.5%，执行前重算）" in body
    assert "规则仓位上限为总资产17.5%" in body


def test_full_ace_reserve_does_not_shrink_to_capacity_limited_notification_target(notice):
    notice.mode = "FULL"
    notice.plan["live_sizing"].update(
        ace_gate_mode="FULL", total_asset=100000, available_cash=30000,
        target_amount=10000, ace_market_value=0, m_market_value=0,
    )
    title, body = notice.push()
    assert "预计2只" not in title
    assert "预估可用预算0元，不开新M" in body


def test_locked_old_position_m_budget_matches_rule_reserve_and_total_cap(notice):
    # 停牌锁住的旧仓占 15%：M 只剩 99.5% − 15% − 70%。
    notice.mode = "FULL"
    notice.config["live_trade"]["cash_buffer_amount"] = 0
    notice.plan["live_sizing"].update(
        ace_gate_mode="FULL", total_asset=100000, available_cash=85000,
        target_amount=70000, ace_market_value=0, m_market_value=15000,
    )
    _title, body = notice.push()
    assert "预估开仓约1.45万（占总资产14.5%，执行前重算）" in body


def test_locked_old_position_default_buffer_can_bind_before_total_cap(notice):
    notice.mode = "FULL"
    notice.plan["live_sizing"].update(
        ace_gate_mode="FULL", total_asset=100000, available_cash=85000,
        target_amount=70000, ace_market_value=0, m_market_value=15000,
    )
    _title, body = notice.push()
    assert "预估开仓约1.40万（占总资产14%，执行前重算）" in body


@pytest.mark.parametrize("issue", ["zero_shares", "expired"])
def test_zero_seed_or_expired_ace_plan_does_not_release_rule_reserve_to_m(notice, issue):
    notice.mode = "FULL"
    notice.config["live_trade"]["cash_buffer_amount"] = 0
    notice.plan["live_sizing"].update(
        ace_gate_mode="FULL", total_asset=100000, available_cash=85000,
        target_amount=10000, ace_market_value=0, m_market_value=15000,
    )
    if issue == "zero_shares":
        notice.plan["live_sizing"]["shares"] = 0
    else:
        notice.plan["execution_expired"] = True
    title, body = notice.push()
    assert "预计2只" not in title
    m_body = body.split("M计划：", 1)[1]
    assert "预估开仓约1.45万（占总资产14.5%，执行前重算）" in m_body
    assert "规则仓位上限为总资产17.5%" in m_body
    assert "70%" not in m_body


@pytest.mark.parametrize("clock, closed", [("10:29:59", False), ("10:30:00", True)])
def test_m_window_boundary_does_not_report_closed_plan_as_second_stock(notice, clock, closed):
    notice.now = datetime.fromisoformat(f"2026-11-18T{clock}")
    title, body = notice.push("早盘")
    assert ("预计2只" not in title) if closed else ("预计2只" in title)
    if closed:
        assert "M：原计划开仓窗口已结束，不新增M持仓" in body


def test_cash_buffer_and_ace_reserve_constrain_m_amount(notice):
    notice.plan["live_sizing"]["available_cash"] = 18000
    notice.config["live_trade"]["cash_buffer_amount"] = 3000
    _title, body = notice.push()
    assert "预估开仓约0.14万（占总资产2.02%，执行前重算）" in body
    assert "预估开仓约1.19万" not in body


def test_no_m_budget_does_not_count_second_stock(notice):
    notice.plan["live_sizing"]["available_cash"] = 1000
    title, body = notice.push()
    assert "预计2只" not in title and "预计1只" in title
    assert "预估可用预算0元，不开新M" in body
    assert "清研环境" not in title


def test_missing_snapshot_never_uses_initial_capital_as_m_amount(notice):
    notice.plan["live_sizing"] = None
    notice.config["position"] = {"initial_cash": 500000}
    title, body = notice.push()
    assert "预计2只" in title
    m_body = body.split("M计划：", 1)[1]
    assert "预估金额待执行前定仓" in m_body
    assert "预估开仓约" not in m_body and "8.75万" not in m_body


@pytest.mark.parametrize("issue", ["expired", "buy_guard", "halt_invalid", "zero_shares", "gate_changed"])
def test_known_ace_block_is_never_counted_as_second_stock(notice, issue):
    if issue == "expired":
        notice.plan["execution_expired"] = True
    elif issue == "buy_guard":
        notice.plan["execution_block_reason"] = "TEST_BUY_GATE_BLOCKED"
    elif issue == "halt_invalid":
        notice.mode = "BLOCKED"
        notice.plan["equity_curve_stop_reason"] = "判定文件过期"
    elif issue == "zero_shares":
        notice.plan["live_sizing"]["shares"] = 0
    else:
        notice.mode = "FULL"  # 缓存仍为停手期，金额不能冒充新状态。
    title, body = notice.push()
    assert "预计2只" not in title
    if issue == "buy_guard":
        assert "TEST_BUY_GATE_BLOCKED" in body
        assert "另有M开仓计划" not in title and "M不开新仓" in body
    if issue == "gate_changed":
        assert "原定仓预估已失效" in body
        assert "预估金额待执行前定仓" in body
        assert "预估开仓约1.19万" not in body


def test_ace_old_holding_keeps_single_m_plan_and_holding_reason(notice):
    notice.plan.update(final_buy=None, live_sizing=None, ace_blocked_by_holdings=True,
                       hold_line="E维通利300股尚未平仓")
    notice.positions = [{"strategy_leg": "E", "ts_code": "001393.SZ", "status": "open",
                         "shares": 300, "buy_price": 44.79, "buy_date": "20261116"}]
    title, body = notice.push()
    assert "M 清研环境（预计1只）" in title and "预计2只" not in title
    assert "当前ACE仍有未平仓旧仓" in body and "维通利300股" in body
    assert "规则仓位上限为总资产17.5%" in body


def test_m_only_plan_is_one_stock_even_with_multiple_candidates(notice):
    notice.plan.update(final_buy=None, live_sizing=None)
    notice.signal["candidates"].append({"ts_code": "301999.SZ", "name": "备选M", "rank": 2})
    title, body = notice.push()
    assert "M 清研环境（预计1只）" in title and "预计2只" not in title
    assert "备选M" in body and "按顺序最多买1只" in body
    assert "规则仓位上限为总资产70%" in body
    assert "预估金额待执行前定仓" in body


@pytest.mark.parametrize("issue", ["old_m", "same_stock", "st", "version", "status", "disabled"])
def test_non_executable_m_candidate_is_not_counted(notice, issue):
    if issue == "old_m":
        notice.positions = [{"strategy_leg": "M", "ts_code": "301001.SZ", "status": "open"}]
    elif issue == "same_stock":
        notice.signal["candidates"][0]["ts_code"] = "002652"  # 验证带后缀/裸代码同票回避。
    elif issue == "st":
        notice.signal["candidates"][0]["name"] = "*ST测试"
    elif issue == "version":
        notice.signal["m_version"] = "OLD_VERSION"
    elif issue == "status":
        notice.signal["status"] = "ERROR"
    else:
        notice.config["strategy_m"]["enabled"] = False
    title, body = notice.push()
    assert "预计2只" not in title and "预计1只" in title
    assert "＋M" not in title
    assert "不开新M" in body


def test_same_stock_first_candidate_uses_next_m_without_adding_count(notice):
    notice.signal["candidates"].insert(0, {"ts_code": "002652.SZ", "name": "同票M", "rank": 0})
    title, body = notice.push()
    assert "预计2只" in title and "清研环境" in title
    assert "同票M" not in body and "同票M" not in title


def test_budget_subtracts_already_bought_ace_cost_once(notice):
    notice.plan["live_sizing"].update(total_asset=100000, available_cash=17500,
                                    target_amount=20000, ace_market_value=10000)
    positions = [{"strategy_leg": "E", "ts_code": "002652.SZ", "status": "open",
                  "shares": 1000, "buy_price": 10, "buy_date": "20261118"}]
    before = deepcopy((notice.plan, positions))
    preview = _m_budget_preview(notice.plan, notice.mode, True, positions, notice.config)
    assert preview["amount"] == 6500  # 17500-1000缓冲-(20000-10000已成交)
    assert (notice.plan, positions) == before


@pytest.mark.parametrize("occasion", ["收盘", "早盘"])
@pytest.mark.parametrize("m_has_candidate", [False, True])
def test_new_framework_nov27_a_and_l_plan_includes_reduced_targets_and_excludes_m(
    notice, occasion, m_has_candidate,
):
    """真实通知拼装覆盖11/27：A首选和L并行，连亏0.3后目标6%/18%；C候选不计开仓。"""
    equity = 149542.17
    notice.config["portfolio_framework"] = "ace_m_l"
    notice.config["strategy_l"] = {"enabled": True}
    notice.streak = 0.3
    notice.now = datetime(2026, 11, 26, 22, 0) if occasion == "收盘" else datetime(2026, 11, 27, 8, 50)
    notice.plan.update(
        action_date="20261127", signal_date="20261126",
        final_buy={"strategy": "A", "ts_code": "300324.SZ", "name": "旋极信息", "shares": 1700},
    )
    notice.plan["live_sizing"].update(
        shares=1700, order_price=6.05, target_amount=equity * .06,
        min_acceptable_amount=equity * .06 * .80 / .825, hard_cap_amount=equity * .085,
        available_cash=equity, total_asset=equity,
    )
    notice.l_signal = {
        "strategy_leg": "L", "l_version": L_VERSION, "status": "SIGNAL_READY",
        "signal_date": "20261126", "planned_buy_date": "20261127",
        "ts_code": "300469.SZ", "name": "信息发展", "l_allowed": True, "l_scale": 1.0,
    }
    # 新框架的M信号版本是M_VERSION_RET5（按涨停前5日涨幅排序；2026-11-27修复前测试数据误用了旧版本号）
    notice.signal.update(signal_date="20261126", planned_buy_date="20261127", m_version=M_VERSION_RET5)
    if not m_has_candidate:
        notice.signal.update(candidates=[], diagnostics={"mood": .0322, "n20_limit_up": 3})
    title, body = notice.push(occasion)
    assert "开仓计划（预计2只）:A 旋极信息＋L 信息发展" in title
    assert "＋M" not in title and "预计3只" not in title and "杭州解百" not in title
    assert "计划实际开仓0.90万（目标6%" in body
    assert "L计划：信息发展(300469.SZ)" in body
    assert "09:20限价预挂（最高为涨停价减0.01元），开盘涨停不买、不递补" in body
    assert "规则仓位上限为总资产18%" in body and "连亏降仓×0.3" in body
    assert "预估开仓约2.69万（占总资产18%，执行前重算）" in body   # 2026-11-27起L也显示预估金额
    assert "版本不符" not in body
    if m_has_candidate:
        assert "ACE今天有开仓计划或持仓，M不开仓" in body
    else:
        assert "M：无候选" in body


def test_recovered_plan_uses_existing_notice_and_close_budget_without_broker(notice, monkeypatch, tmp_path):
    env = notice
    env.plan.update({"final_buy": None, "live_sizing": None, "d_notice": "D不启动｜L计划占用",
                     "candidate_artifacts": {leg: {"calculated": True, "candidate_count": 0} for leg in "ACE"}})
    env.config["portfolio_framework"] = "ace_m_l"
    env.l_signal = {"l_version": L_VERSION, "status": "SIGNAL_READY", "planned_buy_date": "20261118",
                    "ts_code": "301311.SZ", "name": "昆船智能", "l_allowed": True}
    snapshot = tmp_path / "account_daily.csv"
    snapshot.write_text(
        "date,total_asset,available_cash,ace_market_value,m_market_value,l_market_value\n"
        "20261116,10000,9000,0,0,0\n20261117,68126,68126,0,0,0\n", encoding="utf-8")
    monkeypatch.setattr(reports, "ACCOUNT_DAILY_PATH", snapshot)
    monkeypatch.setattr(reports, "_log_decision_chain_summary", lambda _signal: env.plan)
    assert not reports.push_recovered_close_plan("20261117", "20261118", "verified", "QMT补采100只")
    _, title, body = env.notify.call_args.args
    assert title == "✅ 11-17 收盘数据已补齐并核对通过"
    assert "Tushare 逐只核对一致" in body and "11-18 开仓计划" in body
    assert "L计划：昆船智能(301311.SZ)" in body and "预估开仓约4.09万" in body
    assert "无新开仓" not in body and "ACE计划未知" not in body
    assert "D不启动" not in body  # 旧版计划缓存中的退役字段不能重发


def test_recovered_plan_records_delivery_compares_and_respects_morning_receipt(tmp_path, monkeypatch):
    import json

    from src.daemon import plan_notice as notification

    path = tmp_path / "notify.json"
    monkeypatch.setattr(notification, "now_beijing", lambda: datetime(2026, 12, 11, 17, 58))
    sections = {"开仓计划": "📋 明日无新开仓计划", "ACE": "ACE无候选",
                "M": "M无候选", "L": "L已有持仓", "持仓安排": "L 海正生材 541股，计划12-14 14:55平仓"}
    notify = Mock(return_value=True)

    def send(parts=sections, generation=None, occasion="收盘"):
        recovery = ("20261211", generation, "QMT补采5551只，Tushare补齐28只") if generation else None
        return notification.deliver_open_plan_notice(
            path, "20261214", occasion, "开仓计划", "模板", parts, notify, recovery=recovery
        )

    # 首次通知尚未发出时仍要给出完整补齐结果，已发的相同计划不再重复。
    assert send(generation="initial")
    _, title, body = notify.call_args.args
    assert title == "✅ 12-11 收盘数据已补齐并核对通过"
    assert "📋 12-14 开仓计划｜无新开仓" in body and "541股，计划12-14 14:55平仓" in body
    path.unlink()
    notify.reset_mock()
    assert send()
    assert send(generation="a") and send(generation="a") and send(generation="b")
    assert notify.call_count == 1 and notify.call_args.args[1] == "开仓计划"

    changed = dict(sections, M="M计划：清研环境(301288.SZ)｜目标17.5%，预计1.19万")
    notify.return_value = False
    assert not send(changed, "c")
    assert json.loads(path.read_text())["recovered_plan"] == ["20261214", "b"]
    notify.return_value = True
    assert send(changed, "c")
    _, title, body = notify.call_args.args
    assert title == "📋 12-14 开仓计划更新" and "M原为「M无候选」，现为「M计划：清研环境" in body

    assert send(occasion="早盘")
    notify.reset_mock()
    assert send(sections, "d")
    notify.assert_not_called()
    assert json.loads(path.read_text())["last_pushed"] == "20261214-早盘"


@pytest.mark.parametrize("old_record", [{}, {"close_plan": "invalid"},
                                       {"close_plan": {"action_date": "20261214", "sections": {}}}])
def test_recovery_does_not_claim_matching_contents_from_legacy_marker(tmp_path, old_record):
    import json

    path = tmp_path / "notify.json"
    path.write_text(json.dumps({"last_pushed": "20261214-收盘", **old_record}), encoding="utf-8")
    notify = Mock(return_value=True)
    assert plan_notice.deliver_open_plan_notice(
        path, "20261214", "收盘", "", "", {"开仓计划": "📋 明日无新开仓计划"}, notify,
        recovery=("20261211", "new", "日线已补齐"),
    )
    assert "无新开仓" in notify.call_args.args[2]
    assert "已推送的计划一致" not in notify.call_args.args[2]


def _notice_for_al(env, *, own=True, streak=1.0, leg="A", m_pct=0.0, preference=""):
    from src.portfolio_ace_m import CL_REFERENCE_VERSION, ace_limits

    env.mode = "FULL"
    env.config.update(portfolio_framework="ace_m_l", strategy_l={"enabled": True})
    env.config["live_trade"]["cash_buffer_amount"] = 0
    env.streak = streak
    env.signal["m_version"] = M_VERSION_RET5
    env.plan["final_buy"].update(strategy=leg, ts_code="300324.SZ", name="旋极信息")
    env.l_signal = dict(l_version=L_VERSION, planned_buy_date="20261118", signal_date="20261117",
                        ts_code="300469.SZ", name="信息发展", status="SIGNAL_READY", l_allowed=own)
    if leg == "C":
        ref = dict(version=CL_REFERENCE_VERSION, signal_date="20261117", planned_buy_date="20261118",
                   preference=preference, C_count=3, L_count=3)
        for side in ("C", "L"):
            ref[side] = [dict(action_date=f"202611{day:02d}", exit_date=f"202611{day + 1:02d}",
                              ret=.01 if side == preference else -.01) for day in (2, 4, 9)]
        env.l_signal["cl_reference"] = ref
    if m_pct:
        env.positions = [dict(strategy_leg="M", ts_code="300100.SZ", status="open", buy_date="20261117")]
    limits = ace_limits(env.mode, 180000, 180000 * m_pct, streak_mult=streak,
                        al_joint=leg == "A", l_self_allowed=own, cl_preference=preference)
    env.plan["live_sizing"].update(
        ace_gate_mode=env.mode, total_asset=180000, available_cash=180000 * (1 - m_pct),
        ace_market_value=0, m_market_value=180000 * m_pct,
        target_amount=limits["target_amount"], min_acceptable_amount=limits["min_amount"],
        hard_cap_amount=limits["hard_amount"], al_joint=leg == "A", l_self_allowed=own,
        cl_preference=preference,
    )


@pytest.mark.parametrize("own,streak,m_pct,a_rule,a_amount,l_rule,l_amount", [
    (True, 1, 0, "39.8%", "7.16万（目标39.8%", "59.7%", "10.75万"),
    (False, 1, 0, "39.8%", "7.16万（目标39.8%", "25%", "4.50万"),
    (True, .3, 0, "11.94%", "2.15万（目标11.94%", "17.91%", "3.22万"),
    (False, .3, 0, "11.94%", "2.15万（目标11.94%", "7.5%", "1.35万"),
    (True, 1, .10, "39.8%", "5.36万（目标29.8%", "59.7%", "10.75万"),
])
def test_joint_plan_notification_uses_same_reserve_as_execution(notice, own, streak, m_pct,
                                                                a_rule, a_amount, l_rule, l_amount):
    _notice_for_al(notice, own=own, streak=streak, m_pct=m_pct)
    title, body = notice.push("早盘")
    assert "预计2只" in title and "A 旋极信息＋L 信息发展" in title and "＋M" not in title
    assert "A规则目标" + a_rule in body and "计划实际开仓" + a_amount in body
    assert "规则仓位上限为总资产" + l_rule in body and "预估开仓约" + l_amount in body
    assert "目标70%" not in body and "方案甲正常期25%" not in body
    assert ("L自身停手基础目标25%" in body) == (not own)


@pytest.mark.parametrize("leg", ["C", "E"])
def test_l_with_tied_c_or_e_keeps_existing_allocation(notice, leg):
    _notice_for_al(notice, leg=leg)
    title, body = notice.push("早盘")
    assert "预计2只" in title and "ACE规则目标70%" in body
    assert "规则仓位上限为总资产25%" in body and "预估开仓约4.50万" in body
    assert "同日分仓" not in body


@pytest.mark.parametrize("leg,blocked", [("A", True), ("C", False), ("E", False)])
def test_l_notice_does_not_reserve_cached_plan_on_top_of_old_ace(notice, leg, blocked):
    _notice_for_al(notice, leg=leg)
    notice.positions = [dict(strategy_leg="C", ts_code="300123.SZ", status="sell_pending", buy_date="20261117")]
    notice.plan["live_sizing"].update(
        blocked_by_existing_position=blocked, shares=0, ace_market_value=40000, available_cash=140000)
    _, body = notice.push("早盘")
    assert "预估开仓约4.50万" in body and "同日分仓" not in body
    notice.plan["live_sizing"].update(ace_market_value=150000, available_cash=30000)
    _, body = notice.push("早盘")
    assert "预估开仓约2.91万" in body  # 留足旧仓市值，账户总仓位仍不超 99.5%。


def test_l_notice_keeps_today_ace_reserve_and_withholds_amount_without_evidence(notice):
    _notice_for_al(notice, leg="E")
    notice.positions = [dict(strategy_leg="E", ts_code="300324.SZ", status="open", buy_date="20261118",
                             shares=4000, buy_price=10)]
    notice.plan["live_sizing"].update(ace_market_value=40000, available_cash=140000)
    _, body = notice.push("早盘")
    assert "预估开仓约4.50万" in body   # 留足 ACE 70% 里还没成交的 8.60 万之后，L 仍够 25%
    notice.plan["live_sizing"].update(available_cash=120000)
    _, body = notice.push("早盘")
    assert "预估开仓约3.40万" in body   # 现金 12 万（本组缓冲为 0）− 给 ACE 留的 8.60 万
    notice.plan["live_sizing"].update(available_cash=140000)
    notice.positions[0].pop("buy_date")
    _, body = notice.push("早盘")
    assert "预估金额待执行前定仓" in body
    notice.positions[0]["buy_date"] = "20261117"
    notice.plan["live_sizing"].pop("ace_market_value")
    _, body = notice.push("早盘")
    assert "预估金额待执行前定仓" in body


@pytest.mark.parametrize("issue", ["candidate", "same", "held_l", "held_m", "m_holds_a", "version", "date", "disabled"])
def test_l_unavailable_or_only_candidate_cannot_trigger_split(notice, issue):
    _notice_for_al(notice)
    if issue == "candidate":
        notice.plan.update(broadcast_candidates={"A": notice.plan.pop("final_buy")}, live_sizing=None)
    elif issue == "same":
        notice.l_signal.update(ts_code="300324")
    elif issue == "m_holds_a":
        notice.positions = [dict(strategy_leg="M", ts_code="300324", status="open", buy_date="20261117")]
    elif issue.startswith("held"):
        notice.positions = [dict(strategy_leg=issue[-1].upper(), ts_code="300469.SZ", status="open",
                                 buy_date="20261117", planned_exit_date="20261118")]
    elif issue == "version":
        notice.l_signal.update(l_version="OLD")
    elif issue == "date":
        notice.l_signal.update(planned_buy_date="20261119")
    elif issue == "disabled":
        notice.config["strategy_l"]["enabled"] = False
    title, body = notice.push("早盘")
    assert "A、L同日分仓" not in body and "目标39.8%" not in body and "59.7%" not in body
    assert ("M、L同日分仓" in body) == (issue == "candidate")
    if issue not in {"candidate", "m_holds_a"}:
        assert "＋L" not in title


def test_l_late_signal_does_not_reuse_stale_a_only_amount(notice):
    _notice_for_al(notice)
    notice.plan["live_sizing"].update(al_joint=False, l_self_allowed=False, target_amount=148500)
    _, body = notice.push("早盘")
    assert "A规则目标39.8%" in body and "预估开仓约10.75万" in body
    assert "原定仓预估已失效" in body and "14.85万" not in body and "目标70%" not in body


def test_a_sizing_cache_expires_when_l_signal_changes(monkeypatch):
    sizing = Mock(side_effect=[{"shares": 5000}, {"shares": 2000}, {"shares": 1900}])
    signal = {}
    monkeypatch.setattr(reports, "_LIVE_SIZING_CACHE", {})
    monkeypatch.setattr(reports, "_live_plan_sizing_uncached", sizing)
    monkeypatch.setattr("src.rolling_signal_store.latest_signal_for_buy_date", lambda *_: dict(signal))
    args = ({"strategy": "A", "ts_code": "300324.SZ"}, "20261118", "20261117")
    assert reports._live_plan_sizing(*args)["shares"] == 5000
    signal.update(ts_code="300469.SZ", l_allowed=True, status="SIGNAL_READY")
    assert reports._live_plan_sizing(*args)["shares"] == 2000
    assert reports._live_plan_sizing(*args)["shares"] == 2000
    signal.update(l_allowed=False)
    assert reports._live_plan_sizing(*args)["shares"] == 1900
    assert sizing.call_count == 3


@pytest.mark.parametrize("occasion", ["早盘", "收盘"])
@pytest.mark.parametrize("side,streak,c_rule,c_amount,l_rule,l_amount", [
    ("C", 1, "59.7%", "10.75万", "39.8%", "7.16万"),
    ("L", 1, "39.8%", "7.16万", "59.7%", "10.75万"),
    ("L", .3, "11.94%", "2.15万", "17.91%", "3.22万"),
])
def test_cl_split_preview_matches_execution(notice, occasion, side, streak, c_rule, c_amount, l_rule, l_amount):
    _notice_for_al(notice, leg="C", preference=side, streak=streak)
    title, body = notice.push(occasion)
    assert "预计2只" in title and "C 旋极信息＋L 信息发展" in title and "＋M" not in title
    assert "C、L同日分仓" in body and "C规则目标" + c_rule in body
    assert "计划实际开仓" + c_amount in body and "预估开仓约" + l_amount in body
    assert "规则仓位上限为总资产" + l_rule in body and "目标70%" not in body


@pytest.mark.parametrize("issue", ["missing", "damaged", "old"])
def test_cl_unverified_no_stale_sizing_or_count(notice, issue):
    _notice_for_al(notice, leg="C")
    if issue == "missing":
        notice.l_signal.pop("cl_reference")
    elif issue == "damaged":
        notice.l_signal["cl_reference"]["C"][1]["ret"] = None
    else:
        notice.l_signal["cl_reference"]["signal_date"] = "20261116"
    title, body = notice.push("早盘")
    assert "待核验" in title and "预计" not in title
    assert "待核验" in body and "万" not in body and "目标70%" not in body
    assert "M不开仓" in body


@pytest.mark.parametrize("issue", ["same", "different_day", "held_m", "st", "l_stopped", "ace_stopped"])
def test_cl_ineligible_does_not_require_reference(notice, issue):
    _notice_for_al(notice, leg="C", m_pct=.10 if issue == "held_m" else 0)
    notice.l_signal.pop("cl_reference")
    if issue == "same":
        notice.l_signal["ts_code"] = "300324"
    elif issue == "different_day":
        notice.l_signal["signal_date"] = "20261116"
    elif issue == "st":
        notice.l_signal["name"] = "*ST信息"
    elif issue == "l_stopped":
        notice.l_signal["l_allowed"] = False
    elif issue == "ace_stopped":
        notice.mode = "REDUCED"
        notice.plan["live_sizing"] = None
    title, body = notice.push("早盘")
    assert "待核验" not in title and "同日分仓" not in body
    assert ("不开新M" if issue == "held_m" else "M不开仓") in body


def test_c_late_reference_replaces_original_single_budget(notice, monkeypatch):
    _notice_for_al(notice, leg="C", preference="L")
    sizing = Mock(side_effect=[{"shares": 5000}, {"shares": 2000}])
    monkeypatch.setattr(reports, "_LIVE_SIZING_CACHE", {})
    monkeypatch.setattr(reports, "_live_plan_sizing_uncached", sizing)
    args = (notice.plan["final_buy"], "20261118", "20261117")
    reference = notice.l_signal.pop("cl_reference")
    assert reports._live_plan_sizing(*args)["shares"] == 5000
    notice.l_signal["cl_reference"] = reference
    assert reports._live_plan_sizing(*args)["shares"] == 2000
    notice.plan["live_sizing"].update(cl_preference="", target_amount=148500)
    _, body = notice.push("早盘")
    assert "C规则目标39.8%" in body and "预估开仓约10.75万" in body
    assert "原定仓预估已失效" in body and "14.85万" not in body and "目标70%" not in body


@pytest.mark.parametrize("occasion", ["早盘", "收盘"])
@pytest.mark.parametrize("streak,m_rule,m_amount,l_rule,l_amount", [
    (1, "44.775%", "8.06万", "25%", "4.50万"), (.3, "13.4325%", "2.42万", "7.5%", "1.35万"),
])
def test_ml_joint_notice_matches_execution(notice, occasion, streak, m_rule, m_amount, l_rule, l_amount):
    _notice_for_al(notice, streak=streak)
    notice.plan["final_buy"] = None
    title, body = notice.push(occasion)
    assert "预计2只" in title and "L 信息发展＋M 清研环境" in title
    assert "M、L同日分仓" in body and "规则仓位上限为总资产" + m_rule in body
    assert "预估开仓约" + m_amount in body and "预估开仓约" + l_amount in body
    assert "规则仓位上限为总资产" + l_rule in body


@pytest.mark.parametrize("issue", ["same", "different_day", "held_l", "st", "l_stopped", "no_l", "ace_stopped"])
def test_ml_joint_requires_distinct_valid_plans_and_normal_gates(notice, issue):
    _notice_for_al(notice)
    notice.plan["final_buy"] = None
    if issue == "same":
        notice.signal["candidates"][0]["ts_code"] = "300469.SZ"
    elif issue == "different_day":
        notice.signal["signal_date"] = "20261116"
    elif issue == "held_l":
        notice.positions = [dict(strategy_leg="L", ts_code="300100.SZ", status="open", buy_date="20261117")]
    elif issue == "st":
        notice.signal["candidates"][0]["name"] = "*ST清研"
    elif issue == "l_stopped":
        notice.l_signal["l_allowed"] = False
    elif issue == "no_l":
        notice.l_signal = None
    elif issue == "ace_stopped":
        notice.mode = "REDUCED"
    _, body = notice.push("早盘")
    assert "M、L同日分仓" not in body and "44.775%" not in body


def test_ml_joint_without_sizing_reports_exact_rules_without_guessing_cash(notice):
    _notice_for_al(notice)
    notice.plan.update(final_buy=None, live_sizing=None)
    title, body = notice.push("早盘")
    assert "预计2只" in title and "M、L同日分仓" in body
    assert "44.775%" in body and "25%" in body and "预估开仓约" not in body


def test_ml_carried_l_same_stock_cannot_be_counted_as_new_m(notice):
    _notice_for_al(notice)
    notice.plan.update(final_buy=None, live_sizing=None)
    notice.positions = [dict(strategy_leg="L", ts_code="301288.SZ", status="open", buy_date="20261117")]
    title, body = notice.push("早盘")
    assert "预计" not in title and "同日分仓" not in body and "不开新M" in body


@pytest.mark.parametrize("occasion", ["收盘", "早盘"])
def test_a_turnover_does_not_give_the_remainder_to_l(notice, occasion):
    _notice_for_al(notice)
    notice.plan["live_sizing"].update(a_turnover="LIMIT", target_amount=54_000,
                                     min_acceptable_amount=54_000 * .8 / .825, hard_cap_amount=54_000)
    _, body = notice.push(occasion)
    assert "A 相对同类缩量" in body and "不超过30%" in body
    assert "计划实际开仓5.40万" in body and "规则仓位上限为总资产59.7%" in body
    assert "A规则目标39.8%" not in body and "目标70%" not in body


@pytest.mark.parametrize("waiting", [True, False])
def test_morning_notice_says_announcement_check_is_unfinished(notice, monkeypatch, waiting):
    """公告没核完时，早盘标题不能写成“今日无新开仓计划”，否则看起来像本来就没有计划。"""
    from src.candidate_risk import PENDING, RED
    reason = PENDING if waiting else RED + "，明确的股票停牌"
    monkeypatch.setattr(reports, "_candidate_notice", lambda *a, **k: reason)
    notice.signal = None
    notice.plan["final_buy"].update(strategy="A")
    title, body = notice.push("早盘")
    assert ("公告还没核完" in title) == waiting and ("今日无新开仓计划" in title) != waiting
    assert "扬子新材" in body and ("公告还没核完，核完才开仓" in body) == waiting
    if not waiting:  # 收盘时没核完本来就先等首轮结果，不发这条
        assert "公告还没核完" not in "".join(notice.push("收盘"))


def test_morning_notice_l_waiting_for_announcement(notice, monkeypatch):
    import src.candidate_risk as risk
    from src.strategy_l import L_VERSION
    notice.config["portfolio_framework"] = "ace_m_l"
    notice.signal = None
    notice.plan["final_buy"] = notice.plan["live_sizing"] = None
    notice.l_signal = {"strategy_leg": "L", "l_version": L_VERSION, "status": "SIGNAL_READY", "signal_date": "20261117",
                       "planned_buy_date": "20261118", "ts_code": "301268.SZ", "name": "铭利达",
                       "l_allowed": True, "l_scale": 1.0}
    for reason, text in ((risk.PENDING, "公告还没核完，核完才开仓"), (risk.RED + "，明确的股票停牌", "首选未通过开仓核验")):
        monkeypatch.setattr(risk, "candidate_reason", lambda *a, _r=reason, **k: _r)
        assert text in notice.push("早盘")[1]
