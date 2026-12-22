"""单批次候选原件。只在外部核验进程的内存中保留已验证文本，不保存风险判断。"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import NamedTuple

from qmt_native_phase0.qn_c_risk_evidence import BJ, _date
from qmt_native_phase0.qn_disclosures import available


class Original(NamedTuple):
    identity: tuple
    observed: str
    text: str
    files: tuple
    digest: str


def _digest(identity, observed, text, files):
    data = json.dumps([identity, observed, text, files], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def issuer(text, aliases):
    header = re.sub(r"\s", "", unicodedata.normalize("NFKC", text[:1600]))
    match = re.search(r"(?:证券|股票|A股)(?:交易)?(?:代码|代号):?(\d{6})(?!\d)", header)
    if match:
        return match[1] in {c[:6] for c in aliases}
    return None


class DocumentBatch:
    """先核当前索引。曾见同编号冲突则本批不再复用它，缺资料时绝不代填判定。"""
    MAX_ITEMS = 256
    MAX_CHARS = 4_000_000

    def __init__(self, signal, buy):
        self.period = (signal, buy)
        self.items = {}
        self.pdf_only = set()
        self.rejected = set()
        self.chars = 0
        self.warmed = set()
        self.failures = {}
        self.added = {}

    def reject(self, art):
        self.pdf_only.discard(art)
        old = self.items.pop(art, None)
        if old:
            self.chars -= len(old.text)
        self.rejected.add(art)

    def identity(self, row, aliases, observed):
        if not observed.tzinfo or not aliases:
            return None
        stamp = observed.astimezone(BJ).strftime("%Y%m%d%H%M%S")
        signal, buy = self.period
        if not signal + "150000" <= stamp < buy + "091200":
            return None
        try:
            at = available(row, observed)
            if (len(at) <= 8 or not re.fullmatch(r"AN[0-9]{8,32}", row["art"])
                    or not row["title"].strip() or _date(row["visible"]) < _date(row["date"])):
                return None
            return (self.period, tuple(aliases), row["art"], row["date"], row["visible"], row["title"],
                    row.get("indexed"), row.get("displayed"), at)
        except (KeyError, ValueError, TypeError, AttributeError):
            return None

    def check(self, row, aliases, observed):
        art = row["art"]
        key = self.identity(row, aliases, observed)
        old = self.items.get(art)
        if old and (old.identity != key or _digest(*old[:-1]) != old.digest):
            self.reject(art)
        return None if art in self.rejected else key

    def remember(self, row, aliases, observed, text, files, *, pdf_only=False):
        key = self.check(row, aliases, observed)
        art = row["art"]
        if not key or not text or not issuer(text, aliases):
            self.reject(art)
            return
        refs = tuple((file["source"], file["sha256"]) for file in files)
        prefix = "https://pdf.dfcfw.com/pdf/H2_" + art + "_"
        if any(not re.fullmatch(re.escape(prefix) + r"[1-9]\d?\.pdf", url)
               or not re.fullmatch("[0-9a-f]{64}", digest) for url, digest in refs):
            self.reject(art)
            return
        old = self.items.get(art)
        if old:
            if old.text != text or old.files != refs:
                self.reject(art)
            return
        if len(self.items) < self.MAX_ITEMS and self.chars + len(text) <= self.MAX_CHARS:
            fields = key, observed.astimezone(BJ).isoformat(), text, refs
            self.items[art] = Original(*fields, _digest(*fields))
            if pdf_only and len(refs) == 1:
                self.pdf_only.add(art)
            self.chars += len(text)

    def parsed_pdf(self, row, aliases, observed, url, sha256):
        """本轮重新下载的字节完全相同，才可省掉一次完整解析。不能拿混合正文代替 PDF。"""
        if row["art"] in self.pdf_only:
            old = self.restore(row, aliases, observed)
            if old and old.files == ((url, sha256),):
                return old.text
        return None

    def restore(self, row, aliases, observed):
        if self.check(row, aliases, observed):
            old = self.items.get(row["art"])
            if old and old.observed < observed.astimezone(BJ).isoformat():
                return old
        return None
