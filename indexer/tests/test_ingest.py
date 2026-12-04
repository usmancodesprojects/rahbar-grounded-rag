"""End-to-end ingestion tests with a local Chroma and the offline hash embedder."""
import json
from pathlib import Path

import pytest

chromadb = pytest.importorskip("chromadb")

from pipeline import ingest  # noqa: E402
from pipeline.config import IndexerSettings  # noqa: E402

WORDS = ("student credit semester registration warning probation fee refund scholarship hostel "
         "library exam grade attendance transcript withdraw prerequisite clearance convocation").split()


def prose(seed: int, sentences: int = 40) -> str:
    out = []
    for i in range(sentences):
        out.append(" ".join(WORDS[(seed * 7 + i * 3 + j * 5) % len(WORDS)] + f"{seed}q{(i * 5 + j) % 23}"
                            for j in range(9)) + f" rule{seed}x{i}.")
    return "\n".join(out)


def md(title: str, body: str) -> str:
    return f"# {title}\n\n{body}\n"


def make_settings(tmp_path: Path, collection: str = "tcoll") -> ingest.IngestSettings:
    corpus = tmp_path / "corpus"
    corpus.mkdir(exist_ok=True)
    base = IndexerSettings(embed_model="hash", chroma_host="", chroma_port=0, collection=collection,
                           corpus_dir=str(corpus), chunk_size=60, chunk_overlap=10, ollama_url="")
    return ingest.IngestSettings(base, tmp_path / "data", "hash", 0.96)


def write(corpus: Path, files: dict[str, str], index: list[dict]) -> None:
    for name, text in files.items():
        (corpus / name).write_text(text)
    (corpus / "_index.json").write_text(json.dumps(index))


def entry(name: str, version: str, **extra) -> dict:
    return {"file": name, "name": name, "url": f"https://x/{name}", "doc_version": version, **extra}


@pytest.fixture(autouse=True)
def local_chroma(tmp_path, monkeypatch):
    monkeypatch.setenv("CHROMA_PATH", str(tmp_path / "chroma"))


def test_incremental_update_delete_archive_restore(tmp_path):
    s = make_settings(tmp_path)
    corpus = Path(s.base.corpus_dir)
    files = {"alpha.md": md("Alpha", prose(1)), "beta.md": md("Beta", prose(2)),
             "gamma-2023.md": md("Gamma", prose(3))}
    write(corpus, files, [entry("alpha.md", "2026"), entry("beta.md", "2026"),
                          entry("gamma-2023.md", "2023")])
    first = ingest.run(s)
    assert first["chunks_added"] > 0 and first["decisions"]["quarantine"] == 0

    again = ingest.run(s)                                # unchanged corpus
    assert again["chunks_added"] == 0 and again["chunks_embedded_by_model"] == 0
    assert again["documents_new_or_changed"] == []

    files["beta.md"] = md("Beta", prose(2)) + "\nA new paragraph about refund deadlines 2026.\n"
    write(corpus, files, [entry("alpha.md", "2026"), entry("beta.md", "2026"),
                          entry("gamma-2023.md", "2023")])
    changed = ingest.run(s)
    assert changed["documents_new_or_changed"] == ["beta"]
    assert 0 < changed["chunks_added"] <= 3 and changed["chunks_reused"] > 0

    (corpus / "alpha.md").unlink()                       # deletion leaves no orphans
    deleted = ingest.run(s)
    assert deleted["documents_deleted"] == ["alpha"]
    assert "alpha" not in deleted["chroma_chunks_by_doc_id"] and deleted["orphan_doc_ids"] == []

    write(corpus, {"gamma-2026.md": md("Gamma", prose(3) + " revised.")},
          [entry("beta.md", "2026"), entry("gamma-2023.md", "2023"), entry("gamma-2026.md", "2026")])
    newer = ingest.run(s)
    assert newer["status_by_doc"]["gamma-2023"] == "archived"
    assert newer["status_by_doc"]["gamma-2026"] == "active"
    coll = ingest.live_collection(s, ingest.get_client(s.base), None)
    old = coll.get(where={"doc_id": "gamma-2023"}, include=["metadatas"])["metadatas"]
    assert old and all(m["superseded"] for m in old)

    ingest.set_status(s, "gamma-2023", "active", archive_newer=True)    # rollback
    man = ingest.load_manifest(s)["docs"]
    assert man["gamma-2023"]["status"] == "active" and man["gamma-2026"]["status"] == "archived"


def test_batch_with_planted_problems(tmp_path):
    s = make_settings(tmp_path, "bcoll")
    corpus = Path(s.base.corpus_dir)
    base = prose(4, 60)
    files = {"policy.md": md("Policy", base),
             "policy-copy.md": md("Policy", base),                          # exact duplicate
             "policy-near.md": md("Policy", base.replace("rule4x1.", "rule4x1 slightly edited.")),
             "cut.md": md("Cut", prose(5, 30))[:-25],                       # truncated
             "nometa.md": md("NoMeta", prose(6)),                           # missing metadata
             "garbled.md": "��#@!%^&*()_+ " * 80,
             "empty.md": " \n",
             "other.md": md("Other", prose(9, 50))}
    index = [entry("policy.md", "2026"), entry("policy-copy.md", "2026"),
             entry("policy-near.md", "2026"), entry("cut.md", "2026"),
             {"file": "nometa.md"}, entry("garbled.md", "2026"), entry("empty.md", "2026"),
             entry("other.md", "2026")]
    write(corpus, files, index)
    report = ingest.run(s)
    verdict = {v["doc_id"]: v for v in report["verification"]}
    assert verdict["policy"]["decision"] == "accept" and verdict["other"]["decision"] == "accept"
    assert "exact duplicate" in verdict["policy-copy"]["checks"]["uniqueness"]["reason"]
    assert "near-duplicate" in verdict["policy-near"]["checks"]["uniqueness"]["reason"]
    assert verdict["cut"]["checks"]["completeness"]["result"] == "fail"
    assert verdict["nometa"]["checks"]["completeness"]["result"] == "fail"
    assert verdict["garbled"]["checks"]["quality"]["result"] == "fail"
    assert verdict["empty"]["checks"]["quality"]["result"] == "fail"
    quarantined = {p.name for p in (s.root / "quarantine").iterdir()}
    assert {"policy-copy.md", "policy-near.md", "cut.md", "nometa.md", "garbled.md"} <= quarantined
    assert set(report["chroma_chunks_by_doc_id"]) == {"policy", "other"}
