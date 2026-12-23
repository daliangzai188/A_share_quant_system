# coding: utf-8
"""Offline drill: run the packaged strategy file under an accelerated virtual clock against
the mock QMT (date-aware quotes + synthetic minute bars) and the paper broker.

Usage: python run_vday.py STRATEGY_FILE START_BJ(YYYYmmddHHMM) END_BJ SPEED OUT_DIR
"""
import calendar
import datetime as dt
import logging
import os
import sys
import time

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from mock_qmt import MockMarket  # noqa: E402
import qn_vclock  # noqa: E402

BJ = dt.timezone(dt.timedelta(hours=8))


def bj_epoch(text):
    return dt.datetime.strptime(text, '%Y%m%d%H%M').replace(tzinfo=BJ).timestamp()


class VMarket(MockMarket):
    def __init__(self, clock):
        MockMarket.__init__(self)
        self.clock = clock
        self.subs = {}

    def vnow(self):
        return dt.datetime.fromtimestamp(self.clock.now(), BJ)

    def bar(self, code, day):
        g = self.bars.get(code)
        if g is None:
            return None
        row = g[g['date'] == day]
        return None if row.empty else row.iloc[0]

    def quote(self, code):
        now = self.vnow()
        day = now.strftime('%Y%m%d')
        b = self.bar(code, day)
        if b is None:
            return None
        t = now.strftime('%H%M%S')
        if t < '092500':
            last, vol = float(b['preClose']), 0.0
        elif t < '093000':
            last, vol = float(b['open']), float(b['volume']) * 0.05
        else:
            frac = min(1.0, max(0.0, (now.hour * 60 + now.minute - 570 - (90 if now.hour >= 13 else 0)) / 240.0))
            last = float(b['open']) + (float(b['close']) - float(b['open'])) * frac
            vol = float(b['volume']) * max(frac, 0.05)
        pre = float(b['preClose'])
        pct = 0.3 if code.endswith('.BJ') else 0.2 if code[:2] in ('30', '68') else 0.1
        return {'lastPrice': round(last, 2), 'lastClose': pre, 'open': float(b['open']), 'high': max(float(b['high']), last),
                'low': min(float(b['low']), last), 'volume': vol, 'amount': vol * last * 100,
                'timetag': now.strftime('%Y%m%d %H:%M:%S'), 'openInt': 0,
                'upperLimit': round(pre * (1 + pct) + 1e-9, 2), 'lowerLimit': round(pre * (1 - pct) + 1e-9, 2),
                'bidPrice': [round(last - 0.01, 2)] + [0] * 4, 'askPrice': [round(last, 2)] + [0] * 4,
                'bidVol': [1000] + [0] * 4, 'askVol': [1000] + [0] * 4}

    def get_full_tick(self, codes):
        out = {}
        for code in codes:
            q = self.quote(code)
            if q:
                out[code] = q
        return out

    def get_instrument_detail(self, code):
        out = MockMarket.get_instrument_detail(self, code)
        if out:
            num, exch = code.split('.')
            out['InstrumentID'], out['ExchangeID'] = num, exch
            q = self.quote(code)
            if q:
                out.update(UpStopPrice=q['upperLimit'], DownStopPrice=q['lowerLimit'], PreClose=q['lastClose'])
        return out

    def get_market_data_ex(self, fields, codes, period='1d', start_time='', end_time='', count=-1,
                           dividend_type='none', fill_data=False, subscribe=False):
        if period != '1m':
            vday = self.vnow().strftime('%Y%m%d')
            data = MockMarket.get_market_data_ex(self, fields, codes, period, start_time, min(end_time or vday, vday + '235959'),
                                                 count, dividend_type, fill_data, subscribe)
            return data
        now = self.vnow()
        day = now.strftime('%Y%m%d')
        out = {}
        for code in codes:
            b = self.bar(code, day)
            if b is None:
                continue
            idx, rows = [], []
            for m in list(range(571, 691)) + list(range(781, 901)):
                stamp = dt.datetime.strptime(day, '%Y%m%d').replace(hour=m // 60, minute=m % 60, tzinfo=BJ)
                if stamp > now:
                    break
                frac = (m - 570 - (90 if m > 700 else 0)) / 240.0
                px = float(b['open']) + (float(b['close']) - float(b['open'])) * frac
                rows.append({'open': px, 'high': px, 'low': px, 'close': px, 'volume': float(b['volume']) / 240,
                             'amount': float(b['amount']) / 240})
                idx.append(stamp.strftime('%Y%m%d%H%M%S'))
            out[code] = pd.DataFrame(rows, index=idx, columns=['open', 'high', 'low', 'close', 'volume', 'amount'])
        return out

    def subscribe_quote(self, code, period='1m', dividend_type='none'):
        self.subs[code] = len(self.subs) + 1
        return self.subs[code]

    def unsubscribe_quote(self, seq):
        return True

    def set_account(self, account):
        self.account = account

    def run_time(self, *args):
        return None


TUSHARE_RAW = '/Users/eass/Desktop/A_System/data/raw'
CLOSE_REF_LIMIT_COLUMNS = ['trade_date', 'ts_code', 'name', 'close', 'pct_chg', 'fd_amount', 'first_time', 'last_time',
                           'open_times', 'limit', 'limit_amount', 'limit_times', 'limit_data_source',
                           'limit_data_quality', 'strategy_compatible']
CLOSE_REF_DAILY_COLUMNS = ['ts_code', 'open', 'high', 'low', 'close', 'pre_close', 'vol', 'amount']


def close_ref_feeds(start, end):
    """收盘数据核对（2026-12-10）：演练里替推送转发程序发布 Tushare 参考数据（同步工作区里 Tushare 采的原始文件），
    每个信号日一份；守护进程照常核对、不一致就自动重算，ACE/M 核对通过才开仓。先在装文件守卫之前读好。"""
    import base64, csv as _csv, hashlib, json, zlib
    cal = [r for r in _csv.DictReader(open(os.path.join(os.path.dirname(HERE), 'vm_raw/data/raw/trade_calendar.csv'),
                                           encoding='utf-8-sig')) if str(r['is_open']).strip() in ('1', '1.0')]
    days = sorted(r['cal_date'] for r in cal)
    feeds = {}
    for sig in [d for d in days if start[:8] <= d <= end[:8]]:
        def read(rel):
            p = os.path.join(TUSHARE_RAW, rel)
            return list(_csv.DictReader(open(p, encoding='utf-8-sig'))) if os.path.exists(p) else None
        daily = read('daily/%s.csv' % sig)
        if not daily:
            continue
        limits = {}
        for d in days[max(0, days.index(sig) - 9):days.index(sig) + 1]:
            rows = read('limit_list/%s.csv' % d)
            if rows:
                limits[d] = {'columns': CLOSE_REF_LIMIT_COLUMNS,
                             'rows': [[r.get(c) for c in CLOSE_REF_LIMIT_COLUMNS] for r in rows]}
        if sig not in limits:
            continue
        payload = {'version': 1, 'source': 'tushare', 'signal_date': sig, 'generated_at': '%s 16:00:00' % sig,
                   'daily': {sig: {'columns': CLOSE_REF_DAILY_COLUMNS,
                                   'rows': [[r[c] for c in CLOSE_REF_DAILY_COLUMNS] for r in daily]}},
                   'limit_lists': limits}
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        body = base64.b64encode(zlib.compress(text.encode('utf-8'), 9)).decode('ascii')
        feeds[sig] = '|'.join(('v1', sig, hashlib.sha256(body.encode('ascii')).hexdigest()[:16], body))
    return days, feeds


def main(argv=None, kv=None, market=VMarket, prepare=None, paper=None, finish=None, speed_at=None, precise=False):
    """卖出日演练（run_sellday.py，2026-12-23）共用这里的虚拟时钟、守卫和主循环，差别从参数传入；都不传时和原来一样：
    kv 上一段演练留下的状态，market 行情，prepare(ns) 启动前装种子，paper(模拟券商类, 时钟) 换模拟券商，finish(ns, host) 停止前核对，
    speed_at('HHMMSS') 按虚拟时刻给倍速，precise 等待按虚拟时间精确换算（见 qn_vclock 的 slices）。"""
    argv = argv or sys.argv[1:]
    path, start, end, speed, out = argv[0], argv[1], argv[2], float(argv[3]), argv[4]
    clock = qn_vclock.QnVirtualClock(bj_epoch(start), speed, precise)
    kv = {} if kv is None else kv
    C = market(clock)
    if os.environ.get('QN_TEST_GUARD_READ_CSV'):
        # QMT 2.1.33: the name pandas.read_csv refuses every call, even on an in-memory buffer.
        class _guard_funcwrap(object):
            def __init__(self, wrapped):
                self.__wrapped__ = wrapped
                self.__qualname__ = 'pandas.read_csv'

            def __call__(self, *a, **k):
                raise PermissionError('calling pandas.read_csv not allowed')
        pd.read_csv = _guard_funcwrap(pd.read_csv)
    ns = {'__name__': '__main__', 'download_history_data': lambda *a: None,
          'get_py_key': lambda k: (kv.get(k, ''), 0, ''),
          'save_py_key': lambda k, v: (kv.__setitem__(k, v) or (0, '')) if len(v) <= 5000 else (-1, 'too long')}
    exec(compile(open(path, encoding='gbk').read(), path, 'exec'), ns)
    ns['QN_ENVIRON']['QN_TEST_MISSING_TICKS_ARE_UNSEALED'] = '1'
    ns['QN_DEPLOY']['debug_export_dir'] = out
    if os.environ.get('QN_TEST_STATE_STORE', 'log') == 'log':  # the production store (11-08)
        import qn_test_state
        qn_test_state.attach_log_store(ns, kv)
    else:
        ns['QN_DEPLOY']['state_store'] = 'broker'
    overrides = ns['QN_DEPLOY'].setdefault('config_overrides', {})
    overrides['equity_curve_stop.enabled'] = False  # drill: exercise entries regardless of the stop
    cal_days, ref_feeds = close_ref_feeds(start, end)

    def close_ref_reader(name):
        """Tushare 参考数据当天 16:00 起可读（真实转发程序 15:40 起取，两次一样才发布）。"""
        now = dt.datetime.fromtimestamp(clock.now(), BJ)
        today, hhmm = now.strftime('%Y%m%d'), now.strftime('%H%M')
        ready = [d for d in sorted(ref_feeds) if d < today or (d == today and hhmm >= '1600')]
        if not ready:
            return ''
        return ref_feeds[ready[-1]] if name == 'CloseRef' else '%s 16:00:00' % ready[-1]
    ns['QN_CLOSE_REF_READER'][0] = close_ref_reader
    print('drill: Tushare close references for %s' % ','.join(sorted(ref_feeds)), flush=True)
    if prepare is not None:
        prepare(ns)
    blocked = []
    if os.environ.get('QN_TEST_GUARD_FILES'):
        # QMT 2.1.33 replaces open / io.open / os.open / os.remove with guards (_guard_filefunc). Refuse
        # every real file access of the strategy here; only this harness's own output folder and the
        # Python installation (lazy stdlib data) stay reachable. Each refusal is recorded with its caller.
        import builtins, io, traceback
        # the mock market reads its recorded QMT exports lazily (gzip.open): this harness's data folder
        allowed = (os.path.abspath(out), os.path.abspath(sys.prefix), os.path.abspath(sys.base_prefix),
                   os.path.dirname(HERE) + os.sep)

        def guard(name, real):
            def call(file, *a, **k):
                target = os.path.abspath(file) if isinstance(file, (str, bytes, os.PathLike)) else ''
                if isinstance(target, bytes):
                    target = target.decode('utf-8', 'replace')
                if target and target.startswith(allowed):
                    return real(file, *a, **k)
                if not target:  # a file descriptor: no path to judge
                    return real(file, *a, **k)
                where = ' <- '.join('%s:%s' % (os.path.basename(f.filename), f.lineno)
                                    for f in traceback.extract_stack()[-6:-1])
                blocked.append('%s(%s) at %s' % (name, target, where))
                print('FILE GUARD refused %s' % blocked[-1], flush=True)
                raise PermissionError('calling %s not allowed' % name)
            return call
        builtins.open = guard('open', builtins.open)
        io.open = guard('io.open', io.open)
        os.open = guard('os.open', os.open)
        os.remove = guard('os.remove', os.remove)
    qn_vclock.install_virtual_clock(ns['QnLoader'], clock)
    old_factory = logging.getLogRecordFactory()

    def factory(*a, **k):
        rec = old_factory(*a, **k)
        rec.created = clock.now()
        return rec
    logging.setLogRecordFactory(factory)
    real_paper = ns['QnPaperBroker'] if paper is None else paper(ns['QnPaperBroker'], clock)

    fault = os.environ.get('QN_TEST_PASSORDER_FAULT', '')  # raise | silent: the first order only
    faults = []

    class VPaper(real_paper):
        def __init__(self, *a, **k):
            k['now_fn'] = lambda: dt.datetime.fromtimestamp(clock.now(), BJ)
            real_paper.__init__(self, *a, **k)

        def passorder(self, *a, **k):
            if fault and not faults:
                faults.append((dt.datetime.fromtimestamp(clock.now(), BJ).strftime('%m-%d %H:%M:%S'), a[3], a[6]))
                print('TEST FAULT passorder %s: %s' % (fault, faults[-1]), flush=True)
                if fault == 'raise':
                    raise RuntimeError('passorder failed (test fault)')
                return None  # silent: nothing reaches the broker
            return real_paper.passorder(self, *a, **k)
    ns['QnPaperBroker'] = VPaper
    # Accelerated time only: run QMT data jobs on their own thread so a slow mock call does not
    # freeze the engine heartbeat (1 real second = 1 virtual minute here).
    svc = ns['QN_NATIVE_SERVICE']
    real_pump = svc.pump
    svc.pump = lambda budget_seconds=0.08: None
    import threading
    # Real time while a QMT bridge call waits for its reply, like pipeline scripts below: the production
    # deadlines (submit/cancel 8 s, queries 20 s) are wall-clock budgets, but under the virtual clock they
    # shrank to 0.13 s / 0.33 s at 60x, so a busy Mac (Spotlight indexing) timed out submits in the drill
    # although nothing was wrong (11-17 21:50, twice on 11-19 evening). The call itself sets real time at
    # once, so a stalled main loop cannot eat the budget before the loop below notices.
    speed_lock = threading.Lock()
    bridge_calls = [0]
    patches = ns['QN_MODULE_PATCHES']
    native_patch = patches.get('qmt_inner.protocol')

    def real_time_bridge(mod):
        if native_patch is not None:
            native_patch(mod)
        client = getattr(mod, 'FileClient', None)
        if client is None or getattr(client, '_qn_drill_real_time', False):
            return
        inner_call = client.call

        def call(self, method, params):
            with speed_lock:
                bridge_calls[0] += 1
                clock.set_speed(1.0)
            try:
                return inner_call(self, method, params)
            finally:
                with speed_lock:
                    bridge_calls[0] -= 1
        client.call = call
        client._qn_drill_real_time = True
        print('drill: QMT bridge calls run in real time (%s)' % mod.__name__, flush=True)
    patches['qmt_inner.protocol'] = real_time_bridge

    def data_jobs():
        while True:
            real_pump(0.5)
            time.sleep(0.005)
    ns['init'](C)
    svc.context = C
    threading.Thread(target=data_jobs, daemon=True).start()
    end_epoch = bj_epoch(end)
    last = 0
    fast = speed
    while clock.now() < end_epoch:
        # real time while any pipeline script runs (their production timeouts are wall-clock budgets)
        busy = any(p.poll() is None for p in list(ns['QN_PROCESSES'].values()))
        if speed_at is not None:
            fast = speed_at(dt.datetime.fromtimestamp(clock.now(), BJ).strftime('%H%M%S'))
        with speed_lock:
            clock.set_speed(1.0 if busy or bridge_calls[0] else fast)
        ns['a_system_pump'](C)
        time.sleep(0.02)
        if time.time() - last > 20:
            last = time.time()
            host = ns['QN_HOST'][0]
            print('virtual', dt.datetime.fromtimestamp(clock.now(), BJ).strftime('%m-%d %H:%M'),
                  'daemon_alive', host.daemon_thread.is_alive(), 'log', len(ns['QN_LOG_LINES']), flush=True)
    host = ns['QN_HOST'][0]
    host._debug_export()
    if os.environ.get('QN_TEST_GUARD_FILES'):
        print('file accesses refused by the guard: %d' % len(blocked))
        for line in sorted(set(blocked))[:20]:
            print('  ', line)
    print('broker', host.broker.snapshot()['cash'], host.broker.positions)
    if finish is not None:
        finish(ns, host)
    ns['stop'](C)


if __name__ == '__main__':
    main()
