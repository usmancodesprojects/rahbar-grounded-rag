#!/usr/bin/env python3
"""Query coverage (paper 4.2.7): do the golden questions still look like real usage?

    python eval/coverage.py --ollama http://localhost:11434 --versions v1             # before
    python eval/coverage.py --ollama http://localhost:11434 --versions v1,v2          # after

For every live query we find the most similar golden question (cosine of query embeddings). A live
query is *covered* if that similarity >= --threshold. Exit code 1 if the covered share is below
--min-coverage (the paper's example flags a gap when fewer than 85 percent reach the score).
`--calibrate` prints the accuracy of every threshold against the hand labels (expected_covered).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
from collections import Counter
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
STOP = set("the a an of to in on for and or is are do does did i my me we you it be can how what which when "
           "will if at by with from as that this there their has have get any".split())


def cosine(a: list[float], b: list[float]) -> float:
    d = math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / d if d else 0.0


class Embedder:
    def __init__(self, ollama: str, model: str, cache: Path) -> None:
        self.ollama, self.model, self.cache = ollama, model, cache
        self.store: dict[str, list[float]] = json.loads(cache.read_text()) if cache.exists() else {}

    def __call__(self, texts: list[str]) -> list[list[float]]:
        keys = [hashlib.sha256(f"{self.model}|{t}".encode()).hexdigest() for t in texts]
        missing = [(k, t) for k, t in zip(keys, texts, strict=True) if k not in self.store]
        for start in range(0, len(missing), 16):
            batch = missing[start:start + 16]
            r = httpx.post(f"{self.ollama.rstrip('/')}/api/embed", timeout=120, json={
                "model": self.model, "input": ["search_query: " + t for _, t in batch]})
            r.raise_for_status()
            for (k, _), v in zip(batch, r.json()["embeddings"], strict=True):
                self.store[k] = v
        if missing:
            self.cache.write_text(json.dumps(self.store))
        return [self.store[k] for k in keys]


def keywords(texts: list[str], n: int = 2) -> str:
    words = Counter(w for t in texts for w in re.findall(r"[a-z]{4,}", t.lower()) if w not in STOP)
    return ", ".join(w for w, _ in words.most_common(n)) or "misc"


def group(items: list[dict], vectors: list[list[float]], threshold: float = 0.72) -> list[list[dict]]:
    clusters: list[list[int]] = []
    for i, v in enumerate(vectors):
        for c in clusters:
            if any(cosine(v, vectors[j]) >= threshold for j in c):
                c.append(i)
                break
        else:
            clusters.append([i])
    return [[items[i] for i in c] for c in clusters]


def analyse(live: list[dict], golden: list[dict], embed, threshold: float) -> dict:
    gv = embed([g["question"] for g in golden])
    lv = embed([q["query"] for q in live])
    rows = []
    for q, v in zip(live, lv, strict=True):
        best = max(range(len(golden)), key=lambda i: cosine(v, gv[i]))
        rows.append({"query": q["query"], "best_golden": golden[best]["id"],
                     "best_question": golden[best]["question"], "similarity": cosine(v, gv[best]),
                     "expected_covered": q.get("expected_covered"), "topic": q.get("topic")})
    covered = [r for r in rows if r["similarity"] >= threshold]
    gaps = [r for r in rows if r["similarity"] < threshold]
    gap_vectors = [lv[live.index(next(q for q in live if q["query"] == r["query"]))] for r in gaps]
    topics = [{"topic": keywords([r["query"] for r in grp]), "hand_label": Counter(
        r["topic"] for r in grp).most_common(1)[0][0], "queries": [r["query"] for r in grp]}
        for grp in group(gaps, gap_vectors)]
    return {"threshold": threshold, "live_queries": len(rows), "golden_questions": len(golden),
            "covered": len(covered), "coverage": len(covered) / len(rows), "rows": rows,
            "uncovered": [r["query"] for r in gaps], "uncovered_topics": topics}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ollama", required=True)
    ap.add_argument("--embed-model", default="nomic-embed-text:v1.5")
    ap.add_argument("--live", default=str(HERE / "live_queries.jsonl"))
    ap.add_argument("--golden", default=str(HERE / "golden.jsonl"))
    ap.add_argument("--versions", default="v1")
    ap.add_argument("--batches", default="A,B")
    ap.add_argument("--threshold", type=float, default=0.78)
    ap.add_argument("--min-coverage", type=float, default=0.85)
    ap.add_argument("--calibrate", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--cache", default=str(HERE / "results" / "embedding-cache.json"))
    args = ap.parse_args()
    live = [json.loads(x) for x in Path(args.live).read_text().splitlines() if x.strip()]
    versions, batches = set(args.versions.split(",")), set(args.batches.split(","))
    golden = [g for g in map(json.loads, Path(args.golden).read_text().splitlines())
              if g["added_in"] in versions and g["batch"] in batches]
    Path(args.cache).parent.mkdir(parents=True, exist_ok=True)
    embed = Embedder(args.ollama, args.embed_model, Path(args.cache))
    result = analyse(live, golden, embed, args.threshold)
    if args.calibrate:
        print("threshold  accuracy vs hand labels")
        for t in [x / 100 for x in range(60, 96, 2)]:
            ok = sum((r["similarity"] >= t) == r["expected_covered"] for r in result["rows"])
            print(f"  {t:.2f}     {ok / len(result['rows']):.3f}")
    print(f"golden versions {sorted(versions)}: {len(golden)} golden questions, "
          f"{result['live_queries']} live queries, threshold {args.threshold}")
    print(f"COVERAGE {result['coverage']:.1%} ({result['covered']}/{result['live_queries']}); "
          f"required {args.min_coverage:.0%}")
    for t in result["uncovered_topics"]:
        print(f"  gap topic [{t['topic']}] (hand label: {t['hand_label']}): " + " | ".join(t["queries"]))
    if args.out:
        Path(args.out).write_text(json.dumps({**result, "timestamp": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
                                              "versions": sorted(versions), "min_coverage": args.min_coverage}, indent=1))
    return 0 if result["coverage"] >= args.min_coverage else 1


if __name__ == "__main__":
    sys.exit(main())
