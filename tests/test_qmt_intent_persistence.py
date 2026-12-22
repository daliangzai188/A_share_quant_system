"""用原生内存库和模拟券商核对委托落账的次数、顺序及异常保护。"""
import datetime as dt
import importlib.util
import linecache
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from src import candidate_risk, execution_event_store, trade_intent_store
from src.broker_adapter import OrderRequest, OrderResult
from src.broker_execution_service import IntentBrokerExecutionService, SubmitResultUnknown


@pytest.fixture
def runtime():
    # QMT 禁止读取磁盘源码，加载运行层时会替换 linecache.updatecache。
    # 每例使用独立模块，立即还原 pytest 和其他测试使用的源码读取函数。
    path = Path(__file__).resolve().parents[1] / "qmt_native/inqmt/qn_runtime.py"
    spec = importlib.util.spec_from_file_location("test_qn_runtime", path)
    module = importlib.util.module_from_spec(spec)
    with patch.object(linecache, "updatecache", linecache.updatecache):
        spec.loader.exec_module(module)
    return module


@pytest.fixture
def ledger(runtime, monkeypatch, tmp_path):
    for module in (execution_event_store, trade_intent_store):
        monkeypatch.setattr(module, "sqlite3", runtime.qn_sqlite3)
    path = tmp_path / "execution_events.sqlite3"
    execution_event_store.ExecutionEventStore(path)
    store = trade_intent_store.TradeIntentStore(path)
    db = runtime.QN_SQLITE_DATABASES[runtime._qn_sqlite_path(path, False)]
    monkeypatch.setattr(db, "persist", Mock(wraps=db.persist))
    try:
        yield store, db
    finally:
        db.real.close()
        assert not path.exists()


def test_connection_settings_apply_without_exporting_or_losing_pending_writes(ledger, runtime):
    store, db = ledger
    assert db.real.total_changes > 0
    db.real.execute("PRAGMA foreign_keys=OFF")
    db.real.execute("PRAGMA busy_timeout=5")
    with closing(store._connect()) as conn:
        db.persist.assert_not_called()
        assert db.real.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.real.execute("PRAGMA busy_timeout").fetchone()[0] == 10000
        before = runtime.QN_VFS.read(db.path)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO schema_meta VALUES ('test_pending', '1')")
        conn.cursor().execute("PRAGMA busy_timeout=10000")
        assert db.dirty
        db.persist.assert_not_called()
        conn.rollback()
        db.persist.assert_called_once()
        assert runtime.QN_VFS.read(db.path) == before
        # 其他 PRAGMA 不扩大豁免范围，已标记的待保存状态也不能清掉。
        db.persist.reset_mock()
        conn.execute("PRAGMA user_version=1")
        db.persist.assert_called_once()
        db.dirty = True
        conn.execute("PRAGMA foreign_keys=ON")
        assert db.persist.call_count == 2


@pytest.mark.parametrize("case", ["accepted", "timeout", "red"])
def test_submit_persists_each_transition_once_and_never_resends(ledger, runtime, monkeypatch, case):
    store, db = ledger
    req = OrderRequest("688001.SH", "688001.SH", "BUY", 200, "FIXED_PRICE", 10.0,
                       strategy_leg="L", signal_date="20261221", business_date="20261222",
                       source_key="test-pov")
    receipt = candidate_risk.encode(dict(
        version=candidate_risk.VERSION, signal=req.signal_date, buy=req.business_date,
        checked="20261222091000", stage="PREOPEN", covered={req.ts_code: ["L"]},
        red={req.ts_code: ["模拟红色风险"]} if case == "red" else {},
    ))
    monkeypatch.setattr(candidate_risk, "_read", lambda: receipt)
    monkeypatch.setattr(candidate_risk, "_stamp", lambda: "20261222093000")
    now = dt.datetime(2026, 12, 22, 9, 30, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    service = IntentBrokerExecutionService(
        intent_store=store, account_fingerprint_provider=lambda: "simulation",
        business_date_provider=lambda: req.business_date,
        now_provider=lambda: now,
    )

    def restored_status():
        with closing(runtime._QnDatabase(db.path).real) as restored:
            return restored.execute("SELECT status FROM trade_intents").fetchone()[0]

    def place(order):
        assert db.persist.call_count == 4
        assert restored_status() == "SUBMITTING"
        if case == "timeout":
            raise TimeoutError("模拟券商未返回")
        return OrderResult(order.ts_code, order.broker_code, order.side, order.quantity, True, "mock")

    broker = Mock(spec=["place_order"])
    broker.place_order.side_effect = place

    def submit():
        # 只测单次提交；超时后的后台核对由执行服务恢复测试覆盖。
        return service._submit_one(lambda: broker, req, send_until=now + dt.timedelta(minutes=4))

    try:
        if case == "timeout":
            with pytest.raises(SubmitResultUnknown):
                submit()
        else:
            assert submit().accepted == (case == "accepted")
        assert db.persist.call_count == (4 if case == "red" else 5)
        assert restored_status() == {"accepted": "SUBMITTED", "timeout": "RECOVERY_REQUIRED",
                                     "red": "REJECTED"}[case]
        before = runtime.QN_VFS.read(db.path)
        if case == "timeout":
            with pytest.raises(RuntimeError, match="禁止重发"):
                submit()
        else:
            assert submit().accepted == (case == "accepted")
        assert broker.place_order.call_count == (0 if case == "red" else 1)
        assert runtime.QN_VFS.read(db.path) == before
    finally:
        service.shutdown()
