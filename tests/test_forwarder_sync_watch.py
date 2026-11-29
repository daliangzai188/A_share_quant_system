"""虚拟机上的同步自检：Syncthing 和 Mac 断开满 1 分钟就自动重启（qmt_native_phase0/qn_sync_watch.py，2026-11-30 用户要求）。

2026-11-30 05:37 Windows 上的 Syncthing 在 Mac Wi-Fi 断网后超时断开，网络恢复后再也没去连 Mac，直到 06:35 手动让它
重启才连回；交易一直正常，只是 Mac 看不到日志。现在转发程序每 20 秒查一次，断开满 1 分钟自动重启（没在跑就启动），
修好推一次不响铃的通知，修 3 次还不好推一次报警。
"""
import http.server
import importlib.util
import json
import socket
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "qmt_native_phase0"
spec = importlib.util.spec_from_file_location("qn_sync_watch_test", ROOT / "qn_sync_watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
fspec = importlib.util.spec_from_file_location("qmt_notify_forwarder_sync_test", ROOT / "qmt_notify_forwarder.py")
F = importlib.util.module_from_spec(fspec)
fspec.loader.exec_module(F)

DOWN = {"running": True, "connected": False}
UP = {"running": True, "connected": True}
GONE = {"running": False}


class Recorder:
    def __init__(self, ok=True):
        self.acts, self.pushes, self.logs, self.ok = [], [], [], ok

    def act(self, kind):
        self.acts.append(kind)
        return self.ok

    def push(self, title, body, urgent):
        self.pushes.append((title, body, urgent))
        return True

    def log(self, text):
        self.logs.append(text)


def run(state, rec, steps):
    return [W.tick(state, t, result, rec.act, rec.push, rec.log) for t, result in steps]


def test_short_blip_heals_itself_without_action_or_push():
    state, rec = {}, Recorder()
    out = run(state, rec, [(0, DOWN), (20, DOWN), (40, DOWN), (50, UP)])
    assert out == ["waiting", "waiting", "waiting", "ok"]
    assert rec.acts == [] and rec.pushes == [] and state == {}


def test_restart_after_one_minute_and_one_quiet_push_when_back():
    state, rec = {}, Recorder()
    out = run(state, rec, [(0, DOWN), (40, DOWN), (60, DOWN), (80, DOWN), (100, UP)])
    assert out == ["waiting", "waiting", "restart", "cooldown", "recovered"]
    assert rec.acts == ["restart"]
    assert len(rec.pushes) == 1
    title, body, urgent = rec.pushes[0]
    assert title == "✅ 同步已自动恢复" and not urgent
    assert "1次" in body and "交易在虚拟机里照常进行" in body
    assert state == {}
    json.dumps(state)


def test_starts_syncthing_when_it_is_not_running():
    state, rec = {}, Recorder()
    out = run(state, rec, [(0, GONE), (30, GONE), (60, GONE), (90, UP)])
    assert out == ["waiting", "waiting", "start", "recovered"]
    assert rec.acts == ["start"]


def test_three_tries_then_one_alarm_then_slow_retries():
    state, rec = {}, Recorder()
    steps = [(t, DOWN) for t in range(0, 1300, 20)]
    out = run(state, rec, steps)
    times = [t for (t, _), o in zip(steps, out) if o == "restart"]
    assert times == [60, 240, 420, 1020]                      # 每隔3分钟试3次，之后每10分钟一次
    alarms = [p for p in rec.pushes if p[2]]
    assert len(alarms) == 1 and alarms[0][0] == "⛔ 同步自动恢复失败"
    assert "3次" in alarms[0][1] and "交易在虚拟机里照常进行" in alarms[0][1]
    run(state, rec, [(1300, UP)])
    assert rec.pushes[-1][0] == "✅ 同步已自动恢复" and "4次" in rec.pushes[-1][1]
    assert state == {}


def test_unknown_result_changes_nothing():
    state, rec = {"down_since": 0}, Recorder()
    assert W.tick(state, 500, None, rec.act, rec.push, rec.log) == "unknown"
    assert state == {"down_since": 0} and rec.acts == [] and rec.pushes == []


def test_failed_action_still_counts_and_is_logged():
    state, rec = {}, Recorder(ok=False)
    run(state, rec, [(0, DOWN), (60, DOWN)])
    assert state["actions"] == 1 and any("FAILED" in line for line in rec.logs)


def test_api_key_is_read_from_syncthing_config():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "config.xml"
        cfg.write_text('<configuration version="37"><gui enabled="true"><address>127.0.0.1:8384</address>'
                       '<apikey> abc123 </apikey></gui></configuration>', encoding="utf-8")
        assert W.api_key(cfg) == "abc123"
        assert W.api_key(Path(tmp) / "missing.xml") == ""
        cfg.write_text("not xml", encoding="utf-8")
        assert W.api_key(cfg) == ""


class _Handler(http.server.BaseHTTPRequestHandler):
    seen = []
    reply = b"{}"

    def do_GET(self):
        self.__class__.seen.append(("GET", self.path, self.headers.get("X-API-Key")))
        self.send_response(200 if self.headers.get("X-API-Key") == "k" else 403)
        self.end_headers()
        self.wfile.write(self.__class__.reply)

    def do_POST(self):
        self.__class__.seen.append(("POST", self.path, self.headers.get("X-API-Key")))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok": "restarting"}')

    def log_message(self, *args):
        pass  # 测试服务器不打印访问记录


def _server():
    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "http://127.0.0.1:%d" % server.server_address[1]


def test_probe_restart_against_a_local_syncthing_api():
    server, base = _server()
    try:
        _Handler.seen.clear()
        _Handler.reply = json.dumps({"connections": {"MAC": {"connected": True}}}).encode()
        assert W.probe("k", base) == UP
        _Handler.reply = json.dumps({"connections": {"MAC": {"connected": False}}}).encode()
        assert W.probe("k", base) == DOWN
        _Handler.reply = b"not json"
        assert W.probe("k", base) is None
        assert W.probe("wrong", base) is None                      # 密钥不对：查不清，不动作
        assert W.probe("", base) is None
        assert W.restart("k", base) is True
        assert ("POST", "/rest/system/restart", "k") in _Handler.seen
    finally:
        server.shutdown()
    with socket.socket() as sock:                                    # 一个没人听的端口 = Syncthing 没在跑
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert W.probe("k", "http://127.0.0.1:%d" % port, timeout=2) == GONE


def test_forwarder_pushes_quietly_when_fixed_and_loudly_when_not(monkeypatch):
    sent, logs = [], []
    monkeypatch.setattr(F, "send", lambda base, path: sent.append(path) or True)
    monkeypatch.setattr(F, "log", logs.append)
    monkeypatch.setattr(F.qn_sync_watch, "api_key", lambda path=None: "secret-key")
    acts = []
    state = {}
    for t in (0, 60):
        F.watch_sync(state, "https://bark.test/x", t, probe=lambda key: DOWN, act=acts.append)
    F.watch_sync(state, "https://bark.test/x", 100, probe=lambda key: UP, act=acts.append)
    assert acts == ["restart"]
    assert len(sent) == 1 and sent[0].endswith(F.INFO_QUERY) and "passive" in F.INFO_QUERY
    state = {}
    for t in range(0, 700, 20):
        F.watch_sync(state, "https://bark.test/x", t, probe=lambda key: DOWN, act=lambda kind: True)
    assert sent[-1].endswith(F.STALL_QUERY)
    assert not any("secret-key" in line for line in logs)          # 密钥不进日志
    json.dumps(state)


def test_forwarder_without_bark_only_logs(monkeypatch):
    logs = []
    monkeypatch.setattr(F, "send", lambda base, path: (_ for _ in ()).throw(AssertionError("no send")))
    monkeypatch.setattr(F, "log", logs.append)
    monkeypatch.setattr(F.qn_sync_watch, "api_key", lambda path=None: "k")
    state = {}
    for t in (0, 60):
        F.watch_sync(state, "", t, probe=lambda key: DOWN, act=lambda kind: True)
    F.watch_sync(state, "", 100, probe=lambda key: UP, act=lambda kind: True)
    assert any("BARK_URL missing" in line for line in logs)
