# coding: utf-8
"""Local, authenticated file transport. Python 3.6 compatible; no xtquant."""
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from pathlib import Path

PROTOCOL = 1
BEIJING = dt.timezone(dt.timedelta(hours=8))
SUBMIT_EXPIRED_MESSAGE = 'NOT_SUBMITTED: 已过最晚提交时间，本单未发出'

# 2026-12-03（用户同意）：券商交易服务器掉线时账户对象状态字段里的字（见过“登录失败”“初始化中”），
# 与 QMT 宿主 qn_host.py 的 QN_LINK_DOWN_MARKS 是同一组：失败、初始化、断开、未连接、未登录。
# QMT 里的引擎（掉线不下单）和 QMT 外的恢复门禁（当天放行要求券商在线）都用这一份。
LINK_DOWN_MARKS = ('失败', '初始化', '断开', '未连接', '未登录')


def broker_rejection_message(row):
    """只保留券商明确给出的拒因关键词。原文可能带账户或其它隐私，禁止直接输出。"""
    for field in ('m_strCancelInfo', 'm_strErrorMsg', 'm_strStatusMsg', 'status_msg',
                  'error_msg', 'error_info', 'fail_reason', 'cancel_reason', 'entrust_status_msg'):
        value = (row or {}).get(field)
        if not isinstance(value, str):
            continue
        # 只在券商同时给出独立错误码和原因时保留该码，不能将其推断成特定交易所规则。
        if '价格错误' in value:
            if re.search(r'(?<![0-9])88009(?![0-9])', value):
                return 'BROKER_REJECTED/88009价格错误'
            return 'BROKER_REJECTED/价格错误'
        for mark in ('可用资金不足', '资金不足', '资金可用不足', '可用余额不足', '资金余额不足',
                     '有效申报价格范围', '价格笼子', '价格超限', '价格超出', '价格不合法', '无效价格',
                     '数量不合法', '无交易权限', '无此权限', '非交易时间', '不在交易时间', '停牌'):
            if mark in value:
                return 'BROKER_REJECTED/' + mark
    return 'BROKER_REJECTED'


def link_down_status(account_row):
    """账户行里说明交易服务器没连上的状态字段（m_开头、名字含status），如“m_strStatus=登录失败”；
    都正常或没有状态字段时返回空串（模拟券商没有这个字段，按在线处理，同宿主）。"""
    down = []
    for key in sorted(account_row):
        if str(key).startswith('m_') and 'status' in str(key).lower():
            text = '%s=%s' % (key, account_row[key])
            if any(mark in text for mark in LINK_DOWN_MARKS):
                down.append(text)
    return ', '.join(down)

def submit_deadline_timestamp(params, now):
    """签名请求中的北京时间业务截止；旧请求无该字段，仍用原请求有效期。"""
    cutoff = params.get('submit_deadline')
    if not cutoff:
        return None
    day = params.get('business_date') or dt.datetime.fromtimestamp(now, BEIJING).strftime('%Y%m%d')
    return dt.datetime.strptime(day + cutoff, '%Y%m%d%H:%M:%S').replace(tzinfo=BEIJING).timestamp()


def submission_tag(account, intent_id):
    """一笔交易意图在券商委托上的备注（m_strRemark）。QMT 里的引擎下单时写上，QMT 外核实
    “这笔到底到没到券商”时按它在当日委托里找；两边只用这一份算法。"""
    return 'AS' + hashlib.sha256((str(account) + ':' + str(intent_id)).encode('utf-8')).hexdigest()[:28]


def mark_not_sent(exc):
    """标记这个异常发生在请求写出之前：引擎没收到，确定没下单（2026-12-03）。QMT 外的下单入口
    据此按“没发出去”处理、等恢复后重发，而不是按“结果未知”。保留原异常类型和文字。"""
    try:
        exc.not_sent = True
    except Exception:
        pass  # 可以忽略：个别内置异常不能加属性，按原来的“结果未知”处理，不会重复下单
    return exc


# Windows Defender、索引器或另一个 Python 进程可能会短暂以不共享删除/读取的
# 方式打开文件。文件通道本身仍然正常时，这类 sharing violation 不能被上层
# 解释成 QMT 账户断开。总等待约 1.5 秒，仍失败则保持原异常并 fail-closed。
_FILE_BUSY_DELAYS = (0.01, 0.02, 0.04, 0.08, 0.12, 0.18, 0.25, 0.35, 0.50)


def _is_file_busy(exc):
    return isinstance(exc, PermissionError) or getattr(exc, 'winerror', None) in (5, 32, 33)


def _retry_file_operation(operation):
    for attempt in range(len(_FILE_BUSY_DELAYS) + 1):
        try:
            return operation()
        except OSError as exc:
            if not _is_file_busy(exc) or attempt >= len(_FILE_BUSY_DELAYS):
                raise
            time.sleep(_FILE_BUSY_DELAYS[attempt])


def remove_file(path):
    """删除协议临时文件；仅重试 Windows 短暂文件占用。"""
    path = Path(path)
    try:
        _retry_file_operation(path.unlink)
        return True
    except FileNotFoundError:
        return False


def _read_bytes_shared(path):
    """Windows 读取句柄显式共享删除，允许服务端同时原子替换心跳文件。"""
    path = Path(path)
    if os.name != 'nt':
        with path.open('rb') as stream:
            return stream.read()

    # CPython/Windows 的普通 open 在部分版本上没有 FILE_SHARE_DELETE；当另一端
    # 对 heartbeat.json 做 os.replace 时会产生 WinError 5/32。直接用 Win32
    # 共享读句柄消除协议双方自身的竞争，外层重试只处理 Defender 等外部占用。
    import ctypes
    import msvcrt
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    )
    create_file.restype = ctypes.c_void_p
    handle = create_file(
        str(path), 0x80000000, 0x00000001 | 0x00000002 | 0x00000004,
        None, 3, 0x00000080, None,
    )
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        exc = ctypes.WinError(error)
        exc.filename = str(path)
        raise exc
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
    except Exception:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        raise
    with os.fdopen(fd, 'rb') as stream:
        return stream.read()


def lock_owner(stream):
    """Non-blocking exclusive ownership, shared by engine and installer."""
    stream.seek(0)
    if os.name == 'nt':
        import msvcrt
        if stream.read(1) == b'':
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


def signature(value, token):
    return hmac.new(token.encode('utf-8'), canonical(value).encode('utf-8'), hashlib.sha256).hexdigest()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        # 这里只重试本地原子换名，绝不重放券商查询、下单或撤单动作。
        _retry_file_operation(lambda: os.replace(str(tmp), str(path)))
    finally:
        if tmp.exists():
            try:
                remove_file(tmp)
            except OSError:
                # 清理失败不能覆盖真正的写入结果/异常；残留 .tmp 不会被协议消费。
                pass


def read_json(path):
    path = Path(path)

    def _read():
        return json.loads(_read_bytes_shared(path).decode('utf-8-sig'))

    return _retry_file_operation(_read)


def config_path():
    explicit = os.environ.get('QMT_INNER_CONFIG', '')
    if explicit:
        return Path(explicit)
    local = os.environ.get('LOCALAPPDATA')
    if not local:
        raise RuntimeError('QMT_INNER_CONFIG or Windows LOCALAPPDATA is required')
    return Path(local) / 'A_System' / 'qmt_inner' / 'config.json'


def load_settings(path=None):
    cfg = read_json(path or config_path())
    if len(str(cfg.get('token', ''))) < 32:
        raise RuntimeError('Invalid local bridge token')
    if not cfg.get('account_id') or cfg.get('account_type', 'STOCK').upper() != 'STOCK':
        raise RuntimeError('Only an explicitly configured STOCK account is supported')
    return cfg


class FileClient:
    def __init__(self, settings):
        self.settings = settings
        self.root = Path(settings['spool_dir'])
        self.token = settings['token']
        self.instance = None
        self.timeout = float(settings.get('request_timeout_seconds', 8))
        self.query_timeout = float(settings.get('query_timeout_seconds', self.timeout))
        if not 0 < min(self.timeout, self.query_timeout) <= max(self.timeout, self.query_timeout) <= 30:
            raise ValueError('Bridge timeouts must be positive and at most 30 seconds')

    def heartbeat(self):
        envelope = read_json(self.root / 'heartbeat.json')
        body = envelope['body']
        if not hmac.compare_digest(envelope['signature'], signature(body, self.token)):
            raise RuntimeError('Bridge heartbeat authentication failed')
        age = time.time() - body['time']
        if age < -2 or age > float(self.settings.get('heartbeat_max_age_seconds', 5)):
            raise RuntimeError('QMT inner bridge heartbeat is stale')
        if body.get('account_id') != self.settings['account_id'] or body.get('protocol') != PROTOCOL:
            raise RuntimeError('QMT inner bridge account/protocol mismatch')
        return body

    def connect(self):
        self.instance = self.heartbeat()['instance']
        return self.call('hello', {})

    def call(self, method, params):
        # 请求文件写出之前的失败（心跳过期、桥重启、写请求失败）都说明引擎没收到，标成“没发出去”。
        try:
            hb = self.heartbeat()
        except Exception as exc:
            raise mark_not_sent(exc)
        if self.instance != hb['instance']:
            raise mark_not_sent(RuntimeError('QMT inner bridge restarted; reconnect and reconcile before trading'))
        rid = uuid.uuid4().hex
        now = time.time()
        submit_until = submit_deadline_timestamp(params, now) if method == 'submit' else None
        if submit_until is not None and now >= submit_until:
            return dict(accepted=False, order_id='', message=SUBMIT_EXPIRED_MESSAGE)
        timeout = self.timeout if method in ('submit', 'cancel') else self.query_timeout
        body = dict(protocol=PROTOCOL, id=rid, instance=self.instance,
                    account_id=self.settings['account_id'], created=now,
                    expires=now + timeout, method=method, params=params)
        request_path = self.root / 'requests' / (rid + '.json')
        response_path = self.root / 'responses' / (rid + '.json')
        try:
            atomic_json(request_path, dict(body=body, signature=signature(body, self.token)))
        except Exception as exc:
            # atomic_json 最后一步才原子改名成请求文件；失败就没有请求文件，引擎收不到
            raise mark_not_sent(exc)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if response_path.exists():
                reply = read_json(response_path)
                result = reply['body']
                if not hmac.compare_digest(reply['signature'], signature(result, self.token)):
                    raise RuntimeError('Bridge response authentication failed')
                if result.get('id') != rid or result.get('instance') != self.instance:
                    raise RuntimeError('Bridge response identity mismatch')
                # 响应已经完成验签并匹配本次请求，清理文件失败不能把一次成功的
                # 账户查询误报为断链。残留响应使用唯一 rid，不会被后续请求复用。
                try:
                    remove_file(response_path)
                except OSError:
                    pass  # 可以忽略：见上方说明：残留响应用唯一 rid，不会被复用
                if not result.get('ok'):
                    raise RuntimeError('QMT_INNER: ' + str(result.get('error', 'unknown result')))
                return result['result']
            time.sleep(0.02)
        # NEVER replay a timed-out mutation. The server checks expiry immediately
        # before touching the broker; anything already submitted needs reconciliation.
        raise TimeoutError('QMT inner request timed out; result UNKNOWN; do not resubmit: ' + method)
