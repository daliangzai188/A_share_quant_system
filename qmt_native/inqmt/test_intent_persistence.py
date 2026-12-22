# coding: utf-8
"""Check intent-store persistence against the packaged core, with no broker or disk database."""
import os
import sys


def main(core):
    ns = {'__name__': 'qn_core'}
    for name in ('qn_runtime.py', core):
        with open(os.path.join(os.path.dirname(__file__), name), encoding='utf-8') as f:
            exec(compile(f.read(), name, 'exec'), ns)
    loader = ns['QnLoader'](ns['QnCodeBase'](ns['QN_MODULES']))
    intents = loader.load('src.trade_intent_store')
    # The production execution events and trade intents share this database.
    # Python 3.6's SQLite dump loader needs the earlier AUTOINCREMENT table too.
    path = '/A_System/data/state/execution_events.sqlite3'
    loader.load('src.execution_event_store').ExecutionEventStore(path)
    store = intents.TradeIntentStore(path)
    db = ns['QN_SQLITE_DATABASES'][path]
    saves = []
    persist = db.persist

    def record():
        persist()
        saves.append(ns['QN_VFS'].read(path))

    db.persist = record
    spec = intents.TradeIntentSpec(
        idempotency_key='test-buy', account_fingerprint='mock', strategy_leg='L',
        side='BUY', ts_code='688001.SH', business_date='20261222', purpose='BUY',
        source_key='test-pov', target_qty=200, limit_price=10.0)
    iid = store.create_intent(spec)['intent_id']
    states = ['PLANNED', 'VALIDATED', 'PREPARED', 'SUBMITTING', 'SUBMITTED']
    for state in states[1:]:
        store.transition_intent(iid, state, broker_order_id='mock' if state == 'SUBMITTED' else None)
        assert store.get_intent(iid)['status'] == state
    print('intent snapshots:', len(saves))
    assert len(saves) == len(states)
    for index, data in enumerate(saves):
        copy = path + '.restore'
        ns['QN_VFS'].write(copy, data)
        restored = ns['_QnDatabase'](copy).real
        try:
            assert restored.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            assert restored.execute('SELECT status FROM trade_intents').fetchone()[0] == states[index]
            history = restored.execute('SELECT to_status FROM trade_intent_transitions ORDER BY transition_id')
            assert [r[0] for r in history] == states[:index + 1]
        finally:
            restored.close()
    print('RESULT PASS')


if __name__ == '__main__':
    main(sys.argv[1])
