# coding: utf-8
"""Windows 上的同步自检：Syncthing 和 Mac 断开就自动重启它（2026-11-30 用户要求）。

2026-11-30 05:36~05:48（北京时间）Mac 的 Wi-Fi 断了 4 次，虚拟机网卡跟着掉线。网络很快恢复，但 Windows 上的
Syncthing 在 05:37 超时断开后再也没有去连 Mac（Mac 那边一次连接请求都没收到），直到 06:35 手动让它重启才连回。
这期间交易照常（QMT 一直 trading=run、连着券商），只是 Mac 看不到日志，看门狗 06:05 报“交易程序未确认运行”。
用户要求：以后再遇到要自动处理，一分钟能处理就一分钟处理，不能等人。

做法：推送转发程序每 CHECK_SECONDS 秒问一次本机 Syncthing（127.0.0.1:8384，密钥从它自己的 config.xml 读，
不打印、不写日志），只看“和对方设备连没连着”：
- 连续断开满 DOWN_SECONDS：Syncthing 在跑就让它自己重启（/rest/system/restart，和 06:35 手动修好的做法一样）；
  它整个没在跑就用 scripts/open_sync_status.py --start-only 启动（和开机自启同一个入口）。
- 两次处理至少隔 COOLDOWN_SECONDS（Syncthing 每分钟自己重连一次，给它时间）；处理 GIVE_UP_AFTER 次还连不上，
  推一次“同步自动恢复失败”（报警级），之后每 SLOW_RETRY_SECONDS 再试一次，不再重复推送。
- 处理过之后连回来：推一次“同步已自动恢复”（不响铃）；没处理就自己连回来的短暂断开不推送。
只碰同步程序：不碰 QMT、不碰交易、不改 Syncthing 的设置和设备身份。
"""
# 2026-12-02：和同目录其它脚本一样推迟类型注解求值。虚拟机是 Python 3.11 不受影响；回归在 Mac 上用系统自带的
# Python 3.9 跑转发程序（inqmt/test_export.py），`Path | None` 在 3.9 导入时就报错，导出测试从 11-30 起一直没跑成。
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

CHECK_SECONDS = 20
DOWN_SECONDS = 60
COOLDOWN_SECONDS = 180
GIVE_UP_AFTER = 3
SLOW_RETRY_SECONDS = 600
GUI = 'http://127.0.0.1:8384'


def config_path() -> Path:
    return Path(os.environ.get('LOCALAPPDATA', '')) / 'Syncthing' / 'config.xml'


def api_key(path: Path | None = None) -> str:
    """Syncthing 本机管理接口的密钥；读不到返回空串（不报错，也不把内容写进任何日志）。"""
    try:
        node = ET.parse(str(path or config_path())).getroot().find('gui/apikey')
    except (OSError, ET.ParseError):
        return ''
    return (node.text or '').strip() if node is not None else ''


def probe(key: str, base: str = GUI, timeout: float = 5.0) -> dict | None:
    """{'running': False} 接口端口没人听（Syncthing 没在跑）；{'running': True, 'connected': 有没有连上任何对方设备}；
    None 查不清（没有密钥、接口报错、返回内容不对），这时什么都不做。"""
    if not key:
        return None
    request = urllib.request.Request(base + '/rest/system/connections', headers={'X-API-Key': key})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            payload = json.load(resp)
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return {'running': False}
        return None
    except ConnectionRefusedError:
        return {'running': False}
    except (OSError, ValueError):
        return None
    conns = payload.get('connections') if isinstance(payload, dict) else None
    if not isinstance(conns, dict) or not conns:
        return None
    return {'running': True, 'connected': any(isinstance(v, dict) and v.get('connected') for v in conns.values())}


def restart(key: str, base: str = GUI, timeout: float = 10.0) -> bool:
    request = urllib.request.Request(base + '/rest/system/restart', data=b'', method='POST',
                                     headers={'X-API-Key': key})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (OSError, ValueError):
        return False


def start(root: Path) -> bool:
    """和开机自启同一个入口（scripts/open_sync_status.py --start-only）；不等它起来，下一轮再看。"""
    script = root / 'scripts' / 'open_sync_status.py'
    if not script.is_file():
        return False
    try:
        subprocess.Popen([sys.executable, str(script), '--start-only'], cwd=str(root),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), close_fds=True)
        return True
    except OSError:
        return False


def _clock(seconds: float, clock) -> str:
    return clock(seconds) if clock else '%d' % seconds


def tick(state: dict, now: float, result: dict | None, act, push, log, clock=None) -> str:
    """一次检查。result 是 probe() 的结果；act(kind) 执行 'restart' 或 'start' 并返回是否成功发出；
    push(title, body, urgent) 发推送；clock(seconds) 把时间写成北京时间。返回这次做了什么（测试用）。"""
    if result is None:
        return 'unknown'
    if result.get('running') and result.get('connected'):
        since = state.pop('down_since', None)
        actions = state.pop('actions', 0)
        state.pop('last_action', None)
        state.pop('fail_pushed', None)
        if since is not None and actions:
            body = ('虚拟机和Mac之间的同步在%s（北京时间）断开，转发程序自动重启了同步程序%d次，%s恢复，断开约%d分钟。'
                    '交易在虚拟机里照常进行，不受同步影响。' % (_clock(since, clock), actions, _clock(now, clock),
                                                  max(1, round((now - since) / 60))))
            push('✅ 同步已自动恢复', body, False)
            log('sync recovered after %d automatic action(s), down %d s' % (actions, now - since))
            return 'recovered'
        return 'ok'
    since = state.setdefault('down_since', now)
    if now - since < DOWN_SECONDS:
        return 'waiting'
    actions = state.get('actions', 0)
    gap = COOLDOWN_SECONDS if actions < GIVE_UP_AFTER else SLOW_RETRY_SECONDS
    last = state.get('last_action')
    if actions >= GIVE_UP_AFTER and not state.get('fail_pushed') and last is not None and now - last >= COOLDOWN_SECONDS:
        body = ('虚拟机和Mac之间的同步从%s（北京时间）断开，已自动重启同步程序%d次仍连不上Mac（可能是Mac睡眠或关机、'
                '网络断开）。交易在虚拟机里照常进行，但Mac看不到最新日志，值守检查和换版核对用不了。之后每%d分钟再自动试一次，'
                '恢复时会再推送。' % (_clock(since, clock), actions, SLOW_RETRY_SECONDS // 60))
        push('⛔ 同步自动恢复失败', body, True)
        state['fail_pushed'] = True
        log('sync still down after %d automatic actions; failure pushed' % actions)
    if last is not None and now - last < gap:
        return 'cooldown'
    kind = 'restart' if result.get('running') else 'start'
    ok = act(kind)
    state['actions'] = actions + 1
    state['last_action'] = now
    log('sync down for %d s (%s): automatic %s #%d %s' % (
        now - since, 'Syncthing running, peer not connected' if result.get('running') else 'Syncthing not running',
        kind, actions + 1, 'sent' if ok else 'FAILED'))
    return kind
