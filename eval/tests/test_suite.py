"""Metric maths and a full suite run against an in-memory fake API."""
import json
import random
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gate  # noqa: E402
import suite  # noqa: E402

ROW = {"relevant": [{"source": "a.pdf", "page": 3}, {"source": "b.pdf", "page": 1}]}


def hits(*pairs):
    return [{"source": s, "page": p} for s, p in pairs]


def test_rank_metrics():
    retrieved = hits(("x", 1), ("a.pdf", 3), ("y", 2), ("b.pdf", 1), ("z", 9))
    ranks = suite.rank_hits(ROW, retrieved)
    assert ranks == [2, 4]
    assert suite.recall_at(ranks, 3) == 0.5 and suite.recall_at(ranks, 5) == 1.0
    assert suite.mrr(ranks) == 0.5
    assert 0 < suite.ndcg_at(ROW, retrieved, 5) < 1
    perfect = hits(("a.pdf", 3), ("b.pdf", 1))
    assert suite.ndcg_at(ROW, perfect, 5) == pytest.approx(1.0)
    assert suite.mrr(suite.rank_hits(ROW, hits(("q", 1)))) == 0


def test_typo_is_deterministic_and_changes_text():
    q = "What is the minimum attendance requirement for undergraduate students?"
    assert suite.typo(q, random.Random(1)) == suite.typo(q, random.Random(1))
    assert suite.typo(q, random.Random(1)) != q


def test_faithfulness_requires_verbatim_quote():
    ctx = [{"chunk_id": "1", "text": "Attendance is required for exams."}]
    ok = {"answer": "Attendance is required for exams. [r.pdf / 1.21]", "context": ctx}
    bad = {"answer": "Attendance is optional. [r.pdf / 1.21]", "context": ctx}
    assert suite.faithful_extractive(ok) and not suite.faithful_extractive(bad)


def fake_api(request: httpx.Request) -> httpx.Response:
    question = json.loads(request.content)["question"].lower()
    if "parking" in question:
        body = {"answer": "x", "answered_from_context": False, "citations": [], "retrieved": [],
                "context": [], "trace_id": "t"}
    else:
        chunk = "The minimum CGPA is 2.00."
        body = {"answer": f"{chunk} [r.pdf / 5.4]", "answered_from_context": True,
                "citations": [{"source": "r.pdf", "section": "5.4", "page": 24}],
                "retrieved": [{"source": "r.pdf", "page": 24, "section": "5.4", "score": .9, "chunk_id": "c"}],
                "context": [{"chunk_id": "c", "text": chunk}], "trace_id": "t"}
    return httpx.Response(200, json=body)


def test_full_run_and_gate(tmp_path, monkeypatch):
    golden = tmp_path / "g.jsonl"
    rows = [
        {"id": "a", "question": "What CGPA avoids warning?", "type": "answerable", "batch": "A",
         "added_in": "v1", "must_abstain": False, "relevant": [{"source": "r.pdf", "page": 24}],
         "expect": "2.00"},
        {"id": "b", "question": "Monthly parking fee?", "type": "unanswerable", "batch": "A",
         "added_in": "v1", "must_abstain": True, "relevant": [], "expect": ""}]
    golden.write_text("\n".join(json.dumps(r) for r in rows))
    out = tmp_path / "out"
    transport = httpx.MockTransport(fake_api)
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real_client(transport=transport))
    monkeypatch.setattr(sys, "argv", ["suite", "--api", "http://x", "--golden", str(golden),
                                      "--out-dir", str(out), "--label", "t"])
    assert suite.main() == 0
    result = json.loads(next(out.glob("suite-t-*.json")).read_text())
    s = result["summary"]
    assert s["component.recall@5"] == 1.0 and s["e2e.abstention_correctness"] == 1.0
    assert s["e2e.faithfulness_extractive"] == 1.0 and len(result["runs"]) == 2
    cfg = json.loads(json.dumps({"recall5_max_drop": .02, "mrr_max_drop": .05, "faithfulness_min": .95,
                                 "citation_validity_min": .95, "abstention_min_vs_baseline": 0,
                                 "false_abstention_max_rise": .1, "p95_latency_max_ms": 30000}))
    assert all(c["result"] != "FAIL" for c in gate.evaluate(s, s, cfg))
    worse = dict(s, **{"component.recall@5": 0.5})
    assert any(c["result"] == "FAIL" for c in gate.evaluate(worse, s, cfg))
