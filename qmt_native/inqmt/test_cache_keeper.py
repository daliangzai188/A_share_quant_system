# coding: utf-8
"""The host's daily-bar cache keeper against a mock QMT whose cache lacks the previous trading
day: stale stocks are found and downloaded once each, a second pass does nothing, nothing
happens outside the allowed hours, and the thread ends with the strategy.

Usage: python test_cache_keeper.py STRATEGY_FILE   (QMT's Python 3.6)
"""
import csv, io, os, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_system_local as rs
from test_stop_threads import load, drive


def yields_to_collector(ns, host, host_cls, service, vfs):
    """2026-11-23: caching TODAY's bars waits while the close pipeline's step 1 (thread
    qn-script-collect_all_data) runs and goes on after it ends; caching a past day never waits; the
    wait ends without any QMT call when the allowed hours end."""
    rows = csv.DictReader(io.StringIO(vfs.get_text('data/raw/trade_calendar.csv')))
    days = sorted(r['cal_date'] for r in rows if str(r.get('is_open', '')).strip() in ('1', '1.0'))
    today, past = days[-1], days[-2]
    seen = []

    def fake_call(fn, *args, **kwargs):
        name = getattr(fn, '__name__', '')
        seen.append(name)
        if name == 'qmt_universe':
            return ['000001.SZ', '000002.SZ']
        if name == 'qmt_daily_bars':
            codes, start, end = args
            fresh = 'qmt_download_daily' in seen
            return dict((c, [{'date': end if fresh else start}]) for c in codes)
        if name == 'qmt_download_daily':
            return None
        raise AssertionError(name)

    class FakeNow(object):
        def strftime(self, f):
            return {'%Y%m%d': today, '%H%M': '1600'}.get(f) or real_now().strftime(f)

    real_now = ns['_bj_now']
    choice = {}
    host._cache_target = lambda d, t: choice['target']
    ns['_bj_now'] = lambda: FakeNow()
    service.call = fake_call
    host_cls.CACHE_WINDOWS = (('0000', '2400'),)
    errors = []

    def run_pass():
        try:
            host._cache_keeper_pass()
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(repr(exc))

    def collector():
        gate = threading.Event()
        t = threading.Thread(target=gate.wait, name=host.COLLECTOR_THREAD)
        t.daemon = True
        t.start()
        return gate, t

    ok = True
    try:
        # 1. today's bars, step 1 running: no QMT call at all until it ends, then the pass completes
        choice['target'] = today
        host.cache_done = ''
        del seen[:]
        gate, col = collector()
        th = threading.Thread(target=run_pass, name='keeper-test')
        th.start()
        time.sleep(2)
        during = list(seen)
        gate.set()
        col.join()
        th.join(20)
        one = (during == [] and not th.is_alive() and host.cache_done == today
               and seen.count('qmt_download_daily') == 2)
        print('1. today, step 1 running: calls while it ran %d; after it ended done=%s downloads=%d -> %s' % (
            len(during), host.cache_done, seen.count('qmt_download_daily'), 'ok' if one else 'FAIL'))
        # 2. a past day: no waiting even while step 1 runs (the collector may need those bars)
        choice['target'] = past
        host.cache_done = ''
        del seen[:]
        gate, col = collector()
        th = threading.Thread(target=run_pass, name='keeper-test')
        th.start()
        th.join(20)
        two = not th.is_alive() and col.is_alive() and host.cache_done == past and seen.count('qmt_download_daily') == 2
        gate.set()
        col.join()
        print('2. past day while step 1 runs: done=%s downloads=%d -> %s' % (
            host.cache_done, seen.count('qmt_download_daily'), 'ok' if two else 'FAIL'))
        # 3. hours end while waiting: the pass returns without calling QMT
        choice['target'] = today
        host.cache_done = ''
        del seen[:]
        gate, col = collector()
        th = threading.Thread(target=run_pass, name='keeper-test')
        th.start()
        time.sleep(1)
        host_cls.CACHE_WINDOWS = ()
        th.join(20)
        three = not th.is_alive() and seen == [] and host.cache_done == ''
        gate.set()
        col.join()
        print('3. hours end while waiting: calls %d, done=%r -> %s' % (len(seen), host.cache_done, 'ok' if three else 'FAIL'))
        # 4. 2026-12-10: today's collection refused stale snapshots and waits for these bars: no waiting
        host_cls.CACHE_WINDOWS = (('0000', '2400'),)
        vfs.put_text(host.STALE_NOTE, '{"trade_date": "%s", "count": 5000}' % today)
        choice['target'] = today
        host.cache_done = ''
        del seen[:]
        gate, col = collector()
        th = threading.Thread(target=run_pass, name='keeper-test')
        th.start()
        th.join(20)
        four = (not th.is_alive() and col.is_alive() and host.cache_done == today
                and seen.count('qmt_download_daily') == 2)
        gate.set()
        col.join()
        vfs.put_text(host.STALE_NOTE, '{"trade_date": "%s", "count": 5000, "resolved": true}' % today)
        print('4. today, snapshots refused, step 1 running: done=%s downloads=%d -> %s' % (
            host.cache_done, seen.count('qmt_download_daily'), 'ok' if four else 'FAIL'))
        # 5. A returned failure and a normal return without a traded bar both keep the
        # pass open. Symbols filled on a previous pass are not downloaded again.
        choice['target'] = past
        host.cache_done = ''
        cached = {'000001.SZ': past}
        attempts = []

        def retrying_call(fn, *args, **kwargs):
            name = getattr(fn, '__name__', '')
            if name == 'qmt_universe':
                return ['000001.SZ', '000002.SZ', '000003.SZ']
            if name == 'qmt_daily_bars':
                codes, start, end = args
                return dict((c, [{'date': cached[c]}]) for c in codes if c in cached)
            if name == 'qmt_download_daily':
                code, start, end = args
                attempts.append(code)
                if code == '000002.SZ':
                    if attempts.count(code) == 1:
                        return False
                    if attempts.count(code) == 2:
                        return True
                cached[code] = end
                return True
            raise AssertionError(name)

        vfs.put_text(host.STALE_NOTE, '{"trade_date": "%s", "count": 1, "sample": ["000002.SZ"]}' % past)
        service.call = retrying_call
        host._cache_keeper_pass()
        explicit_failure_retried = host.cache_done == '' and attempts == ['000002.SZ', '000003.SZ']
        host._cache_keeper_pass()
        missing_bar_retried = host.cache_done == '' and attempts == ['000002.SZ', '000003.SZ', '000002.SZ']
        host._cache_keeper_pass()
        five = (explicit_failure_retried and missing_bar_retried and host.cache_done == past
                and attempts == ['000002.SZ', '000003.SZ', '000002.SZ', '000002.SZ'])
        vfs.put_text(host.STALE_NOTE, '{"trade_date": "%s", "count": 1, "resolved": true}' % past)
        print('5. explicit failure and missing traded bar followed by retry: done=%s attempts=%s -> %s' % (
            host.cache_done, attempts, 'ok' if five else 'FAIL'))
        choice['target'] = today
        probe_ok = checks_today_probe(host, service, vfs, today)
        ok = one and two and three and four and five and probe_ok and not errors
        msgs = [m for m in host.messages if 'collect' in m and 'cache keeper' in m]
        print('   keeper lines:', [m.encode('ascii', 'backslashreplace').decode()[-70:] for m in msgs[-4:]])
        if errors:
            print('   errors:', errors)
    finally:
        ns['_bj_now'] = real_now
        del host._cache_target
        host_cls.CACHE_WINDOWS = ()
    return ok


def checks_today_probe(host, service, vfs, today):
    """A partial cache bypasses the probe, and an empty cache checks traded stocks first."""
    already, known = 'TEST01.SZ', 'TEST05.SZ'
    no_trades = ['TEST02.SZ', 'TEST03.SZ', 'TEST04.SZ']
    universe = [already] + no_trades + [known]
    available = {already, known}
    cached = {already}
    attempts = []

    def call(fn, *args):
        name = fn.__name__
        if name == 'qmt_universe':
            return universe
        if name == 'qmt_daily_bars':
            return dict((code, [{'date': today}]) for code in args[0] if code in cached)
        if name == 'qmt_download_daily':
            code = args[0]
            attempts.append(code)
            if code in available:
                cached.add(code)
            return True
        if name == 'qmt_full_ticks':
            return {}
        raise AssertionError(name)

    vfs.put_text(host.STALE_NOTE, '{"trade_date": "%s", "sample": ["%s"]}' % (today, known))
    service.call = call
    host.cache_done = ''
    host._cache_keeper_pass()
    partial_cache = host.cache_done == today and attempts == no_trades + [known]
    print('6. partial today cache, traded stock after three suspended stocks -> %s' % (
        'ok' if partial_cache else 'FAIL'))

    host.cache_done = ''
    available.clear()
    cached.clear()
    del attempts[:]
    host._cache_keeper_pass()
    unavailable = host.cache_done == '' and attempts == [known, already, no_trades[0]]
    available.add(known)
    del attempts[:]
    host._cache_keeper_pass()
    ready = host.cache_done == today and attempts[:1] == [known] and attempts.count(known) == 1
    vfs.put_text(host.STALE_NOTE, '{"trade_date": "%s", "resolved": true}' % today)
    print('7. empty cache limits unavailable downloads, then reads known traded stock once -> %s' % (
        'ok' if unavailable and ready else 'FAIL'))
    return partial_cache and unavailable and ready


def main():
    C = rs.MockContext()
    ns = load(sys.argv[1], {})
    ns['QN_DEPLOY']['cache_keeper'] = True
    downloads = []
    ns['download_history_data'] = lambda code, period, start, end: downloads.append((code, period, start, end))
    host_cls = ns['QnHost']
    host_cls.CACHE_WINDOWS = (('0000', '2400'),)
    # which thread asked for each download: the keeper ('a-system-cache') or the close pipeline's
    # collector, which may download the same end date (e.g. on a trading day before its close)
    callers = []
    service = ns['QN_NATIVE_SERVICE']
    real_call = service.call

    def call(fn, *args, **kwargs):
        if getattr(fn, '__name__', '') == 'qmt_download_daily':
            callers.append((threading.current_thread().name,) + tuple(args))
        return real_call(fn, *args, **kwargs)
    service.call = call
    ns['init'](C)
    host = ns['QN_HOST'][0]

    def pump(seconds, until=None):
        t = time.time()
        while time.time() - t < seconds and not (until and until()):
            ns['a_system_pump'](C)
            time.sleep(0.002)
    pump(600, until=lambda: host.cache_done)
    msgs = [m for m in host.messages if 'cache keeper' in m]
    for m in msgs:
        print('  ', m.encode('ascii', 'backslashreplace').decode()[:150])
    mine = [c[1:] for c in callers if c[0] == 'a-system-cache']
    ranges = set((d[1], d[2]) for d in mine)
    first = len(mine)
    codes = set(d[0] for d in mine)
    print('keeper downloads', first, 'distinct', len(codes), 'ranges', ranges, 'period', set(d[1] for d in downloads),
          '| collector downloads', len(callers) - first, '| done', host.cache_done)
    ok = host.cache_done != '' and first > 0 and len(codes) == first and ranges and all(r[1] == host.cache_done for r in ranges)
    ok &= len(ranges) == 1 and all(d[1] == '1d' for d in downloads)
    pump(15)
    ok &= len([c for c in callers if c[0] == 'a-system-cache']) == first  # current: no second round
    host.cache_done = ''
    host_cls.CACHE_WINDOWS = ()
    before = len(callers)
    host._cache_keeper_pass()  # returns before any QMT call outside the allowed hours
    ok &= len(callers) == before and host.cache_done == ''
    # which day is kept: the previous open day; today only after 15:35 once today's raw daily
    # table exists (today's close pipeline is done, the cache can no longer change its result)
    # dates far from the real calendar: the pipeline of this run writes real raw tables up to today
    days = ['20301026', '20301027', '20301028']
    vfs, root = ns['QN_VFS'], ns['QN_ROOT']
    clock = {'hm': '1600'}
    real_now = ns['_bj_now']
    ns['_bj_now'] = lambda: type('T', (), {'strftime': lambda self, f: clock['hm'] if f == '%H%M' else real_now().strftime(f)})()
    try:
        before_file = host._cache_target(days, '20301028')
        vfs.put_text('data/raw/daily/20301028.csv', 'ts_code,trade_date\n000001.SZ,20301028\n')
        after_file = host._cache_target(days, '20301028')
        clock['hm'] = '1520'
        before_1535 = host._cache_target(days, '20301028')
        clock['hm'] = '0600'
        morning = host._cache_target(days, '20301029')
        # 2026-12-10: today's collection refused stale snapshots -> today is cached without its raw table
        days2 = days + ['20301029']
        clock['hm'] = '1600'
        no_note = host._cache_target(days2, '20301029')
        vfs.put_text(host.STALE_NOTE, '{"trade_date": "20301029", "count": 5000}')
        refused = host._cache_target(days2, '20301029')
        clock['hm'] = '1520'
        refused_1520 = host._cache_target(days2, '20301029')
        clock['hm'] = '1600'
        vfs.put_text(host.STALE_NOTE, '{"trade_date": "20301029", "count": 5000, "resolved": true}')
        resolved = host._cache_target(days2, '20301029')
        vfs.put_text(host.STALE_NOTE, '{"trade_date": "20301028", "count": 5000}')
        other_day = host._cache_target(days2, '20301029')
    finally:
        ns['_bj_now'] = real_now
    print('target: before the close table %s, after it %s, at 15:20 %s, next morning %s' % (
        before_file, after_file, before_1535, morning))
    print('target with stale snapshots refused: none %s, refused %s, refused at 15:20 %s, resolved %s, other day %s' % (
        no_note, refused, refused_1520, resolved, other_day))
    ok &= (before_file, after_file, before_1535, morning) == ('20301027', '20301028', '20301027', '20301028')
    ok &= (no_note, refused, refused_1520, resolved, other_day) == ('20301028', '20301029', '20301028', '20301028', '20301028')
    ok &= yields_to_collector(ns, host, host_cls, service, vfs)
    service.call = call
    thread = host.cache_thread
    ns['stop'](C)
    time.sleep(6)
    print('thread alive after stop:', thread.is_alive())
    ok &= not thread.is_alive()
    print('RESULT', 'PASS' if ok else 'FAIL')


if __name__ == '__main__':
    main()
