"""L 计划的推送和回测同一逻辑（2026-11-27 用户要求）。

11-27 晚上推送“明日L计划：凡拓数创，11-30买入”，可是 L 还持有信息发展（计划 11-30 收盘卖出），L 同一时间最多1只，
回测里卖出日当天仍算占用，11-30 不买凡拓数创。推送和回测说法相反。现在：
- 虚拟机晚上的 L 计划推送（qmt_notify_forwarder.l_plan_message）按信号日收盘后的持仓下结论；
- 收盘和 08:50 的开仓计划推送（open_plan_notification.l_plan_notice）先看 L 持仓，写明持有哪只、哪天卖；
- 回测（ace_m_replay.replay_ace_m_l）在同样情况下确实不买。
"""
import base64
import hashlib
import importlib.util
import json
import tempfile
import zlib
from pathlib import Path

import pytest

from src import portfolio_ace_m as PM
from src import strategy_l as SL
from src.ace_m_replay import replay_ace_m_l
from src.open_plan_notification import l_plan_notice

PATH = Path(__file__).resolve().parents[1] / "qmt_native_phase0" / "qmt_notify_forwarder.py"
spec = importlib.util.spec_from_file_location("qmt_notify_forwarder_l_notice_test", PATH)
F = importlib.util.module_from_spec(spec)
spec.loader.exec_module(F)
from qn_l_notice_budget import ACCOUNT, DECISION, POSITIONS, TRADES
from src.equity_curve_stop import METHOD_ID

HEADER = ("trade_key,entry_date,ts_code,name,strategy_leg,signal_date,planned_exit_date,entry_filled_qty,"
          "exit_date,exit_filled_qty\n")
A_OPEN = "20261127|300324.SZ|A|20261126,20261127,300324.SZ,旋极信息,A,20261126,20261130,1900,,0\n"
L_OPEN = "20261127|300469.SZ|L|20261126,20261127,300469.SZ,信息发展,L,20261126,20261130,900,,0\n"
C_DONE = "20261124|002173.SZ|C|20261123,20261124,002173.SZ,创新医疗,C,20261123,20261126,1300,20261126,1300\n"
PLAN = {"signal_date": "20261127", "planned_buy_date": "20261130", "status": "SIGNAL_READY", "ts_code": "301313.SZ",
        "name": "凡拓数创", "branch": 1, "l_allowed": True}


def _forwarder_message(monkeypatch, tmp, rows, *, received="2026-11-27T19:45:52+08:00", plan=PLAN):
    export, mirror = Path(tmp) / "export", Path(tmp) / "mirror"
    export.mkdir()
    (export / "trade_completion_summary.csv").write_text(HEADER + "".join(rows), encoding="utf-8")
    (export / "trade_completion_summary.csv.json").write_text(json.dumps({"received_at": received}), encoding="utf-8")
    plan_path = Path(tmp) / "l.json"
    plan_path.write_text(json.dumps({"signals": [plan]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(F, "EXPORT_DIR", export)
    monkeypatch.setattr(F, "MIRROR_DIR", mirror)
    monkeypatch.setattr(F, "L_PLAN_PATH", plan_path)
    return F.l_plan_message("20261127", morning=False)


def test_evening_push_says_no_new_l_while_l_still_held(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        title, body = _forwarder_message(monkeypatch, tmp, [C_DONE, A_OPEN, L_OPEN])
    assert title == "📋 明日L计划：不开新L（仍有L持仓）"
    assert "L首选凡拓数创(301313.SZ)，分支1" in body
    assert "L仍持有信息发展(300469.SZ)，计划11-30收盘卖出；L同一时间最多1只，11-30不买凡拓数创，也不递补" in body
    assert "买入。" not in body


def test_evening_push_pick_held_by_ace(monkeypatch):
    plan = dict(PLAN, ts_code="300324.SZ", name="旋极信息")
    with tempfile.TemporaryDirectory() as tmp:
        title, body = _forwarder_message(monkeypatch, tmp, [A_OPEN], plan=plan)
    assert title == "📋 明日L计划：不开新L（首选是ACE（A）的持仓）"
    assert "这只股票是ACE（A）的持仓，计划11-30收盘卖出；L不买其他策略持有的股票，11-30不买" in body


def test_evening_push_buys_when_nothing_blocks(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        title, body = _forwarder_message(monkeypatch, tmp, [C_DONE])
    assert title == "📋 明日L计划：凡拓数创"
    assert "计划买入日11-30" in body and "如果ACE当天计划买同一只，L不买" in body
    assert "09:20限价预挂（最高为涨停价减0.01元），开盘涨停不买、不递补" in body


def test_evening_push_does_not_judge_with_stale_positions(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        title, body = _forwarder_message(monkeypatch, tmp, [L_OPEN], received="2026-11-27T14:16:32+08:00")
    assert title == "📋 明日L计划：凡拓数创"                         # 收盘卖出可能还没反映进来，不下结论
    assert "持仓数据还没更新到信号日收盘，11-30买不买以开盘前持仓为准" in body


def test_evening_push_position_carried_over():
    assert F.l_exit_words("20261127", "20261130") == "原计划11-27卖出、还没卖掉（顺延）"
    assert F.l_exit_words("20261130", "20261130") == "计划11-30收盘卖出"


def _write_budget_snapshot(root, *, allowed, decision_date, account_date, cash, losing, missing_fill, ace_value=0):
    folder = root / 'state' / 'live'
    folder.mkdir(parents=True)
    decision = dict(signal_date=decision_date, action_date='20261130', allowed=allowed, method_id=METHOD_ID,
                    ma_window=60, lag_trading_days=6, shadow_last_date=decision_date,
                    recent_exit_dates=['20261119','20261123','20261126'], recent_closed_count=3,
                    ma_allowed=allowed, previous_allowed=allowed, signals_agree=True,
                    recent_compound_return=0.02 if allowed else -0.02)
    pnl = '9000' if losing else '11000'
    l_exit = '' if missing_fill else pnl
    files = {
        DECISION: json.dumps(decision),
        ACCOUNT: ('date,recorded_at,total_asset,available_cash,ace_market_value,m_market_value,l_market_value\n'
                  f'{account_date},2026-11-27 15:05:04,179039.40,{cash},{ace_value},0,0\n'),
        TRADES: ('trade_key,entry_date,exit_date,ts_code,strategy_leg,entry_filled_qty,entry_fill_amount,'
                 'exit_filled_qty,exit_fill_amount\n'
                 f'a,20261126,20261127,300324.SZ,A,1000,10000,1000,{pnl}\n'
                 f'l,20261126,20261127,300469.SZ,L,1000,10000,1000,{l_exit}\n'),
        POSITIONS: json.dumps([
            dict(buy_date='20261126', sell_date='20261127', ts_code=code, strategy_leg=leg, status='closed')
            for code, leg in [('300324.SZ', 'A'), ('300469.SZ', 'L')]
        ]),
    }
    entries = {}
    for name, content in files.items():
        data = content.encode()
        bid = hashlib.sha256(data).hexdigest()[:32]
        (folder / ('B_' + bid)).write_bytes(base64.b64encode(zlib.compress(data)))
        entries[name] = [bid, 0.0, len(data), 0]
    manifest = json.dumps({'files': entries, 'saved_at': '2026-11-27 17:54:50'}).encode()
    packed = base64.b64encode(zlib.compress(manifest))
    mid = hashlib.sha256(packed).hexdigest()[:32]
    (folder / ('M_' + mid)).write_bytes(packed)
    (folder / 'pointer.json').write_text(json.dumps({'Pointer': mid}), encoding='utf-8')


@pytest.mark.parametrize(('allowed', 'own', 'losing', 'cash', 'ace_line', 'expected'), [
    # E 2026-12-18 删除前的旧日志写“A/C/E”，换版当天可能读到，两种写法都要认。
    (False, True, False, 179039.40, '明日A/C/E均无开仓计划', ('60%', '10.74万元', '占收盘总资产60%')),
    (False, True, False, 179039.40, '明日A/C均无开仓计划', ('60%', '10.74万元', '占收盘总资产60%')),
    (True, True, False, 179039.40, '开仓计划：策略A 300324.SZ 旋极信息', ('25%', '4.48万元', '占收盘总资产25%')),
    # 有 1.9 万现金被占用时，先给 ACE 留 70%，L 只剩 3.37 万。
    (True, True, False, 160000, '开仓计划：策略A 300324.SZ 旋极信息', ('25%', '3.37万元', '占收盘总资产18.81%')),
    (False, True, False, 41000, '明日A/C均无开仓计划', ('60%', '4.00万元', '占收盘总资产22.34%')),
    (True, False, True, 179039.40, '明日A/C均无开仓计划', ('7.5%', '1.34万元', '连亏降仓×0.3', '自身停手')),
    (False, False, True, 179039.40, '明日A/C均无开仓计划', ('7.5%', '1.34万元', '连亏降仓×0.3', '自身停手')),
    (False, True, False, 179039.40, '开仓计划：策略A 301313.SZ 凡拓数创', ('与ACE同票', '预计开仓0元')),
    (True, True, False, 160000, None, ('25%', '3.37–4.48万元', '取决于ACE资金预留')),
    (False, True, False, 1000, '明日A/C均无开仓计划', ('60%', '预估可用预算0元')),
])
def test_close_budget_notice(monkeypatch, tmp_path, allowed, own, losing, cash, ace_line, expected):
    title, body = _budget_message(monkeypatch, tmp_path, allowed=allowed, own=own, losing=losing, cash=cash,
                                  ace_line=ace_line)
    assert title == '📋 明日L计划：凡拓数创'
    for piece in expected:
        assert piece in body


def _budget_message(monkeypatch, tmp_path, *, allowed=True, own=True, losing=False, cash=179039.40,
                    ace_line=None, decision_date='20261127', account_date='20261127', corrupt=False,
                    require_producer=False, missing_fill=False, terminal_log=None, ace_value=0, held_rows=(),
                    cl_reference=None):
    (tmp_path / 'config').mkdir()
    config = {'portfolio_framework': 'ace_m_l',
              'equity_curve_stop': {'enabled': True, 'require_producer_identity': require_producer}}
    (tmp_path / 'config/config.json').write_text(json.dumps(config), encoding='utf-8')
    _write_budget_snapshot(tmp_path, allowed=allowed, decision_date=decision_date,
                           account_date=account_date, cash=cash, losing=losing, missing_fill=missing_fill,
                           ace_value=ace_value)
    if corrupt:
        body = next((tmp_path / 'state/live').glob('B_*'))
        body.write_bytes(base64.b64encode(zlib.compress(b'changed')))
    if ace_line is not None:
        (tmp_path / 'XtClient_FormulaOutput_20261127.log').write_text(
            '┃ 信号日：20261126；操作日：20261127\n┃━━━━━━━━━━━━━━ 最终开仓计划 ━━━━━━━━━━━━━━\n'
            '┃ ★ 开仓计划：策略A 301313.SZ 凡拓数创\n'
            '┃ 信号日：20261127；操作日：20261130\n┃━━━━━━━━━━━━━━ 最终开仓计划 ━━━━━━━━━━━━━━\n'
            f'┃ ★ {ace_line}\n', encoding='utf-8')
    if terminal_log is not None:
        (tmp_path / 'XtClient_FormulaOutput_20261127.log').write_text(terminal_log, encoding='utf-8')
    monkeypatch.setattr(F, 'ROOT', tmp_path)
    monkeypatch.setattr(F, 'STATE_DIR', tmp_path / 'state')
    monkeypatch.setattr(F, 'LOG_MIRROR_DIR', tmp_path)
    monkeypatch.setattr(F, 'log', lambda _message: None)
    plan = dict(PLAN, l_allowed=own, l_version=SL.L_VERSION)
    if cl_reference is not None:
        plan["cl_reference"] = cl_reference
    return _forwarder_message(monkeypatch, tmp_path, [C_DONE, *held_rows], plan=plan)


@pytest.mark.parametrize("ace_line", ["开仓计划：策略E 002652.SZ 扬子新材", None])
def test_evening_budget_counts_carried_ace_once(monkeypatch, tmp_path, ace_line):
    _, body = _budget_message(monkeypatch, tmp_path, cash=139039.40, ace_value=40000,
                              held_rows=(A_OPEN,), ace_line=ace_line)
    assert "预估开仓约4.48万元" in body and "取决于ACE资金预留" not in body


def test_evening_budget_with_old_ace_still_checks_conflicts_and_missing_market_value(monkeypatch, tmp_path):
    _, body = _budget_message(monkeypatch, tmp_path, cash=139039.40, ace_value=40000,
                              held_rows=(A_OPEN,), ace_line="开仓计划：策略A 301313.SZ 凡拓数创")
    assert "与ACE同票" in body and "预计开仓0元" in body
    (tmp_path / "missing").mkdir()
    _, body = _budget_message(monkeypatch, tmp_path / "missing", cash=139039.40,
                              held_rows=(A_OPEN,), ace_line="开仓计划：策略C 002173.SZ 创新医疗")
    assert "收盘账户与持仓需核对" in body and "万元" not in body


@pytest.mark.parametrize(('option', 'expected'), [
    ({'account_date': '20261126'}, '本次目标仓位25%（方案甲正常期）。预估开仓金额待盘前核定'),
    ({'decision_date': '20261126'}, '预计开仓比例和金额待盘前核定（方案甲状态未核实）'),
    ({'require_producer': True}, '预计开仓比例和金额待盘前核定（方案甲判定来源未核实）'),
    ({'corrupt': True}, '预计开仓比例和金额待盘前核定（收盘定仓数据未核实）'),
    ({'missing_fill': True}, '预计开仓比例和金额待盘前核定（收盘定仓数据未核实）'),
    ({'cash': 'nan'}, '预估开仓金额待盘前核定（收盘账户与持仓需核对）'),
])
def test_close_budget_notice_marks_missing_or_stale_inputs(monkeypatch, tmp_path, option, expected):
    _, body = _budget_message(monkeypatch, tmp_path, **option)
    assert expected in body and '万元' not in body


def _notice(signal, occasion):
    positions = [{"status": "open", "strategy_leg": "L", "ts_code": "300469.SZ", "name": "信息发展",
                  "planned_exit_date": "20261130"},
                 {"status": "open", "strategy_leg": "A", "ts_code": "300324.SZ", "name": "旋极信息",
                  "planned_exit_date": "20261130"}]
    return l_plan_notice(signal, occasion=occasion, action_date="20261130", gate_mode=PM.GATE_REDUCED,
                         has_l_position=True, streak_mult=0.3, ace_codes={"300324.SZ"}, l_version=SL.L_VERSION,
                         positions=positions)


def test_open_plan_push_same_words_at_close_and_morning():
    # 收盘时 L 计划还没算出：原来写“等晚上单独推送”，现在先看持仓
    text, first = _notice(None, "收盘")
    assert first == ""
    assert text == "L：仍有L持仓信息发展(300469.SZ)，计划11-30收盘卖出；L同一时间最多1只，11-30不开新L。"
    signal = {"planned_buy_date": "20261130", "l_version": SL.L_VERSION, "status": "SIGNAL_READY",
              "ts_code": "301313.SZ", "name": "凡拓数创"}
    text, first = _notice(signal, "早盘")
    assert first == ""
    assert text == ("L：仍有L持仓信息发展(300469.SZ)，计划11-30收盘卖出；L同一时间最多1只，11-30不开新L，"
                    "首选凡拓数创(301313.SZ)不买，也不递补。")


def test_replay_does_not_buy_new_l_on_the_old_ones_exit_day():
    """回测本身：11-27 买的 L 计划 11-30 收盘卖，11-30 的首选不买；12-01 才能买新的。"""
    days = ["20261127", "20261130", "20261201", "20261202"]
    nxt = dict(zip(days[:-1], days[1:]))
    picks = {"20261127": ["300469.SZ"], "20261130": ["301313.SZ"], "20261201": ["300100.SZ"]}

    def l_outcome(code, day):
        return nxt[day], 10.0, 0.01

    _, trades = replay_ace_m_l(days, {}, {d: True for d in days}, {}, lambda c, d: None, picks, l_outcome,
                               {d: True for d in days})
    l_trades = trades[trades["family"] == "L"]
    assert list(zip(l_trades["action_date"], l_trades["ts_code"])) == [("20261127", "300469.SZ"),
                                                                        ("20261201", "300100.SZ")]   # 11-30 没有 L 买入


def _terminal_plan(monkeypatch, leg, *, code="300324.SZ"):
    from unittest.mock import Mock
    from src.daemon import reports

    logger = Mock()
    monkeypatch.setattr(reports, "logger", lambda: logger)
    buy = dict(strategy=leg, ts_code=code, name="旋极信息", shares=1000)
    live = dict(shares=1000, order_price=10, total_asset=179039.4, available_cash=179039.4,
                target_amount=125327.58, min_acceptable_amount=121529.77, hard_cap_amount=125327.58)
    reports._log_decision_chain_lines(
        "20261127", False, False, buy, buy, "", "20261130", "",
        {k: "" for k in "ACE"}, "", "", buy, leg, "明日", live,
    )
    return logger.info.call_args.args[0]


@pytest.mark.parametrize("leg,own,losing,expected", [
    ("A", True, False, ("A、L同日分仓", "目标仓位59.7%", "10.68万元", "占收盘总资产59.64%")),
    ("A", False, False, ("A、L同日分仓", "目标仓位25%", "4.48万元", "自身停手")),
    ("A", False, True, ("A、L同日分仓", "目标仓位7.5%", "1.34万元", "自身停手", "连亏降仓×0.3")),
    ("A", True, True, ("A、L同日分仓", "目标仓位17.91%", "3.21万元", "连亏降仓×0.3")),
    ("C", True, False, ("目标仓位25%", "4.48万元", "占收盘总资产25%")),
    ("E", True, False, ("目标仓位25%", "4.48万元", "占收盘总资产25%")),
])
def test_evening_uses_current_qmt_terminal_allocation(monkeypatch, tmp_path, leg, own, losing, expected):
    """真实终端计划交给外部转发，现金缓冲会略微压低相对总资产的比例。"""
    _, body = _budget_message(monkeypatch, tmp_path, own=own, losing=losing,
                              terminal_log=_terminal_plan(monkeypatch, leg),
                              cl_reference=_cl_reference("") if leg == "C" else None)
    for text in expected:
        assert text in body


def test_evening_marker_cannot_leak_between_plans_or_same_stock(monkeypatch, tmp_path):
    line = _terminal_plan(monkeypatch, "A")
    # 旧程序重新生成同日计划，以最后一次完整计划为准。
    old = "\n".join(x for x in line.splitlines() if "分仓规则" not in x)
    _, body = _budget_message(monkeypatch, tmp_path, terminal_log=line + "\n" + old)
    assert "目标仓位25%" in body and "4.48万元" in body and "59.7%" not in body
    (tmp_path / "same").mkdir()
    _, same = _budget_message(monkeypatch, tmp_path / "same", terminal_log=_terminal_plan(
        monkeypatch, "A", code=PLAN["ts_code"]))
    assert "预计开仓0元" in same and "59.7%" not in same


def test_evening_new_budget_on_already_loaded_old_portfolio_module(monkeypatch, tmp_path):
    # 外部程序未重启时已经导入旧资金模块，连新关键字参数也不能传。
    old_target, old_limits = PM.l_target_pct, PM.ace_limits
    monkeypatch.delattr(PM, "al_joint_plan")
    monkeypatch.setattr(PM, "l_target_pct", lambda *, ace_mode, l_self_allowed, streak_mult:
                        old_target(ace_mode=ace_mode, l_self_allowed=l_self_allowed, streak_mult=streak_mult))
    monkeypatch.setattr(PM, "ace_limits", lambda gate, total, m, *, streak_mult:
                        old_limits(gate, total, m, streak_mult=streak_mult))
    _, old = _budget_message(monkeypatch, tmp_path, ace_line="开仓计划：策略A 300324.SZ 旋极信息")
    assert "目标仓位25%" in old and "4.48万元" in old
    (tmp_path / "new").mkdir()
    _, new = _budget_message(monkeypatch, tmp_path / "new", terminal_log=_terminal_plan(monkeypatch, "A"))
    assert "分仓版本未同步" in new and "万元" not in new


def test_evening_cannot_split_when_m_holds_a_stock(monkeypatch, tmp_path):
    monkeypatch.setattr(F, "open_positions_at_close", lambda *_: [
        {"leg": "M", "code": "300324", "name": "旋极信息", "exit": "20261130", "locked": False}])
    _, body = _budget_message(monkeypatch, tmp_path, terminal_log=_terminal_plan(monkeypatch, "A"))
    assert "59.7%" not in body and "目标仓位25%" in body


def _cl_reference(preference):
    ref = dict(version=PM.CL_REFERENCE_VERSION, signal_date="20261127", planned_buy_date="20261130",
               preference=preference, C_count=3, L_count=3)
    for leg in ("C", "L"):
        ref[leg] = [dict(action_date=f"202611{d}", exit_date=f"202611{d + 1}",
                         ret=.02 if leg == preference else -.02) for d in (11, 16, 18)]
    return ref


@pytest.mark.parametrize("side,losing,rule,amount", [
    ("L", False, "59.7%", "10.68万元"), ("C", False, "39.8%", "7.12万元"),
    ("C", True, "11.94%", "2.14万元"),
])
def test_evening_c_l_split_matches_current_terminal(monkeypatch, tmp_path, side, losing, rule, amount):
    _, body = _budget_message(monkeypatch, tmp_path, losing=losing,
                              terminal_log=_terminal_plan(monkeypatch, "C"), cl_reference=_cl_reference(side))
    assert "C、L同日分仓" in body and "目标仓位" + rule in body
    assert "预估开仓约" + amount in body


@pytest.mark.parametrize("issue", ["missing", "old", "damaged"])
def test_evening_c_l_unverified_has_no_amount(monkeypatch, tmp_path, issue):
    ref = _cl_reference("L")
    if issue == "missing":
        ref = None
    elif issue == "old":
        ref["signal_date"] = "20261126"
    else:
        ref["preference"] = "C"
    title, body = _budget_message(monkeypatch, tmp_path, terminal_log=_terminal_plan(monkeypatch, "C"),
                                  cl_reference=ref)
    assert "待核验" in title and "C、L分仓待核验" in body
    assert "万元" not in body and "%" not in body and "09:20" not in body


def test_evening_c_l_old_terminal_marker_keeps_old_budget(monkeypatch, tmp_path):
    _, body = _budget_message(monkeypatch, tmp_path, ace_line="开仓计划：策略C 300324.SZ 旋极信息",
                              cl_reference=_cl_reference("L"))
    assert "目标仓位25%" in body and "4.48万元" in body and "同日分仓" not in body


@pytest.mark.parametrize("late", ["C", "L", "tie", "after_cutoff", "old_terminal", "correction"])
def test_late_cl_reference_updates_only_pending_changed_budget(monkeypatch, tmp_path, late):
    import datetime as dt

    monkeypatch.setattr(F, "CHECKS_DIR", tmp_path)
    code = "C" if late == "C" else "L"
    title, body = _budget_message(monkeypatch, tmp_path, terminal_log=_terminal_plan(monkeypatch, "C"))
    F.remember_cl_notice("20261127", title, body)
    if late == "old_terminal":
        (tmp_path / "XtClient_FormulaOutput_20261127.log").write_text("", encoding="utf-8")
    if late == "correction":
        monkeypatch.setattr(F, "l_reconciliation_result",
                            lambda _: {"status": "MISMATCH", "changed_candidates": True})
    plan = dict(PLAN, l_version=SL.L_VERSION, cl_reference=_cl_reference("" if late == "tie" else code))
    F.L_PLAN_PATH.write_text(json.dumps({"signals": [plan]}), encoding="utf-8")
    pushed = []

    def push(title, body, alert):
        pushed.append((title, body, alert))
        return True

    now = dt.datetime(2026, 11, 30, 8, 50 if late == "after_cutoff" else 20)
    for _ in range(2):  # 转发器重启后不重复补发
        F.maybe_push_cl_update("20261127", plan, now, {}, push)
    if late not in ("C", "L"):
        assert not pushed
    else:
        assert len(pushed) == 1 and "L计划更新" in pushed[0][0] and not pushed[0][2]
        assert ("39.8%" if late == "C" else "59.7%") in pushed[0][1]


def test_late_cl_update_waits_for_retry_after_failed_push(monkeypatch, tmp_path):
    import datetime as dt

    monkeypatch.setattr(F, "CHECKS_DIR", tmp_path)
    title, body = _budget_message(monkeypatch, tmp_path, terminal_log=_terminal_plan(monkeypatch, "C"))
    F.remember_cl_notice("20261127", title, body)
    plan = dict(PLAN, l_version=SL.L_VERSION, cl_reference=_cl_reference("C"))
    F.L_PLAN_PATH.write_text(json.dumps({"signals": [plan]}), encoding="utf-8")
    now, runner, calls = dt.datetime(2026, 11, 27, 19), {}, []

    def push(*args):
        calls.append(args)
        return len(calls) == 2

    F.maybe_push_cl_update("20261127", plan, now, runner, push)
    F.maybe_push_cl_update("20261127", plan, now, runner, push)
    assert len(calls) == 1
    key, tried = runner["cl_notice_last"]
    runner["cl_notice_last"] = (key, tried - F.L_PUSH_RETRY_SECONDS - 1)
    F.maybe_push_cl_update("20261127", plan, now, runner, push)
    F.maybe_push_cl_update("20261127", plan, now, {}, push)
    assert len(calls) == 2


def test_forwarder_publishes_cl_budget_only_once_after_late_attachment(monkeypatch, tmp_path):
    import datetime as dt
    from types import SimpleNamespace

    monkeypatch.setattr(F, "CHECKS_DIR", tmp_path)
    monkeypatch.setattr(F, "l_framework_on", lambda: True)
    monkeypatch.setattr(F, "L_SIGNAL", PATH)
    _budget_message(monkeypatch, tmp_path, terminal_log=_terminal_plan(monkeypatch, "C"))
    plan = dict(PLAN, l_version=SL.L_VERSION, lhb_source="tushare")
    F.L_PLAN_PATH.write_text(json.dumps({"signals": [plan]}), encoding="utf-8")
    now = dt.datetime(2026, 11, 27, 18, 0)
    notices = []

    def push(title, body, alert):
        notices.append((title, body))
        return True

    def poll(runner):
        F.maybe_run_l_signal("live", runner, now=now, days=["20261127", "20261130"],
                             popen=lambda *a, **kw: pytest.fail("不应重复生成计划"), push=push)

    done = SimpleNamespace(poll=lambda: 0, returncode=0)
    poll(dict(l_proc=done, l_proc_kind="signal", l_proc_date="20261127"))
    assert len(notices) == 1 and "待核验" in notices[0][0]
    plan["cl_reference"] = _cl_reference("L")
    F.L_PLAN_PATH.write_text(json.dumps({"signals": [plan]}), encoding="utf-8")
    poll(dict(l_proc=done, l_proc_kind="cl_reference", l_proc_date="20261127"))
    poll({})
    assert len(notices) == 2 and "L计划更新" in notices[1][0] and "59.7%" in notices[1][1]


@pytest.mark.parametrize("decision,same,expected", [
    ("BLOCK", False, ("", "", "")), ("BLOCK", True, "L不开仓、不递补"),
    ("UNKNOWN", False, "待核验"), ("LIMIT", False, ("300324.SZ", "C", "")),
    ("NORMAL", False, ("300324.SZ", "C", "")),
])
def test_c_risk_preview_preserves_reserve_and_rejects_blocked_same_stock(decision, same, expected):
    from qn_l_notice_budget import C_CHECK, C_REQ, c_review_for_preview
    req = dict(version="C2", code="300324.SZ", signal_date="20261127", planned_buy_date="20261130")
    files = {C_REQ: json.dumps(req),
             C_CHECK: json.dumps(dict(days={"20261127": dict(c_level=decision, c_notice=req)}))}
    result = c_review_for_preview(files, "20261127", "20261130",
                                  "300324.SZ" if same else "300469.SZ", "300324.SZ", "C")
    if isinstance(expected, tuple):
        assert result == expected
    else:
        assert expected in result[2]
