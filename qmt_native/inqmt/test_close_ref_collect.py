# coding: utf-8
"""收盘数据核对在 QMT 采集里的两道防线（2026-12-10；12-07~12-09 行情线路落后，15:10 用了停在一两个小时前的快照，
涨停池少了 2/8/21 只，过去日子的涨停池之后也一直没改）：
  1. 当天日线要靠快照补时，快照早于 15:00:00 的超过 20 只 → 拒绝生成（写 data/state/close_snapshot_stale.json），
     缓存维护随后从QMT服务器下载当天日线，重试时快照仍过时也用下载的日线照常生成、记录标成已解决（12-10），
     快照都是 15:00 以后的 → 照常生成；只有少数几只过时 → 在容许范围内照常生成；
  2. 有 Tushare 参考数据时：存着的过去日子涨停池和参考不一致 → 重新生成（重新生成后一致就用自己的）；
     重新生成后仍不一致 → 整天改用参考数据；参考日线里 QMT 缺的、价格不同的股票 → 改用参考数据；
     做了什么写进 data/state/close_data_repair.json。

Usage: python test_close_ref_collect.py   (QMT's Python 3.6; inqmt/qn_core_full.py + the mock QMT exports)
"""
import csv, io, json, os, sys, threading, time
HERE = os.path.dirname(os.path.abspath(__file__)); BASE = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import mock_qmt

ns = {'__name__': 'qn_core'}
for name in ('qn_runtime.py', 'qn_core_full.py'):
    exec(compile(open(os.path.join(HERE, name), encoding='utf-8').read(), name, 'exec'), ns)
vfs = ns['QN_VFS']
for rel, text in ns['QN_STATIC_FILES'].items():
    vfs.put_text(rel, text)
vfs.put_bytes('data/raw/trade_calendar.csv', open(os.path.join(BASE, 'vm_raw/data/raw/trade_calendar.csv'), 'rb').read())
lists = '/Users/eass/Desktop/A_System/data/raw/limit_list'
for f in sorted(os.listdir(lists)):
    if '20260701' <= f[:8] <= '20261008':
        vfs.put_bytes('data/raw/limit_list/' + f, open(os.path.join(lists, f), 'rb').read())
config = json.loads(vfs.get_text('config/config.json'))
config['close_data_check'] = dict(config.get('close_data_check') or {}, enabled=True, snapshot_min_time='15:00:00',
                                  snapshot_stale_tolerance=20, fd_amount_tolerance=0.02, volume_tolerance=0.01)
vfs.put_text('config/config.json', json.dumps(config, ensure_ascii=False))
ns['QN_ENVIRON']['QN_TEST_MISSING_TICKS_ARE_UNSEALED'] = '1'
DAY, PAST = '20261019', '20261016'
STALE_NOTE, REPAIR_NOTE, REF = ('data/state/close_snapshot_stale.json', 'data/state/close_data_repair.json',
                                'data/reference/close_reference.json')
LIMIT_COLUMNS = ['trade_date', 'ts_code', 'name', 'close', 'pct_chg', 'fd_amount', 'first_time', 'last_time',
                 'open_times', 'limit', 'limit_amount', 'limit_times', 'limit_data_source', 'limit_data_quality',
                 'strategy_compatible']
DAILY_COLUMNS = ['ts_code', 'open', 'high', 'low', 'close', 'pre_close', 'vol', 'amount']

market = mock_qmt.MockMarket(); market.today = DAY
full = dict(market.bars)
service = ns['QN_NATIVE_SERVICE']; service.bind(market, mock_qmt.mock_globals())
stop = threading.Event()
threading.Thread(target=lambda: [service.pump() or time.sleep(0.002) for _ in iter(stop.is_set, True)], daemon=True).start()
codebase = ns['QnCodeBase'](ns['QN_MODULES'])


def run(start=PAST):
    try:
        ns['QnLoader'](codebase).run_main('scripts.collect_all_data', ['--start-date', start, '--end-date', DAY,
                                                                       '--require-end-date-limit'])
        return 'ok'
    except BaseException as exc:
        return 'error: %s' % exc


def rows(rel):
    try:
        return list(csv.DictReader(io.StringIO(vfs.get_text(rel).lstrip(u'﻿'))))
    except Exception:
        return None


def exists(rel):
    try:
        vfs.get_text(rel)
        return True
    except Exception:
        return False


# ── 1. 快照新鲜度（把“今天”定在 10-19 15:15，当天日线不在缓存里，只能靠快照） ─────────────────
import calendar
real_time = time.time
offset = real_time() - calendar.timegm((2026, 10, 19, 7, 15, 0))          # 北京时间 10-19 15:15
today_bar = dict((c, g[g['date'] == DAY].iloc[0]) for c, g in full.items() if (g['date'] == DAY).any())
market.bars = dict((c, g[g['date'] != DAY]) for c, g in full.items())
clocks = {}


def full_tick(codes):
    out = {}
    for c in codes:
        b = today_bar.get(c)
        if b is not None:
            out[c] = {'timetag': '%s %s' % (DAY, clocks.get(c, clocks.get('*'))), 'lastPrice': b['close'],
                      'open': b['open'], 'high': b['high'], 'low': b['low'], 'lastClose': b['preClose'],
                      'volume': b['volume'], 'amount': b['amount']}
    return out


market.get_full_tick = full_tick
qn_time = ns['qn_time']                       # 打包进 QMT 的模块用的是运行时复制的 time 模块
qn_time.time = lambda: real_time() - offset
try:
    clocks['*'] = '13:30:00'
    first = run(DAY)
    note = json.loads(vfs.get_text(STALE_NOTE)) if exists(STALE_NOTE) else {}
    # 12-10: the cache keeper then downloads today's bars from QMT's server; with the snapshots still
    # stale the next retry uses those bars and marks the note resolved
    market.bars = dict(full)
    keeper = run(DAY)
    done_note = json.loads(vfs.get_text(STALE_NOTE)) if exists(STALE_NOTE) else {}
    n_keeper = len(rows('data/raw/daily/%s.csv' % DAY) or [])
    market.bars = dict((c, g[g['date'] != DAY]) for c, g in full.items())
    clocks['*'] = '15:00:03'
    second = run(DAY)
    n_fresh = len(rows('data/raw/daily/%s.csv' % DAY) or [])
    for c in sorted(today_bar)[:10]:
        clocks[c] = '14:10:00'
    third = run(DAY)
finally:
    qn_time.time = real_time
ok1 = ('行情快照停在' in first and note.get('trade_date') == DAY and note.get('count', 0) > 4000
       and note.get('first_count') == note.get('count') and not note.get('resolved')
       and keeper == 'ok' and n_keeper > 4000 and done_note.get('resolved') is True
       and done_note.get('downloaded', 0) > 4000 and done_note.get('first_count') == note.get('count')
       and second == 'ok' and n_fresh > 4000 and third == 'ok')
print('1. stale snapshots refused (%s, %s stale), then QMT daily bars used (%s, %d rows, %s from QMT), '
      'fresh accepted (%d rows), 10 stale tolerated (%s): %s' % (
          first[:60], note.get('count'), keeper, n_keeper, done_note.get('downloaded'), n_fresh, third, ok1))

# ── 2. 参考数据：过去日子重建、整天改用参考、日线补齐 ───────────────────────────────────
market.bars = dict(full)
market.get_full_tick = mock_qmt.MockMarket.get_full_tick.__get__(market)
base = run()
truth_past = rows('data/raw/limit_list/%s.csv' % PAST)
truth_day = rows('data/raw/limit_list/%s.csv' % DAY)
daily = rows('data/raw/daily/%s.csv' % DAY)
no_tick = [r['ts_code'] for r in daily if market._tick_path(DAY, r['ts_code']) is None and r['ts_code'] not in
           set(x['ts_code'] for x in truth_day)]
missing_code, changed_code = no_tick[0], no_tick[1]
ref_daily = []
for r in daily:
    row = [r['ts_code']] + [float(r[k]) for k in DAILY_COLUMNS[1:]]
    if r['ts_code'] == changed_code:
        row[4] = round(row[4] + 0.01, 2)                                     # 收盘价差一分钱
    ref_daily.append(row)
fake = dict(truth_day[0], ts_code='600999.SH', name='参考多出')
ref_day = truth_day + [fake]
for r in ref_day:
    r['limit_data_source'] = 'limit_list_d'


def table(rs):
    return {'columns': LIMIT_COLUMNS, 'rows': [[r.get(c) for c in LIMIT_COLUMNS] for r in rs]}


reference = {'version': 1, 'source': 'tushare', 'signal_date': DAY, 'generated_at': '2026-10-19 17:00:00',
             'daily': {DAY: {'columns': DAILY_COLUMNS, 'rows': ref_daily}},
             'limit_lists': {PAST: table(truth_past), DAY: table(ref_day)}}
vfs.put_text(REF, json.dumps(reference, ensure_ascii=False))
short = truth_past[1:]                                                       # 存着的过去日子少了一只
buf = io.StringIO()
w = csv.DictWriter(buf, fieldnames=LIMIT_COLUMNS, extrasaction='ignore')
w.writeheader(); w.writerows(short)
vfs.put_text('data/raw/limit_list/%s.csv' % PAST, buf.getvalue())
bars_missing = full[missing_code]
market.bars[missing_code] = bars_missing[bars_missing['date'] != DAY]          # QMT缓存缺这一只当天日线
repaired = run()
repair = json.loads(vfs.get_text(REPAIR_NOTE)) if exists(REPAIR_NOTE) else {}
past_after = rows('data/raw/limit_list/%s.csv' % PAST)
day_after = rows('data/raw/limit_list/%s.csv' % DAY)
daily_after = dict((r['ts_code'], r) for r in rows('data/raw/daily/%s.csv' % DAY))
ok2 = (base == 'ok' and repaired == 'ok'
       and sorted(r['ts_code'] for r in past_after) == sorted(r['ts_code'] for r in truth_past)
       and PAST in repair.get('rebuilt_days', []))
print('2. stored past-day list missing one name rebuilt from QMT data (%d -> %d names): %s' % (
    len(short), len(past_after or []), ok2))
ok3 = (sorted(r['ts_code'] for r in day_after) == sorted(r['ts_code'] for r in ref_day)
       and DAY in repair.get('reference_days', [])
       and [r['limit_data_source'] for r in day_after if r['ts_code'] == '600999.SH'] == ['limit_list_d'])
print('3. list still disagreeing after the rebuild replaced by the reference (%d names): %s' % (len(day_after), ok3))
ok4 = (missing_code in daily_after and abs(float(daily_after[changed_code]['close'])
                                           - float([x for x in ref_daily if x[0] == changed_code][0][4])) < 1e-9
       and repair.get('daily_patched', {}).get(DAY, 0) >= 2)
print('4. daily bars missing / differing taken from the reference (%s): %s' % (repair.get('daily_patched'), ok4))
stop.set()
ok = ok1 and ok2 and ok3 and ok4
print('RESULT %s' % ('PASS' if ok else 'FAIL'))
sys.exit(0 if ok else 1)
