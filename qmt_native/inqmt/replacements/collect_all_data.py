# coding: utf-8
"""QMT-native close pipeline step 1: same CLI and outputs as the Tushare collector.

Writes data/raw/{daily,daily_basic,limit_list}/<date>.csv for every open day in
[--start-date, --end-date] that is missing (the end date is always rebuilt), from QMT
data obtained through the host's callback-thread service. Fails (non-zero exit) when
the end date cannot be produced completely, so the daemon keeps its fail-closed rule:
no plans from incomplete data.

Close-data check (2026-12-10, user's request "neither miss nor miscount"; src/close_data_check.py), on when
config close_data_check.enabled:
- the day's bar is patched from a full-tick snapshot only if the snapshot is fresh (taken at or after
  snapshot_min_time); with more than snapshot_stale_tolerance stale snapshots (the quote line lags, 12-07~12-09)
  the run fails and the daemon retries every 5 minutes until QMT's own daily bars arrive (about 16:00);
- with the Tushare reference (data/reference/close_reference.json, written by the host from the registry): a past
  day whose stored limit list disagrees is rebuilt; a day still disagreeing after the rebuild takes the
  reference list whole; the reference day's bars that QMT lacks or that differ are replaced by the reference
  values. What was done goes to data/state/close_data_repair.json for the daemon's push.
"""
import argparse
import csv
import json
import os
import sys
import time
from pathlib import Path

import pandas as pd

from qn_host import native_service
from qn.limit_reconstruct import reconstruct
from qn.native import (QN_LIMIT_COLUMNS, apply_today_ticks_to_bars, build_daily_basic_rows, build_daily_rows,
                       build_limit_rows, limit_candidates, patch_bars_from_reference, qmt_daily_bars, qmt_details,
                       qmt_download_daily, qmt_full_ticks, qmt_ticks, qmt_universe, stale_today_ticks,
                       streak_state_from_lists, tick_clock)
from src.close_data_check import (PRICE_TOLERANCE, REPAIR_NOTE_PATH, STALE_NOTE_PATH, compare_limit_rows,
                                  describe_mismatch, load_reference, read_csv_rows, reference_daily_rows,
                                  reference_limit_rows, settings_from_config)
from src.market_rules import is_st_name, limit_up_price, market_segment, price_limit_pct

PROJECT_ROOT = Path(__file__).absolute().parents[1]
RAW = PROJECT_ROOT / 'data' / 'raw'
DAILY_COLUMNS = ['ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'pre_close', 'change', 'pct_chg', 'vol',
                 'amount']
BASIC_COLUMNS = ['ts_code', 'trade_date', 'turnover_rate', 'turnover_rate_f', 'volume_ratio', 'pe', 'pe_ttm', 'pb',
                 'ps', 'ps_ttm', 'dv_ratio', 'dv_ttm', 'total_share', 'float_share', 'free_share', 'total_mv',
                 'circ_mv']
BAR_CHUNK = 200
DETAIL_CHUNK = 100
MAX_DAILY_DOWNLOADS = 400  # stale local-cache names re-downloaded one by one (QMT local cache can lag)
HISTORY_DAYS = 60
TICK_RETRY_ROUNDS = 6
TICK_RETRY_WAIT = 30
TICK_PROGRESS_EVERY = 20  # progress line while fetching limit-up candidates' ticks (output only)
ENSURE_DAYS = 15  # recent open days whose raw tables step 13 and strategy E read back
M_LOOKBACK_DAYS = 20  # strategy M: daily tables of the 19 open days before the signal date (plus E's 5)


def parse_args():
    parser = argparse.ArgumentParser(description='QMT 原生数据采集（替代 Tushare 第①步）')
    parser.add_argument('--start-date')
    parser.add_argument('--end-date')
    parser.add_argument('--config', default='config/config.json')
    parser.add_argument('--overwrite', action='store_true')
    parser.add_argument('--no-daily-basic', action='store_true')
    parser.add_argument('--no-adj-factor', action='store_true')
    parser.add_argument('--skip-daily', action='store_true')
    parser.add_argument('--skip-limit', action='store_true')
    parser.add_argument('--require-end-date-limit', action='store_true')
    return parser.parse_args()


def open_days():
    with (RAW / 'trade_calendar.csv').open(encoding='utf-8-sig') as stream:
        rows = list(csv.DictReader(stream))
    return sorted({r['cal_date'] for r in rows if str(r.get('is_open')) in ('1', '1.0', 'True')
                   and r.get('exchange', 'SSE') in ('SSE', '')})


def has_rows(path):
    if not path.exists():
        return False
    with path.open(encoding='utf-8-sig') as stream:
        stream.readline()
        return bool(stream.readline().strip())


def write_frame(rows, columns, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows, columns=columns).to_csv(path, index=False)


def chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def load_limit_lists(days):
    lists = []
    for day in days:
        path = RAW / 'limit_list' / ('%s.csv' % day)
        if path.exists():
            with path.open(encoding='utf-8-sig') as stream:
                lists.append((day, list(csv.DictReader(stream))))
    return lists


def close_check_inputs(config_arg):
    """(settings, reference): the close-data check settings and, when it is on, the Tushare reference."""
    try:
        with (PROJECT_ROOT / config_arg).open(encoding='utf-8-sig') as stream:
            config = json.load(stream)
    except (OSError, ValueError):
        config = {}
    settings = settings_from_config(config)
    return settings, (load_reference(PROJECT_ROOT) if settings['enabled'] else None)


def limit_days_to_rebuild(reference, settings, calendar, end):
    """Past days whose stored limit list disagrees with the reference (12-07/12-08 stayed short for good:
    a stored past list is never rebuilt otherwise)."""
    days = set()
    for day in sorted((reference or {}).get('limit_lists') or {}):
        if day >= end or day not in calendar:
            continue
        check = compare_limit_rows(read_csv_rows(RAW / 'limit_list' / ('%s.csv' % day)),
                                   reference_limit_rows(reference, day),
                                   fd_tolerance=float(settings['fd_amount_tolerance']))
        if not check['ok']:
            print('QMT原生采集：%s 存的涨停池和Tushare不一致（%s），重新生成' % (
                day, describe_mismatch({day: {'limit': check}})))
            days.add(day)
    return days


def is_bj(code):
    return market_segment(code) == 'bj'


def read_note(rel):
    try:
        return json.loads((PROJECT_ROOT / rel).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def write_note(rel, payload):
    path = PROJECT_ROOT / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')


def snapshot_clock_line(ticks, day):
    clocks = sorted(tick_clock(t) for t in ticks.values()
                    if str(t.get('timetag') or '').replace('-', '')[:8] == day and float(t.get('volume') or 0) > 0
                    and tick_clock(t))
    if not clocks:
        return '无有效快照时间'
    return '%d只，最早%s，中位%s，最晚%s' % (len(clocks), clocks[0], clocks[len(clocks) // 2], clocks[-1])


def safe_times(value):
    try:
        return int(float(value or 1))
    except (TypeError, ValueError):
        return 1


def main():
    args = parse_args()
    calendar = open_days()
    end = args.end_date or calendar[-1]
    start = args.start_date or end
    targets = [d for d in calendar if start <= d <= end]
    if not targets:
        raise RuntimeError('no open day in %s..%s' % (start, end))
    settings, reference = close_check_inputs(args.config)
    if reference:
        print('QMT原生采集：有Tushare核对数据（信号日 %s，%s生成）' % (reference.get('signal_date'),
                                                         reference.get('generated_at', '?')))
    # After a QMT restart only the persisted limit lists survive; every recent day that lacks
    # a raw table is rebuilt from QMT (ticks are kept by QMT for about a month).
    end_idx = calendar.index(end) if end in calendar else len(calendar) - 1
    recent = calendar[max(0, end_idx - ENSURE_DAYS + 1):end_idx + 1]
    rebuild_limit = limit_days_to_rebuild(reference, settings, calendar, end) if reference else set()
    todo = [d for d in sorted(set(targets) | set(recent) | rebuild_limit)
            if d == end or args.overwrite or d in rebuild_limit
            or not all(has_rows(RAW / sub / ('%s.csv' % d)) for sub in ('daily', 'daily_basic', 'limit_list'))]
    print('QMT原生采集：目标交易日 %s，需生成 %s' % (','.join(targets), ','.join(todo) or '无'))
    if not todo:
        return
    first_idx = calendar.index(todo[0])
    hist_start = calendar[max(0, first_idx - HISTORY_DAYS)]
    rules = {'is_st_name': is_st_name, 'price_limit_pct': price_limit_pct, 'limit_up_price': limit_up_price}

    t0 = time.time()
    universe = native_service.call(qmt_universe)
    details = {}
    for part in chunks(universe, DETAIL_CHUNK):
        details.update(native_service.call(qmt_details, part))
    bars = {}
    for part in chunks(universe, BAR_CHUNK):
        bars.update(native_service.call(qmt_daily_bars, part, hist_start, end))
    stale = [c for c in universe if not bars.get(c) or bars[c][-1]['date'] < end]
    today = time.strftime('%Y%m%d', time.gmtime(time.time() + 8 * 3600))
    if end >= today:
        # Today's daily bar is not in QMT's local cache until later in the evening; after the close
        # the full-tick snapshot carries the final OHLCV (identical to the daily bar), applied below.
        stale_past = [c for c in stale if bars.get(c) and len(bars[c]) and bars[c][-1]['date'] < calendar[calendar.index(end) - 1]]
    else:
        stale_past = stale
    print('QMT原生采集：日线首读 %.1fs，本地缓存未到 %s 的股票 %d 只（其中历史日期缺失 %d 只，逐只补下载，上限 %d）' % (
        time.time() - t0, end, len(stale), len(stale_past), MAX_DAILY_DOWNLOADS))
    stale = stale_past
    for code in stale[:MAX_DAILY_DOWNLOADS]:
        native_service.call(qmt_download_daily, code, hist_start, end)
    for part in chunks(stale, BAR_CHUNK):
        again = native_service.call(qmt_daily_bars, part, hist_start, end)
        for code, rows in again.items():
            if rows and (not bars.get(code) or rows[-1]['date'] >= bars[code][-1]['date']):
                bars[code] = rows
    missing_end = [c for c in universe if not bars.get(c) or bars[c][-1]['date'] < end]
    patched, stale_snap = [], {}
    if missing_end:
        ticks_now = {}
        for part in chunks(missing_end, BAR_CHUNK):
            ticks_now.update(native_service.call(qmt_full_ticks, part))
        if settings['enabled'] and end >= today:
            print('QMT原生采集：%s 当日快照时间 %s' % (end, snapshot_clock_line(ticks_now, end)))
            stale_snap = stale_today_ticks(ticks_now, end, str(settings['snapshot_min_time']))
            if len(stale_snap) <= int(settings['snapshot_stale_tolerance']):
                if stale_snap:
                    print('QMT原生采集：%d 只快照早于 %s（%s），在容许的 %d 只以内，照常用快照' % (
                        len(stale_snap), settings['snapshot_min_time'], ','.join(sorted(stale_snap)[:10]),
                        int(settings['snapshot_stale_tolerance'])))
                stale_snap = {}
        patched = apply_today_ticks_to_bars(bars, ticks_now, end, skip=stale_snap)
    print('QMT原生采集：股票 %d 只，日线 %.1fs，%s 无当日日线 %d 只（停牌或缓存滞后），由当日快照补齐 %d 只' % (
        len(universe), time.time() - t0, end, len(missing_end), len(patched)))
    ref_patched = {}
    for day in sorted((reference or {}).get('daily') or {}):
        if day in todo:
            codes = patch_bars_from_reference(bars, day, reference_daily_rows(reference, day), PRICE_TOLERANCE,
                                              float(settings['volume_tolerance']), is_bj)
            if codes:
                ref_patched[day] = codes
                print('QMT原生采集：%s 日线有 %d 只QMT缺或和Tushare不同，改用Tushare的值（%s）' % (
                    day, len(codes), ','.join(codes[:10])))
    unresolved = sorted(c for c in stale_snap if not (bars.get(c) and bars[c][-1]['date'] >= end))
    stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(time.time() + 8 * 3600))
    earlier = read_note(STALE_NOTE_PATH)
    earlier = earlier if str(earlier.get('trade_date', '')) == end else {}
    if unresolved:
        clocks = sorted(stale_snap[c] for c in unresolved)
        # 12-10: the host's daily cache keeper sees this note and downloads today's bars from QMT's server
        # (15:35-23:00); every retry of this step then finds fewer stocks without today's bar
        write_note(STALE_NOTE_PATH, {'trade_date': end, 'count': len(unresolved), 'earliest': clocks[0],
                                     'latest': clocks[-1], 'min_clock': str(settings['snapshot_min_time']),
                                     'sample': unresolved[:10], 'at': stamp,
                                     'first_count': earlier.get('first_count', len(unresolved)),
                                     'first_at': earlier.get('first_at', stamp)})
        raise RuntimeError('%s 有 %d 只股票的行情快照停在 %s 以前（最早 %s，最晚 %s），行情线路可能落后，'
                           '拒绝用过时快照补当天日线；等QMT日线到齐后自动重试' % (
                               end, len(unresolved), settings['snapshot_min_time'], clocks[0], clocks[-1]))
    if earlier and not earlier.get('resolved'):
        # an earlier run refused stale snapshots; today's bars now come from QMT's daily data (downloaded
        # by the cache keeper) or Tushare: record how, for the daemon's "已补齐" notice
        from_reference, from_snapshot = set(ref_patched.get(end) or []), set(patched)
        from_qmt = sum(1 for c in universe if bars.get(c) and bars[c][-1]['date'] >= end
                       and c not in from_snapshot and c not in from_reference)
        write_note(STALE_NOTE_PATH, dict(earlier, resolved=True, resolved_at=stamp, downloaded=from_qmt,
                                         from_reference=len(from_reference)))
        print('QMT原生采集：%s 之前因快照过时拒绝生成，现在当天日线有 %d 只来自QMT服务器、%d 只来自Tushare，照常生成' % (
            end, from_qmt, len(from_reference)))

    # Strategy E reads the raw daily table of the 5 open days before the signal date and strategy M
    # (2026-11-12 ACE+M) the 19 before it (20-day average amount, 5-day return); after a cold start
    # those files may be missing, so they are rebuilt from the same QMT bars. A rebuilt day must be
    # complete (>= 4000 rows), otherwise it is not written and M fails closed for the day.
    for day in calendar[max(0, calendar.index(targets[0]) - M_LOOKBACK_DAYS):calendar.index(targets[0])]:
        if not has_rows(RAW / 'daily' / ('%s.csv' % day)):
            rows = build_daily_rows(bars, day)
            if len(rows) < 4000:
                print('QMT原生采集：%s 日线只有 %d 行，不补写（M当日按数据不完整不开仓）' % (day, len(rows)))
                continue
            write_frame(rows, DAILY_COLUMNS, RAW / 'daily' / ('%s.csv' % day))
            write_frame(build_daily_basic_rows(bars, details, day), BASIC_COLUMNS,
                        RAW / 'daily_basic' / ('%s.csv' % day))
            print('QMT原生采集：补齐 %s 日线（供E量比、M成交额与涨幅回看）' % day)
    # Strategy M: current names (ST check) and listing dates of the whole universe on the end date.
    name_rows = []
    for code in sorted(universe):
        det = details.get(code) or {}
        name_rows.append({'ts_code': code, 'name': str(det.get('InstrumentName') or ''),
                          'list_date': str(det.get('OpenDate') or '')[:8]})
    if len(name_rows) >= 4000:
        write_frame(name_rows, ['ts_code', 'name', 'list_date'], RAW / 'stock_names' / ('%s.csv' % end))

    previous_days = calendar[max(0, first_idx - HISTORY_DAYS):first_idx]
    streak = streak_state_from_lists(load_limit_lists(previous_days))
    repair = {'signal_date': end, 'reference_signal_date': (reference or {}).get('signal_date'),
              'rebuilt_days': [], 'reference_days': [], 'daily_patched': dict((d, len(c)) for d, c in ref_patched.items())}
    for day in todo:
        daily_rows = build_daily_rows(bars, day)
        if len(daily_rows) < 4000:
            raise RuntimeError('%s 日线只有 %d 行，数据不完整，拒绝生成' % (day, len(daily_rows)))
        if day < today:
            # A past day comes only from QMT's local cache (today's snapshot cannot fill it). 10-28:
            # the cache held 3447 of ~5400 bars of 10-27; with up to 400 downloads per attempt a
            # retry would have passed the 4000-row floor and stored a table missing ~1100 stocks
            # for good (a stored past day is never rebuilt). It must match the previous days.
            prior = calendar[max(0, calendar.index(day) - 5):calendar.index(day)]
            expected = max([len(build_daily_rows(bars, d)) for d in prior] or [0])
            if len(daily_rows) < 0.98 * expected:
                raise RuntimeError('%s 日线只有 %d 行（前 5 个交易日最多 %d 行），QMT 本地缓存未补全，拒绝生成' % (
                    day, len(daily_rows), expected))
        write_frame(daily_rows, DAILY_COLUMNS, RAW / 'daily' / ('%s.csv' % day))
        write_frame(build_daily_basic_rows(bars, details, day), BASIC_COLUMNS, RAW / 'daily_basic' / ('%s.csv' % day))
        if day != end and day not in rebuild_limit and has_rows(RAW / 'limit_list' / ('%s.csv' % day)):
            # a persisted list for a past day stays as it was produced on that day (unless the close-data
            # check found it disagrees with the Tushare reference: rebuild_limit)
            with (RAW / 'limit_list' / ('%s.csv' % day)).open(encoding='utf-8-sig') as stream:
                for row in csv.DictReader(stream):
                    streak[row['ts_code']] = (day, int(float(row.get('limit_times') or 1)))
            continue
        candidates = limit_candidates(bars, details, day, calendar, rules)
        ref_rows = reference_limit_rows(reference, day) if reference else None
        ticks = {}
        pending = sorted(candidates)
        t_ticks = time.time()
        for round_no in range(TICK_RETRY_ROUNDS):
            for i, code in enumerate(pending, 1):
                rows = native_service.call(qmt_ticks, code, day)
                if rows:
                    ticks[code] = rows
                if i % TICK_PROGRESS_EVERY == 0 and i < len(pending):
                    # 11-23: 147 candidates, step 1 silent for minutes before its time limit; this shows how far it got
                    print('QMT原生采集：%s 逐笔 %d/%d，已用 %.0fs' % (day, i, len(pending), time.time() - t_ticks))
            pending = [c for c in pending if c not in ticks]
            if not pending or day != end or os.environ.get('QN_TEST_MISSING_TICKS_ARE_UNSEALED') == '1':
                break
            print('QMT原生采集：%s 还有 %d 只涨停候选没有逐笔数据，%d秒后重试（%d/%d）' % (
                day, len(pending), TICK_RETRY_WAIT, round_no + 1, TICK_RETRY_ROUNDS))
            time.sleep(TICK_RETRY_WAIT)
        # Offline tests only: the phase-0 export has no ticks for close==limit names Tushare did not
        # count, so they are treated as not sealed. Never set inside QMT.
        allow_missing = os.environ.get('QN_TEST_MISSING_TICKS_ARE_UNSEALED') == '1'
        if pending and day == end and not allow_missing and ref_rows is None:
            raise RuntimeError('%s 有 %d 只涨停候选缺少逐笔数据，无法判断收盘封板，拒绝生成涨停池: %s'
                               % (day, len(pending), ','.join(pending[:10])))
        prev_market_day = calendar[calendar.index(day) - 1]
        limit_rows, stats = build_limit_rows(candidates, ticks, bars, streak, day, prev_market_day, reconstruct)
        if ref_rows is not None:
            check = compare_limit_rows(limit_rows, ref_rows, fd_tolerance=float(settings['fd_amount_tolerance']))
            if not check['ok']:
                print('QMT原生采集：%s 重新生成的涨停池和Tushare仍不一致（%s），整天改用Tushare涨停池 %d 只' % (
                    day, describe_mismatch({day: {'limit': check}}), len(ref_rows)))
                limit_rows = [dict((c, r.get(c)) for c in QN_LIMIT_COLUMNS) for r in ref_rows]
                repair['reference_days'].append(day)
            elif day in rebuild_limit or day in ref_patched:
                repair['rebuilt_days'].append(day)
        write_frame(limit_rows, QN_LIMIT_COLUMNS, RAW / 'limit_list' / ('%s.csv' % day))
        for row in limit_rows:
            streak[row['ts_code']] = (day, safe_times(row['limit_times']))
        print('QMT原生采集：%s 日线 %d 行，涨停候选 %d，收盘封住 %d，未封住 %d，无逐笔 %d' % (
            day, len(daily_rows), stats['candidates'], stats['written'], len(stats['unsealed']),
            len(stats['no_ticks'])))
    if args.require_end_date_limit and not (RAW / 'limit_list' / ('%s.csv' % end)).exists():
        raise RuntimeError('%s 涨停池未生成' % end)
    if reference:
        repair['at'] = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(time.time() + 8 * 3600))
        write_note(REPAIR_NOTE_PATH, repair)
    print('QMT原生采集完成，用时 %.1fs' % (time.time() - t0))


if __name__ == '__main__':
    main()
