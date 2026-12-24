# -*- coding: utf-8 -*-
"""Forward A_System phone notifications from QMT's log to Bark (and rebuild exported files).

From 2026-10-23 QMT's built-in Python may not use the network. The QMT-native A_System
turns every Bark request of the production notifier into one marked line in QMT's log:

    [A_SYSTEM_NOTIFY live] <id> /<title>/<body>?<query>      (URL-encoded, ASCII only)

This program runs OUTSIDE QMT (normal Windows Python, network allowed), reads new lines of
QMT's log files, and sends each line of the live copy once to the real Bark address from
C:\\A_System\\.env. It never talks to QMT and cannot place or cancel orders.

QMT also writes files a program outside QMT needs as marked chunks,
    [A_SYSTEM_EXPORT live] <path> <id> <i>/<n> <base64 zlib chunk>
which are rebuilt into %LOCALAPPDATA%\\A_System\\qmt_native\\qmt_export\\. Once such an export of the live copy
exists, the checks that cannot run inside QMT (qmt_external_checks.py: factor health and the
trade-by-trade alignment) are started once per trading day after 18:40 Beijing time.

QMT writes strategy output to userdata\\log\\XtClient_FormulaOutput_YYYYMMDD.log and keeps the
file open: the size and time shown in the directory lag behind, so the real length is taken
from an open handle.

QMT's built-in Python cannot see future trading days nor reach Tushare, so every 6 hours this
program writes the SSE trade calendar (Tushare, TUSHARE_TOKEN from .env) into the registry key of
the trading switch (value TradeCalendar); the strategy merges the future days.

Close-data check (2026-12-10, when config close_data_check.enabled): from 15:40 on a trading day until 08:40 of
the next one, scripts/build_close_reference.py fetches the signal day's daily bars and the last 10 days' limit-up
lists from Tushare and, once two fetches agree, writes them into the same registry key (value CloseRef); QMT checks
its own limit-up pool against them and repairs it (src/close_data_check.py, docs/close_data_check.md).

QMT 2.1.33 stops every Python strategy while its own process holds a connection outside its
whitelist; such a stop (in QMT's own log XtClient_YYYYMMDD.log) is pushed at once with what to do.

Every 20 s it asks the local Syncthing whether it is connected to the Mac; after 1 minute disconnected it
restarts Syncthing (or starts it when it is not running) and pushes once it is back (11-30: qn_sync_watch.py,
docs/incident_20261130_sync_stall.md).

The live copy's state (11-08: no longer in the broker's key-value store, whose calls froze QMT when
the trade server dropped) comes as [A_SYSTEM_STATE live] lines; qn_state_sink.StateSink (same
folder) stores it in the registry key HKCU\\Software\\A_System\\QmtNative\\StateLive and a disk copy
under %LOCALAPPDATA%\\A_System\\qmt_native\\state\\, where the strategy reads it back when it starts.

QMT's process is checked every 10 s: when it is gone, "⛔ QMT已关闭" is pushed at once, and
"🔑 QMT已重新打开，请登录" when it is back.

Every 2 minutes the newest two dated strategy logs (XtClient_FormulaOutput_YYYYMMDD.log) are copied into
C:\\A_System\\reports\\qmt_native\\ when they grew (written as *.tmp, which is not synced, then renamed), so the
Mac always has today's log for the daily checks and version-switch verification (2026-11-27).

The live copy prints a status line every 20 s. When none arrives for 10 minutes (QMT's Python
frozen, the strategy stopped, or QMT closed) this program pushes an alarm itself, repeats it
hourly (not 23:00-07:00) and reports the recovery; on trading days 3 minutes are enough during the opening
(09:10-09:36) and closing (14:50-15:01) windows (2026-12-23). Every other push comes out of QMT, so a frozen
QMT is otherwise silent (10-24 18:04 to 10-27 00:05 passed without a single push). A stop by the
user (stop_windows.py leaves C:\\A_System\\.manual_stop.json until start_windows.py) raises no alarm.

The L plan job is stopped and started again when it runs longer than 40 minutes, and a notice is pushed when a
Windows update waits for a restart (2026-12-23), because QMT needs a password after every restart.

Usage: py -3.11 qmt_notify_forwarder.py [--logs GLOB] [--mode live] [--from-start] [--once]
                                        [--strategy A_SYSTEM_QMT_INNER] [--stall-minutes 10] [--mirror-minutes 2]
"""
from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import glob
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

ROOT = Path(os.environ.get('A_SYSTEM_ROOT', r'C:\A_System'))
BASE = Path(os.environ.get('LOCALAPPDATA', str(ROOT / 'runtime'))) / 'A_System' / 'qmt_native'
STATE = BASE / 'qmt_notify_forwarder.json'
LOG = ROOT / 'logs' / 'qmt_notify_forwarder.log'
MARK = re.compile(rb'\[A_SYSTEM_NOTIFY (live|shadow)\] ([0-9A-Za-z]+-[0-9]+) (/[\x21-\x7e]+)')
EXPORT = re.compile(rb'\[A_SYSTEM_EXPORT (live|shadow)\] ([\x21-\x7e]+) ([0-9A-Za-z]+-[0-9a-f]+) (\d+)/(\d+) ([A-Za-z0-9+/=]*)')
EXPORT_DIR = BASE / 'qmt_export'
STATE_DIR = BASE / 'state'
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(1, str(ROOT))
import qn_state_sink  # noqa: E402
import qn_sync_watch  # noqa: E402
CHECKS = Path(__file__).resolve().with_name('qmt_external_checks.py')
CHECKS_DIR = BASE / 'external_checks'
# 2026-11-14：实盘成交汇总在 C:\A_System 里再放一份，随两端双向同步实时到 Mac（AppData 不在同步文件夹里）
MIRROR_DIR = ROOT / 'reports' / 'qmt_native' / 'qmt_export'
# 2026-11-27（用户同意）：QMT 策略日志每2分钟复制一份到同步目录，Mac 上随时能读当天日志（值守检查、换版核对），
# 不再靠在虚拟机界面里手动起复制循环。两端 Syncthing 是“回收站”式版本保留，同名文件只留一份旧版本。
LOG_MIRROR_DIR = ROOT / 'reports' / 'qmt_native'
KEEP_IDS = 5000
BJ = dt.timezone(dt.timedelta(hours=8))
REMIND_SECONDS = 3600
# 2026-12-23（用户同意）：交易日开仓、收盘平仓两段，停止输出满 3 分钟就报警，其余时间仍是 10 分钟。
# 11-16 到 12-23 的日志里，这两段状态行最长间隔 61 秒。
STALL_TIGHT_WINDOWS = (('0910', '0936'), ('1450', '1501'))
STALL_TIGHT_SECONDS = 180
QUIET_HOURS = ('2300', '0700')  # no repeated stall reminders at night (the first alarm still goes out)
STALL_QUERY = '?' + urllib.parse.urlencode({'group': 'A股实盘', 'level': 'timeSensitive', 'sound': 'alarm'})
INFO_QUERY = '?' + urllib.parse.urlencode({'group': 'A股实盘', 'level': 'passive'})


def log(text: str) -> None:
    line = '%s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), text)
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open('a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    except OSError:
        pass  # 可以忽略：转发程序自己的日志写不了时不能影响转发


CAL_KEY = r'Software\A_System\QmtNative'
CAL_VALUE = 'TradeCalendar'
CAL_REFRESH_SECONDS = 6 * 3600
CAL_RETRY_SECONDS = 3600


def env_value(name: str) -> str:
    env = ROOT / '.env'
    if env.is_file():
        for raw in env.read_text(encoding='utf-8-sig', errors='replace').splitlines():
            key, sep, val = raw.strip().partition('=')
            if sep and key.strip() == name:
                return val.strip().strip('"').strip("'")
    return ''


def calendar_feed(rows) -> str:
    """QMT's built-in Python knows no future trading day and may not use the network (11-05), so
    this program hands it the SSE calendar through the registry key of the trading switch:
    "v1|SSE|<first day>|<one 0/1 per consecutive calendar day>|<sha256[:8]>"."""
    days = dict((str(d), bool(o)) for d, o in rows)
    ordered = sorted(days)
    if len(ordered) < 120:
        raise ValueError('calendar too short: %d days' % len(ordered))
    first = dt.datetime.strptime(ordered[0], '%Y%m%d').date()
    bits = []
    for i in range(len(ordered)):
        day = first + dt.timedelta(days=i)
        key = day.strftime('%Y%m%d')
        if key not in days:
            raise ValueError('calendar has a gap at %s' % key)
        if days[key] and day.weekday() >= 5:
            raise ValueError('weekend %s marked open' % key)
        bits.append('1' if days[key] else '0')
    for year in sorted(set(d[:4] for d in ordered)):
        if ordered[0] <= year + '0101' and year + '1231' <= ordered[-1]:
            opens = sum(1 for d in ordered if d.startswith(year) and days[d])
            if not 230 <= opens <= 255:
                raise ValueError('%s has %d trading days' % (year, opens))
    text = ''.join(bits)
    return 'v1|SSE|%s|%s|%s' % (ordered[0], text, hashlib.sha256((ordered[0] + text).encode('ascii')).hexdigest()[:8])


def fetch_calendar(token: str, today: dt.date) -> list:
    import tushare as ts
    frame = ts.pro_api(token).trade_cal(exchange='SSE', start_date=(today - dt.timedelta(days=90)).strftime('%Y%m%d'),
                                         end_date=(today + dt.timedelta(days=400)).strftime('%Y%m%d'))
    return [(str(d), str(o).strip() in ('1', '1.0')) for d, o in zip(frame['cal_date'], frame['is_open'])]


def write_calendar_registry(value: str) -> None:
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, CAL_KEY) as key:
        winreg.SetValueEx(key, CAL_VALUE, 0, winreg.REG_SZ, value)
        winreg.SetValueEx(key, CAL_VALUE + 'At', 0, winreg.REG_SZ, dt.datetime.now(BJ).strftime('%Y-%m-%d %H:%M:%S'))


CALENDAR_FILE = ROOT / 'data' / 'raw' / 'trade_calendar.csv'
CALENDAR_ALERT_DAYS = 8


def extend_calendar_file(rows: list, today: str, path: Path = CALENDAR_FILE) -> int:
    """把今天之后的日历补进 data/raw/trade_calendar.csv，已有的历史一行不动；返回改动的行数。

    2026-12-23：QMT 用注册表日历，早就到明年；本程序、公告核验、L 计划和盘后检查用这份文件，原来只到 12-31，
    跨年后找不到下一个交易日，公告核验不启动，按规则四个策略都不开仓。交易所调整休市安排时也会跟着更正。"""
    text = path.read_text(encoding='utf-8-sig').splitlines()
    head = text[0].split(',')
    if head != ['exchange', 'cal_date', 'is_open', 'pretrade_date']:
        raise ValueError('trade calendar columns changed: %s' % head)
    old = {line.split(',')[1]: line for line in text[1:] if line.strip()}
    if not old or today not in old:
        raise ValueError('trade calendar file does not contain today')
    fresh = {day: is_open for day, is_open in rows}
    merged, changed = dict(old), 0
    last = max((d for d, line in old.items() if d <= today and line.split(',')[2] in ('1', '1.0')), default='')
    for day in sorted(d for d in fresh if d > today):
        line = 'SSE,%s,%d,%s' % (day, 1 if fresh[day] else 0, last)
        if merged.get(day) != line:
            merged[day], changed = line, changed + 1
        if fresh[day]:
            last = day
    if changed:
        temporary = path.with_suffix('.tmp')
        temporary.write_text('\n'.join([text[0]] + [merged[d] for d in sorted(merged, reverse=True)]) + '\n', encoding='utf-8-sig')
        os.replace(temporary, path)
    return changed


def alert_calendar_end(state: dict, today: str, push=None, path: Path = CALENDAR_FILE) -> None:
    """文件里剩下的交易日不多、又没自动延长成功，每天提醒一次；到期后所有策略都会停止开仓。"""
    left = [d for d in open_dates() if d > today] if path == CALENDAR_FILE else [
        line.split(',')[1] for line in path.read_text(encoding='utf-8-sig').splitlines()[1:]
        if line.split(',')[1] > today and line.split(',')[2] in ('1', '1.0')]
    if len(left) >= CALENDAR_ALERT_DAYS or state.get('calendar_alert') == today:
        return
    if (push or l_push)('⚠️ 交易日历快到期', '虚拟机外部程序的交易日历只剩%d个交易日（到%s），自动延长没有成功。到期后公告核验不会启动，'
                        '所有策略都不开仓。请让 Claude 处理。' % (len(left), max(left) if left else today), True):
        state['calendar_alert'] = today


def refresh_calendar(state: dict, now: float, fetch=fetch_calendar, write=write_calendar_registry,
                     extend=None, alert=None) -> bool:
    """Every 6 hours (an hour after a failure) write the SSE trade calendar for QMT.

    extend、alert 只由正式主循环传入：测试和回归调用本函数时不碰真实日历文件，也不推送。"""
    if now < state.get('calendar_next', 0):
        return False
    state['calendar_next'] = now + CAL_RETRY_SECONDS
    today = dt.datetime.fromtimestamp(now, BJ).strftime('%Y%m%d')
    try:
        return _refresh_calendar(state, now, today, fetch, write, extend)
    finally:
        try:
            if alert:
                alert(state, today)
        except (OSError, ValueError, IndexError) as exc:
            log('trade calendar end check failed: %s: %s' % (type(exc).__name__, str(exc)[:200]))


def _refresh_calendar(state: dict, now: float, today: str, fetch, write, extend) -> bool:
    token = env_value('TUSHARE_TOKEN') or os.environ.get('TUSHARE_TOKEN', '')
    if not token:
        log('trade calendar: TUSHARE_TOKEN missing in %s; QMT calendar not refreshed' % (ROOT / '.env'))
        return False
    try:
        rows = fetch(token, dt.datetime.fromtimestamp(now, BJ).date())
        value = calendar_feed(rows)
        write(value)
    except Exception as exc:
        log('trade calendar refresh failed (retry in 1 h): %s: %s' % (type(exc).__name__, str(exc)[:200]))
        return False
    state['calendar_next'] = now + CAL_REFRESH_SECONDS
    last_open = max(d for d, o in rows if o)
    try:
        changed = extend(rows, today) if extend else 0
        if changed:
            log('trade calendar file extended: %d future days updated, open days through %s' % (changed, last_open))
    except Exception as exc:
        state['calendar_next'] = now + CAL_RETRY_SECONDS
        log('trade calendar file not extended (retry in 1 h): %s: %s' % (type(exc).__name__, str(exc)[:200]))
    log('trade calendar written for QMT: %d days from %s, open days through %s' % (len(rows), min(d for d, _ in rows), last_open))
    return True


QMT_IMAGE = 'XtItClient.exe'
QMT_CHECK_SECONDS = 10


def qmt_running():
    """True/False whether QMT's process exists (tasklist sees elevated processes too), None if unknown."""
    try:
        out = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq ' + QMT_IMAGE, '/FO', 'CSV', '/NH'],
                             capture_output=True, text=True, timeout=20,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout
    except Exception:
        return None
    return QMT_IMAGE.lower() in out.lower()


def watch_qmt_process(state: dict, base: str, now: float, running, manual_stop: bool) -> None:
    """11-05 23:29: QMT was closed and the first push came 5 minutes later. Push at once when QMT's
    process is gone (two checks in a row, 10 s apart) and again when it is back."""
    if running is None:
        return
    if running:
        state['qmt_absent'] = 0
        closed_at = state.pop('qmt_closed_at', None)
        if closed_at is not None and base:
            body = ('QMT在 %s（北京时间）重新打开，之前关闭了 %d 分钟。请在虚拟机里登录（新版要先点“用户账户控制”的“是”），'
                    '登录后A_SYSTEM会自动启动；已经登录就不用管。' % (bj_clock(now), max(0, now - closed_at) / 60))
            if send(base, stall_path('🔑 QMT已重新打开，请登录', body)):
                log('QMT reopened push sent')
        return
    state['qmt_absent'] = state.get('qmt_absent', 0) + 1
    if state['qmt_absent'] < 2 or 'qmt_closed_at' in state:
        return
    state['qmt_closed_at'] = now
    if not base:
        log('BARK_URL missing; QMT closed push not sent')
        return
    body = ('QMT交易端在 %s（北京时间）关闭或退出，A_System不在运行：不交易，也不执行止损、止盈、到期卖出。守护程序会自动重新打开QMT：'
            '请在虚拟机里点“用户账户控制”的“是”，再输入密码登录；登录后A_SYSTEM自动启动。' % bj_clock(now))
    if manual_stop:
        body += '（之前执行过 stop_windows.py，交易处于暂停。）'
    if send(base, stall_path('⛔ QMT已关闭', body)):
        log('QMT closed push sent')


def bark_base() -> str:
    value = os.environ.get('BARK_URL', '')
    env = ROOT / '.env'
    if not value and env.is_file():
        for raw in env.read_text(encoding='utf-8-sig', errors='replace').splitlines():
            key, sep, val = raw.strip().partition('=')
            if sep and key.strip() == 'BARK_URL':
                value = val.strip().strip('"').strip("'")
    return value.rstrip('/')


def load_state() -> dict:
    try:
        state = json.loads(STATE.read_text(encoding='utf-8'))
        if isinstance(state, dict):
            return state
    except (OSError, ValueError):
        pass  # 可以忽略：状态文件读不了按初始状态重新开始
    return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    os.replace(tmp, STATE)


def send(base: str, path: str) -> bool:
    for attempt in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(base + path, method='GET'), timeout=10) as resp:
                if 200 <= resp.status < 300:
                    return True
                log('Bark returned HTTP %s' % resp.status)
        except Exception as exc:  # network trouble: retry with a short backoff
            log('Bark send failed (attempt %d): %s' % (attempt + 1, exc))
        time.sleep(min(30, 2 ** attempt))
    return False


def store_export(rel: str, ident: str, chunks: dict, total: int) -> None:
    data = zlib.decompress(base64.b64decode(''.join(chunks[i] for i in range(1, total + 1))))
    target = EXPORT_DIR / Path(rel).name
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + '.tmp')
    tmp.write_bytes(data)
    os.replace(tmp, target)
    meta = {'path': rel, 'id': ident, 'bytes': len(data), 'received_at': dt.datetime.now(BJ).isoformat()}
    (EXPORT_DIR / (Path(rel).name + '.json')).write_text(json.dumps(meta), encoding='utf-8')
    try:  # 同步用的副本写不成不影响原来的导出（检查只读 AppData 那份）
        MIRROR_DIR.mkdir(parents=True, exist_ok=True)
        tmp = MIRROR_DIR / (target.name + '.tmp')
        tmp.write_bytes(data)
        os.replace(tmp, MIRROR_DIR / target.name)
        (MIRROR_DIR / (target.name + '.json')).write_text(json.dumps(meta), encoding='utf-8')
    except OSError as exc:
        log('export mirror failed: %s' % exc)


def collect_exports(chunk: bytes, mode: str, pending: dict) -> None:
    for match in EXPORT.finditer(chunk):
        line_mode, rel, ident, index, total, part = (g.decode('ascii') for g in match.groups())
        if line_mode != mode:
            continue
        item = pending.setdefault((rel, ident), {})
        item[int(index)] = part
        if len(item) == int(total):
            try:
                store_export(rel, ident, item, int(total))
                log('export rebuilt: %s (%s)' % (rel, ident))
            except Exception as exc:
                log('export %s %s unreadable: %s' % (rel, ident, exc))
            del pending[(rel, ident)]


def open_dates() -> list[str]:
    try:
        lines = (ROOT / 'data' / 'raw' / 'trade_calendar.csv').read_text(encoding='utf-8-sig').splitlines()
    except OSError:
        return []
    head = lines[0].split(',')
    i_date, i_open = head.index('cal_date'), head.index('is_open')
    return sorted(r.split(',')[i_date] for r in lines[1:] if r.split(',')[i_open].strip() in ('1', '1.0'))


def maybe_run_checks(mode: str, runner: dict) -> None:
    """Start the outside-QMT checks once per trading day after 18:40 (retry every 30 min until 23:00)."""
    proc = runner.get('proc')
    if proc is not None:
        if proc.poll() is None:
            return
        log('external checks finished with exit code %s' % proc.returncode)
        runner['proc'] = None
    if mode != 'live' or not CHECKS.is_file() or not (EXPORT_DIR / 'trade_completion_summary.csv.json').is_file():
        return
    now = dt.datetime.now(BJ)
    day = now.strftime('%Y%m%d')
    if day not in open_dates() or not ('1840' <= now.strftime('%H%M') < '2300'):
        return
    if (CHECKS_DIR / ('done_%s.json' % day)).is_file() or time.time() - runner.get('started', 0) < 1800:
        return
    CHECKS_DIR.mkdir(parents=True, exist_ok=True)
    with (CHECKS_DIR / ('run_%s.log' % day)).open('ab') as out:
        runner['proc'] = subprocess.Popen([sys.executable, str(CHECKS), '--signal-date', day], cwd=str(ROOT),
                                          stdout=out, stderr=subprocess.STDOUT)
    runner['started'] = time.time()
    log('external checks started for %s' % day)


L_SIGNAL = ROOT / 'scripts' / 'run_strategy_l_signal.py'
L_RETRY_SECONDS = 600      # 龙虎榜取数及双源对账未完成时，10 分钟后再试
CL_ATTACHMENT_RETRY_SECONDS = 1200  # 同一份 C、L 分仓资料补传仍间隔 20 分钟
L_TASK_TIMEOUT_SECONDS = 2400  # 跑满 40 分钟还没结束算卡住（平时约 20 秒；12-03 网络慢时跑了 33 分钟，最后是成功的）
L_PLAN_PATH = ROOT / 'reports' / 'strategy_l' / 'l_signals_recent.json'
L_PLAN_QUERY = '?' + urllib.parse.urlencode({'group': 'A股实盘', 'level': 'active'})
L_ALERT_QUERY = '?' + urllib.parse.urlencode({'group': 'A股实盘', 'level': 'timeSensitive'})
L_PUSH_RETRY_SECONDS = 600


def l_framework_on() -> bool:
    """只有组合框架开关是 ACE+M+L（config.json 的 portfolio_framework=ace_m_l）才跑 L；读不了配置按现行（不跑）。"""
    try:
        config = json.loads((ROOT / 'config' / 'config.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return False
    return str(config.get('portfolio_framework') or '').strip().lower() == 'ace_m_l'


def open_positions_at_close(signal_date: str, buy_date: str = '') -> list | None:
    """信号日收盘后仍持有的策略仓位（QMT 导出的逐笔成交汇总：买入股数>0、卖出股数<买入股数）。

    locked=True 是停牌锁住、买入日 buy_date 已不占名额的旧仓（2026-12-25，规则见 src/suspended_holding.py）。

    导出时间早于信号日 15:05（收盘卖出还没反映进来）或读不到，返回 None：推送里不下结论。
    QMT 内容不变也每 30 分钟重新导出一次，received_at 能说明数据是不是收盘后的。
    """
    close = dt.datetime.strptime(signal_date + '1505', '%Y%m%d%H%M').replace(tzinfo=BJ)
    for folder in (EXPORT_DIR, MIRROR_DIR):
        try:
            meta = json.loads((folder / 'trade_completion_summary.csv.json').read_text(encoding='utf-8'))
            received = dt.datetime.fromisoformat(str(meta['received_at']))
            text = (folder / 'trade_completion_summary.csv').read_text(encoding='utf-8-sig')
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if received.tzinfo is None or received < close:
            continue
        from src.suspended_holding import DailySuspensions, slot_released

        suspended, held = DailySuspensions(ROOT / 'data' / 'raw'), []
        for row in csv.DictReader(io.StringIO(text)):
            try:
                bought = int(float(row.get('entry_filled_qty') or 0))
                sold = int(float(row.get('exit_filled_qty') or 0))
            except ValueError:
                continue
            if bought > 0 and sold < bought:
                held.append({'leg': str(row.get('strategy_leg', '')).strip().upper(),
                             'code': str(row.get('ts_code', '')).strip(), 'name': str(row.get('name', '')).strip(),
                             'exit': str(row.get('planned_exit_date', '')).strip(),
                             'locked': slot_released(dict(row, buy_date=row.get('entry_date')), buy_date, suspended)})
        return held
    return None


def _mmdd(day: str) -> str:
    return '%s-%s' % (day[4:6], day[6:8]) if len(day) == 8 else day


def l_exit_words(exit_day: str, buy_day: str) -> str:
    """持仓的卖出说法：计划卖出日不早于买入日写“计划MM-DD收盘卖出”，早于（跌停/停牌顺延）写还没卖掉。"""
    if not exit_day:
        return '还没卖出'
    if exit_day >= buy_day:
        return '计划%s收盘卖出' % _mmdd(exit_day)
    return '原计划%s卖出、还没卖掉（顺延）' % _mmdd(exit_day)


def l_plan_message(signal_date: str, morning: bool) -> tuple:
    """L 计划算好后的推送（标题，正文）：读 L 晚间信号写的滚动文件里这个信号日的那条。"""
    label = '今日' if morning else '明日'
    try:
        payload = json.loads(L_PLAN_PATH.read_text(encoding='utf-8'))
        signals = payload.get('signals', []) if isinstance(payload, dict) else payload
        plan = [x for x in signals if isinstance(x, dict) and str(x.get('signal_date', '')) == signal_date][-1]
    except (OSError, ValueError, IndexError) as exc:
        return ('⚠️ %sL计划读不到' % label, 'L晚间信号说已完成，但计划文件里没有信号日%s的计划（%s），请查日志。' % (
            signal_date, exc))
    buy = str(plan.get('planned_buy_date', ''))
    when = '%s-%s' % (buy[4:6], buy[6:8]) if len(buy) == 8 else buy
    source_note = ('本计划使用东方财富龙虎榜，Tushare 数据到齐后复核。'
                   if plan.get('lhb_source') == 'eastmoney' else '')
    if str(plan.get('status', '')) != 'SIGNAL_READY' or not plan.get('ts_code'):
        return ('📋 %sL无计划' % label, '龙虎榜信号日%s没有符合L规则的股票（分支%s），%s不开L；ACE和M照常。%s' % (
            signal_date, plan.get('branch', ''), when, source_note))
    code, name = str(plan.get('ts_code', '')), str(plan.get('name', ''))
    head = 'L首选%s(%s)，分支%s' % (name, code, plan.get('branch', ''))
    # 2026-11-27（用户要求通知和回测同一逻辑）：回测里持仓到卖出日收盘才释放；L 同一时间最多1只；
    # 首选是 ACE/M 当天持有的股票不买；都不递补。收盘后的持仓能确定买不了，就直接写不买。
    held = open_positions_at_close(signal_date, buy)
    if held is not None:
        own_l = [x for x in held if x['leg'] == 'L' and not x['locked']]
        if own_l:
            x = own_l[0]
            return ('📋 %sL计划：不开新L（仍有L持仓）' % label,
                    '%s。但L仍持有%s(%s)，%s；L同一时间最多1只，%s不买%s，也不递补（和回测一致）。%s' % (
                        head, x['name'], x['code'], l_exit_words(x['exit'], buy), when, name, source_note))
        same = [x for x in held if x['code'] == code]
        if same:
            from src.portfolio_ace_m import fund_family

            x = same[0]
            owner = 'ACE（%s）' % x['leg'] if fund_family(x['leg']) == 'ACE' else x['leg']
            return ('📋 %sL计划：不开新L（首选是%s的持仓）' % (label, owner),
                    '%s。但这只股票是%s的持仓，%s；L不买%s持有的股票，%s不买，也不递补（和回测一致）。%s' % (
                        head, owner, l_exit_words(x['exit'], buy), '账户里还' if owner == 'L' else '其他策略', when,
                        source_note))
    from qmt_native_phase0.qn_candidate_review import load
    risk = load(ROOT / 'reports' / 'candidate_risk' / signal_date / 'latest.json').get('receipt') or {}
    if risk.get("signal") == signal_date and risk.get("buy") == buy and risk.get("red", {}).get(code):
        return ("📋 %sL计划：暂无可执行首选" % label,
                "%s。暂不计入开仓预算，不递补，最终以早盘正式计划为准。" % head)
    if (risk.get("buy") != buy or "L" not in risk.get("covered", {}).get(code, [])
            or (morning and risk.get("stage") != "PREOPEN")):
        source_note += "预算为预估，以早盘正式计划为准。"
    allowed = plan.get('l_allowed')
    own = '待核实'
    if isinstance(allowed, bool):
        own = '正常' if allowed else '自身停手'
    try:
        from qn_l_notice_budget import l_budget_text

        config = json.loads((ROOT / 'config' / 'config.json').read_text(encoding='utf-8-sig'))
        budget_text = l_budget_text(plan, signal_date, config=config, state_dir=STATE_DIR, log_dir=LOG_MIRROR_DIR, held=held)
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, zlib.error) as exc:
        log('L close budget unavailable for %s: %s' % (signal_date, exc))
        budget_text = '预计开仓比例和金额待盘前核定（收盘定仓数据未核实）。'
    if budget_text.startswith('C公告风险排除同票'):
        return ('📋 %sL不开仓：%s' % (label, name), '%s。%s%s' % (head, budget_text, source_note))
    if budget_text.startswith('C、L分仓待核验'):
        return ('⚠️ %sL计划待核验：%s' % (label, name),
                '%s，计划买入日%s。%s%s' % (head, when, budget_text, source_note))
    tail = ('如果ACE当天计划买同一只，L不买、不递补（08:50开仓计划推送会写明）。' if held is not None else
            '持仓数据还没更新到信号日收盘，%s买不买以开盘前持仓为准（08:50开仓计划推送会写明）。' % when)
    return ('📋 %sL计划：%s' % (label, name),
            '%s，计划买入日%s。%s L自身状态：%s。09:20限价预挂（最高为涨停价减0.01元），开盘涨停不买、不递补，'
            '买入后下一个交易日收盘卖出。%s%s' % (head, when, budget_text, own, tail, source_note))


def l_push(title: str, body: str, alert: bool = False) -> bool:
    base = bark_base()
    if not base:
        log('L push skipped: no Bark URL')
        return False
    return send(base, '/%s/%s%s' % (urllib.parse.quote(title), urllib.parse.quote(body),
                                    L_ALERT_QUERY if alert else L_PLAN_QUERY))


def maybe_alert_l_missing(runner: dict, now: dt.datetime, days: list, push=None) -> None:
    """L 计划到点还没生成就提醒（初级）：当晚 23:00 后提醒“明早 08:20 再试”；次日 09:10 后兜底也没成，提醒今日 L 不开仓。

    每个信号日每种提醒只推一次（推成功才写标记）；推送失败 10 分钟后再试。"""
    push = push or l_push
    day, hhmm = now.strftime('%Y%m%d'), now.strftime('%H%M')
    if day not in days:
        return
    if '2300' <= hhmm:
        sig, kind = day, 'late'
    elif '0910' <= hhmm < '1200':
        past = [d for d in days if d < day]
        sig, kind = (past[-1] if past else ''), 'missing'
    else:
        return
    if not sig or (CHECKS_DIR / ('l_done_%s.json' % sig)).is_file() or (CHECKS_DIR / ('l_%s_%s.json' % (kind, sig))).is_file():
        return
    if time.time() - runner.get('l_alert_tried', 0) < L_PUSH_RETRY_SECONDS:
        return
    runner['l_alert_tried'] = time.time()
    log_name = 'external_checks/l_signal_%s.log' % sig
    if kind == 'late':
        title = '⚠️ 明日L计划还没生成'
        body = ('截至23:00尚未生成L计划，请查Tushare、东方财富数据和晚间任务日志（%s）。'
                '明早08:20会再试一次，再失败明日L不开仓。ACE和M不受影响。' % log_name)
    else:
        title = '⛔ 今日L不开仓：L计划没生成'
        body = ('信号日%s的L计划晚上和今早08:20兜底都没生成。请查Tushare、东方财富数据和任务日志（%s）。'
                '今日L不开仓，ACE和M照常。'
                '请在Claude发送：甲·临时复核' % (sig, log_name))
    if push(title, body, True):
        CHECKS_DIR.mkdir(parents=True, exist_ok=True)
        (CHECKS_DIR / ('l_%s_%s.json' % (kind, sig))).write_text(json.dumps({'signal_date': sig, 'at': time.time()}),
                                                                 encoding='utf-8')
        log('L %s alert pushed for %s' % (kind, sig))


def l_signal_window(now: dt.datetime, days: list) -> str:
    """策略 L 晚间信号（ACE+M+L，2026-11-26）：返回该跑的信号日，不在时间窗内返回空。

    交易日16:30后算当天，凌晨及休市日16:30后可补最近交易日。交易日09:10以后到16:30以前不启动。"""
    day, hhmm = now.strftime('%Y%m%d'), now.strftime('%H%M')
    if day in days and hhmm >= '1630':
        return day
    if hhmm < '0910' or (day not in days and hhmm >= '1630'):
        return max((d for d in days if d < day), default='')
    return ''


def l_published_plans(days: list, today: str) -> dict:
    """只处理已完成发布流程的计划，包含无候选日以及已被 Tushare 更正的计划。"""
    try:
        payload = json.loads(L_PLAN_PATH.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {}
    signals = payload.get('signals', []) if isinstance(payload, dict) else payload
    if not isinstance(signals, list):
        return {}
    trade_days = dict(zip(days, days[1:]))
    eligible = {}
    for item in signals:
        if not isinstance(item, dict) or not item.get('lhb_source'):
            continue
        sig = str(item.get('signal_date', ''))
        buy = str(item.get('planned_buy_date', ''))
        status = item.get('status')
        if not sig or sig > today or trade_days.get(sig) != buy:
            continue
        if status != 'NO_CANDIDATE' and (status != 'SIGNAL_READY' or not item.get('ts_code')):
            continue
        if (CHECKS_DIR / ('l_done_%s.json' % sig)).is_file():
            eligible[sig] = item
    return eligible


def l_reconciliation_result(signal_date: str) -> dict:
    path = L_PLAN_PATH.parent / 'l_reconciliation' / ('%s.json' % signal_date)
    try:
        result = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {}
    if not isinstance(result, dict) or result.get('signal_date') != signal_date:
        return {}
    return result if result.get('status') in ('MATCHED', 'MISMATCH') else {}


def remember_cl_notice(signal_date: str, title: str, body: str) -> None:
    """仅在确实发过待核验通知时保留补发依据。旧版或已推送正式预算无需补发。"""
    marker = CHECKS_DIR / ('l_cl_pending_%s.json' % signal_date)
    try:
        if 'L计划待核验' in title and 'C、L分仓待核验' in body:
            marker.write_text(json.dumps({'signal_date': signal_date}), encoding='utf-8')
        else:
            marker.unlink(missing_ok=True)
    except OSError as exc:
        log('L budget notice marker unavailable for %s: %s' % (signal_date, exc))


def maybe_push_cl_update(signal_date: str, plan: dict, now: dt.datetime, runner: dict, push) -> None:
    """当天 C、L 基准补齐且确实改变比例时更新一次。复用计划进程和重试间隔，不另做轮询。"""
    ref = plan.get('cl_reference')
    buy = str(plan.get('planned_buy_date', ''))
    if (not isinstance(ref, dict) or not ref.get('preference')
            or plan.get('l_allowed') is not True or plan.get('status') != 'SIGNAL_READY'
            or now.strftime('%Y%m%d%H%M') >= buy + '0850'):
        return
    key = (signal_date, ref['preference'], plan.get('ts_code'))
    last = runner.get('cl_notice_last')
    if last and last[0] == key and time.time() - last[1] < L_PUSH_RETRY_SECONDS:
        return
    runner['cl_notice_last'] = (key, time.time())
    marker = CHECKS_DIR / ('l_cl_pending_%s.json' % signal_date)
    if not marker.is_file():
        return
    # Tushare 更正优先，若更正通知失败，等原通道补发，避免同一预算重复通知。
    correction = l_reconciliation_result(signal_date)
    if (correction.get('status') == 'MISMATCH' and correction.get('changed_candidates')
            and not (CHECKS_DIR / ('l_reconciliation_notice_%s.json' % signal_date)).is_file()):
        return
    title, body = l_plan_message(signal_date, morning=now.strftime('%Y%m%d') == buy)
    if 'C、L同日分仓' in body and push('📋 C、L分仓已核验｜L计划更新', body, False):
        remember_cl_notice(signal_date, title, body)
        log('C/L budget update pushed for %s' % signal_date)


def maybe_push_l_correction(signal_date: str, buy_date: str, today: str, result: dict, runner: dict, push) -> None:
    marker = CHECKS_DIR / ('l_reconciliation_notice_%s.json' % signal_date)
    if marker.is_file():
        return
    if today < buy_date and _paired_close_notice(signal_date, buy_date, ""):
        return  # 已明确有L仓，本次仅校正龙虎榜数据，不重复发不开仓通知。
    tried = runner.setdefault('l_reconciliation_alert_tried', {})
    now = time.time()
    if now - tried.get(signal_date, 0) < L_PUSH_RETRY_SECONDS:
        return
    tried[signal_date] = now
    public_first = result.get('public_first') or '无候选'
    tushare_first = result.get('tushare_first') or '无候选'
    detail = '信号日%s，东方财富首选%s，Tushare 首选%s。' % (signal_date, public_first, tushare_first)
    candidates = []
    for item in (result.get('tushare_candidates') or [])[:3]:
        if isinstance(item, dict):
            code, name = str(item.get('ts_code') or ''), str(item.get('name') or '')
            if code:
                candidates.append('%s(%s)' % (name, code) if name else code)
        elif item:
            candidates.append(str(item))
    total = result.get('tushare_count')
    summary = ('Tushare 共%s只候选' % total if total is not None else 'Tushare 候选总数未记录')
    lineup = '%s，前%s名为%s。' % (summary, len(candidates), '、'.join(candidates)) if candidates else summary + '。'
    if result.get('plan_replaced'):
        plan_title, plan_body = l_plan_message(signal_date, morning=(today == buy_date))
        body = detail + lineup + '已更新正式计划。%s。%s' % (plan_title, plan_body)
    else:
        body = detail + lineup + '已过%s开仓计划更新截止时间，本次执行依据已发布的计划。' % _mmdd(buy_date)
    if push('📋 L计划更新｜以Tushare为准', body, False):
        if result.get('plan_replaced'):
            remember_cl_notice(signal_date, plan_title, plan_body)
        marker.write_text(json.dumps({'signal_date': signal_date, 'at': now}), encoding='utf-8')
        log('L correction pushed for %s (plan_replaced=%s): %s' %
            (signal_date, bool(result.get('plan_replaced')), lineup))


def needs_cl_attachment(plan: dict, runner: dict) -> bool:
    if plan.get('status') != 'SIGNAL_READY' or plan.get('l_allowed') is not True:
        return False
    path = L_PLAN_PATH.parent / 'cl_reference.json'
    try:
        stat = path.stat()
        key = (plan['signal_date'], plan.get('generated_at'), plan.get('ts_code'), stat.st_mtime_ns)
        last = runner.get('cl_attachment')
        if last and last[0] == key and time.time() - last[1] < CL_ATTACHMENT_RETRY_SECONDS:
            return False
        runner['cl_attachment'] = (key, time.time())
        ref = json.loads(path.read_text(encoding='utf-8-sig'))
        return (isinstance(ref, dict) and ref.get('signal_date') == plan['signal_date']
                and ref.get('planned_buy_date') == plan['planned_buy_date'] and ref != plan.get('cl_reference'))
    except (OSError, ValueError, KeyError):
        return False


def start_l_task(runner: dict, signal_date: str, popen, *, reconcile: bool, write_registry: bool, log_path: Path,
                 attach_cl: bool = False) -> None:
    CHECKS_DIR.mkdir(parents=True, exist_ok=True)
    log_path.touch()  # 对账服务重启后仍能从日志时间保留重试间隔
    mode = 'reconciliation' if reconcile else ('cl_reference' if attach_cl else 'signal')
    cmd = [sys.executable, str(L_SIGNAL), '--signal-date', signal_date]
    if reconcile:
        cmd.append('--reconcile-only')
    if attach_cl:
        cmd.append('--attach-cl-only')
    if write_registry:
        cmd.append('--write-registry')
    with log_path.open('ab') as out:
        runner['l_proc'] = popen(cmd, cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT)
    runner['l_proc_kind'], runner['l_proc_date'], runner['l_proc_started'] = mode, signal_date, time.time()
    if mode == 'signal':
        runner['l_signal_date'], runner['l_started'] = signal_date, time.time()
    log('L %s started for %s' % (mode, signal_date))


def _paired_close_notice(signal_date, buy_date, code):
    """只合并同一次初选已告知的L。晚到首选仍按原样预报，已持有L则不用再报。"""
    path = "data/state/open_plan_push.json"
    try:
        _, files = qn_state_sink.read_committed_snapshot(str(STATE_DIR / "live"), (path,))
        state = json.loads(files[path])
        review = state.get("close_review") or {}
        if (not buy_date or state.get("initial_plan") != buy_date or review.get("action") != buy_date
                or review.get("signal") != signal_date):
            return False
        if state.get("initial_l_held") is True:
            return True
        return bool(code and code in state.get("initial_l_codes", []))
    except (OSError, KeyError, ValueError, TypeError, AttributeError, zlib.error):
        return False  # 无法确认由双轮通知接手，保留原来的独立L通知，不能漏报。


def l_task_stuck(mode: str, runner: dict, now: dt.datetime, days: list | None, push) -> bool:
    """L 程序还没结束时调用：跑满 40 分钟就结束它（只结束自己启动的这一个）并推送，返回 True 让调度重新启动。

    2026-12-23（用户同意）：以前没结束就一直等，既不重试，也轮不到“L计划没生成”的提醒。到点时第一步的采集子程序
    （自带 15 分钟上限）早已结束，结果文件都是先写临时文件再换名，结束进程不会留下半截数据。"""
    ran = time.time() - runner.get('l_proc_started', time.time())
    if ran >= L_RETRY_SECONDS:
        alert_l_missing_if_on(mode, runner, now, days, push)
    if ran < L_TASK_TIMEOUT_SECONDS:
        return False
    proc = runner['l_proc']
    proc.kill()
    proc.wait(timeout=10)
    runner['l_proc'] = None
    kind, sig = runner.pop('l_proc_kind', 'signal'), runner.pop('l_proc_date', '')
    log('L %s for %s stopped: still running after %d s' % (kind, sig, ran))
    pushed = runner.setdefault('l_stuck_pushed', set())
    if (kind, sig) not in pushed and QUIET_HOURS[1] <= now.strftime('%H%M') < QUIET_HOURS[0]:  # 夜里只记日志，不吵醒
        what = {'signal': 'L计划', 'reconciliation': 'L计划和Tushare对账的'}.get(kind, 'C、L分仓资料的')
        if (push or l_push)('⚠️ L计划程序卡住，已自动结束',
                            '信号日%s，%s程序跑了%d分钟没有结束，已自动结束，还来得及就马上重来。L计划最后有没有生成，'
                            '仍按原来的推送通知。ACE和M不受影响，不用操作。' % (sig, what, ran / 60), False):
            pushed.add((kind, sig))
    return True


def maybe_run_l_signal(mode: str, runner: dict, now: dt.datetime | None = None, days: list | None = None,
                       popen=subprocess.Popen, push=None) -> None:
    """计划生成与发布后的对账共用一个进程槽。已过执行截止的对账始终以只读模式启动。"""
    proc = runner.get('l_proc')
    now = now or dt.datetime.now(BJ)
    if proc is not None and proc.poll() is None:
        if not l_task_stuck(mode, runner, now, days, push):
            return
    elif proc is not None:
        code, sig = proc.returncode, runner.pop('l_proc_date', '')
        kind = runner.pop('l_proc_kind', 'signal')
        log('L %s for %s finished with exit code %s' % (kind, sig, code))
        if kind == 'signal' and code == 0 and sig:
            CHECKS_DIR.mkdir(parents=True, exist_ok=True)
            (CHECKS_DIR / ('l_done_%s.json' % sig)).write_text(json.dumps({'signal_date': sig, 'at': time.time()}),
                                                                 encoding='utf-8')
            title, body = l_plan_message(sig, morning=now.hour < 12)
            plans = l_published_plans(days if days is not None else open_dates(), now.strftime("%Y%m%d"))
            item = plans.get(sig) or {}
            buy = item.get("planned_buy_date")
            if (now.hour >= 12 and title.startswith("📋") and buy
                    and _paired_close_notice(sig, buy, item.get("ts_code") or "")):
                log("L plan for %s included in initial close notice" % sig)
                remember_cl_notice(sig, title, body)
            else:
                if (now.hour >= 12 and item.get("ts_code") and title.startswith("📋 明日L计划：")
                        and not title.startswith(("📋 明日L计划：不开新L", "📋 明日L计划：暂无可执行首选"))):
                    title += "（初选待审核）"
                if not (push or l_push)(title, body, False):
                    log('L plan push failed for %s (the 08:50 morning plan push repeats it)' % sig)
                else:
                    remember_cl_notice(sig, title, body)
        runner['l_proc'] = None
    if mode != 'live' or not L_SIGNAL.is_file() or not l_framework_on():
        return
    days = days if days is not None else open_dates()
    maybe_alert_l_missing(runner, now, days, push)
    sig = l_signal_window(now, days)
    if sig and not (CHECKS_DIR / ('l_done_%s.json' % sig)).is_file():
        if runner.get('l_signal_date') != sig or time.time() - runner.get('l_started', 0) >= L_RETRY_SECONDS:
            start_l_task(runner, sig, popen, reconcile=False, write_registry=True,
                         log_path=CHECKS_DIR / ('l_signal_%s.log' % sig))
            return
    today, hhmm = now.strftime('%Y%m%d'), now.strftime('%H%M')
    plans = l_published_plans(days, today)
    pending = []
    for day in sorted(plans, reverse=True):
        result = l_reconciliation_result(day)
        if result.get('status') == 'MISMATCH' and result.get('changed_candidates'):
            maybe_push_l_correction(day, str(plans[day]['planned_buy_date']), today, result, runner, push or l_push)
        elif not result and 'eastmoney' in (plans[day].get('lhb_source'), plans[day].get('lhb_initial_source')):
            pending.append(day)
        if day == sig:
            maybe_push_cl_update(day, plans[day], now, runner, push or l_push)
    # 不与 Tushare 更正并发。失败按既有间隔重试，不占用其他对账机会。
    if sig in plans and needs_cl_attachment(plans[sig], runner):
        start_l_task(runner, sig, popen, reconcile=False, write_registry=True, attach_cl=True,
                     log_path=CHECKS_DIR / ('l_cl_reference_%s.log' % sig))
        return
    for day in pending:
        path = CHECKS_DIR / ('l_reconciliation_%s.log' % day)
        try:
            last_attempt = path.stat().st_mtime
        except FileNotFoundError:
            last_attempt = 0.
        if time.time() - last_attempt >= L_RETRY_SECONDS:
            buy_date = str(plans[day]['planned_buy_date'])
            can_replace = today < buy_date or (today == buy_date and hhmm < '0910')
            start_l_task(runner, day, popen, reconcile=True, write_registry=can_replace, log_path=path)
            return


# 收盘数据核对（2026-12-10，src/close_data_check.py）：收盘后从 Tushare 取核对用的参考数据写进注册表 CloseRef。
# 交易日15:40起到下一个交易日08:40，没发布前每5分钟取一次（前后两次一样才发布，所以至少两次）；发布后到当晚23:00
# 每小时再取一次，Tushare 晚上改了数据也能跟上。只有 config.json 的 close_data_check.enabled 打开才跑。
CLOSE_REF = ROOT / 'scripts' / 'build_close_reference.py'
CLOSE_REF_RETRY_SECONDS = 300
CLOSE_REF_RECHECK_SECONDS = 3600
CLOSE_REF_TIMEOUT_SECONDS = 1200  # 跑满 20 分钟还没结束算卡住（上线以来 216 次用时 9～77 秒）


def close_check_on() -> bool:
    try:
        config = json.loads((ROOT / 'config' / 'config.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return False
    return bool((config.get('close_data_check') or {}).get('enabled'))


def close_ref_window(now: dt.datetime, days: list) -> str:
    """该取参考数据的信号日；不在时间窗内返回空。信号日=15:40后的当天或之前最近的交易日，取到下一个交易日08:40为止。"""
    today, hhmm = now.strftime('%Y%m%d'), now.strftime('%H%M')
    past = [d for d in days if d < today or (d == today and hhmm >= '1540')]
    if not past:
        return ''
    sig = past[-1]
    later = [d for d in days if d > sig]
    if later and (today > later[0] or (today == later[0] and hhmm >= '0840')):
        return ''
    return sig


def close_ref_stuck(runner: dict, now: dt.datetime, push) -> bool:
    """取核对数据的程序还没结束时调用：跑满 20 分钟就结束它（只结束自己启动的这一个）并推送，返回 True 让调度重新启动。

    2026-12-24（用户同意，和 L 任务同样处理）：以前没结束就一直等，参考数据一直取不到，次日 ACE 和 M 都不开新仓。
    结果文件都是先写临时文件再换名，注册表一次写一个值，结束进程不会留下半截数据。"""
    ran = time.time() - runner.get('ref_started', time.time())
    if ran < CLOSE_REF_TIMEOUT_SECONDS:
        return False
    proc = runner['ref_proc']
    proc.kill()
    proc.wait(timeout=10)
    runner['ref_proc'] = None
    sig = runner.pop('ref_proc_date', '')
    log('close reference for %s stopped: still running after %d s' % (sig, ran))
    pushed = runner.setdefault('ref_stuck_pushed', set())
    if sig not in pushed and QUIET_HOURS[1] <= now.strftime('%H%M') < QUIET_HOURS[0]:  # 夜里只记日志，不吵醒
        if (push or l_push)('⚠️ 收盘数据核对取数卡住，已自动重来',
                            '信号日%s，从Tushare取核对数据的程序跑了%d分钟没有结束，已自动结束并重来。'
                            '次日08:30前核对通过就不影响开仓；到时还没通过会另外推送。不用操作。' % (sig, ran / 60), False):
            pushed.add(sig)
    return True


def maybe_run_close_reference(mode: str, runner: dict, now: dt.datetime | None = None, days: list | None = None,
                              popen=subprocess.Popen, push=None) -> None:
    proc = runner.get('ref_proc')
    now = now or dt.datetime.now(BJ)
    if proc is not None and proc.poll() is None:
        if not close_ref_stuck(runner, now, push):
            return
    elif proc is not None:
        code, sig = proc.returncode, runner.pop('ref_proc_date', '')
        log('close reference for %s finished with exit code %s' % (sig, code))
        if code == 0 and sig:
            CHECKS_DIR.mkdir(parents=True, exist_ok=True)
            (CHECKS_DIR / ('close_ref_done_%s.json' % sig)).write_text(
                json.dumps({'signal_date': sig, 'at': time.time()}), encoding='utf-8')
        runner['ref_proc'] = None
    if mode != 'live' or not CLOSE_REF.is_file() or not close_check_on():
        return
    sig = close_ref_window(now, days if days is not None else open_dates())
    if not sig:
        return
    done = (CHECKS_DIR / ('close_ref_done_%s.json' % sig)).is_file()
    if done and (now.strftime('%Y%m%d') != sig or now.strftime('%H%M') >= '2300'):
        return
    wait = CLOSE_REF_RECHECK_SECONDS if done else CLOSE_REF_RETRY_SECONDS
    if runner.get('ref_signal_date') == sig and time.time() - runner.get('ref_started', 0) < wait:
        return
    CHECKS_DIR.mkdir(parents=True, exist_ok=True)
    with (CHECKS_DIR / ('close_ref_%s.log' % sig)).open('ab') as out:
        runner['ref_proc'] = popen([sys.executable, str(CLOSE_REF), '--signal-date', sig], cwd=str(ROOT),
                                   stdout=out, stderr=subprocess.STDOUT)
    runner['ref_proc_date'], runner['ref_signal_date'], runner['ref_started'] = sig, sig, time.time()
    log('close reference started for %s' % sig)


def run_duty_safely(runner: dict, error_key: str, label: str, duty, *args, **kwargs) -> bool:
    """跑一项定时调度；出任何错只记日志（同一个错误只记一次，恢复正常后清掉），不拖垮状态保存、推送转发、
    日志复制等其他功能。返回这次有没有正常跑完。"""
    try:
        duty(*args, **kwargs)
        runner.pop(error_key, None)
        return True
    except Exception as exc:  # noqa: BLE001
        text = '%s: %s' % (type(exc).__name__, exc)
        if runner.get(error_key) != text:
            runner[error_key] = text
            log('%s scheduling failed, other forwarder duties continue: %s' % (label, text))
        return False


def review_candidates(mode: str, runner: dict) -> None:
    if mode != 'live' or time.time() < runner.get('risk_check_at', 0):
        return
    stamp = time.time()
    runner['risk_check_at'] = stamp + 60
    # 09:12 后不再取证，只留到 09:30 说明公告没核完、当天不开仓。
    if '0930' <= dt.datetime.fromtimestamp(stamp, BJ).strftime('%H%M') < '1500':
        return
    from qmt_native_phase0.qn_candidate_review import tick
    tick(ROOT, BASE, runner, open_dates(), log, push=l_push)


def run_candidate_risk(mode: str, runner: dict) -> None:
    if mode != 'live' or (runner.get('cr_proc') is None and time.time() < runner.get('cr_check_at', 0)):
        return
    runner['cr_check_at'] = time.time() + 60
    import qn_c_risk_task
    now = dt.datetime.now(BJ)
    days = open_dates()
    sig = close_ref_window(now, days)
    if now.strftime('%Y%m%d') in days and '1500' <= now.strftime('%H%M') < '1540':
        sig = now.strftime('%Y%m%d')
    buy = next((day for day in days if day > sig), '') if sig else ''
    qn_c_risk_task.tick(ROOT, STATE_DIR, runner, sig, buy, qn_state_sink.read_committed_snapshot, l_push)


def run_close_reference_safely(mode: str, runner: dict, **kwargs) -> None:
    """收盘数据核对的取数调度出错不拖垮其他功能。取不到参考数据时 QMT 里按规则 ACE、M 不开新仓并推送，不会悄悄放行。"""
    run_duty_safely(runner, 'ref_error', 'close reference', maybe_run_close_reference, mode, runner, **kwargs)


def alert_l_missing_if_on(mode: str, runner: dict, now: dt.datetime | None, days: list | None, push) -> None:
    if mode == 'live' and L_SIGNAL.is_file() and l_framework_on():
        maybe_alert_l_missing(runner, now or dt.datetime.now(BJ), days if days is not None else open_dates(), push)


def run_l_signal_safely(mode: str, runner: dict, now: dt.datetime | None = None, days: list | None = None,
                        popen=subprocess.Popen, push=None) -> None:
    """L 计划生成和对账的调度出错不拖垮其他功能（2026-12-10 起，和收盘数据核对取数同样处理）。
    出错时 L 计划生不成，当天 L 不开仓；“明日L计划还没生成”（23:00）和“今日L不开仓”（次日09:10）两条提醒
    另外单独再试一次，不会因为调度出错变成悄悄不开 L。每条提醒每个信号日只推一次，不会重复。"""
    if run_duty_safely(runner, 'l_error', 'L signal', maybe_run_l_signal, mode, runner, now=now, days=days,
                       popen=popen, push=push):
        return
    run_duty_safely(runner, 'l_alert_error', 'L missing-plan alert', alert_l_missing_if_on, mode, runner, now, days,
                    push)


def alert_checks_not_run(mode: str, runner: dict, now: dt.datetime | None = None, days: list | None = None,
                         push=None) -> None:
    """交易日 22:30 后补查当天的方案甲日报是否送达；未送达时推一次提醒。
    和外部检查自己出错时推的是同一条、同一个标记（failed_日期.json），一天只推一次；推送失败 10 分钟后再试。"""
    now = now or dt.datetime.now(BJ)
    day = now.strftime('%Y%m%d')
    if mode != 'live' or now.strftime('%H%M') < '2230' or day not in (days if days is not None else open_dates()):
        return
    flag = CHECKS_DIR / ('failed_%s.json' % day)
    if any((CHECKS_DIR / ('%s_%s.json' % (kind, day))).is_file() for kind in ('done', 'daily', 'failed')):
        return
    if time.time() - runner.get('checks_alert_tried', 0) < L_PUSH_RETRY_SECONDS:
        return
    runner['checks_alert_tried'] = time.time()
    reason = runner.get('checks_error')
    if not reason:
        if not CHECKS.is_file():
            reason = '未找到QMT外策略检查脚本'
        elif not (EXPORT_DIR / 'trade_completion_summary.csv.json').is_file():
            reason = '未收到QMT成交汇总导出'
        else:
            reason = '策略检查尚未确认完成'
    body = ('今天的QMT外策略检查没有确认完成（%s）。次日停手判定不受影响。'
            '请在Claude发送：甲·临时复核（先修好这项检查）。' % reason)
    if (push or l_push)('⚠️ 今天的方案甲策略日报没有生成', body, True):    # 和 L 提醒同一个分组（A股实盘，时效性提醒）
        CHECKS_DIR.mkdir(parents=True, exist_ok=True)
        flag.write_text('{}', encoding='utf-8')
        log('external checks not-run alert pushed for %s' % day)


def run_checks_safely(mode: str, runner: dict, now: dt.datetime | None = None, days: list | None = None,
                      push=None) -> None:
    """启动 QMT 外策略检查（18:40~23:00）出错不拖垮其他功能（2026-12-10 起，和收盘参考取数、L 计划同样处理）；
    22:30 后也查启动前置条件不足或外部检查迟迟没结束的情况。"""
    run_duty_safely(runner, 'checks_error', 'external checks', maybe_run_checks, mode, runner)
    run_duty_safely(runner, 'checks_alert_error', 'external checks alert', alert_checks_not_run, mode, runner, now,
                    days, push)


def alive_pattern(strategy: str) -> re.Pattern:
    """A status line of the live copy: printed by QMT's strategy thread every 20 s."""
    return re.compile(re.escape(strategy.encode('ascii')) + rb'[^\n]*\[A_SYSTEM\] \d\d:\d\d:\d\d status: ')


def bj_clock(seconds: float) -> str:
    return dt.datetime.fromtimestamp(seconds, BJ).strftime('%m-%d %H:%M')


CLIENT_LINE = re.compile(rb'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ \[\w+\] \[0x[0-9a-fA-F]+\] \[(0x[0-9a-fA-F]+)\] (.*)$')
ILLEGAL = re.compile(rb'\[monitor\] illegal ip: (\S+)')
REMOTE = re.compile(rb'\[monitor\]TCP - PID:\d+ remoteIP:\[([^\]]+)\]')


def watch_client_stops(patterns: list[str], strategy: str, state: dict, base: str, start_at_end: bool) -> int:
    """QMT 2.1.33 watches the TCP connections of its own process every 3 s and stops every Python
    strategy while one goes to an address outside its whitelist (11-04 22:48: Windows fetched a
    certificate from i.pki.goog inside QMT, the starting A_SYSTEM was stopped 2 s later). The stop
    and its reason are in QMT's own log (XtClient_YYYYMMDD.log): push at once with what to do,
    instead of only the stall alarm 10 minutes later. A stop clicked by the user comes from the
    UI thread, not from the monitor thread, and is not reported."""
    offsets = state.setdefault('client_offsets', {})
    watch = state.setdefault('client_watch', {})
    threads = set(watch.get('monitor_threads', []))
    target = b'fromula:' + strategy.encode('ascii') + b','
    pushed = 0
    files = sorted(set(f for p in patterns for f in glob.glob(p)))[-3:]
    for name in files:
        try:
            with open(name, 'rb') as handle:
                size = handle.seek(0, os.SEEK_END)
                if name not in offsets:
                    offsets[name] = size if start_at_end else 0
                start = offsets[name] if offsets[name] <= size else 0
                if start == size:
                    continue
                handle.seek(start)
                chunk = handle.read(size - start)
        except OSError:
            continue
        end = chunk.rfind(b'\n') + 1
        for raw in chunk[:end].splitlines():
            match = CLIENT_LINE.match(raw.rstrip(b'\r'))
            if not match:
                continue
            stamp, thread, rest = match.group(1).decode('ascii'), match.group(2).decode('ascii'), match.group(3)
            if b'[monitor]' in rest:
                threads.add(thread)
                ip = ILLEGAL.search(rest) or REMOTE.search(rest)  # the flagged connection is logged every 3 s
                if ip:
                    watch['illegal_ip'] = ip.group(1).decode('ascii', 'replace')
                    watch['illegal_at'] = stamp
            elif b'[TradeStrategy]try stop' in rest and target in rest and thread in threads:
                watch['stop'] = {'thread': thread, 'at': stamp}
            elif b'stop success' in rest and watch.get('stop', {}).get('thread') == thread:
                stop = watch.pop('stop')
                if watch.get('pushed_at') == stop['at']:
                    continue
                body = ('QMT新版网络监控在%s（北京时间）以“非法IP %s”停止了A_SYSTEM：是QMT自己的连接被误判，不是stop，'
                        '交易开关不变。处理：在QMT“模型交易”的A_SYSTEM行点 ▶；若2秒内又被停，等2-3分钟那条连接断开后再点。'
                        '启动后自动补跑。' % (stop['at'][5:], watch.get('illegal_ip', '?')))
                if not base:
                    log('BARK_URL missing; QMT monitor stop at %s not pushed' % stop['at'])
                elif send(base, stall_path('⛔ QMT误判非法IP，停止了A_SYSTEM', body)):
                    log('QMT monitor stop pushed: %s illegal ip %s' % (stop['at'], watch.get('illegal_ip', '?')))
                    watch['pushed_at'] = stop['at']
                    pushed += 1
        offsets[name] = start + end
    watch['monitor_threads'] = sorted(threads)[-8:]
    for name in [n for n in offsets if n not in files]:
        del offsets[name]
    return pushed


def stall_path(title: str, body: str) -> str:
    return '/%s/%s%s' % (urllib.parse.quote(title), urllib.parse.quote(body), STALL_QUERY)


def info_path(title: str, body: str) -> str:
    """不响铃的通知（只进通知列表）：已经自动处理好的事，夜里不吵醒用户。"""
    return '/%s/%s%s' % (urllib.parse.quote(title), urllib.parse.quote(body), INFO_QUERY)


def watch_sync(state: dict, base: str, now: float, probe=None, act=None) -> str:
    """2026-11-30（用户要求）：同步和 Mac 断开满 1 分钟就自动重启 Syncthing，做法和理由见 qn_sync_watch.py。"""
    key = qn_sync_watch.api_key()
    result = (probe or qn_sync_watch.probe)(key)

    def default_act(kind: str) -> bool:
        return qn_sync_watch.restart(key) if kind == 'restart' else qn_sync_watch.start(ROOT)

    def push(title: str, body: str, urgent: bool) -> bool:
        if not base:
            log('BARK_URL missing; sync notice not sent: %s' % title)
            return False
        return send(base, stall_path(title, body) if urgent else info_path(title, body))

    return qn_sync_watch.tick(state.setdefault('sync', {}), now, result, act or default_act, push, log, clock=bj_clock)


def stall_limit(now: float, normal: float, days: list | None = None) -> float:
    """多久没有输出算停摆：交易日开仓、收盘两段 3 分钟，其余时间照旧；日历读不了也照旧。"""
    stamp = dt.datetime.fromtimestamp(now, BJ)
    if not any(start <= stamp.strftime('%H%M') < end for start, end in STALL_TIGHT_WINDOWS):
        return normal
    try:
        trading = stamp.strftime('%Y%m%d') in (open_dates() if days is None else days)
    except (ValueError, IndexError):
        return normal
    return min(normal, STALL_TIGHT_SECONDS) if trading else normal


def check_stall(state: dict, base: str, now: float, stall_seconds: float, stopped_at: float | None = None) -> None:
    """Push an alarm when the live copy has printed no status line for stall_seconds.

    stopped_at: time of C:\\A_System\\.manual_stop.json (written by stop_windows.py, removed by
    start_windows.py). A stop by the user is no stall; once status lines come again well after
    it (strategy restarted some other way), alarms apply again."""
    alive = state.setdefault('alive_at', now)  # first start: count from now
    alarm = state.get('stall_alarm_at')
    silent = now - alive
    if stopped_at is not None and stopped_at >= alive - 60:
        if state.get('stall_quiet') != stopped_at:
            state['stall_quiet'] = stopped_at
            log('strategy stopped by the user at %s (Beijing): no stall alarm until it runs again' % bj_clock(stopped_at))
        return
    if silent < stall_seconds:
        if alarm and base and alive > state.get('stall_since', 0):  # 有新输出才算恢复，时限从3分钟放回10分钟不算
            body = 'QMT内A_SYSTEM在%s（北京时间）后停止输出，%s恢复，期间%d分钟。' % (
                bj_clock(state.get('stall_since', alive)), bj_clock(alive), (alive - state.get('stall_since', alive)) / 60)
            if send(base, stall_path('✅ A_System策略已恢复输出', body)):
                log('stall recovery pushed')
                state.pop('stall_alarm_at', None)
                state.pop('stall_count', None)
        return
    if alarm and (now - alarm < REMIND_SECONDS or not QUIET_HOURS[1] <= dt.datetime.fromtimestamp(now, BJ).strftime('%H%M') < QUIET_HOURS[0]):
        return
    if not base:
        log('BARK_URL missing; stall alarm not sent')
        return
    count = state.get('stall_count', 0) + 1
    body = ('QMT内A_SYSTEM已%d分钟没有任何输出（最后一次：%s 北京时间）。QMT内置Python可能卡死、策略被停止或QMT已关闭，'
            '下单和推送都已中断。请检查QMT：停止再启动策略无效时，需要退出并重新登录QMT。' % (silent / 60, bj_clock(alive)))
    if count > 1:
        body += '（第%d次提醒）' % count
    if send(base, stall_path('🛑 A_System策略已停止输出', body)):
        log('stall alarm pushed: no status line for %d s (#%d)' % (silent, count))
        state.update(stall_alarm_at=now, stall_count=count, stall_since=alive)


RESTART_KEY = r'SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired'
RESTART_SINCE_KEY = r'SOFTWARE\Microsoft\WindowsUpdate\UX\StateVariables'
RESTART_CHECK_SECONDS = 3600


def pending_restart() -> float | None:
    """Windows 更新装好在等重启时，返回从什么时候起（时间戳，读不到时间返回 0）；没有在等返回 None。不用管理员权限。"""
    try:
        import winreg
    except ImportError:  # 不是 Windows（测试）
        return None
    access = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
    try:
        winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, RESTART_KEY, 0, access).Close()
    except FileNotFoundError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, RESTART_SINCE_KEY, 0, access) as key:
            since = int(winreg.QueryValueEx(key, 'CurrentRebootRecognitionTime')[0]) / 1000  # 毫秒时间戳
    except (OSError, ValueError, TypeError):
        return 0.0
    return since if 1.6e9 < since < time.time() + 86400 else 0.0


def watch_restart(state: dict, now: float, probe=pending_restart, push=None) -> None:
    """2026-12-23（用户同意）：Windows 更新装好后会挑半夜自动重启，重启后 QMT 要人输密码，没人在就耽误开仓和平仓。
    每小时看一次，发现在等重启就推送；一直没重启的，每周五 15:30 后再提醒一次。22:00 到 08:00 不推。"""
    if now - state.get('restart_checked', 0) < RESTART_CHECK_SECONDS:
        return
    state['restart_checked'] = now
    since = probe()
    if since is None:
        if state.pop('restart_pushed', None):
            log('Windows no longer waits for a restart')
        return
    stamp = dt.datetime.fromtimestamp(now, BJ)
    today, hhmm = stamp.strftime('%Y%m%d'), stamp.strftime('%H%M')
    last = state.get('restart_pushed')
    if not '0800' <= hhmm < '2200' or (last and not (stamp.weekday() == 4 and hhmm >= '1530' and last != today)):
        return
    body = ('虚拟机的Windows更新%s已装好，在等重启。不安排的话，它可能在哪天半夜自己重启，重启后QMT要你输密码才能交易，'
            '会耽误开仓和平仓。建议安排在周六上午：在Claude发送“把Windows重启安排到周六上午10点”，到时候在电脑前输入QMT登录密码。'
            '已经安排好的不用管。' % ('从%s起' % bj_clock(since) if since else ''))
    if (push or l_push)('🔁 虚拟机Windows在等重启', body, False):
        state['restart_pushed'] = today
        log('Windows restart notice pushed (waiting since %s)' % (bj_clock(since) if since else 'unknown'))


def make_state_sink(mode: str):
    try:
        registry = qn_state_sink.WinRegistry(mode)
    except ImportError:  # not Windows (tests): a JSON file stands in for the registry key
        BASE.mkdir(parents=True, exist_ok=True)
        registry = qn_state_sink.JsonRegistry(str(BASE / ('state_registry_%s.json' % mode)))
    sink = qn_state_sink.StateSink(registry, mode=mode, disk_dir=str(STATE_DIR), log=log)
    note = sink.restore_from_disk()
    if note:
        log(note)
    return sink


def scan(patterns: list[str], mode: str, state: dict, base: str, start_at_end: bool, pending: dict,
         alive: re.Pattern | None = None, sink=None) -> int:
    offsets = state.setdefault('offsets', {})
    sent = state.setdefault('sent', [])
    seen = set(sent)
    forwarded = 0
    files = sorted(set(f for p in patterns for f in glob.glob(p)))[-20:]  # dated names sort by day
    for name in files:
        try:
            with open(name, 'rb') as handle:
                size = handle.seek(0, os.SEEK_END)  # directory metadata of an open file lags
                if name not in offsets:
                    offsets[name] = size if start_at_end else 0
                start = offsets[name] if offsets[name] <= size else 0  # file rotated/truncated
                if start == size:
                    continue
                handle.seek(start)
                chunk = handle.read(size - start)
        except OSError:
            continue
        end = chunk.rfind(b'\n') + 1  # only complete lines; the rest is read next time
        if alive is not None and alive.search(chunk[:end]):
            state['alive_at'] = time.time()
        collect_exports(chunk[:end], mode, pending)
        if sink is not None:
            try:
                for note in sink.feed(chunk[:end]):
                    log(note)
            except Exception as exc:  # never let state lines stop the notifications
                log('state lines in %s not processed: %s: %s' % (os.path.basename(name), type(exc).__name__, exc))
        for match in MARK.finditer(chunk[:end]):
            line_mode, ident, path = (g.decode('ascii') for g in match.groups())
            if line_mode != mode or ident in seen:
                continue
            if not base:
                log('BARK_URL missing in %s; notification %s not sent' % (ROOT / '.env', ident))
                return forwarded
            if not send(base, path):
                return forwarded  # keep the offset: this line is retried next scan
            seen.add(ident)
            sent.append(ident)
            del sent[:-KEEP_IDS]
            forwarded += 1
            log('forwarded %s %s' % (ident, path.split('?', 1)[0][:120]))
        offsets[name] = start + end
    for name in [n for n in offsets if n not in files]:
        del offsets[name]
    return forwarded


def mirror_strategy_logs(patterns: list[str], state: dict, now: float, every: float,
                         dest: Path | None = None) -> int:
    """Copy the newest two dated strategy logs into the synced folder when they grew; returns files copied.

    Only the bytes present when the file was opened are copied (QMT keeps appending); the copy is written as
    *.tmp (not synced) and renamed, so the Mac never receives half a file. Errors only skip this round.
    """
    if every <= 0 or now - float(state.get('mirror_at', 0) or 0) < every:
        return 0
    state['mirror_at'] = now
    dest = LOG_MIRROR_DIR if dest is None else dest
    sizes, errors = state.setdefault('mirror_sizes', {}), state.setdefault('mirror_errors', {})
    files = sorted(set(f for p in patterns for f in glob.glob(p)))[-2:]  # dated names sort by day
    names = {os.path.basename(f) for f in files}
    copied = 0
    for name in files:
        base = os.path.basename(name)
        target, tmp = dest / base, dest / (base + '.tmp')
        try:
            with open(name, 'rb') as src:
                size = src.seek(0, os.SEEK_END)  # directory metadata of an open file lags
                if sizes.get(base) == size and target.is_file():
                    continue
                src.seek(0)
                dest.mkdir(parents=True, exist_ok=True)
                with open(tmp, 'wb') as out:
                    left = size
                    while left > 0:
                        block = src.read(min(1 << 20, left))
                        if not block:
                            break
                        out.write(block)
                        left -= len(block)
            os.replace(tmp, target)
        except OSError as exc:
            text = '%s: %s' % (type(exc).__name__, exc)
            if errors.get(base) != text:  # 同一个错误只记一次，下一轮照常重试
                log('strategy log %s not copied to the synced folder: %s' % (base, text))
            errors[base] = text
            continue
        sizes[base] = size
        errors.pop(base, None)
        copied += 1
    for key in [k for k in list(sizes) + list(errors) if k not in names]:
        sizes.pop(key, None)
        errors.pop(key, None)
    return copied


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--logs', action='append', help='glob of QMT log files (repeatable)')
    parser.add_argument('--mode', default='live', choices=('live', 'shadow'))
    parser.add_argument('--from-start', action='store_true', help='also forward lines already in the logs')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--interval', type=float, default=3.0)
    parser.add_argument('--strategy', default='A_SYSTEM_QMT_INNER', help='QMT file name of the live copy')
    parser.add_argument('--stall-minutes', type=float, default=10.0, help='alarm after this long without output; 0 = off')
    parser.add_argument('--client-logs', action='append', help="glob of QMT's own logs (strategy stops by its network monitor)")
    parser.add_argument('--mirror-minutes', type=float, default=2.0,
                        help='copy the strategy logs into the synced folder this often; 0 = off')
    args = parser.parse_args()
    watch = args.mode == 'live' and args.stall_minutes > 0
    alive = alive_pattern(args.strategy) if watch else None
    args.logs = args.logs or [r'C:\QMT\GJQMT\userdata\log\XtClient_FormulaOutput_*.log']
    args.client_logs = args.client_logs or [r'C:\QMT\GJQMT\userdata\log\XtClient_2*.log']
    state = load_state()
    first = not state.get('offsets')
    log('notification forwarder started: mode=%s logs=%s bark=%s' % (
        args.mode, args.logs, 'configured' if bark_base() else 'MISSING'))
    beat = 0.0
    pending, runner = {}, {}
    sink = make_state_sink(args.mode)
    while True:
        base = bark_base()
        scan(args.logs, args.mode, state, base, start_at_end=first and not args.from_start, pending=pending,
             alive=alive, sink=sink)
        if watch and time.time() - state.get('qmt_checked', 0) >= QMT_CHECK_SECONDS:
            state['qmt_checked'] = time.time()
            watch_qmt_process(state, base, time.time(), qmt_running(), (ROOT / '.manual_stop.json').is_file())
        if watch and time.time() - state.get('sync_checked', 0) >= qn_sync_watch.CHECK_SECONDS:
            state['sync_checked'] = time.time()
            watch_sync(state, base, time.time())
        if watch:
            refresh_calendar(state, time.time(), extend=extend_calendar_file, alert=alert_calendar_end)
            watch_client_stops(args.client_logs, args.strategy, state, base,
                               start_at_end='client_offsets' not in state and not args.from_start)
        first = False
        if args.mode == 'live' and not args.once:
            mirror_strategy_logs(args.logs, state, time.time(), args.mirror_minutes * 60)
        if watch:
            marker = ROOT / '.manual_stop.json'
            check_stall(state, base, time.time(), stall_limit(time.time(), args.stall_minutes * 60),
                        marker.stat().st_mtime if marker.is_file() else None)
            run_duty_safely(runner, 'restart_error', 'Windows restart check', watch_restart, state, time.time())
        save_state(state)
        if not args.once:
            run_checks_safely(args.mode, runner)
            run_l_signal_safely(args.mode, runner)
            run_duty_safely(runner, 'cr_error', 'C candidate review', run_candidate_risk, args.mode, runner)
            run_duty_safely(runner, 'risk_error', 'candidate disclosure', review_candidates, args.mode, runner)
            if not runner.get('cr_attaching'):
                run_close_reference_safely(args.mode, runner)
        if time.time() - beat > 600:
            beat = time.time()
            log('alive: %d log files watched%s' % (len(state.get('offsets', {})), (
                '; last strategy status %d s ago' % (time.time() - state['alive_at'])) if 'alive_at' in state else ''))
        if args.once:
            return
        time.sleep(args.interval)


if __name__ == '__main__':
    sys.exit(main())
