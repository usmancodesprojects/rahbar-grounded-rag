"""Verification stage (paper 4.2.1): runs after extraction and before chunking.

For every document it records pass/fail, with a reason, for four checks:

* quality       empty, garbled or failed extraction
* completeness  required metadata present (source, title, version/date, page count),
                declared page count and byte size match, text not cut off
* recency       a newer version of the same document series exists
* uniqueness    exact duplicate (content hash) or near-duplicate (embedding similarity)

Decision rule: a failed quality, completeness or uniqueness check quarantines the
document. A failed recency check alone archives the document (indexed with
``superseded=True`` so it is excluded from retrieval unless a dated question asks).
"""
from __future__ import annotations

import hashlib
import math
import re
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .models import Document

CHECKS = ("quality", "completeness", "recency", "uniqueness")
MONTHS = {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
          "january", "february", "march", "april", "june", "july", "august", "september",
          "october", "november", "december"}
TERMINAL = ('.', '!', '?', '"', "'", ')', ']', '}', ':', '|', '”', '’', '%')

# Thresholds. They are plain module constants so the report can print them.
MIN_WORDS = 30
MAX_EMPTY_PAGE_FRACTION = 0.5
MIN_ALPHA_RATIO = 0.55
MAX_REPLACEMENT_RATIO = 0.01
NEAR_DUPLICATE_COSINE = 0.96


@dataclass
class CheckResult:
    ok: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"result": "pass" if self.ok else "fail", "reason": self.reason}


@dataclass
class Verdict:
    doc_id: str
    file: str
    checks: dict[str, CheckResult] = field(default_factory=dict)
    decision: str = "accept"            # accept | archive | quarantine
    sha256: str = ""
    series: str = ""
    version: str = ""
    pages: int = 0
    words: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"doc_id": self.doc_id, "file": self.file, "decision": self.decision,
                "sha256": self.sha256, "series": self.series, "doc_version": self.version,
                "pages": self.pages, "words": self.words,
                "checks": {name: result.to_dict() for name, result in self.checks.items()}}


def doc_id_for(file_name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", file_name.rsplit(".", 1)[0].lower()).strip("-")


def series_for(entry: dict[str, Any]) -> str:
    """Documents of one series are versions of the same thing (explicit ``series`` wins)."""
    if entry.get("series"):
        return str(entry["series"])
    tokens = [t for t in doc_id_for(entry["file"]).split("-")
              if t not in MONTHS and not re.fullmatch(r"(?:19|20)\d{2}(?:\d{2})?|v\d+|\d{1,2}", t)]
    return "-".join(tokens)


def version_key(version: str) -> tuple[int, ...]:
    """'2026-06' > '2026' > '2023-08'; unparsable versions sort first."""
    numbers = [int(n) for n in re.findall(r"\d+", version or "")]
    return tuple(numbers + [0] * (3 - len(numbers))) if numbers else (0, 0, 0)


def text_of(doc: Document) -> str:
    return "\n".join(page.text for page in doc.pages)


def normalised_hash(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).casefold().encode()).hexdigest()


def cosine(a: list[float], b: list[float]) -> float:
    denominator = math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / denominator if denominator else 0.0


def shingles(text: str, size: int = 5) -> set[int]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {zlib.crc32(" ".join(words[i:i + size]).encode()) for i in range(max(0, len(words) - size + 1))}


def jaccard(a: set[int], b: set[int]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def signature_texts(text: str, words: int = 300) -> list[str]:
    tokens = text.split()
    if len(tokens) <= words * 2:
        return [" ".join(tokens)]
    middle = len(tokens) // 2 - words // 2
    return [" ".join(tokens[:words]), " ".join(tokens[middle:middle + words])]


def check_quality(doc: Document | None, error: str | None) -> CheckResult:
    if error or doc is None:
        return CheckResult(False, f"extraction failed: {error or 'no document'}")
    text = text_of(doc)
    words = len(text.split())
    if not doc.pages:
        return CheckResult(False, "extraction produced no pages")
    if words < MIN_WORDS:
        return CheckResult(False, f"empty or near-empty text ({words} words)")
    empty = sum(1 for p in doc.pages if not p.text.strip())
    if empty / len(doc.pages) > MAX_EMPTY_PAGE_FRACTION:
        return CheckResult(False, f"{empty} of {len(doc.pages)} pages are empty")
    visible = [c for c in text if not c.isspace()]
    alpha = sum(c.isalnum() for c in visible) / max(1, len(visible))
    replacement = text.count("�") / max(1, len(text))
    if alpha < MIN_ALPHA_RATIO or replacement > MAX_REPLACEMENT_RATIO:
        return CheckResult(False, f"garbled text (alphanumeric {alpha:.2f}, "
                                  f"replacement chars {replacement:.3f})")
    return CheckResult(True, f"{words} words, {len(doc.pages) - empty} of {len(doc.pages)} pages with text")


def check_completeness(entry: dict[str, Any], doc: Document | None, actual_bytes: int,
                       actual_sha: str) -> CheckResult:
    problems: list[str] = []
    missing = [name for name, keys in (("source", ("url", "source")), ("title", ("name", "title")),
                                        ("version/date", ("doc_version", "date", "fetched_at")))
               if not any(entry.get(k) for k in keys)]
    if missing:
        problems.append("missing metadata: " + ", ".join(missing))
    declared_bytes = entry.get("bytes")
    declared_sha = entry.get("sha256")
    if declared_bytes and int(declared_bytes) != actual_bytes:
        problems.append(f"file size {actual_bytes} differs from recorded {declared_bytes} "
                        "(truncated download)")
    elif declared_sha and declared_sha != actual_sha:
        problems.append("content hash differs from the recorded hash (corrupt or edited)")
    if doc is None or not doc.pages:
        if not problems:
            problems.append("missing metadata: page count")
    else:
        declared_pages = entry.get("pages")
        if declared_pages and len(doc.pages) < int(declared_pages):
            problems.append(f"{len(doc.pages)} pages extracted but {declared_pages} declared")
        if not entry["file"].lower().endswith(".pdf"):
            tail = text_of(doc).rstrip()
            if "[truncated]" in tail.lower() or (tail and not tail.endswith(TERMINAL)):
                problems.append("text ends mid-sentence (truncated)")
    if problems:
        return CheckResult(False, "; ".join(problems))
    return CheckResult(True, f"metadata present, {len(doc.pages) if doc else 0} page(s)")


@dataclass
class Peer:
    """A document already accepted (this run or a previous one) to compare against."""
    doc_id: str
    sha256: str
    content_hash: str
    series: str
    version: str
    vectors: list[list[float]]
    shingles: set[int] = field(default_factory=set)


def verify_documents(
    documents: list[tuple[dict[str, Any], Document | None, str | None, bytes]],
    peers: list[Peer],
    embed: Callable[[list[str]], list[list[float]]],
    near_duplicate: float = NEAR_DUPLICATE_COSINE,
) -> tuple[list[Verdict], list[Peer]]:
    """Verify documents in order. ``peers`` are previously accepted documents.

    Returns the verdicts and the full peer list (old peers plus newly accepted ones).
    """
    verdicts: list[Verdict] = []
    peers = list(peers)
    for entry, doc, error, raw in documents:
        doc_id = doc_id_for(entry["file"])
        sha = hashlib.sha256(raw).hexdigest()
        verdict = Verdict(doc_id, entry["file"], sha256=sha, series=series_for(entry),
                          version=str(entry.get("doc_version") or entry.get("date") or ""),
                          pages=len(doc.pages) if doc else 0,
                          words=len(text_of(doc).split()) if doc else 0)
        verdict.checks["quality"] = check_quality(doc, error)
        verdict.checks["completeness"] = check_completeness(entry, doc, len(raw), sha)
        text = text_of(doc) if doc else ""
        content_hash = normalised_hash(text) if text else ""
        others = [p for p in peers if p.doc_id != doc_id]
        verdict.checks["recency"] = CheckResult(True, "no newer version detected")
        # Uniqueness: exact hash first, then embedding similarity.
        vectors: list[list[float]] = []
        grams: set[int] = set()
        exact = next((p for p in others if p.sha256 == sha or
                      (content_hash and p.content_hash == content_hash)), None)
        if exact:
            verdict.checks["uniqueness"] = CheckResult(False, f"exact duplicate of {exact.doc_id}")
        elif text and verdict.checks["quality"].ok:
            vectors = embed(signature_texts(text))
            grams = shingles(text)
            best, best_peer = 0.0, None
            for peer in others:
                if not peer.vectors or (verdict.series and peer.series == verdict.series):
                    continue  # versions of one series are expected to be similar
                score = sum(max(cosine(v, w) for w in peer.vectors) for v in vectors) / len(vectors)
                if score > best:
                    best, best_peer = score, peer
            if best_peer is not None and best >= near_duplicate:
                overlap = jaccard(grams, best_peer.shingles) if best_peer.shingles else 0.0
                verdict.checks["uniqueness"] = CheckResult(
                    False, f"near-duplicate of {best_peer.doc_id} (cosine {best:.3f}, "
                           f"5-gram overlap {overlap:.2f})")
            else:
                verdict.checks["uniqueness"] = CheckResult(
                    True, "unique" + (f" (closest {best_peer.doc_id}, cosine {best:.3f})"
                                      if best_peer else ""))
        else:
            verdict.checks["uniqueness"] = CheckResult(True, "not compared (no usable text)")
        if any(not verdict.checks[name].ok for name in ("quality", "completeness", "uniqueness")):
            verdict.decision = "quarantine"
        verdicts.append(verdict)
        if verdict.decision != "quarantine":
            peers.append(Peer(doc_id, sha, content_hash, verdict.series, verdict.version,
                              vectors, grams))
    # Recency needs the whole picture: a newer version may arrive later in the same batch.
    for verdict in verdicts:
        if verdict.decision == "quarantine" or not verdict.series:
            continue
        newer = [p for p in peers if p.doc_id != verdict.doc_id and p.series == verdict.series
                 and version_key(p.version) > version_key(verdict.version)]
        if newer:
            latest = max(newer, key=lambda p: version_key(p.version))
            verdict.checks["recency"] = CheckResult(
                False, f"newer version {latest.version} ({latest.doc_id}) exists")
            verdict.decision = "archive"
    return verdicts, peers


def format_table(verdicts: list[Verdict]) -> str:
    header = f"{'document':52} {'quality':8} {'complete':8} {'recency':8} {'unique':8} decision"
    lines = [header, "-" * len(header)]
    for v in verdicts:
        cells = [("PASS" if v.checks[c].ok else "FAIL") for c in CHECKS]
        lines.append(f"{v.file[:52]:52} {cells[0]:8} {cells[1]:8} {cells[2]:8} {cells[3]:8} {v.decision}")
        for name in CHECKS:
            if not v.checks[name].ok:
                lines.append(f"    {name}: {v.checks[name].reason}")
    return "\n".join(lines)
