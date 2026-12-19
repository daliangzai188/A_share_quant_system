"""Package the QMT-native A_System into ONE strategy file for QMT's built-in Python.

The file is ASCII, `# coding: gbk`, and contains:
  * the runtime, the bundled production modules, the paper broker and the host,
    compressed (zlib + base64) and executed at load time;
  * QN_DEPLOY: account, mode (shadow|live), release id and seed files (calendar, limit
    lists, theme reference, fill tables, migrated state);
  * QMT entry points init / a_system_pump / handlebar / order/deal/error callbacks / stop.

Usage: venv/bin/python build_qmt_strategy.py MODE ACCOUNT CASH OUT_FILE
"""
import base64
import csv
import datetime
import hashlib
import io
import json
import math
import os
import sys
import zlib
from pathlib import Path

from inqmt.eq_confirm_history import combined_executions

HERE = Path(__file__).resolve().parent
INQMT = HERE / 'inqmt'
REPO = Path('/Users/eass/Desktop/A_System')


def pack(data):
    return base64.b64encode(zlib.compress(data, 9)).decode('ascii')


EQ_SEED = Path(os.environ['QN_EQ_SEED']) if os.environ.get('QN_EQ_SEED') else None
# 2026-12-18 E removed: the A/C-only shadow continues in its own namespace; older ones stay for rollback.
ACE_M_L_EQ_REL = 'qn_state/equity_stop_ace_m_l_ac'
ACE_M_L_EQ_FILES = ('asof_base.csv', 'asof_dtypes.json', 'seed_limit_up_merged.csv',
                     'seed_compact_daily.csv', 'seed_market_sentiment.csv',
                     'seed_market_emotion.csv', 'sentiment_history.csv', 'state.json')


def ace_m_l_seed_files():
    """Package an explicitly frozen new-framework seed, never the legacy NAV.

    build_eq_seed.py writes the legacy directory layout; the output is mapped to
    a separate runtime namespace so restored legacy state cannot overwrite it.
    An already versioned layout is accepted as well.  Explicit selection also
    embeds the new seed in pre-activation regression artifacts.
    """
    config_path = REPO / 'config/config.json'
    config = json.loads(config_path.read_text(encoding='utf-8-sig')) if config_path.exists() else {}
    selected = os.environ.get('QN_EQ_SEED_ACE_M_L')
    if not selected and str(config.get('portfolio_framework') or 'ace_m').strip().lower() != 'ace_m_l':
        return {}
    root = Path(selected) if selected else HERE / 'eqseed_prod_ace_m_l_ac'
    versioned = root / ACE_M_L_EQ_REL
    source = versioned if versioned.exists() else root / 'qn_state/equity_stop'
    nav = source / 'shadow_nav.csv' if source == versioned else root / 'reports/equity_curve_stop/shadow_nav_latest.csv'
    paths = {name: source / name for name in ACE_M_L_EQ_FILES}
    paths['shadow_nav.csv'] = nav
    missing = [name for name, path in paths.items() if not path.is_file() or not path.stat().st_size]
    if missing:
        raise RuntimeError('ACE+M+L equity seed is incomplete at %s: %s; legacy fallback is forbidden' %
                           (root, ', '.join(sorted(missing))))
    data = {name: path.read_bytes() for name, path in paths.items()}
    state = json.loads(data['state.json'].decode('utf-8-sig'))
    for name in ('seed_until', 'replay_start'):
        value = state.get(name)
        if not isinstance(value, str) or len(value) != 8 or not value.isdigit():
            raise RuntimeError('ACE+M+L equity seed has an invalid %s' % name)
    if state['replay_start'] > state['seed_until']:
        raise RuntimeError('ACE+M+L equity seed replay_start is after seed_until')
    for name in ('replay_cash', 'initial_cash'):
        value = float(state[name])
        if not math.isfinite(value) or value <= 0:
            raise RuntimeError('ACE+M+L equity seed has an invalid %s' % name)
    rows = list(csv.DictReader(io.StringIO(data['shadow_nav.csv'].decode('utf-8-sig'))))
    dates = [row.get('action_date', '') for row in rows]
    if (not dates or dates != sorted(set(dates)) or dates[-1] != state['seed_until']
            or state['replay_start'] not in dates
            or any(len(day) != 8 or not day.isdigit() for day in dates)):
        raise RuntimeError('ACE+M+L equity seed NAV dates do not match state.json')
    for row in rows:
        value = float(row['shadow_nav'])
        if not math.isfinite(value) or value <= 0:
            raise RuntimeError('ACE+M+L equity seed NAV contains an invalid value')
    # Validate the immutable prefix only. The short window is recalculated
    # by the strategy, so later rows of the fixture NAV are not input here.
    n = dates.index(state['replay_start']) + 1
    combined_executions(state, dates[:n], [float(r['shadow_nav']) for r in rows[:n]], [])
    return {ACE_M_L_EQ_REL + '/' + name: body for name, body in data.items()}


def ace_m_l_seed_digest(seed):
    """Bind regression/deployment to these exact derived inputs only."""
    names = set(ACE_M_L_EQ_FILES + ('shadow_nav.csv',))
    hashes = {rel: hashlib.sha256(zlib.decompress(base64.b64decode(body))).hexdigest()
              for rel, body in seed.items()
              if rel.startswith(ACE_M_L_EQ_REL + '/') and rel.rsplit('/', 1)[-1] in names}
    return hashlib.sha256(json.dumps(hashes, sort_keys=True, separators=(',', ':')).encode('ascii')).hexdigest() if hashes else ''


def persist_patterns():
    """QN_PERSIST_INCLUDE of inqmt/qn_host.py (single source of truth)."""
    import re
    src = (INQMT / 'qn_host.py').read_text(encoding='utf-8')
    block = src[src.index('QN_PERSIST_INCLUDE = ('):]
    block = block[:block.index('\n)\n') + 3]
    ns = {'_hre': re}
    exec(block, ns)
    return ns['QN_PERSIST_INCLUDE']


def seed_files():
    seed = {}

    def add(rel, path):
        seed[rel] = pack(Path(path).read_bytes())
    add('data/raw/trade_calendar.csv', HERE / 'vm_raw/data/raw/trade_calendar.csv')
    lists = {}
    for src in (REPO / 'data/raw/limit_list', HERE / 'vm_raw/data/raw/limit_list',
                HERE / 'vm_raw_latest_unz/data/raw/limit_list'):
        if src.exists():
            for f in src.glob('2026*.csv'):
                lists[f.name] = f
    for name in sorted(lists)[-60:]:
        add('data/raw/limit_list/' + name, lists[name])
    for f in ('fill_rate_table.csv', 'fill_rate_fallback.csv'):
        add('data/processed/' + f, REPO / 'data/processed' / f)
    # theme reference only when production has one (10-22: it has none, so theme features are
    # unavailable there; shipping an old copy would make the theme columns differ from production)
    theme = HERE / 'vm_raw_latest_unz/data/processed/stock_theme_reference.csv'
    if theme.exists():
        add('data/processed/stock_theme_reference.csv', theme)
    basic = HERE / 'vm_raw_latest_unz/data/raw/stock_basic/stock_basic_all.csv'
    add('data/raw/stock_basic/stock_basic_all.csv', basic if basic.exists() else HERE / 'vm_raw/data/raw/stock_basic/stock_basic_all.csv')
    state = HERE / 'vm_state/files'
    # every production state file the QMT-native host persists (same whitelist), so the new
    # system starts exactly where production stopped
    include = persist_patterns()
    for p in sorted(state.rglob('*')):
        rel = p.relative_to(state).as_posix()
        if (not p.is_file() or 'sync-conflict' in rel or rel.startswith('logs/')
                or rel.startswith(ACE_M_L_EQ_REL + '/')):
            continue
        if any(rx.search(rel) for rx in include):
            data = p.read_bytes()
            if rel.endswith('.sqlite3'):
                import sqlite3
                con = sqlite3.connect(str(p))
                data = b'-- QN_SQLITE_DUMP v1\n' + '\n'.join(con.iterdump()).encode('utf-8')
            seed[rel] = pack(data)
    if EQ_SEED is not None:
        # step-13 seed taken from the production run (see build_eq_seed.py)
        for p in sorted((EQ_SEED / 'qn_state' / 'equity_stop').glob('*')):
            add('qn_state/equity_stop/' + p.name, p)
        add('reports/equity_curve_stop/shadow_nav_latest.csv', EQ_SEED / 'reports/equity_curve_stop/shadow_nav_latest.csv')
        decision = EQ_SEED / 'data/state/equity_curve_stop_decision.json'
        if decision.exists():
            add('data/state/equity_curve_stop_decision.json', decision)
    else:
        add('reports/equity_curve_stop/shadow_nav_latest.csv', REPO / 'reports/equity_curve_stop/shadow_nav_latest.csv')
    # This is intentionally last: the independently recomputed seed takes
    # precedence over historical vm_state files in the new namespace only.
    for rel, data in ace_m_l_seed_files().items():
        seed[rel] = pack(data)
    return seed


LOADER = ("exec(compile(_qn_zlib.decompress(_qn_b64.b64decode(_QN_BLOB)).decode('utf-8'), "
          "'<A_SYSTEM_QMT_NATIVE>', 'exec'))")
ENTRY = r'''
QN_HOST = [None]


def _qn_globals():
    return globals()


def init(ContextInfo):
    if QN_HOST[0] is not None:
        print('[A_SYSTEM] already initialised in this QMT session')
        return
    if bool(getattr(ContextInfo, 'do_back_test', False)):
        raise RuntimeError('A_System must not run in backtest mode')
    g = _qn_globals()
    deploy = QN_DEPLOY
    if deploy['mode'] == 'live':
        ContextInfo.set_account(deploy['account_id'])
        broker = None
    else:
        def _quote(code, _C=ContextInfo):
            try:
                tick = (_C.get_full_tick([code]) or {}).get(code)
                return dict(tick) if tick else None
            except Exception:
                return None
        broker = QnPaperBroker(deploy['account_id'], deploy['paper_cash'], _quote)
    # shadow state never leaks into live; a validation run may start from a fresh prefix
    prefix = deploy.get('state_prefix') or ('AS_QNL' if deploy['mode'] == 'live' else 'AS_QNS')
    store = None
    if callable(g.get('get_py_key')):
        import threading as _qn_th
        callback_thread = _qn_th.get_ident()

        import time as _qn_tm

        def _timed(name, args):
            # time the broker call itself, not the wait for the callback thread
            t0 = _qn_tm.time()
            try:
                return g[name](*args)
            finally:
                if store is not None:
                    store.last_call_seconds = _qn_tm.time() - t0

        def _on_callback_thread(name, *args):
            # QMT's key-value API only works on the strategy callback thread
            if _qn_th.get_ident() == callback_thread:
                return _timed(name, args)
            # Wait for the call itself (QMT gives up on the trade server after about a minute, 62 s
            # seen on 10-22): a write that outlives its caller lands after later saves and breaks them.
            return QN_NATIVE_SERVICE.call(lambda C, gg: _timed(name, args), _timeout=600.0)
        store = QnStateStore(lambda k: _on_callback_thread('get_py_key', k),
                             lambda k, v: _on_callback_thread('save_py_key', k, v), prefix)
    if deploy.get('state_store', 'log') == 'log':
        # 11-08: state in QMT's log + the registry; the broker key-value store is read once to move
        # its state over and never written again
        store = QnLogStore(deploy['mode'], legacy=store)
    host = QnHost(ContextInfo, g, deploy, QN_MODULES, QN_STATIC_FILES, broker=broker, store=store)
    QN_HOST[0] = host
    try:
        host.boot()
    except BaseException:
        QN_HOST[0] = None
        raise
    ContextInfo.run_time('a_system_pump', '100nMilliSecond', '2020-01-01 00:00:00')
    print('[A_SYSTEM] started: mode=%s release=%s' % (deploy['mode'], deploy['release']))


def a_system_pump(ContextInfo):
    if QN_HOST[0] is not None:
        QN_HOST[0].pump()


def handlebar(ContextInfo):
    pass


def order_callback(ContextInfo, orderInfo):
    if QN_HOST[0] is not None and QN_DEPLOY['mode'] == 'live':
        QN_HOST[0].callback('order', orderInfo)


def deal_callback(ContextInfo, dealInfo):
    if QN_HOST[0] is not None and QN_DEPLOY['mode'] == 'live':
        QN_HOST[0].callback('deal', dealInfo)


def orderError_callback(ContextInfo, passOrderInfo, msg):
    if QN_HOST[0] is not None and QN_DEPLOY['mode'] == 'live':
        QN_HOST[0].callback('error', {'message': str(msg), 'request': str(passOrderInfo)})


def stop(ContextInfo):
    if QN_HOST[0] is not None:
        QN_HOST[0].stop()
        QN_HOST[0] = None
'''


def main():
    mode, account, cash, out = sys.argv[1], sys.argv[2], float(sys.argv[3]), Path(sys.argv[4])
    assert mode in ('shadow', 'live')
    custom = os.environ.get('QN_STATE_PREFIX', '')
    # live always keeps its state under AS_QNL (a different prefix would lose it on the next build)
    if custom and (mode == 'live' or not custom.startswith('AS_QNS') or not custom.isalnum() and '_' not in custom):
        raise SystemExit('QN_STATE_PREFIX is for shadow validation runs only and must start with AS_QNS')
    parts = []
    for name in ('qn_runtime.py', 'qn_core_full.py', 'qn_paper_broker.py', 'qn_host.py'):
        parts.append('# ===== %s =====\n' % name + (INQMT / name).read_text(encoding='utf-8'))
    source = '\n'.join(parts)
    digest = hashlib.sha256(source.encode('utf-8')).hexdigest()[:12]
    release = '%s-%s' % (datetime.datetime.now().strftime('%Y%m%d%H%M'), digest)
    # 2026-11-15: the full code identity (runtime, core, paper broker, host, plus this file's wrapper and loader) that
    # deploy.sh binds to the regression log; seed data change every day (calendar, limit lists, state), so they get a
    # separate digest that is only reported
    code_digest = hashlib.sha256((source + LOADER + ENTRY).encode('utf-8')).hexdigest()[:16]
    deploy = {'release': release, 'account_id': account, 'mode': mode, 'paper_cash': cash, 'seed': seed_files(),
              'state_prefix': os.environ.get('QN_STATE_PREFIX', ''),
              # one-off operator repair: files whose seed version may replace a lost state body
              'repair_from_seed': [p for p in os.environ.get('QN_REPAIR_FROM_SEED', '').split(',') if p],
              # one-off operator reset: start from the seed after 3 starts found no complete snapshot
              'reset_if_broken': int(os.environ.get('QN_RESET_STATE_IF_BROKEN', '') == '1'),  # JSON-safe
              'debug_export_dir': r'C:\qn_shadow_out' if mode == 'shadow' else ''}
    blob = pack(source.encode('utf-8'))
    seed_digest = hashlib.sha256(json.dumps(deploy['seed'], sort_keys=True).encode('ascii')).hexdigest()[:16]
    eq_seed_digest = ace_m_l_seed_digest(deploy['seed'])
    lines = ['# coding: gbk',
             '# A_System QMT-native strategy, release %s, mode %s.' % (release, mode),
             '# code %s, seed %s.' % (code_digest, seed_digest),
             '# Generated by build_qmt_strategy.py. Paste the whole file into a QMT Python strategy.',
             '# No file access, no network: everything runs in memory inside QMT.',
             'import base64 as _qn_b64', 'import zlib as _qn_zlib',
             '_QN_BLOB = (']
    if eq_seed_digest:
        # Keep line 3 unchanged: existing artifact readers bind code/whole seed there.
        lines.insert(3, '# eq_ace_m_l_seed %s.' % eq_seed_digest)
    for i in range(0, len(blob), 4000):
        lines.append("    '%s'" % blob[i:i + 4000])
    lines.append(')')
    lines.append(LOADER)
    lines.append('del _QN_BLOB')
    lines.append('QN_DEPLOY = %s' % json.dumps({k: v for k, v in deploy.items() if k != 'seed'}, sort_keys=True))
    lines.append('QN_DEPLOY["seed"] = {')
    for rel, data in sorted(deploy['seed'].items()):
        lines.append('    %s: (' % json.dumps(rel))
        for i in range(0, len(data), 4000):
            lines.append("        '%s'" % data[i:i + 4000])
        lines.append('    ),')
    lines.append('}')
    text = '\n'.join(lines) + '\n' + ENTRY
    assert all(ord(c) < 128 for c in text)
    out.write_text(text, encoding='ascii')
    print('release', release, 'code', code_digest, 'seed', seed_digest, 'bytes', len(text), 'seed files',
          len(deploy['seed']), '->', out)


if __name__ == '__main__':
    main()
