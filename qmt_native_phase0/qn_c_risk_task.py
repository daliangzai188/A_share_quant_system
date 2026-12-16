"""由现有转发进程在收盘后调度。只核对这一只 C，绝不登录或调用交易接口。"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

REQUEST = "data/processed/c_risk_request.json"
ROOT = Path(__file__).resolve().parents[1]
BJ = dt.timezone(dt.timedelta(hours=8))
RETRY = 600
TIMEOUT = 120


def request_from_snapshot(folder, read_snapshot, signal, buy):
    _, files = read_snapshot(str(folder), (REQUEST,))
    req = json.loads(files.get(REQUEST, b"{}"))
    if not req or req.get("signal_date") != signal:
        return {}
    code = req.get("code", "")
    if (not re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", code) or signal >= buy or
            req != dict(version="C1", signal_date=signal, planned_buy_date=buy, code=code)):
        raise ValueError("C candidate does not match the trading calendar")
    return req


def archive_path(root, req):
    return root / "reports/c_risk" / (req["signal_date"] + "_" + req["code"] + ".json")


def read_object(path):
    if not path.is_file():
        return {}
    obj = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("C risk: invalid archive")
    return obj


def receipt_for(root, req):
    if (req.get("version") != "C1" or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", req["code"])
            or not re.fullmatch(r"[0-9]{8}", req["signal_date"])
            or not re.fullmatch(r"[0-9]{8}", req["planned_buy_date"])
            or req["signal_date"] >= req["planned_buy_date"]):
        raise ValueError("C risk: invalid request")
    result = read_object(archive_path(root, req))
    if not result or result.get("decision") == "UNKNOWN":
        return {}
    if (any(result.get(k) != v for k, v in req.items()) or not result.get("facts")
            or result.get("decision") not in ("NORMAL", "LIMIT", "BLOCK")
            or not isinstance(result.get("reason"), str) or not result["reason"].strip()):
        raise ValueError("C risk: archive does not match the request")
    from src.c_risk_history import classification
    if (result["facts"].get("verified_date_limit") != req["signal_date"]
            or classification(result["facts"]["flags"]) != result["decision"]):
        raise ValueError("C risk: evidence does not support decision")
    return dict(req, decision=result["decision"], reason=result["reason"][:180])


def collect(root, req, build):
    from scripts.build_close_reference import write_json
    if receipt_for(root, req):
        return
    result = build(req["code"], req["signal_date"], root)
    if result.get("code") != req["code"] or result.get("signal_date") != req["signal_date"]:
        raise ValueError("C risk: different evidence")
    evidence = dict(result, **req)
    evidence["checked_at"] = dt.datetime.now(BJ).isoformat()
    write_json(archive_path(root, req), evidence)


def attach(root, req, writer, stamp):
    """只追加已核验的分级，沿用原参考行情的两次取数、内容散列与生成时间。"""
    from scripts.build_close_reference import reference_digest, reference_problem, write_json, encode_feed
    receipt = receipt_for(root, req)
    sig = req["signal_date"]
    folder = root / "reports/close_reference"
    marker, ref = folder / ("published_%s.json" % sig), folder / ("close_reference_%s.json" % sig)
    meta, payload = read_object(marker), read_object(ref)
    payload.pop("c_risk", None)
    if not receipt or not meta or not payload:
        return False
    if (meta.get("signal_date") != sig or payload.get("signal_date") != sig or reference_problem(payload)
            or meta.get("digest") != reference_digest(payload)):
        raise ValueError("C risk: published market data mismatch")
    payload["c_risk"] = receipt
    feed = encode_feed(payload)
    writer(feed, stamp)
    write_json(ref, payload)
    write_json(marker, dict(meta, c_risk=receipt, bytes=len(feed)))
    return True


def tick(root, state_dir, runner, signal, buy, read_snapshot, push, popen=subprocess.Popen, clock=time.time):
    """只占用转发器原有轮询，公告慢请求在子进程执行，不阻塞状态保存或行情取数。"""
    t = clock()
    proc = runner.get("cr_proc")
    if proc is not None:
        if proc.poll() is None:
            if t - runner["cr_began"] > TIMEOUT:
                proc.kill()
            return
        runner.update(cr_proc=None, cr_attaching=False, cr_next=0)
        if proc.returncode and runner.get("cr_failed") != runner.get("cr_req"):
            if push("C 候选核验未成功", "%s 公告核验或凭据送达异常，未核实前不开该股，继续重试。" %
                    runner["cr_req"]["code"], True):
                runner["cr_failed"] = runner["cr_req"]
    if not signal or not buy or t < runner.get("cr_next", 0):
        return
    runner["cr_next"] = t + 60
    folder = state_dir / "live"
    if not (folder / "pointer.json").is_file():
        return
    config = read_object(root / "config/config.json")
    if config.get("c_risk_enabled") is not True:
        return
    req = request_from_snapshot(folder, read_snapshot, signal, buy)
    if not req:
        return
    path = archive_path(root, req)
    assessment = read_object(path)
    receipt = receipt_for(root, req)
    if receipt:
        if assessment.get("same_day_alerts") and runner.get("cr_same") != req:
            if push("C 候选当日新增公告", "%s %s。仅提示，分级仅使用信号日前已披露资料。" %
                    (req["code"], receipt["reason"]), True):
                runner["cr_same"] = req
        meta = read_object(root / "reports/close_reference" / ("published_%s.json" % signal))
        if not meta or meta.get("c_risk") == receipt or runner.get("ref_proc") is not None:
            return
        if t < runner.get("cr_attach_retry", 0):
            return
        runner["cr_attach_retry"] = t + 90
    else:
        if assessment and runner.get("cr_alert") != req:
            if push("C 候选风险尚未核实", "%s %s，暂停该股开仓，继续核查。" %
                    (req["code"], assessment.get("reason", "")), True):
                runner["cr_alert"] = req
        if runner.get("cr_req") == req and t - runner["cr_began"] < RETRY:
            return
    args = [sys.executable, str(Path(__file__).resolve()), "attach" if receipt else "collect",
            signal, buy, req["code"]]
    logs = root / "reports/c_risk"
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / ("check_%s.log" % signal)).open("ab") as out:
        runner["cr_proc"] = popen(args, cwd=str(root), stdout=out, stderr=subprocess.STDOUT)
    runner.update(cr_began=t, cr_attaching=bool(receipt), cr_req=req)


def main():
    sys.path.insert(0, str(ROOT))
    import qn_state_sink
    from scripts.build_close_reference import open_days, write_registry
    mode, signal, buy, code = sys.argv[1:]
    now = dt.datetime.now(BJ)
    days = open_days()
    if days[days.index(signal) + 1] != buy or not signal+"1500" <= now.strftime("%Y%m%d%H%M") < buy+"0840":
        raise ValueError("C risk: outside of review window")
    folder = Path(os.environ["LOCALAPPDATA"]) / "A_System/qmt_native/state/live"
    req = request_from_snapshot(folder, qn_state_sink.read_committed_snapshot, signal, buy)
    if not req or req["code"] != code:
        return 3
    if mode == "collect":
        from qn_c_risk_evidence import build_evidence
        collect(ROOT, req, build_evidence)
        return 0
    if mode == "attach" and attach(ROOT, req, write_registry, now.isoformat()):
        return 0
    return 3


if __name__ == "__main__":
    sys.exit(main())
