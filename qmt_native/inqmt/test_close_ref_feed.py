# coding: utf-8
"""收盘数据核对的参考数据经注册表进 QMT（2026-12-10）：推送转发程序（QMT 外，Tushare）把信号日日线和最近 10 个交易日
的涨停池写进注册表 CloseRef（"v1|信号日|sha256(正文)[:16]|base64(zlib(JSON))"），CloseRefAt 是写入时间。宿主每分钟看一次
CloseRefAt，变了才读正文、校验后写进内存文件 data/reference/close_reference.json（守护进程和收盘采集读的同一路径）：
  1. 格式、校验码、信号日都对 → 写进内存文件，内容和推送转发写的 JSON 一字不差；
  2. 写入时间没变 → 一分钟后再看也不读正文；写入时间变了、内容一样 → 文件不变；
  3. 校验码不对、信号日对不上、格式不认识 → 不写，原文件不变，记一条日志；
  4. 一分钟内不重复看注册表。

Usage: python test_close_ref_feed.py STRATEGY_FILE   (QMT's Python 3.6)
"""
import base64, hashlib, json, os, sys, zlib
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_stop_threads import load


def feed(payload, digest=None, version='v1', sig=None):
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    body = base64.b64encode(zlib.compress(text.encode('utf-8'), 9)).decode('ascii')
    return '|'.join((version, sig or payload['signal_date'],
                     digest or hashlib.sha256(body.encode('ascii')).hexdigest()[:16], body)), text


def main():
    ns = load(sys.argv[1], {})
    box, reads, logs = {}, [], []

    def reader(name):
        reads.append(name)
        return box.get(name, '')

    ns['QN_CLOSE_REF_READER'][0] = reader
    host = ns['QnHost'].__new__(ns['QnHost'])
    host.log = logs.append
    vfs, path = ns['QN_VFS'], ns['QN_CLOSE_REF_PATH']

    def poll():
        host.close_ref_checked = 0.0
        host._poll_close_ref()

    def current():
        try:
            return vfs.get_text(path)
        except Exception:
            return None

    payload = {'version': 1, 'source': 'tushare', 'signal_date': '20261209', 'generated_at': '2026-12-09 17:00:00',
               'daily': {'20261209': {'columns': ['ts_code'], 'rows': [['600000.SH']]}},
               'limit_lists': {'20261209': {'columns': ['ts_code'], 'rows': [['002164.SZ']]}}}
    box['CloseRef'], text = feed(payload)
    box['CloseRefAt'] = '2026-12-09 17:00:05'
    poll()
    ok1 = current() == text and any('loaded' in l for l in logs)
    print('1. valid feed written: %s' % ok1)

    del reads[:]
    poll()
    no_body = reads == ['CloseRefAt']
    box['CloseRefAt'] = '2026-12-09 18:00:05'
    before = current()
    poll()
    ok2 = no_body and current() == before and reads[-1] == 'CloseRef'
    print('2. same stamp not re-read, same content unchanged: %s' % ok2)

    before = current()
    payload2 = dict(payload, generated_at='2026-12-09 19:00:00')
    bad = [feed(payload2, digest='0' * 16)[0], feed(payload2, sig='20261208')[0], feed(payload2, version='v9')[0],
           'v1|20261209|abc']
    rejected = 0
    for i, b in enumerate(bad):
        box['CloseRef'], box['CloseRefAt'] = b, '2026-12-09 19:00:%02d' % i
        poll()
        rejected += current() == before and 'rejected' in logs[-1]     # 同样的原因连着出现只记一条日志
    ok3 = rejected == len(bad)
    print('3. bad checksum / wrong date / unknown format rejected: %s (%d/%d)' % (ok3, rejected, len(bad)))

    box['CloseRef'], text2 = feed(payload2)
    box['CloseRefAt'] = '2026-12-09 20:00:00'
    host.close_ref_checked = 0.0
    host._poll_close_ref()
    first = current() == text2
    box['CloseRefAt'] = '2026-12-09 20:01:00'
    del reads[:]
    host._poll_close_ref()                       # 刚看过，一分钟内不再看
    ok4 = first and reads == []
    print('4. new feed loaded, no second look within a minute: %s' % ok4)
    ok = ok1 and ok2 and ok3 and ok4
    print('RESULT %s' % ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
