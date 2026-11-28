"""RAGOps ingestion Job: verify, then incrementally update the data lake and the index.

    python -m pipeline.ingest run                        # verify + incremental update
    python -m pipeline.ingest run --verify-only          # report only, write nothing
    python -m pipeline.ingest restore --doc-id ID [--archive-newer]   # rollback an archived version
    python -m pipeline.ingest archive --doc-id ID
    python -m pipeline.ingest count [--doc-id ID]        # chunks per document id in the vector store

The Job is the only writer to the vector store. State lives on the data volume:

    <DATA_DIR>/<collection>/lake/        accepted documents (copies of the incoming files)
    <DATA_DIR>/<collection>/quarantine/  documents that failed verification
    <DATA_DIR>/<collection>/archive/     superseded versions, restorable
    <DATA_DIR>/<collection>/state/manifest.json
    <DATA_DIR>/<collection>/reports/     verification and ingestion reports
    <DATA_DIR>/_cache/                   extraction and embedding caches (shared)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from .chunk import chunk
from .clean import clean
from .config import IndexerSettings, get_settings
from .models import Chunk, Document, Page
from .store import get_client
from .verify import (CHECKS, Peer, doc_id_for, format_table, normalised_hash, signature_texts,
                     text_of, verify_documents, version_key)

RUN_ID = uuid4().hex[:12]
EXTRACT_VERSION = "1"
SUFFIXES = {".pdf", ".md", ".html", ".txt"}


def log(msg: str, **fields: object) -> None:
    print(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "logger": "rahbar.ingest", "request_id": RUN_ID, "msg": msg, **fields}),
          flush=True)


# ----------------------------------------------------------------------------- settings

@dataclass(frozen=True)
class IngestSettings:
    base: IndexerSettings
    data_dir: Path
    embed_backend: str
    near_duplicate: float

    @property
    def root(self) -> Path:
        return self.data_dir / self.base.collection

    @property
    def live_name(self) -> str:
        return f"live-{self.base.collection}"

    def fingerprint(self) -> str:
        return f"{self.base.embed_model}|{self.base.chunk_size}|{self.base.chunk_overlap}"


def load_settings() -> IngestSettings:
    return IngestSettings(
        base=get_settings(), data_dir=Path(os.environ.get("DATA_DIR", "/data")),
        embed_backend=os.environ.get("EMBED_BACKEND", "ollama"),
        near_duplicate=float(os.environ.get("NEAR_DUPLICATE_COSINE", "0.96")))


# ----------------------------------------------------------------------------- embeddings

def hash_vector(text: str, dim: int = 256) -> list[float]:
    """Deterministic offline embedding (tests only): hashed bag of words, L2-normalised."""
    vec = [0.0] * dim
    for word in text.lower().split():
        h = int.from_bytes(hashlib.sha1(word.encode()).digest()[:4], "big")
        vec[h % dim] += 1.0 if (h >> 16) & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class Embedder:
    """Embeds document-side text with a persistent cache; counts what really hit the model."""

    def __init__(self, settings: IngestSettings) -> None:
        self.settings = settings
        self.model_calls = 0       # texts actually sent to the embedding model
        self.cache_hits = 0
        cache = settings.data_dir / "_cache"
        cache.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(cache / "embeddings.sqlite"))
        self.db.execute("CREATE TABLE IF NOT EXISTS emb (k TEXT PRIMARY KEY, v TEXT)")

    def _key(self, text: str) -> str:
        return hashlib.sha256(f"{self.settings.base.embed_model}\0{text}".encode()).hexdigest()

    def _call(self, texts: list[str]) -> list[list[float]]:
        if self.settings.embed_backend == "hash":
            return [hash_vector(t) for t in texts]
        from .embed import embed

        return embed(texts, self.settings.base)

    def __call__(self, texts: list[str]) -> list[list[float]]:
        keys = [self._key(t) for t in texts]
        found: dict[str, list[float]] = {}
        for key in set(keys):
            row = self.db.execute("SELECT v FROM emb WHERE k=?", (key,)).fetchone()
            if row:
                found[key] = json.loads(row[0])
        missing = list(dict.fromkeys(t for t, k in zip(texts, keys, strict=True) if k not in found))
        self.cache_hits += len(texts) - len(missing)
        if missing:
            self.model_calls += len(missing)
            for text, vector in zip(missing, self._call(missing), strict=True):
                found[self._key(text)] = vector
                self.db.execute("INSERT OR REPLACE INTO emb VALUES (?, ?)",
                                (self._key(text), json.dumps(vector)))
            self.db.commit()
        return [found[k] for k in keys]


# ----------------------------------------------------------------------------- discovery

def discover_entries(corpus_dir: str) -> list[dict[str, Any]]:
    """Entries from every ``_index*.json`` plus any unindexed file (which will fail metadata)."""
    root = Path(corpus_dir)
    entries: dict[str, dict[str, Any]] = {}
    for index in sorted(root.glob("_index*.json")):
        for entry in json.loads(index.read_text(encoding="utf-8")):
            entries[entry["file"]] = entry
    for path in sorted(root.glob("*")):
        if (path.suffix.lower() in SUFFIXES and path.name not in entries
                and not path.name.lower().startswith("readme")):
            entries[path.name] = {"file": path.name}
    return [e for e in entries.values() if (root / e["file"]).exists()]


def entry_fingerprint(entry: dict[str, Any], sha: str, settings: IngestSettings) -> str:
    keep = {k: entry.get(k) for k in ("name", "url", "doc_version", "date", "superseded",
                                      "series", "pages", "bytes", "sha256")}
    return hashlib.sha256(json.dumps([sha, keep, settings.fingerprint()],
                                     sort_keys=True).encode()).hexdigest()


def extract_cached(path: Path, entry: dict[str, Any], sha: str,
                   settings: IngestSettings) -> tuple[Document | None, str | None]:
    cache = settings.data_dir / "_cache" / "extract"
    cache.mkdir(parents=True, exist_ok=True)
    cached = cache / f"{sha}-{EXTRACT_VERSION}.json"
    version = str(entry.get("doc_version") or "unknown")
    superseded = bool(entry.get("superseded", False))
    if cached.exists():
        pages = [Page(**p) for p in json.loads(cached.read_text())]
        return Document(path.name, version, superseded, pages), None
    try:
        from .extract import extract

        doc = clean(extract(str(path), version, superseded))
    except Exception as exc:  # corrupt or unreadable files are a verification outcome
        return None, f"{type(exc).__name__}: {str(exc)[:120]}"
    cached.write_text(json.dumps([p.__dict__ for p in doc.pages]))
    return doc, None


# ----------------------------------------------------------------------------- manifest

def manifest_path(settings: IngestSettings) -> Path:
    return settings.root / "state" / "manifest.json"


def load_manifest(settings: IngestSettings) -> dict[str, Any]:
    path = manifest_path(settings)
    if path.exists():
        return json.loads(path.read_text())
    return {"version": 1, "docs": {}, "generation": None}


def save_manifest(settings: IngestSettings, manifest: dict[str, Any]) -> None:
    path = manifest_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, indent=1, sort_keys=True))
    tmp.replace(path)


def move_file(settings: IngestSettings, name: str, src: str, dst: str, copy_from: Path | None = None) -> None:
    target = settings.root / dst
    target.mkdir(parents=True, exist_ok=True)
    source = settings.root / src / name if src else copy_from
    if source is None or not source.exists():
        return
    if src:
        shutil.move(str(source), str(target / name))
    else:
        shutil.copy2(source, target / name)


# ----------------------------------------------------------------------------- chroma

def live_collection(settings: IngestSettings, client: Any, dimension: int | None) -> Any:
    try:
        return client.get_collection(settings.live_name, embedding_function=None)
    except Exception:
        if dimension is None:
            raise
        return client.create_collection(
            settings.live_name, embedding_function=None,
            metadata={"embed_model": settings.base.embed_model, "dimension": dimension,
                      "hnsw:space": "cosine"})


def publish_pointer(settings: IngestSettings, client: Any, dimension: int) -> str:
    generation = uuid4().hex
    pointer = client.get_or_create_collection(settings.base.collection, embedding_function=None)
    pointer.modify(metadata={"embed_model": settings.base.embed_model, "dimension": dimension,
                             "generation": generation, "active_collection": settings.live_name})
    return generation


def chunk_metadata(c: Chunk, doc_id: str, series: str, status: str) -> dict[str, Any]:
    meta = c.metadata()
    meta.update({"doc_id": doc_id, "series": series, "archived": status == "archived",
                 "superseded": c.superseded or status == "archived"})
    return meta


def stable_ids(chunks: list[Chunk], doc_id: str) -> list[Chunk]:
    """IDs depend on document, version, page, section, text and occurrence, not position."""
    seen: dict[str, int] = {}
    out = []
    for c in chunks:
        base = f"{doc_id}\0{c.doc_version}\0{c.page}\0{c.section}\0{c.text}"
        n = seen.get(base, 0)
        seen[base] = n + 1
        c.id = hashlib.sha256(f"{base}\0{n}".encode()).hexdigest()
        out.append(c)
    return out


def counts_by_doc(collection: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    offset = 0
    while True:
        batch = collection.get(include=["metadatas"], limit=500, offset=offset)
        if not batch["ids"]:
            break
        for meta in batch["metadatas"]:
            key = (meta or {}).get("doc_id", "<none>")
            counts[key] = counts.get(key, 0) + 1
        offset += len(batch["ids"])
    return counts


# ----------------------------------------------------------------------------- run

def run(settings: IngestSettings, verify_only: bool = False,
        embedder: Embedder | None = None) -> dict[str, Any]:
    started = time.perf_counter()
    root = settings.root
    for sub in ("lake", "quarantine", "archive", "state", "reports"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(settings)
    docs: dict[str, Any] = manifest["docs"]
    embedder = embedder or Embedder(settings)
    corpus = Path(settings.base.corpus_dir)
    entries = discover_entries(settings.base.corpus_dir)
    present = {doc_id_for(e["file"]) for e in entries}

    unchanged: list[str] = []
    todo: list[tuple[dict[str, Any], Document | None, str | None, bytes]] = []
    changed_ids: set[str] = set()
    for entry in entries:
        raw = (corpus / entry["file"]).read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        doc_id = doc_id_for(entry["file"])
        fp = entry_fingerprint(entry, sha, settings)
        old = docs.get(doc_id)
        if old and old.get("fingerprint") == fp:
            unchanged.append(doc_id)
            continue
        doc, error = extract_cached(corpus / entry["file"], entry, sha, settings)
        todo.append((entry, doc, error, raw))
        if old:
            changed_ids.add(doc_id)

    # Peers: previously accepted documents that are not being re-verified now.
    peers = [Peer(i, d["sha256"], d.get("content_hash", ""), d["series"], d["doc_version"],
                  d.get("signature", []))
             for i, d in docs.items()
             if i in unchanged and d["status"] in ("active", "archived")]
    verdicts, _ = verify_documents(todo, peers, embedder, settings.near_duplicate)
    index_flags = {doc_id_for(e["file"]): bool(e.get("superseded")) for e, *_ in todo}
    for v in verdicts:   # the corpus index may itself declare a version superseded
        if v.decision == "accept" and index_flags.get(v.doc_id):
            v.checks["recency"].ok = False
            v.checks["recency"].reason = "marked superseded in the corpus index"
            v.decision = "archive"

    report: dict[str, Any] = {
        "run_id": RUN_ID, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "collection": settings.base.collection, "embed_model": settings.base.embed_model,
        "chunk_size": settings.base.chunk_size, "chunk_overlap": settings.base.chunk_overlap,
        "near_duplicate_cosine": settings.near_duplicate, "verify_only": verify_only,
        "documents_seen": len(entries), "unchanged": sorted(unchanged),
        "verification": [v.to_dict() for v in verdicts]}
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    print(format_table(verdicts) if verdicts else "no new or changed documents", flush=True)
    if verify_only:
        (root / "reports" / f"verify-{ts}.json").write_text(json.dumps(report, indent=1))
        return report

    client = get_client(settings.base)
    stats = {"chunks_added": 0, "chunks_deleted": 0, "chunks_reused": 0,
             "chunks_metadata_updated": 0}
    collection: Any = None
    dimension = None
    try:
        collection = live_collection(settings, client, None)
        dimension = int(collection.metadata["dimension"])
    except Exception:
        pass

    def ensure(dim: int) -> Any:
        nonlocal collection, dimension
        if collection is None:
            collection = live_collection(settings, client, dim)
            dimension = dim
        return collection

    # --- deleted documents: no orphan chunks may remain
    deleted = [i for i in docs if i not in present]
    for doc_id in deleted:
        if collection is not None:
            existing = collection.get(where={"doc_id": doc_id}, include=[])["ids"]
            if existing:
                collection.delete(ids=existing)
            stats["chunks_deleted"] += len(existing)
        for sub in ("lake", "archive", "quarantine"):
            f = root / sub / docs[doc_id]["file"]
            if f.exists():
                f.unlink()
        log("document deleted", doc_id=doc_id)
        del docs[doc_id]

    # --- new / changed documents
    by_id = {v.doc_id: v for v in verdicts}
    for entry, doc, error, raw in todo:
        doc_id = doc_id_for(entry["file"])
        v = by_id[doc_id]
        old = docs.get(doc_id)
        record: dict[str, Any] = {
            "file": entry["file"], "sha256": v.sha256, "series": v.series,
            "doc_version": v.version or "unknown", "pages": v.pages, "words": v.words,
            "title": entry.get("name") or entry.get("title") or "",
            "fingerprint": entry_fingerprint(entry, v.sha256, settings),
            "verified_at": report["started"], "decision": v.decision,
            "reasons": {n: v.checks[n].reason for n in CHECKS if not v.checks[n].ok},
            "chunk_ids": [], "content_hash": ""}
        if doc is not None:
            record["content_hash"] = normalised_hash(text_of(doc))
            sig = signature_texts(text_of(doc))
            record["signature"] = embedder(sig) if v.decision != "quarantine" else []
        old_ids = list(old["chunk_ids"]) if old else []
        if v.decision == "quarantine":
            record["status"] = "quarantined"
            move_file(settings, entry["file"], "", "quarantine", corpus / entry["file"])
            if old_ids and collection is not None:
                collection.delete(ids=old_ids)
                stats["chunks_deleted"] += len(old_ids)
            for sub in ("lake", "archive"):
                f = root / sub / entry["file"]
                if f.exists():
                    f.unlink()
        else:
            assert doc is not None
            status = "archived" if v.decision == "archive" else "active"
            record["status"] = status
            pieces = stable_ids(chunk(doc, settings.base.chunk_size, settings.base.chunk_overlap),
                                doc_id)
            if not pieces:
                raise ValueError(f"no indexable passages from {entry['file']}")
            new_ids = [c.id for c in pieces]
            keep = set(new_ids) & set(old_ids)
            stale = [i for i in old_ids if i not in set(new_ids)]
            fresh = [c for c in pieces if c.id not in keep]
            if fresh:
                vectors = embedder([c.text for c in fresh])
                coll = ensure(len(vectors[0]))
                for start in range(0, len(fresh), 100):
                    batch = fresh[start:start + 100]
                    coll.add(ids=[c.id for c in batch], documents=[c.text for c in batch],
                             metadatas=[chunk_metadata(c, doc_id, v.series, status) for c in batch],
                             embeddings=vectors[start:start + len(batch)])
            if stale and collection is not None:
                collection.delete(ids=stale)
            if keep and collection is not None:
                kept = [c for c in pieces if c.id in keep]
                for start in range(0, len(kept), 100):
                    batch = kept[start:start + 100]
                    collection.update(ids=[c.id for c in batch],
                                      metadatas=[chunk_metadata(c, doc_id, v.series, status)
                                                 for c in batch])
                stats["chunks_metadata_updated"] += len(kept)
            stats["chunks_added"] += len(fresh)
            stats["chunks_deleted"] += len(stale)
            stats["chunks_reused"] += len(keep)
            record["chunk_ids"] = new_ids
            record["chunks"] = len(new_ids)
            for sub in ("lake", "archive", "quarantine"):
                f = root / sub / entry["file"]
                if f.exists():
                    f.unlink()
            move_file(settings, entry["file"], "", "archive" if status == "archived" else "lake",
                      corpus / entry["file"])
        docs[doc_id] = record
        log("document processed", doc_id=doc_id, decision=v.decision, status=record["status"],
            chunks=len(record["chunk_ids"]))

    # --- a newer accepted version archives its older siblings (they stay restorable)
    for doc_id, d in docs.items():
        if d["status"] != "active" or not d.get("series"):
            continue
        newer = [o for i, o in docs.items() if i != doc_id and o["status"] == "active"
                 and o.get("series") == d["series"]
                 and version_key(o["doc_version"]) > version_key(d["doc_version"])]
        if newer and collection is not None:
            ids = d["chunk_ids"]
            for start in range(0, len(ids), 100):
                got = collection.get(ids=ids[start:start + 100], include=["metadatas"])
                collection.update(ids=got["ids"], metadatas=[
                    {**m, "superseded": True, "archived": True} for m in got["metadatas"]])
            d["status"] = "archived"
            d["reasons"] = {"recency": f"newer version {newer[0]['doc_version']} arrived"}
            move_file(settings, d["file"], "lake", "archive")
            log("document archived", doc_id=doc_id, superseded_by=newer[0]["doc_version"])

    # --- publish and prove
    changed = bool(todo or deleted)
    if collection is not None and dimension is not None and (changed or not manifest.get("generation")):
        manifest["generation"] = publish_pointer(settings, client, dimension)
    manifest["settings"] = settings.fingerprint()
    save_manifest(settings, manifest)
    per_doc = counts_by_doc(collection) if collection is not None else {}
    orphans = sorted(set(per_doc) - set(docs))
    report.update({
        **stats, "chunks_embedded_by_model": embedder.model_calls,
        "embedding_cache_hits": embedder.cache_hits,
        "documents_new_or_changed": [doc_id_for(e["file"]) for e, *_ in todo],
        "documents_deleted": deleted, "documents_changed": sorted(changed_ids),
        "decisions": {d: sum(1 for v in verdicts if v.decision == d)
                      for d in ("accept", "archive", "quarantine")},
        "chroma_chunks_total": sum(per_doc.values()), "chroma_chunks_by_doc_id": per_doc,
        "orphan_doc_ids": orphans, "generation": manifest.get("generation"),
        "status_by_doc": {i: d["status"] for i, d in sorted(docs.items())},
        "seconds": round(time.perf_counter() - started, 1)})
    (root / "reports" / f"verify-{ts}.json").write_text(json.dumps(
        {k: report[k] for k in ("run_id", "started", "verification", "unchanged")}, indent=1))
    (root / "reports" / f"ingest-{ts}.json").write_text(json.dumps(report, indent=1))
    summary = {k: report[k] for k in (
        "documents_seen", "chunks_added", "chunks_deleted", "chunks_reused",
        "chunks_embedded_by_model", "embedding_cache_hits", "chroma_chunks_total",
        "decisions", "orphan_doc_ids", "seconds")}
    log("ingestion finished", **summary)
    return report


def set_status(settings: IngestSettings, doc_id: str, status: str, archive_newer: bool = False) -> dict[str, Any]:
    manifest = load_manifest(settings)
    docs = manifest["docs"]
    if doc_id not in docs:
        raise SystemExit(f"unknown document id {doc_id}")
    client = get_client(settings.base)
    collection = live_collection(settings, client, None)
    changed: list[str] = []

    def flip(i: str, to: str) -> None:
        d = docs[i]
        if d["status"] == to or d["status"] == "quarantined":
            return
        ids = d["chunk_ids"]
        for start in range(0, len(ids), 100):
            batch = collection.get(ids=ids[start:start + 100], include=["metadatas"])
            collection.update(ids=batch["ids"], metadatas=[
                {**m, "superseded": to == "archived", "archived": to == "archived"}
                for m in batch["metadatas"]])
        move_file(settings, d["file"], "lake" if to == "archived" else "archive",
                  "archive" if to == "archived" else "lake")
        d["status"] = to
        changed.append(f"{i}->{to}")

    flip(doc_id, status)
    if status == "active" and archive_newer:
        base = docs[doc_id]
        for i, d in docs.items():
            if (i != doc_id and d.get("series") == base["series"] and d["status"] == "active"
                    and version_key(d["doc_version"]) > version_key(base["doc_version"])):
                flip(i, "archived")
    if changed:
        manifest["generation"] = publish_pointer(settings, client, int(collection.metadata["dimension"]))
    save_manifest(settings, manifest)
    log("status changed", changed=changed)
    return {"changed": changed, "chunks_by_doc": counts_by_doc(collection)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RAGOps ingestion: verify and update")
    sub = parser.add_subparsers(dest="cmd")
    p_run = sub.add_parser("run")
    p_run.add_argument("--verify-only", action="store_true")
    p_restore = sub.add_parser("restore")
    p_restore.add_argument("--doc-id", required=True)
    p_restore.add_argument("--archive-newer", action="store_true")
    p_archive = sub.add_parser("archive")
    p_archive.add_argument("--doc-id", required=True)
    p_count = sub.add_parser("count")
    p_count.add_argument("--doc-id")
    args = parser.parse_args(argv)
    settings = load_settings()
    try:
        if args.cmd in (None, "run"):
            result: Any = run(settings, verify_only=getattr(args, "verify_only", False))
            print(json.dumps({k: v for k, v in result.items()
                              if k not in ("verification", "chroma_chunks_by_doc_id")}, indent=1))
            print(json.dumps({"chroma_chunks_by_doc_id": result.get("chroma_chunks_by_doc_id", {})},
                             indent=1))
        elif args.cmd == "restore":
            result = set_status(settings, args.doc_id, "active", args.archive_newer)
            print(json.dumps(result, indent=1))
        elif args.cmd == "archive":
            print(json.dumps(set_status(settings, args.doc_id, "archived"), indent=1))
        elif args.cmd == "count":
            coll = live_collection(settings, get_client(settings.base), None)
            counts = counts_by_doc(coll)
            print(json.dumps({args.doc_id: counts.get(args.doc_id, 0)} if args.doc_id else counts,
                             indent=1))
    except SystemExit:
        raise
    except Exception as exc:
        log("ingestion failed", error=f"{type(exc).__name__}: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
