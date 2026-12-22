"""对公告索引内的同编号 PDF 做限时、限量的文本提取。仅在外部转发程序使用。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

MAX_BYTES = 6_000_000
MAX_TEXT = 400_000
MAX_PAGES = 60
AUDIT_PREFIX_PAGES = 12


class AuditExcerpt(ValueError):
    """仅供诊断，不得作为完整附件返回或用于解除风险。"""

    def __init__(self, excerpt, sha256):
        super().__init__("超长审计报告仅提取前部")
        self.excerpt, self.sha256 = excerpt, sha256


def extract(data, *, audit=False):
    from pypdf import PdfReader

    if not data.startswith(b"%PDF-") or len(data) > MAX_BYTES:
        raise ValueError("附件类型或大小异常")
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise ValueError("加密报告")
    count = len(reader.pages)
    if audit and MAX_PAGES < count <= 400:
        # 旧流程在这里直接拒绝。仅就长年审补充意见、签字页线索，不扫描附注或扩大全文上限。
        prefix = []
        for i in range(AUDIT_PREFIX_PAGES):
            part = reader.pages[i].extract_text() or ""
            if not part.strip() or len(part) > 8000:
                break
            prefix.append(part)
        return dict(pages=count, prefix=prefix)
    if not 1 <= count <= MAX_PAGES:
        raise ValueError("加密或页数超限")
    pages = []
    for page in reader.pages:
        part = page.extract_text() or ""
        if not part.strip():
            raise ValueError("空白页或扫描件")
        pages.append(part)
        if sum(map(len, pages)) > MAX_TEXT:
            raise ValueError("文字过长")
    return "\n".join(pages)


def worker(data, seconds, *, audit=False):
    # 外部解析器单独运行，异常 PDF 不占住核验线程。禁止执行文档内的链接或脚本。
    run = subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve())] + (["--audit"] if audit else []),
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=min(8, seconds),
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        check=True,
    )
    output = run.stdout.decode("utf-8")
    return json.loads(output) if audit else output


def documents(data, art):
    if not re.fullmatch("AN[0-9]{8,32}", art):
        raise ValueError("附件编号异常")
    values = data.get("attach_list_ch") or data.get("attach_list") or []
    urls = {str(data.get("attach_url") or "").split("?")[0]}
    for item in values:
        urls.add(str(item["attach_url"]).split("?")[0])
    urls.discard("")
    base = "https://pdf.dfcfw.com/pdf/H2_" + art + "_"
    urls = urls or {base + "1.pdf"}
    if len(urls) > 4 or any(not re.fullmatch(re.escape(base) + r"[1-9]\d?\.pdf", url) for url in urls):
        raise ValueError("附件来源或数量待核")
    return sorted(urls)


def read_pdf(source, url, aliases):
    budget = source.until - time.monotonic()
    if budget <= 1:
        raise TimeoutError("核验时限不足")
    with source.session.request(
        "GET", url, stream=True, allow_redirects=False, timeout=(min(4, budget / 2), min(6, budget / 2))
    ) as resp:
        if resp.status_code in (408, 500, 502, 503, 504):
            raise TimeoutError("附件暂时不可用")
        if resp.status_code != 200 or int(resp.headers.get("Content-Length") or 0) > MAX_BYTES:
            raise ValueError("附件响应异常")
        buf = bytearray()
        for chunk in resp.iter_content(65536):
            buf.extend(chunk)
            if len(buf) > MAX_BYTES or time.monotonic() >= source.until:
                raise ValueError("附件超限")
    left = source.until - time.monotonic()
    if left <= 0 or not buf.startswith(b"%PDF-"):
        raise ValueError("附件格式或时限异常")
    digest = hashlib.sha256(buf).hexdigest()
    context = getattr(source, "_pdf_context", None)
    text = None
    if context and source.batch is not None:
        row, observed = context
        text = source.batch.parsed_pdf(row, aliases, observed, url, digest)
    if text is None:
        # 剩余时间紧张时优先完成正常核验，不把预算花在补充诊断上。
        if getattr(source, "_audit_url", None) == url and left >= 12:
            text = worker(bytes(buf), left, audit=True)
            if isinstance(text, dict):
                raise AuditExcerpt(text, digest)
        else:
            text = worker(bytes(buf), left)
    header = re.sub(r"\s+", "", text[:1600])
    codes = re.findall(r"(?:证券|股票|A股)(?:交易)?代码[：:]?(\d{6})(?!\d)", header)
    if not codes or codes[0] not in {c[:6] for c in aliases}:
        raise ValueError("附件主体待核")
    return text, dict(source=url, sha256=digest)


if __name__ == "__main__":
    audit_mode = sys.argv[1:] == ["--audit"]
    value = extract(sys.stdin.buffer.read(MAX_BYTES + 1), audit=audit_mode)
    sys.stdout.buffer.write((json.dumps(value, ensure_ascii=False) if audit_mode else value).encode("utf-8"))
