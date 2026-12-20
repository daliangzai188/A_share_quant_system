"""唯一串行券商执行通道。

所有QMT查询、下单、撤单和成交确认都通过同一个工作线程FIFO执行。调用方可以保留
同步函数写法，但不再直接持有或并发调用原始QMT adapter。
"""
from __future__ import annotations

import itertools
import queue
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from qmt_inner.protocol import SUBMIT_EXPIRED_MESSAGE, link_down_status
from src.market_rules import order_submit_deadline

from src.config_check import new_entry_block_reason
from src.portfolio_ace_m import ALL_LEGS, REMARK_LEG_MATCH_ORDER, fund_family
from src.broker_adapter import (
    AccountSnapshot,
    BrokerAdapter,
    OrderFill,
    OrderRequest,
    OrderResult,
    PositionSnapshot,
    QuoteSnapshot,
)
from src.trade_intent_store import (
    ERROR_NOT_DELIVERED,
    RECOVERABLE_STATUSES,
    STATUS_CANCELLED,
    STATUS_CANCEL_REQUESTED,
    STATUS_FAILED,
    STATUS_FILLED,
    STATUS_PARTIALLY_FILLED,
    STATUS_PLANNED,
    STATUS_PREPARED,
    STATUS_RECOVERY_REQUIRED,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_SUBMITTING,
    STATUS_VALIDATED,
    TERMINAL_STATUSES,
    TradeIntentSpec,
    TradeIntentStore,
    build_idempotency_key,
)
from src.strategy_identity import normalize_strategy_leg


AdapterProvider = Callable[[], BrokerAdapter]

_submit_retry_hook = threading.local()


def run_order_job(job: Callable[[], None], on_retry: Callable[[], None]) -> None:
    """在交易任务线程中标记首笔已应答或转入核实，以便调度其它资金族。"""
    old = getattr(_submit_retry_hook, "callback", None)
    _submit_retry_hook.callback = on_retry
    try:
        job()
    finally:
        _submit_retry_hook.callback = old


def release_next_order_job() -> None:
    callback = getattr(_submit_retry_hook, "callback", None)
    if callback is not None:
        callback()


@dataclass
class BrokerCommand:
    sequence: int
    operation: str
    adapter_provider: AdapterProvider | None
    function: Callable[..., Any] | None
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    future: Future[Any] = field(default_factory=Future)
    enqueued_at: float = field(default_factory=time.monotonic)


class BrokerExecutionService:
    """进程内唯一FIFO执行器；原始adapter只能在工作线程中被调用。"""

    def __init__(
        self,
        *,
        name: str = "qmt-execution",
        default_timeout: float = 120.0,
        max_queue_size: int = 0,
        timeout_callback: Callable[[str, int], None] | None = None,
    ) -> None:
        self.name = str(name or "qmt-execution")
        self.default_timeout = max(float(default_timeout), 0.1)
        self._queue: queue.Queue[BrokerCommand | object] = queue.Queue(
            maxsize=max(int(max_queue_size or 0), 0)
        )
        self._sequence = itertools.count(1)
        self._lifecycle_lock = threading.RLock()
        self._worker: threading.Thread | None = None
        self._stop_token = object()
        self._stopping = False
        self._poisoned = False
        self._poison_reason = ""
        self._poison_sequence = 0
        self._timeout_callback = timeout_callback
        self._worker_ident: int | None = None
        self._metrics_lock = threading.Lock()
        self._submitted = 0
        self._completed = 0
        self._failed = 0
        self._active_operation = ""
        self._last_sequence = 0

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._worker is not None and self._worker.is_alive():
                return
            if self._stopping:
                raise RuntimeError("券商执行服务已停止，不能重新接收命令")
            self._worker = threading.Thread(
                target=self._run,
                daemon=True,
                name=self.name,
            )
            self._worker.start()

    def _run(self) -> None:
        self._worker_ident = threading.get_ident()
        while True:
            command = self._queue.get()
            try:
                if command is self._stop_token:
                    return
                if not isinstance(command, BrokerCommand):
                    continue
                with self._lifecycle_lock:
                    poisoned_after_earlier_command = (
                        self._poisoned and command.sequence > self._poison_sequence
                    )
                    poison_reason = self._poison_reason
                if poisoned_after_earlier_command:
                    command.future.set_exception(
                        RuntimeError(
                            "券商执行服务已因前一条超时命令中毒，"
                            f"拒绝继续访问QMT:{poison_reason}"
                        )
                    )
                    continue
                with self._metrics_lock:
                    self._active_operation = command.operation
                    self._last_sequence = command.sequence
                try:
                    if command.function is not None:
                        result = command.function(*command.args, **command.kwargs)
                    else:
                        if command.adapter_provider is None:
                            raise RuntimeError("券商命令缺少adapter_provider")
                        adapter = command.adapter_provider()
                        method = getattr(adapter, command.operation)
                        result = method(*command.args, **command.kwargs)
                except BaseException as exc:  # Future负责把原异常送回调用线程
                    with self._metrics_lock:
                        self._failed += 1
                    command.future.set_exception(exc)
                else:
                    with self._metrics_lock:
                        self._completed += 1
                    command.future.set_result(result)
                finally:
                    with self._metrics_lock:
                        self._active_operation = ""
            finally:
                self._queue.task_done()

    def _submit(
        self,
        *,
        operation: str,
        adapter_provider: AdapterProvider | None,
        function: Callable[..., Any] | None,
        args: tuple[Any, ...],
        kwargs: Mapping[str, Any],
        timeout: float | None,
    ) -> Any:
        # 工作线程内的重入调用直接执行，避免adapter内部辅助函数再次走代理时死锁。
        if self._worker_ident is not None and threading.get_ident() == self._worker_ident:
            if function is not None:
                return function(*args, **dict(kwargs))
            if adapter_provider is None:
                raise RuntimeError("券商命令缺少adapter_provider")
            return getattr(adapter_provider(), operation)(*args, **dict(kwargs))

        self.start()
        with self._lifecycle_lock:
            if self._stopping:
                raise RuntimeError("券商执行服务正在停止，拒绝新命令")
            if self._poisoned:
                raise RuntimeError(
                    "券商执行服务已因未知结果超时中毒，"
                    f"必须重启进程后恢复:{self._poison_reason}"
                )
            command = BrokerCommand(
                sequence=next(self._sequence),
                operation=str(operation),
                adapter_provider=adapter_provider,
                function=function,
                args=args,
                kwargs=dict(kwargs),
            )
            self._queue.put(command)
            with self._metrics_lock:
                self._submitted += 1

        wait_timeout = self.default_timeout if timeout is None else max(float(timeout), 0.01)
        # 必须用 future.result(timeout) 等：QMT 原生版把 Future 换成只计 QMT 能运行时间的版本，
        # 平台冻结（10-28、10-30 回调线程卡住 50~60 秒）不算进超时，否则一次冻结就会误判通道卡死、
        # 重启进程（回归 test_freeze 守这一条；2026-12-03 改成 concurrent.futures.wait 时绕开了它）。
        # 超时后命令已经做完的（命令自己抛的 TimeoutError，如QMT桥没回应——Python 3.11 起
        # concurrent.futures.TimeoutError 就是内置 TimeoutError，会在这里被接住；或刚好在超时那一刻做完），
        # 按命令的真实结果交给调用方，不能当成“工作线程卡住”去封锁通道。
        try:
            return command.future.result(timeout=wait_timeout)
        except FutureTimeoutError as exc:
            if command.future.done():
                return command.future.result()
            # 命令可能已经在QMT内部执行，绝不能把超时解释为“肯定未提交”。调用方必须
            # 让对应交易意图进入RECOVERY_REQUIRED，再查券商真实委托。
            reason = (
                f"sequence={command.sequence} operation={command.operation} "
                f"timeout={wait_timeout:.1f}s"
            )
            callback: Callable[[str, int], None] | None = None
            with self._lifecycle_lock:
                if not self._poisoned:
                    self._poisoned = True
                    self._poison_reason = reason
                    self._poison_sequence = command.sequence
                    callback = self._timeout_callback
            if callback is not None:
                try:
                    callback(reason, command.sequence)
                except BaseException:
                    # 超时回调只负责触发进程级恢复，其自身失败
                    # 不能改写原始命令“结果未知”的事实。
                    pass
            raise TimeoutError(
                f"券商执行命令超时:{reason};"
                "结果未知，执行通道已封锁，禁止盲目重发"
            ) from exc

    def call(
        self,
        adapter_provider: AdapterProvider,
        operation: str,
        *args: Any,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._submit(
            operation=operation,
            adapter_provider=adapter_provider,
            function=None,
            args=args,
            kwargs=kwargs,
            timeout=timeout,
        )

    def call_function(
        self,
        function: Callable[..., Any],
        *args: Any,
        operation: str = "callable",
        timeout: float | None = None,
        **kwargs: Any,
    ) -> Any:
        return self._submit(
            operation=operation,
            adapter_provider=None,
            function=function,
            args=args,
            kwargs=kwargs,
            timeout=timeout,
        )

    def proxy(self, adapter_provider: AdapterProvider) -> "SerializedBrokerProxy":
        return SerializedBrokerProxy(self, adapter_provider)

    def metrics(self) -> dict[str, Any]:
        with self._metrics_lock:
            return {
                "name": self.name,
                "worker_alive": bool(self._worker and self._worker.is_alive()),
                "submitted": self._submitted,
                "completed": self._completed,
                "failed": self._failed,
                "queue_depth": self._queue.qsize(),
                "active_operation": self._active_operation,
                "last_sequence": self._last_sequence,
                "poisoned": self._poisoned,
                "poison_reason": self._poison_reason,
                "poison_sequence": self._poison_sequence,
            }

    def shutdown(self, *, wait: bool = True, timeout: float = 10.0) -> None:
        with self._lifecycle_lock:
            if self._stopping:
                worker = self._worker
            else:
                self._stopping = True
                worker = self._worker
                if worker is not None and worker.is_alive():
                    self._queue.put(self._stop_token)
        if wait and worker is not None and worker.is_alive():
            worker.join(timeout=max(float(timeout), 0.0))


class SerializedBrokerProxy(BrokerAdapter):
    """BrokerAdapter兼容代理；每个公开动作都进入同一执行服务。"""

    def __init__(self, service: BrokerExecutionService, adapter_provider: AdapterProvider):
        self._service = service
        self._adapter_provider = adapter_provider

    @property
    def execution_service(self) -> BrokerExecutionService:
        return self._service

    def connect(self) -> None:
        self._service.call(self._adapter_provider, "connect")

    def disconnect(self) -> None:
        self._service.call(self._adapter_provider, "disconnect")

    def query_account(self) -> AccountSnapshot:
        return self._service.call(self._adapter_provider, "query_account")

    def query_positions(self) -> list[PositionSnapshot]:
        return self._service.call(self._adapter_provider, "query_positions")

    def query_orders(self) -> list[dict[str, Any]]:
        return self._service.call(self._adapter_provider, "query_orders")

    def query_trades(self) -> list[dict[str, Any]]:
        return self._service.call(self._adapter_provider, "query_trades")

    def get_full_tick(self, ts_codes: list[str]) -> dict[str, QuoteSnapshot]:
        return self._service.call(self._adapter_provider, "get_full_tick", ts_codes)

    def get_minute_bars(
        self,
        ts_codes: list[str],
        *,
        start_time: str,
        end_time: str,
    ) -> dict[str, list[dict[str, Any]]]:
        return self._service.call(
            self._adapter_provider,
            "get_minute_bars",
            ts_codes,
            start_time=start_time,
            end_time=end_time,
        )

    def place_order(self, request: OrderRequest) -> OrderResult:
        return self._service.call(self._adapter_provider, "place_order", request)

    def cancel_order(self, order_id: str) -> bool:
        return self._service.call(self._adapter_provider, "cancel_order", order_id)

    def get_order_fill(self, order_id: str) -> OrderFill:
        return self._service.call(self._adapter_provider, "get_order_fill", order_id)

    def get_serialized_attribute(self, name: str, default: Any = None) -> Any:
        def read_attribute() -> Any:
            return getattr(self._adapter_provider(), name, default)

        return self._service.call_function(
            read_attribute,
            operation=f"getattr:{name}",
        )


def _infer_strategy_leg(request: OrderRequest) -> str:
    declared = normalize_strategy_leg(request.strategy_leg)
    if declared:
        return declared
    text = f"{request.strategy_name}|{request.remark}".upper()
    for leg in REMARK_LEG_MATCH_ORDER:
        markers = (f"STRATEGY_{leg}", f"A_SYSTEM_{leg}", f"{leg}策略", f"|{leg}|")
        if any(marker in text for marker in markers):
            return leg
    # ABC公共执行路径必须由调用方声明实际腿；UNKNOWN会被统一执行器拒绝。
    return ""


class SubmitResultUnknown(RuntimeError):
    """一笔委托发出后没拿到明确结果（超时、没回应、桥报错）：意图已记为 RECOVERY_REQUIRED，
    由下单入口先到券商当日委托里核实，再决定重试还是放弃（2026-12-03 起不再封锁通道、不重启）。"""

    def __init__(self, intent_id: str, cause: BaseException):
        super().__init__(f"券商提交结果未知:intent={intent_id} {type(cause).__name__}:{cause}")
        self.intent_id = intent_id
        self.cause = cause


# 下单失败重试规则（2026-12-03，用户定的）：
# 1. 只有券商交易服务器在线才发单（QMT 里的引擎发单前看账户状态，掉线就退回“没发出去”）；
#    掉线或请求没发出去时，在有效时间内等恢复再发，这种退回不算尝试次数。
# 2. 发出去没回应（约8~10秒）：先到券商当日委托里核实。查到就按真实委托记账；券商在线、连续两次
#    都查不到，就认定没送达、这一笔取消，换一笔新的再发；同一笔委托最多真正发出3次。
# 3. 每次重发前看有效时间（src/market_rules.order_submit_deadline：09:20竞价预挂到09:24:50，
#    连续竞价按各自提交截止时间），过了就算还有次数也取消；3次都不行或过了时间，这笔今天取消并推送。
# 4. 发单失败不再封锁执行通道、不再重启程序；核实不了的（一直掉线）留给后台每30秒继续核实。
SUBMIT_MAX_SENDS = 3
SUBMIT_MAX_LINK_RETRIES = 20          # 掉线退回不算次数，防止反复掉线时无限循环
SUBMIT_MAX_HOLD_SECONDS = 300.0       # 一笔委托连等待带核实最多占用调用方5分钟
SUBMIT_LINK_POLL_SECONDS = 2.0
RESOLVE_FIRST_WAIT_SECONDS = 1.0      # 让已过期的请求先在引擎里作废，再查委托
RESOLVE_POLL_SECONDS = 1.5
RESOLVE_ONLINE_CONFIRMATIONS = 2      # 连续两次查到券商在线、当日委托里没有这笔，才认定没送达
RESOLVE_MIN_SECONDS = 15.0
RETRY_SOURCE_SUFFIX = "#R"
ERROR_LINK_DOWN = "BROKER_LINK_DOWN"
ERROR_REQUEST_NOT_SENT = "REQUEST_NOT_SENT"
ERROR_SUBMIT_DEADLINE_EXPIRED = "SUBMIT_DEADLINE_EXPIRED"
ERROR_LATE_FILL_EXISTS = "LATE_FILL_EXISTS"
LINK_RETRY_ERROR_CODES = frozenset({ERROR_LINK_DOWN, ERROR_REQUEST_NOT_SENT})
RETRYABLE_ERROR_CODES = LINK_RETRY_ERROR_CODES | {ERROR_NOT_DELIVERED}
LINK_DOWN_MESSAGE_MARK = "券商交易服务器掉线"
_BEIJING = timezone(timedelta(hours=8))


def _beijing_now() -> datetime:
    return datetime.now(_BEIJING)


def account_link_online(account: Any) -> bool:
    """下单前后判断券商交易服务器在线：账户原始行里没有“登录失败、初始化、断开、未连接、未登录”。
    没有原始行（模拟券商、测试替身）时按在线，QMT 里的引擎发单前还会再看一次。"""

    raw = getattr(account, "raw", None)
    if not isinstance(raw, dict) or not raw:
        return True
    return not link_down_status(raw)


def order_belongs_to_intent(order: Mapping[str, Any], intent_id: str, tag: str) -> bool:
    """券商当日委托是不是这笔意图下的：QMT 引擎按提交记录回填的意图号，或委托备注里的提交标记。"""

    if str(order.get("execution_intent_id", "") or "") == str(intent_id):
        return True
    return bool(tag) and str(order.get("m_strRemark", "") or "") == tag


class IntentBrokerExecutionService(BrokerExecutionService):
    """在唯一串行通道内原子推进交易意图和真实QMT动作。"""

    def __init__(
        self,
        *,
        intent_store: TradeIntentStore,
        account_fingerprint_provider: Callable[[], str],
        business_date_provider: Callable[[], str],
        name: str = "qmt-intent-execution",
        default_timeout: float = 120.0,
        timeout_callback: Callable[[str, int], None] | None = None,
        recovery_required_callback: Callable[[str, int], None] | None = None,
        submit_event_callback: Callable[[str, dict[str, Any]], None] | None = None,
        now_provider: Callable[[], datetime] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        super().__init__(
            name=name,
            default_timeout=default_timeout,
            timeout_callback=timeout_callback,
        )
        self._recovery_required_callback = recovery_required_callback
        self._submit_event_callback = submit_event_callback
        self._now = now_provider or _beijing_now
        self._sleep = sleep or time.sleep
        self._resolving: set[str] = set()
        self._resolving_lock = threading.Lock()
        self._background_confirmations: dict[str, int] = {}
        self.intent_store = intent_store
        self.account_fingerprint_provider = account_fingerprint_provider
        self.business_date_provider = business_date_provider

    def proxy(self, adapter_provider: AdapterProvider) -> "IntentSerializedBrokerProxy":
        return IntentSerializedBrokerProxy(self, adapter_provider)

    def _notify_recovery_required(self, reason: str) -> None:
        # 只剩本地账本写不进去（券商已受理、事务绑定失败）和线程被强行中止这类情形走这里：
        # 本地状态已不可信，先毒化唯一执行通道，阻止进程退出前队列中的下一笔命令继续执行，
        # 再通知宿主做进程级事实恢复。下单超时、没回应不再走这里（2026-12-03，见 submit_order）。
        with self._lifecycle_lock:
            if not self._poisoned:
                self._poisoned = True
                self._poison_reason = str(reason)
                self._poison_sequence = 0
        callback = self._recovery_required_callback
        if callback is None:
            return
        try:
            callback(str(reason), 0)
        except BaseException:
            # 权威意图已经标成RECOVERY_REQUIRED；回调只负责让宿主进程
            # 立即重启恢复，回调失败不能掩盖原始券商未知结果异常。
            pass

    def _emit(self, event: str, info: dict[str, Any]) -> None:
        callback = self._submit_event_callback
        if callback is None:
            return
        try:
            callback(event, dict(info))
        except Exception:
            pass  # 可以忽略：通知失败不改变下单结果；结果和原因已写进交易意图账本

    def _intent_spec(self, request: OrderRequest) -> TradeIntentSpec:
        account_fingerprint = str(self.account_fingerprint_provider() or "").strip()
        business_date = str(request.business_date or self.business_date_provider() or "").strip()
        strategy_leg = _infer_strategy_leg(request)
        purpose = str(request.purpose or ("OPEN" if request.side.upper() == "BUY" else "CLOSE")).upper()
        source_key = str(request.source_key or "").strip()
        if not strategy_leg:
            raise RuntimeError(
                f"统一交易意图缺少strategy_leg:{request.ts_code} {request.remark}"
            )
        # 旧计划、旧缓存和委托备注只能用于对账及退出，不能恢复已退役策略的开仓权。
        if request.side.strip().upper() == "BUY":
            # 旧接力请求会把接收资金的 A/C/E（E 2026-12-18删除）填在 strategy_leg，须同时核对来源。
            retired = str(request.strategy_name or "").strip().upper() in {"STRATEGY_D", "A_SYSTEM_D_RELAY_PAIR"}
            retired = retired or any(
                str(value or "").strip().upper().startswith(("D_FIRST_BOARD", "D接力买-"))
                for value in (source_key, request.remark)
            )
            if strategy_leg not in ALL_LEGS or retired:
                raise RuntimeError(f"非在用策略，拒绝新买入:{strategy_leg} {request.ts_code}")
        if not source_key:
            raise RuntimeError(
                f"统一交易意图缺少source_key:{request.ts_code} {request.remark}"
            )
        key = build_idempotency_key(
            account_fingerprint=account_fingerprint,
            business_date=business_date,
            strategy_leg=strategy_leg,
            side=request.side,
            ts_code=request.ts_code,
            purpose=purpose,
            source_key=source_key,
        )
        return TradeIntentSpec(
            idempotency_key=key,
            account_fingerprint=account_fingerprint,
            strategy_leg=strategy_leg,
            side=request.side,
            ts_code=request.ts_code,
            business_date=business_date,
            signal_date=request.signal_date,
            planned_exit_date=request.planned_exit_date,
            purpose=purpose,
            source_key=source_key,
            target_qty=request.quantity,
            target_amount=max(float(request.quantity or 0) * float(request.price or 0), 0.0),
            price_type=request.price_type,
            limit_price=request.price,
            metadata={
                "broker_code": request.broker_code,
                "strategy_name": request.strategy_name,
                "remark": request.remark,
                **dict(request.metadata or {}),
            },
        )

    # ------------------------------------------------------------------
    # 下单入口：发单、核实、重试、放弃（2026-12-03）
    # ------------------------------------------------------------------

    @staticmethod
    def _attempt_request(request: OrderRequest, attempt_no: int) -> OrderRequest:
        """第n笔（n≥2）换一个来源键，新建一笔交易意图；QMT 里的提交标记随意图号变，不会被当成同一笔。"""

        if attempt_no <= 1:
            return request
        return replace(request, source_key=f"{request.source_key}{RETRY_SOURCE_SUFFIX}{attempt_no}")

    def _attempt_chain(self, request: OrderRequest) -> list[tuple[OrderRequest, dict[str, Any]]]:
        """同一笔委托已经建过的意图（第1笔、#R2、#R3…），按先后。"""

        chain: list[tuple[OrderRequest, dict[str, Any]]] = []
        attempt_no = 1
        while attempt_no <= SUBMIT_MAX_SENDS + SUBMIT_MAX_LINK_RETRIES + 1:
            attempt = self._attempt_request(request, attempt_no)
            row = self.intent_store.get_by_idempotency_key(self._intent_spec(attempt).idempotency_key)
            if row is None:
                break
            chain.append((attempt, row))
            attempt_no += 1
        return chain

    def _caller_deadline(self, request: OrderRequest, now: datetime) -> datetime | None:
        """调用方给的最晚提交时间（HH:MM:SS，北京时间当天）；没给返回 None。"""
        caller = str(getattr(request, "submit_deadline", "") or "").strip()
        if not caller:
            return None
        try:
            cap = datetime.strptime(caller, "%H:%M:%S").time()
        except ValueError:
            raise ValueError(f"submit_deadline格式应为HH:MM:SS：{caller!r}") from None
        return now.replace(hour=cap.hour, minute=cap.minute, second=cap.second, microsecond=0)

    def _submit_deadline(self, request: OrderRequest) -> datetime | None:
        now = self._now()
        deadline = order_submit_deadline(now)
        cap = self._caller_deadline(request, now)
        if deadline is None or cap is None:
            return deadline
        return min(deadline, cap)

    def submit_order(
        self,
        adapter_provider: AdapterProvider,
        request: OrderRequest,
        *,
        timeout: float | None = None,
    ) -> OrderResult:
        deadline = self._submit_deadline(request)  # 这笔委托的有效截止时间，开始时定下，整个重试过程不变
        hold_until = self._now() + timedelta(seconds=SUBMIT_MAX_HOLD_SECONDS)
        send_until = min(deadline, hold_until) if deadline is not None else None
        chain = self._attempt_chain(request)
        sends = sum(1 for _, row in chain if str(row.get("error_code", "")) == ERROR_NOT_DELIVERED)
        link_retries = sum(1 for _, row in chain if str(row.get("error_code", "")) in LINK_RETRY_ERROR_CODES)
        if chain:
            last_request, last_row = chain[-1]
            retryable = (
                str(last_row.get("status", "")) in {STATUS_REJECTED, STATUS_CANCELLED}
                and str(last_row.get("error_code", "")) in RETRYABLE_ERROR_CODES
                and not dict(last_row.get("metadata") or {}).get("submit_gave_up")
            )
            if not retryable:
                # 已受理、已成、结果未知、业务拒单、今天已放弃：按原来的幂等规则返回，不再发
                return self._submit_one(adapter_provider, last_request, send_until=send_until, timeout=timeout)
        if send_until is None or self._now() >= send_until:
            return self._deadline_rejection(request)
        attempt_no = len(chain) + 1
        while True:
            attempt = self._attempt_request(request, attempt_no)
            attempt_no += 1
            try:
                result = self._submit_one(adapter_provider, attempt, send_until=send_until, timeout=timeout)
            except SubmitResultUnknown as unknown:
                # 核实到这笔委托的有效截止时间（至少15秒、最多占用调用方5分钟）：截止前券商恢复在线、
                # 确认没送达，还来得及重发；过了截止时间仍核实不了，交给后台
                now = self._now()
                limit = min(hold_until, max(deadline or now, now + timedelta(seconds=RESOLVE_MIN_SECONDS)))
                state, found = self._resolve_unknown(adapter_provider, attempt, unknown.intent_id, until=limit)
                if found is not None:
                    if found.accepted and attempt_no > 2:
                        self._emit("sent_after_retry", self._event_info(request, found.intent_id, sends + 1, "", deadline))
                    return found
                row = self.intent_store.get_intent(unknown.intent_id) or {}
                if state != ERROR_NOT_DELIVERED:
                    return self._give_up(request, row, sends + 1, "发出后没有回应，券商一直核实不了（多半掉线），"
                                         "后台每30秒继续核实；核实前同策略不再买入", unknown=True, deadline=deadline)
                sends += 1
                why = "发出后没有回应，核实券商没收到"
            else:
                if result.accepted:
                    if attempt_no > 2:
                        self._emit("sent_after_retry", self._event_info(request, result.intent_id, sends + 1, "", deadline))
                    return result
                row = self.intent_store.get_intent(result.intent_id) if result.intent_id else None
                if row is None or str(row.get("error_code", "")) not in LINK_RETRY_ERROR_CODES:
                    return result  # 业务拒单（资金、T+1、时段、废单、同策略已有买单）：不重试，和原来一样
                link_retries += 1
                why = str(result.message or "券商交易服务器掉线，本单未发出")
            if sends >= SUBMIT_MAX_SENDS:
                return self._give_up(request, row, sends, f"尝试{sends}次未成功（{why}）", deadline=deadline)
            if self._now() >= send_until:
                return self._give_up(request, row, sends, f"已过这笔委托的有效时间（{why}）", deadline=deadline)
            if link_retries > SUBMIT_MAX_LINK_RETRIES:
                return self._give_up(request, row, sends, f"券商连接反复中断（{why}）", deadline=deadline)
            release_next_order_job()
            if not self._wait_until_online(adapter_provider, until=send_until):
                return self._give_up(request, row, sends, f"券商交易服务器到有效时间截止仍未恢复（{why}）", deadline=deadline)

    @staticmethod
    def _event_info(request: OrderRequest, intent_id: str, sends: int, reason: str,
                    deadline: datetime | None) -> dict[str, Any]:
        return {
            "intent_id": str(intent_id or ""),
            "strategy_leg": _infer_strategy_leg(request),
            "ts_code": request.ts_code,
            "name": str(dict(request.metadata or {}).get("name", "") or ""),
            "side": str(request.side).upper(),
            "purpose": str(request.purpose or ""),
            "channel": str(dict(request.metadata or {}).get("execution_channel", "") or request.remark or ""),
            "quantity": int(request.quantity or 0),
            "price": float(request.price or 0.0),
            "sends": int(sends),
            "reason": reason,
            "deadline": deadline.strftime("%H:%M:%S") if deadline is not None else "",
            "source_key": str(request.source_key or ""),
        }

    def _give_up(self, request: OrderRequest, row: Mapping[str, Any] | None, sends: int, reason: str,
                 *, deadline: datetime | None, unknown: bool = False) -> OrderResult:
        """这笔委托今天取消：在最后一笔意图上记下原因（以后同一来源键再调用也不会再发），推送通知。"""

        intent_id = str((row or {}).get("intent_id", "") or "")
        if intent_id:
            current = self.intent_store.get_intent(intent_id) or {}
            status = str(current.get("status", ""))
            try:
                self.intent_store.transition_intent(
                    intent_id, status, expected_statuses={status},
                    reason="下单入口今日放弃这笔委托：" + reason,
                    metadata_patch={"submit_gave_up": reason, "caller_gave_up": True},
                )
            except Exception:
                pass  # 可以忽略：只是补记放弃原因；状态未变，同一来源键再调用按状态处理，不会重复下单
        self._emit("unknown" if unknown else "gave_up", self._event_info(request, intent_id, sends, reason, deadline))
        return OrderResult(
            ts_code=request.ts_code,
            broker_code=request.broker_code,
            side=request.side,
            quantity=request.quantity,
            accepted=False,
            message=("SUBMIT_RESULT_UNKNOWN: " if unknown else "SUBMIT_GAVE_UP: ") + reason,
            intent_id=intent_id,
        )

    def _probe(self, adapter_provider: AdapterProvider) -> tuple[bool, list[dict[str, Any]] | None]:
        """查一次账户状态和当日委托；任何一项查不到都按“不在线、委托未知”。"""

        try:
            account = self.call(adapter_provider, "query_account")
        except Exception:
            return False, None
        online = account_link_online(account)
        try:
            orders = self.call(adapter_provider, "query_orders")
        except Exception:
            return False, None
        if not isinstance(orders, (list, tuple)) or not all(isinstance(item, Mapping) for item in orders):
            return False, None
        return online, [dict(item) for item in orders]

    def _wait_until_online(self, adapter_provider: AdapterProvider, *, until: datetime) -> bool:
        while self._now() < until:
            try:
                if account_link_online(self.call(adapter_provider, "query_account")):
                    return self._now() < until
            except Exception:
                pass  # 可以忽略：查不到账户按“还没恢复”，到截止时间由调用方放弃并推送
            remaining = (until - self._now()).total_seconds()
            if remaining > 0:
                self._sleep(min(SUBMIT_LINK_POLL_SECONDS, remaining))
        return False

    def _order_tag(self, adapter_provider: AdapterProvider, intent_id: str) -> str:
        def compute() -> str:
            method = getattr(adapter_provider(), "order_tag", None)
            return str(method(intent_id) or "") if callable(method) else ""

        try:
            return str(self.call_function(compute, operation="order_tag") or "")
        except Exception:
            return ""

    def _apply_found_order(self, intent_id: str, order: Mapping[str, Any]) -> dict[str, Any]:
        from src.trade_recovery import TradeRecoveryCoordinator, normalize_broker_orders

        normalized = normalize_broker_orders([order])
        intent = self.intent_store.get_intent(intent_id) or {}
        if not normalized:
            raise RuntimeError(f"券商委托无法归一化:{intent_id}")
        return TradeRecoveryCoordinator(self.intent_store)._apply_order_truth(intent, normalized[0], None)

    def _resolve_unknown(
        self,
        adapter_provider: AdapterProvider,
        request: OrderRequest,
        intent_id: str,
        *,
        until: datetime,
    ) -> tuple[str, OrderResult | None]:
        """核实一笔结果未知的委托：查到→按真实委托返回；在线两次都查不到→认定没送达（CANCELLED）；
        到时间还核实不了→留 RECOVERY_REQUIRED 给后台。"""

        with self._resolving_lock:
            self._resolving.add(intent_id)
        try:
            release_next_order_job()
            tag = self._order_tag(adapter_provider, intent_id)
            self._sleep(RESOLVE_FIRST_WAIT_SECONDS)
            confirmations = 0
            while True:
                online, orders = self._probe(adapter_provider)
                if orders is not None:
                    matches = [item for item in orders if order_belongs_to_intent(item, intent_id, tag)]
                    if len(matches) > 1:
                        return "AMBIGUOUS", None
                    if matches:
                        row = self._apply_found_order(intent_id, matches[0])
                        return "FOUND", self._result_from_row(request, row)
                    confirmations = confirmations + 1 if online else 0
                    if confirmations >= RESOLVE_ONLINE_CONFIRMATIONS:
                        self.intent_store.transition_intent(
                            intent_id, STATUS_CANCELLED, expected_statuses={STATUS_RECOVERY_REQUIRED},
                            reason="提交后没有回应；券商在线，连续两次查当日委托都没有这笔，认定没送达",
                            error_code=ERROR_NOT_DELIVERED,
                        )
                        return ERROR_NOT_DELIVERED, None
                else:
                    confirmations = 0
                if self._now() >= until:
                    return "UNRESOLVED", None
                self._sleep(RESOLVE_POLL_SECONDS)
        finally:
            with self._resolving_lock:
                self._resolving.discard(intent_id)

    @staticmethod
    def _result_from_row(request: OrderRequest, row: Mapping[str, Any]) -> OrderResult:
        status = str(row.get("status", ""))
        order_id = str(row.get("broker_order_id", "") or "")
        rejected = status == STATUS_REJECTED or not order_id
        return OrderResult(
            ts_code=request.ts_code,
            broker_code=request.broker_code,
            side=request.side,
            quantity=request.quantity,
            accepted=not rejected,
            order_id=order_id,
            message="BROKER_REJECTED" if rejected else "BROKER_ACKNOWLEDGED_AFTER_CHECK",
            intent_id=str(row.get("intent_id", "") or ""),
        )

    def _deadline_rejection(self, request: OrderRequest, intent_id: str = "", status: str = "") -> OrderResult:
        if intent_id:
            self.intent_store.transition_intent(
                intent_id, STATUS_REJECTED, expected_statuses={status},
                reason=SUBMIT_EXPIRED_MESSAGE, error_code=ERROR_SUBMIT_DEADLINE_EXPIRED,
            )
        return OrderResult(
            ts_code=request.ts_code, broker_code=request.broker_code, side=request.side,
            quantity=request.quantity, accepted=False, order_id="", message=SUBMIT_EXPIRED_MESSAGE, intent_id=intent_id,
        )

    def _submit_one(
        self,
        adapter_provider: AdapterProvider,
        request: OrderRequest,
        *,
        send_until: datetime | None,
        timeout: float | None = None,
    ) -> OrderResult:
        spec = self._intent_spec(request)
        row = self.intent_store.create_intent(spec)
        intent_id = str(row["intent_id"])
        status = str(row["status"])
        if status in {STATUS_SUBMITTED, STATUS_PARTIALLY_FILLED, STATUS_CANCEL_REQUESTED}:
            order_id = str(row.get("broker_order_id", "") or "")
            if not order_id:
                raise RuntimeError(f"活跃交易意图缺少券商单号:{intent_id}")
            return OrderResult(
                ts_code=request.ts_code,
                broker_code=request.broker_code,
                side=request.side,
                quantity=request.quantity,
                accepted=True,
                order_id=order_id,
                message="ORDER_ALREADY_SUBMITTED_IDEMPOTENT",
                intent_id=intent_id,
            )
        if status == STATUS_FILLED:
            return OrderResult(
                ts_code=request.ts_code,
                broker_code=request.broker_code,
                side=request.side,
                quantity=request.quantity,
                accepted=True,
                order_id=str(row.get("broker_order_id", "") or ""),
                message="ORDER_ALREADY_FILLED_IDEMPOTENT",
                intent_id=intent_id,
            )
        if status in {STATUS_SUBMITTING, STATUS_RECOVERY_REQUIRED}:
            raise RuntimeError(
                f"交易意图结果未知，必须先按券商真实状态恢复，禁止重发:{intent_id}"
            )
        if status in TERMINAL_STATUSES:
            return OrderResult(
                ts_code=request.ts_code,
                broker_code=request.broker_code,
                side=request.side,
                quantity=request.quantity,
                accepted=False,
                order_id=str(row.get("broker_order_id", "") or ""),
                message=f"INTENT_TERMINAL_{status}",
                intent_id=intent_id,
            )

        if send_until is None or self._now() >= send_until:
            return self._deadline_rejection(request, intent_id, status)
        if status == STATUS_PLANNED:
            row = self.intent_store.transition_intent(
                intent_id, STATUS_VALIDATED, expected_statuses={STATUS_PLANNED}, reason="统一执行校验通过"
            )
            status = str(row["status"])
        if status == STATUS_VALIDATED:
            row = self.intent_store.transition_intent(
                intent_id, STATUS_PREPARED, expected_statuses={STATUS_VALIDATED}, reason="券商提交前事务落盘"
            )
            status = str(row["status"])
        if status != STATUS_PREPARED:
            raise RuntimeError(f"交易意图不在可提交状态:{intent_id} status={status}")

        return self.call_function(
            lambda: self._execute_prepared(adapter_provider, request, spec, intent_id, send_until),
            operation=f"submit_intent:{intent_id}",
            timeout=timeout,
        )

    def _reject_for_active_buy(self, request: OrderRequest, spec: TradeIntentSpec, intent_id: str) -> OrderResult | None:
        # 同一资金族（ACE=A/C及E、D等历史仓，M，新框架再加 L）同一时间只许一笔未终态买入意图。各族资金分开、按规则各自定仓，
        # 回测里同一天各自在开盘买入（2026-11-12 ACE+M；2026-11-26 ACE+M+L），所以一族的买单不挡另一族
        # （2026-11-18：M 09:20竞价单挡住了E 09:24竞价单和09:30第一片POV）。
        conflicts = [
            conflict
            for conflict in self.intent_store.list_active_intents(
                account_fingerprint=spec.account_fingerprint,
                side="BUY",
                exclude_intent_id=intent_id,
            )
            if fund_family(conflict.get("strategy_leg", "")) == fund_family(spec.strategy_leg)
        ]
        if conflicts:
            conflict = conflicts[0]
            return self._reject_buy(
                request, intent_id, error_code="ACTIVE_BUY_INTENT_EXISTS",
                reason=("已有未终态买入意图占用统一资金通道:"
                        f"{conflict.get('strategy_leg', '')} {conflict.get('ts_code', '')} {conflict.get('status', '')}"),
                detail=f"{conflict.get('strategy_leg', '')}:{conflict.get('ts_code', '')}:{conflict.get('status', '')}",
            )
        # 同族当天这只股票有晚到并已成交的买单（当时放弃或认定没送达，后来在券商成交）：策略后面的补仓
        # 不知道这笔成交，再买会超过计划仓位。宁可少买，这只股票当天同族不再买（2026-12-03）。
        late = [
            row
            for row in self.intent_store.list_late_filled_buys(
                account_fingerprint=spec.account_fingerprint,
                business_date=spec.business_date,
                ts_code=spec.ts_code,
            )
            if fund_family(row.get("strategy_leg", "")) == fund_family(spec.strategy_leg)
        ]
        if late:
            row = late[0]
            return self._reject_buy(
                request, intent_id, error_code=ERROR_LATE_FILL_EXISTS,
                reason=(f"同族今天这只股票已有晚到成交{int(row.get('filled_qty', 0) or 0)}股"
                        f"（{row.get('strategy_leg', '')} 委托{row.get('broker_order_id', '')}），当天不再买"),
                detail=f"{row.get('strategy_leg', '')}:{row.get('ts_code', '')}:{int(row.get('filled_qty', 0) or 0)}",
            )
        return None

    def _reject_buy(self, request: OrderRequest, intent_id: str, *, error_code: str, reason: str, detail: str) -> OrderResult:
        self.intent_store.transition_intent(
            intent_id,
            STATUS_REJECTED,
            expected_statuses={STATUS_PREPARED},
            reason=reason,
            error_code=error_code,
        )
        return OrderResult(
            ts_code=request.ts_code,
            broker_code=request.broker_code,
            side=request.side,
            quantity=request.quantity,
            accepted=False,
            message=f"{error_code}:{detail}",
            intent_id=intent_id,
        )

    def _execute_prepared(
        self,
        adapter_provider: AdapterProvider,
        request: OrderRequest,
        spec: TradeIntentSpec,
        intent_id: str,
        send_until: datetime,
    ) -> OrderResult:
        """在唯一执行线程里把一笔 PREPARED 意图发给券商。"""

        if self._now() >= send_until:
            return self._deadline_rejection(request, intent_id, STATUS_PREPARED)
        if request.side.upper() == "BUY":
            # 首挂、补仓、重试和恢复都必须经过这里。只在发新买单前检查，已提交委托照常对账。
            from src.candidate_risk import candidate_reason
            reason = candidate_reason(_infer_strategy_leg(request), request.ts_code,
                                      request.signal_date, request.business_date)
            if reason:
                return self._reject_buy(request, intent_id, error_code="CANDIDATE_RISK",
                                        reason=reason, detail=reason)
            rejected = self._reject_for_active_buy(request, spec, intent_id)
            if rejected is not None:
                return rejected
        self.intent_store.transition_intent(
            intent_id,
            STATUS_SUBMITTING,
            expected_statuses={STATUS_PREPARED},
            reason="进入唯一QMT执行通道",
        )
        try:
            adapter = adapter_provider()
            if self._now() >= send_until:
                return self._deadline_rejection(request, intent_id, STATUS_SUBMITTING)
            result = adapter.place_order(replace(
                request, business_date=spec.business_date, submit_deadline=send_until.strftime("%H:%M:%S"),
                metadata={**dict(request.metadata or {}), "_execution_intent_id": intent_id},
            ))
        except Exception as exc:
            if getattr(exc, "not_sent", False):
                # 请求写出之前就失败了（桥心跳过期、桥重启、写请求失败）：引擎没收到，确定没下单
                self.intent_store.transition_intent(
                    intent_id,
                    STATUS_REJECTED,
                    expected_statuses={STATUS_SUBMITTING},
                    reason="请求没发到QMT引擎，确定没下单",
                    error_code=ERROR_REQUEST_NOT_SENT,
                    error_message=f"{type(exc).__name__}:{exc}",
                )
                return OrderResult(
                    ts_code=request.ts_code,
                    broker_code=request.broker_code,
                    side=request.side,
                    quantity=request.quantity,
                    accepted=False,
                    message=f"NOT_SUBMITTED: 请求没发到QMT引擎（{exc}）",
                    intent_id=intent_id,
                )
            # 发出去了但没拿到明确结果：记成结果未知，交给下单入口核实（不封锁通道、不重启）
            self.intent_store.transition_intent(
                intent_id,
                STATUS_RECOVERY_REQUIRED,
                expected_statuses={STATUS_SUBMITTING},
                reason="QMT提交抛异常，结果未知",
                error_code=type(exc).__name__,
                error_message=str(exc),
            )
            raise SubmitResultUnknown(intent_id, exc) from exc
        except BaseException as exc:
            # 线程被强行中止等非普通异常：维持原来的封锁通道、进程级恢复
            try:
                self.intent_store.transition_intent(
                    intent_id,
                    STATUS_RECOVERY_REQUIRED,
                    expected_statuses={STATUS_SUBMITTING},
                    reason="QMT提交被中止，结果未知",
                    error_code=type(exc).__name__,
                    error_message=str(exc),
                )
            finally:
                self._notify_recovery_required(
                    f"券商提交被中止且结果未知:intent={intent_id} {type(exc).__name__}:{exc}"
                )
            raise
        if bool(result.accepted):
            order_id = str(result.order_id or "").strip()
            if not order_id:
                self.intent_store.transition_intent(
                    intent_id,
                    STATUS_RECOVERY_REQUIRED,
                    expected_statuses={STATUS_SUBMITTING},
                    reason="QMT受理但未返回券商单号",
                    error_code="MISSING_ORDER_ID",
                )
                raise SubmitResultUnknown(intent_id, RuntimeError("QMT受理委托但未返回order_id"))
            try:
                self.intent_store.transition_intent(
                    intent_id,
                    STATUS_SUBMITTED,
                    expected_statuses={STATUS_SUBMITTING},
                    reason="QMT委托已受理",
                    broker_order_id=order_id,
                )
            except BaseException as exc:
                self._notify_recovery_required(
                    f"券商已受理但事务账本绑定失败:intent={intent_id} order={order_id} "
                    f"{type(exc).__name__}:{exc}"
                )
                raise
        else:
            message = str(result.message or "")
            if message == SUBMIT_EXPIRED_MESSAGE:
                return self._deadline_rejection(request, intent_id, STATUS_SUBMITTING)
            link_down = message.startswith("NOT_SUBMITTED") and LINK_DOWN_MESSAGE_MARK in message
            self.intent_store.transition_intent(
                intent_id,
                STATUS_REJECTED,
                expected_statuses={STATUS_SUBMITTING},
                reason="券商交易服务器掉线，引擎没下单" if link_down else "QMT明确拒单",
                error_code=ERROR_LINK_DOWN if link_down else "QMT_REJECTED",
                error_message=message,
            )
        return replace(result, intent_id=intent_id)

    # ------------------------------------------------------------------
    # 后台核实（守护进程每30秒调一次，2026-12-03）
    # ------------------------------------------------------------------

    def reconcile_unknown_intents(self, adapter_provider: AdapterProvider) -> dict[str, list[dict[str, Any]]]:
        """核实还停在 RECOVERY_REQUIRED 的意图，并盯“认定没送达”的单子有没有晚到。

        返回 resolved（查到了券商委托、已按真实状态记账）、not_delivered（券商在线、连续两轮查不到，认定没送达）、
        late（认定没送达或调用方已放弃后，又在券商出现的委托）、pending（还核实不了）。正在下单入口里核实的意图不碰。
        """

        account_fingerprint = str(self.account_fingerprint_provider() or "").strip()
        business_date = str(self.business_date_provider() or "").strip()
        report: dict[str, list[dict[str, Any]]] = {"resolved": [], "not_delivered": [], "late": [], "pending": []}
        with self._resolving_lock:
            busy = set(self._resolving)
        unknown = [
            row for row in self.intent_store.list_recoverable_intents(
                account_fingerprint=account_fingerprint, business_date_on_or_before=business_date)
            if str(row.get("status", "")) == STATUS_RECOVERY_REQUIRED and str(row["intent_id"]) not in busy
        ]
        watch = [
            row for row in self.intent_store.list_intents_with_error_code(
                account_fingerprint=account_fingerprint, business_date=business_date, error_code=ERROR_NOT_DELIVERED)
            if str(row.get("status", "")) == STATUS_CANCELLED and str(row["intent_id"]) not in busy
        ]
        if not unknown and not watch:
            self._background_confirmations.clear()
            return report
        online, orders = self._probe(adapter_provider)
        if orders is None:
            self._background_confirmations.clear()
            report["pending"].extend(unknown)
            return report
        # 按全部编号（合同号、内部引用号）匹配：重启后QMT可能换一种编号返回同一张委托（2026-12-16）。
        from src.trade_recovery import broker_order_aliases

        by_order_id: dict[str, Any] = {}
        clashes: set[str] = set()
        for item in orders:
            for alias in broker_order_aliases(item):
                if alias in by_order_id and by_order_id[alias] is not item:
                    clashes.add(alias)
                by_order_id[alias] = item
        for alias in clashes:
            by_order_id.pop(alias, None)
        for row in unknown:
            intent_id = str(row["intent_id"])
            order_id = str(row.get("broker_order_id", "") or "")
            tag = self._order_tag(adapter_provider, intent_id)
            matches = ([by_order_id[order_id]] if order_id in by_order_id else []) if order_id else [
                item for item in orders if order_belongs_to_intent(item, intent_id, tag)]
            if len(matches) == 1:
                updated = self._apply_found_order(intent_id, matches[0])
                self._background_confirmations.pop(intent_id, None)
                metadata = dict(updated.get("metadata") or {})
                report["late" if metadata.get("caller_gave_up") or metadata.get("late_arrival") else "resolved"].append(updated)
                continue
            if order_id or len(matches) > 1 or str(row.get("business_date", "")) != business_date:
                self._background_confirmations.pop(intent_id, None)
                report["pending"].append(row)  # 有单号却不在当日委托、或跨日：交启动恢复规则处理
                continue
            count = self._background_confirmations.get(intent_id, 0) + 1 if online else 0
            self._background_confirmations[intent_id] = count
            if count >= RESOLVE_ONLINE_CONFIRMATIONS:
                updated = self.intent_store.transition_intent(
                    intent_id, STATUS_CANCELLED, expected_statuses={STATUS_RECOVERY_REQUIRED},
                    reason="后台核实：券商在线，连续两轮查当日委托都没有这笔，认定没送达",
                    error_code=ERROR_NOT_DELIVERED,
                )
                self._background_confirmations.pop(intent_id, None)
                report["not_delivered"].append(updated)
            else:
                report["pending"].append(row)
        for row in watch:
            intent_id = str(row["intent_id"])
            tag = self._order_tag(adapter_provider, intent_id)
            matches = [item for item in orders if order_belongs_to_intent(item, intent_id, tag)]
            if len(matches) != 1:
                continue
            self.intent_store.reopen_undelivered_intent(
                intent_id, error_code=ERROR_NOT_DELIVERED,
                reason="认定没送达后，这笔委托又出现在券商当日委托里（晚到），改回按券商真实状态记账",
            )
            report["late"].append(self._apply_found_order(intent_id, matches[0]))
        return report

    def request_cancel(
        self,
        adapter_provider: AdapterProvider,
        order_id: str,
        *,
        timeout: float | None = None,
    ) -> bool:
        account_fingerprint = str(self.account_fingerprint_provider() or "").strip()
        business_date = str(self.business_date_provider() or "").strip()
        intent = self.intent_store.get_by_broker_order_id(
            order_id,
            account_fingerprint=account_fingerprint,
            business_date=business_date,
        )
        if intent is not None and str(intent["status"]) in {
            STATUS_SUBMITTED,
            STATUS_PARTIALLY_FILLED,
        }:
            self.intent_store.transition_intent(
                str(intent["intent_id"]),
                STATUS_CANCEL_REQUESTED,
                expected_statuses={STATUS_SUBMITTED, STATUS_PARTIALLY_FILLED},
                reason="撤单请求进入唯一QMT执行通道",
            )
        try:
            return bool(self.call(adapter_provider, "cancel_order", order_id, timeout=timeout))
        except Exception as exc:
            # 2026-12-03：撤单没回应或报错不再封锁通道、不再重启。请求没发到引擎的，订单状态没变；
            # 其余记成 RECOVERY_REQUIRED（有券商单号），后台每30秒按单号查当日委托改回真实状态。
            if not getattr(exc, "not_sent", False):
                self._mark_cancel_unknown(order_id, account_fingerprint, business_date, exc)
            raise
        except BaseException as exc:
            try:
                self._mark_cancel_unknown(order_id, account_fingerprint, business_date, exc)
            finally:
                self._notify_recovery_required(
                    f"撤单被中止且终态未知:order={order_id} {type(exc).__name__}:{exc}"
                )
            raise

    def _mark_cancel_unknown(self, order_id: str, account_fingerprint: str, business_date: str,
                             exc: BaseException) -> None:
        current = self.intent_store.get_by_broker_order_id(
            order_id,
            account_fingerprint=account_fingerprint,
            business_date=business_date,
        )
        if current is not None and str(current["status"]) not in TERMINAL_STATUSES:
            self.intent_store.transition_intent(
                str(current["intent_id"]),
                STATUS_RECOVERY_REQUIRED,
                expected_statuses={str(current["status"])},
                reason="撤单调用异常，订单终态未知",
                error_code=type(exc).__name__,
                error_message=str(exc),
            )

    def query_order_fill(
        self,
        adapter_provider: AdapterProvider,
        order_id: str,
        *,
        timeout: float | None = None,
    ) -> OrderFill:
        fill: OrderFill = self.call(
            adapter_provider, "get_order_fill", order_id, timeout=timeout
        )
        intent = self.intent_store.get_by_broker_order_id(
            order_id,
            account_fingerprint=str(self.account_fingerprint_provider() or "").strip(),
            business_date=str(self.business_date_provider() or "").strip(),
        )
        if intent is None:
            return fill
        status = str(intent["status"])
        if status in TERMINAL_STATUSES:
            return fill
        qty = max(int(fill.filled_qty or 0), 0)
        if fill.is_filled and qty <= 0:
            # QMT偶尔先回“全成”终态，成交数量字段晚一拍。
            # 终态已明确时用原始委托量恢复，避免产生FILLED+0股。
            qty = int(intent["target_qty"])
        amount = qty * max(float(fill.avg_price or 0.0), 0.0)
        if fill.is_filled or qty >= int(intent["target_qty"]):
            target = STATUS_FILLED
        elif fill.is_terminal:
            target = STATUS_CANCELLED if status != STATUS_SUBMITTING else STATUS_REJECTED
        elif qty > 0:
            target = STATUS_PARTIALLY_FILLED
        else:
            return fill
        allowed_current = set(RECOVERABLE_STATUSES) | {STATUS_SUBMITTED, STATUS_PARTIALLY_FILLED}
        if status in allowed_current:
            self.intent_store.transition_intent(
                str(intent["intent_id"]),
                target,
                expected_statuses={status},
                reason="QMT成交/委托终态确认",
                filled_qty=qty,
                filled_amount=amount,
            )
        return fill


class IntentSerializedBrokerProxy(SerializedBrokerProxy):
    def __init__(
        self,
        service: IntentBrokerExecutionService,
        adapter_provider: AdapterProvider,
    ) -> None:
        super().__init__(service, adapter_provider)
        self._intent_service = service

    def place_order(self, request: OrderRequest) -> OrderResult:
        # 配置检查不通过时只禁止开新仓（src/config_check）：一切 BUY 在这里拒绝，不建意图、不碰券商；卖出照常
        if str(request.side).upper() == "BUY":
            blocked = new_entry_block_reason()
            if blocked:
                return OrderResult(
                    ts_code=request.ts_code,
                    broker_code=request.broker_code,
                    side=request.side,
                    quantity=request.quantity,
                    accepted=False,
                    message="NEW_ENTRY_BLOCKED_BY_CONFIG：配置检查不通过，禁止开新仓：%s" % blocked,
                )
        return self._intent_service.submit_order(self._adapter_provider, request)

    def cancel_order(self, order_id: str) -> bool:
        return self._intent_service.request_cancel(self._adapter_provider, order_id)

    def reconcile_unknown_intents(self) -> dict[str, list[dict[str, Any]]]:
        return self._intent_service.reconcile_unknown_intents(self._adapter_provider)

    def get_order_fill(self, order_id: str) -> OrderFill:
        return self._intent_service.query_order_fill(self._adapter_provider, order_id)
