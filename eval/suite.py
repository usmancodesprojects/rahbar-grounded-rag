#!/usr/bin/env python3
"""The RAGOps evaluation suite (Part B). One command runs all three levels, twice, and writes a
timestamped result file.

    python eval/suite.py --api http://api:8000 --ollama http://host.minikube.internal:11434 \
        --label baseline --out-dir eval/results

Levels (paper Table 1):
  module     the embedding model: paraphrase vs unrelated cosine, time per text, determinism
  component  retrieval: recall@3, recall@5, MRR, nDCG@5, and the same under typo noise
  e2e        answers: faithfulness, abstention, citations, latency p50/p95

The API is called with X-Bypass-Cache so the semantic cache cannot hide retrieval changes.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import sys
import time
from pathlib import Path
from statistics import mean

import httpx

HERE = Path(__file__).resolve().parent
EMBED_PREFIX = "search_document: "


# ------------------------------------------------------------------------------------ golden

def load_golden(path: Path, batches: set[str], versions: set[str]) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [r for r in rows if r["batch"] in batches and r["added_in"] in versions]


# ------------------------------------------------------------------------------------ metrics

def norm(text: str) -> str:
    return " ".join(text.translate(str.maketrans({"’": "'", "‘": "'", "“": '"',
                                                  "”": '"'})).split()).casefold()


def target_sets(row: dict) -> list[set[tuple[str, int]]]:
    """One acceptable-set per ground-truth target: the page itself plus declared alternatives."""
    out = []
    for r in row["relevant"]:
        acceptable = {(r["source"], r["page"])}
        acceptable |= {(a["source"], a["page"]) for a in r.get("alt", [])}
        out.append(acceptable)
    return out


def rank_hits(row: dict, retrieved: list[dict]) -> list[int | None]:
    """For each target, the 1-based rank of its first hit (None if absent)."""
    ranks: list[int | None] = []
    for acceptable in target_sets(row):
        rank = next((i for i, hit in enumerate(retrieved, 1)
                     if (hit["source"], hit.get("page")) in acceptable), None)
        ranks.append(rank)
    return ranks


def recall_at(ranks: list[int | None], k: int) -> float:
    return sum(r is not None and r <= k for r in ranks) / len(ranks)


def mrr(ranks: list[int | None]) -> float:
    found = [r for r in ranks if r is not None]
    return 1.0 / min(found) if found else 0.0


def ndcg_at(row: dict, retrieved: list[dict], k: int = 5) -> float:
    sets = target_sets(row)
    gains, used = [], set()
    for i, hit in enumerate(retrieved[:k]):
        gain = 0
        for t, acceptable in enumerate(sets):
            if t not in used and (hit["source"], hit.get("page")) in acceptable:
                used.add(t)
                gain = 1
                break
        gains.append(gain)
    dcg = sum(g / math.log2(i + 2) for i, g in enumerate(gains))
    ideal = sum(1 / math.log2(i + 2) for i in range(min(len(sets), k)))
    return dcg / ideal if ideal else 0.0


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    pos = q * (len(ordered) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def avg(values: list[float]) -> float | None:
    return mean(values) if values else None


def typo(text: str, rng: random.Random, rate: float = 0.3) -> str:
    words = text.split(" ")
    for i, word in enumerate(words):
        core = re.sub(r"\W", "", word)
        if len(core) > 4 and rng.random() < rate:
            j = rng.randrange(1, len(word) - 2)
            words[i] = word[:j] + word[j + 1] + word[j] + word[j + 2:]
    return " ".join(words)


def lines_of(answer: str) -> list[str]:
    out = []
    for line in filter(str.strip, answer.splitlines()):
        quote, sep, _ = line.strip().rpartition(" [")
        out.append((quote if sep else line).strip(' "“”'))
    return out


def faithful_extractive(response: dict) -> bool:
    """Every displayed answer line is a verbatim quote of a retrieved chunk."""
    chunks = [norm(c["text"]) for c in (response.get("context") or [])]
    lines = lines_of(response["answer"])
    return bool(lines) and all(any(norm(line).removesuffix(".") in chunk for chunk in chunks)
                               for line in lines)


# ------------------------------------------------------------------------------------ clients

def ask(client: httpx.Client, api: str, question: str, retrieval_only: bool = False) -> tuple[dict, float]:
    headers = {"X-Bypass-Cache": "1", "X-Include-Context": "1"}
    if retrieval_only:
        headers["X-Retrieval-Only"] = "1"
    started = time.perf_counter()
    response = client.post(f"{api.rstrip('/')}/api/ask", json={"question": question},
                           headers=headers, timeout=180)
    elapsed = (time.perf_counter() - started) * 1000
    response.raise_for_status()
    return response.json(), elapsed


def embed(client: httpx.Client, ollama: str, model: str, texts: list[str]) -> list[list[float]]:
    response = client.post(f"{ollama.rstrip('/')}/api/embed",
                           json={"model": model, "input": [EMBED_PREFIX + t for t in texts],
                                 "truncate": False}, timeout=120)
    response.raise_for_status()
    return response.json()["embeddings"]


def cosine(a: list[float], b: list[float]) -> float:
    d = math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / d if d else 0.0


def judge(client: httpx.Client, ollama: str, model: str, question: str, answer: str,
          context: list[dict], seed: int) -> bool | None:
    """LLM judge: is the answer supported by the context and does it address the question?"""
    prompt = (
        "You are a strict grader. CONTEXT is retrieved text. ANSWER is a reply to QUESTION.\n"
        'Reply with JSON {"supported": true or false}. "supported" is true only if the ANSWER '
        "is stated in the CONTEXT and directly addresses the QUESTION.\n\n"
        f"QUESTION: {question}\nANSWER: {answer}\nCONTEXT:\n"
        + "\n".join(f"- {c['text'][:600]}" for c in context[:3]))
    try:
        response = client.post(f"{ollama.rstrip('/')}/api/chat", timeout=180, json={
            "model": model, "stream": False, "format": "json",
            "options": {"temperature": 0, "seed": seed, "num_predict": 20},
            "messages": [{"role": "user", "content": prompt}]})
        response.raise_for_status()
        return bool(json.loads(response.json()["message"]["content"]).get("supported"))
    except Exception:
        return None


# ------------------------------------------------------------------------------------ levels

def module_level(client: httpx.Client, ollama: str, model: str) -> dict:
    pairs = json.loads((HERE / "embedding_pairs.json").read_text())
    texts = sorted({t for group in pairs.values() for pair in group for t in pair})
    started = time.perf_counter()
    vectors = dict(zip(texts, embed(client, ollama, model, texts), strict=True))
    per_text_ms = (time.perf_counter() - started) * 1000 / len(texts)
    sims = {name: [cosine(vectors[a], vectors[b]) for a, b in group] for name, group in pairs.items()}
    probe = texts[:12]
    first, second = embed(client, ollama, model, probe), embed(client, ollama, model, probe)
    worst = max(abs(x - y) for u, v in zip(first, second, strict=True) for x, y in zip(u, v, strict=True))
    return {"paraphrase_pairs": len(sims["paraphrase"]), "unrelated_pairs": len(sims["unrelated"]),
            "paraphrase_mean_cosine": mean(sims["paraphrase"]),
            "unrelated_mean_cosine": mean(sims["unrelated"]),
            "gap": mean(sims["paraphrase"]) - mean(sims["unrelated"]),
            "paraphrase_min_cosine": min(sims["paraphrase"]), "unrelated_max_cosine": max(sims["unrelated"]),
            "embed_ms_per_text": per_text_ms, "determinism_max_abs_diff": worst,
            "dimension": len(first[0])}


def retrieval_metrics(rows: list[dict], responses: dict[str, dict]) -> dict:
    scored = [r for r in rows if r["relevant"] and not r["must_abstain"]]
    per = []
    for row in scored:
        retrieved = responses[row["id"]]["retrieved"]
        ranks = rank_hits(row, retrieved)
        per.append({"id": row["id"], "recall@3": recall_at(ranks, 3), "recall@5": recall_at(ranks, 5),
                    "mrr": mrr(ranks), "ndcg@5": ndcg_at(row, retrieved, 5),
                    "ranks": ranks, "top1_score": retrieved[0]["score"] if retrieved else None})
    return {"n": len(per), **{m: avg([p[m] for p in per]) for m in ("recall@3", "recall@5", "mrr", "ndcg@5")},
            "per_question": per}


def run_once(client: httpx.Client, args: argparse.Namespace, rows: list[dict], seed: int) -> dict:
    result: dict = {"seed": seed}
    started = time.perf_counter()
    # module level
    if args.ollama and not args.skip_module:
        result["module"] = module_level(client, args.ollama, args.embed_model)
    else:
        result["module"] = None
    # clean pass: one API call per question serves component and end-to-end levels
    responses: dict[str, dict] = {}
    latencies: list[float] = []
    errors: list[str] = []
    for row in rows:
        try:
            response, ms = ask(client, args.api, row["question"])
        except Exception as exc:
            errors.append(f"{row['id']}: {type(exc).__name__}: {exc}")
            continue
        responses[row["id"]] = response
        latencies.append(ms)
    rows = [r for r in rows if r["id"] in responses]
    component = retrieval_metrics(rows, responses)
    # noise pass: typos in the query, retrieval only
    rng = random.Random(seed)
    noisy_q = {r["id"]: typo(r["question"], rng) for r in rows}
    noisy: dict[str, dict] = {}
    for row in rows:
        if row["relevant"] and not row["must_abstain"]:
            try:
                noisy[row["id"]], _ = ask(client, args.api, noisy_q[row["id"]], retrieval_only=True)
            except Exception as exc:
                errors.append(f"{row['id']} (typo): {exc}")
    noisy_rows = [r for r in rows if r["id"] in noisy]
    component_noise = retrieval_metrics(noisy_rows, noisy)
    # end-to-end
    answered = [(r, responses[r["id"]]) for r in rows if responses[r["id"]]["answered_from_context"]]
    must = [(r, responses[r["id"]]) for r in rows if r["must_abstain"]]
    answerable = [(r, responses[r["id"]]) for r in rows if not r["must_abstain"]]
    faithful = [faithful_extractive(resp) for _, resp in answered]
    validity = []
    accuracy = []
    for row, resp in answered:
        got = {(c["source"], c.get("page")) for c in resp["citations"]}
        have = {(h["source"], h.get("page")) for h in resp["retrieved"]}
        validity.append(len(got & have) / len(got) if got else 0.0)
        if row["relevant"] and not row["must_abstain"]:
            want = set().union(*target_sets(row))
            accuracy.append(1.0 if got & want else 0.0)
    expect_rows = [(r, resp) for r, resp in answerable if r["expect"]]
    matched = [norm(r["expect"]) in norm(resp["answer"]) for r, resp in expect_rows
               if resp["answered_from_context"]]
    judge_rows = []
    if args.ollama and not args.no_judge:
        for row, resp in answered:
            verdict = judge(client, args.ollama, args.judge_model, row["question"], resp["answer"],
                            resp.get("context") or [], seed)
            judge_rows.append({"id": row["id"], "judge_supported": verdict})
    labels = {}
    label_path = HERE / "judge_labels.jsonl"
    if label_path.exists():
        labels = {j["id"]: j["label"] for j in map(json.loads, label_path.read_text().splitlines()) if j}
    agree = [bool(j["judge_supported"]) == bool(labels[j["id"]]) for j in judge_rows
             if j["judge_supported"] is not None and j["id"] in labels]
    scored_judge = [j["judge_supported"] for j in judge_rows if j["judge_supported"] is not None]
    e2e = {
        "n_questions": len(rows), "n_answered": len(answered),
        "faithfulness_extractive": avg([float(f) for f in faithful]),
        "faithfulness_judge": avg([float(v) for v in scored_judge]),
        "judge_labelled": len(agree), "judge_agreement": avg([float(a) for a in agree]),
        "abstention_correctness": avg([float(not resp["answered_from_context"]) for _, resp in must]),
        "n_must_abstain": len(must),
        "false_abstention_rate": avg([float(not resp["answered_from_context"]) for _, resp in answerable]),
        "citation_validity": avg(validity), "citation_accuracy": avg(accuracy),
        "answer_contains_expected": avg([float(m) for m in matched]),
        "latency_p50_ms": percentile(latencies, 0.5), "latency_p95_ms": percentile(latencies, 0.95),
        "latency_mean_ms": avg(latencies)}
    result.update({
        "component": {k: v for k, v in component.items()},
        "component_noise": {k: v for k, v in component_noise.items()},
        "e2e": e2e, "judge": judge_rows, "errors": errors,
        "per_question": [{
            "id": r["id"], "type": r["type"], "question": r["question"],
            "answered": responses[r["id"]]["answered_from_context"],
            "answer": responses[r["id"]]["answer"][:300], "trace_id": responses[r["id"]].get("trace_id"),
            "citations": responses[r["id"]]["citations"],
            "top1": (responses[r["id"]]["retrieved"] or [{}])[0],
            "noisy_query": noisy_q.get(r["id"])} for r in rows],
        "seconds": round(time.perf_counter() - started, 1)})
    return result


FLAT = [("module", "paraphrase_mean_cosine"), ("module", "unrelated_mean_cosine"), ("module", "gap"),
        ("module", "embed_ms_per_text"), ("module", "determinism_max_abs_diff"),
        ("component", "recall@3"), ("component", "recall@5"), ("component", "mrr"),
        ("component", "ndcg@5"),
        ("component_noise", "recall@3"), ("component_noise", "recall@5"), ("component_noise", "mrr"),
        ("component_noise", "ndcg@5"),
        ("e2e", "faithfulness_extractive"), ("e2e", "faithfulness_judge"), ("e2e", "judge_agreement"),
        ("e2e", "abstention_correctness"), ("e2e", "false_abstention_rate"),
        ("e2e", "citation_validity"), ("e2e", "citation_accuracy"), ("e2e", "answer_contains_expected"),
        ("e2e", "latency_p50_ms"), ("e2e", "latency_p95_ms")]


def flat(run: dict) -> dict[str, float | None]:
    out = {}
    for level, key in FLAT:
        section = run.get(level) or {}
        out[f"{level}.{key}"] = section.get(key)
    return out


def fmt(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.1f}" if abs(value) >= 100 else f"{value:.4f}"


def markdown(meta: dict, runs: list[dict], diffs: dict[str, float | None]) -> str:
    first = flat(runs[0])
    lines = [f"# Evaluation suite: {meta['label']}", "",
             f"- time: {meta['timestamp']}   api: {meta['api']}   golden questions: {meta['n_questions']}",
             f"- embedding model: {meta['embed_model']}   judge: {meta['judge_model']}   seed: {meta['seed']}",
             f"- release label: {meta.get('batches')} batches, golden versions {meta.get('versions')}", "",
             "| level.metric | run 1 | run 2 | abs. difference |", "|---|---|---|---|"]
    second = flat(runs[1]) if len(runs) > 1 else {}
    for key in first:
        lines.append(f"| {key} | {fmt(first[key])} | {fmt(second.get(key))} | {fmt(diffs.get(key))} |")
    noise = runs[0]["component"], runs[0]["component_noise"]
    lines += ["", "Noise test (typos in queries, retrieval only), change versus clean:", ""]
    for m in ("recall@3", "recall@5", "mrr", "ndcg@5"):
        a, b = noise[0].get(m), noise[1].get(m)
        if a is not None and b is not None:
            lines.append(f"- {m}: {a:.4f} -> {b:.4f} ({b - a:+.4f})")
    if runs[0]["errors"]:
        lines += ["", "Errors: " + "; ".join(runs[0]["errors"][:5])]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--api", required=True)
    ap.add_argument("--ollama", default="")
    ap.add_argument("--embed-model", default="nomic-embed-text:v1.5")
    ap.add_argument("--judge-model", default="llama3.2:1b")
    ap.add_argument("--golden", default=str(HERE / "golden.jsonl"))
    ap.add_argument("--batches", default="A", help="A or A,B")
    ap.add_argument("--versions", default="v1", help="v1 or v1,v2")
    ap.add_argument("--label", default="run")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--out-dir", default=str(HERE / "results"))
    ap.add_argument("--skip-module", action="store_true")
    ap.add_argument("--no-judge", action="store_true")
    args = ap.parse_args()
    rows = load_golden(Path(args.golden), set(args.batches.split(",")), set(args.versions.split(",")))
    if not rows:
        sys.exit("no golden questions selected")
    random.seed(args.seed)
    runs = []
    with httpx.Client() as client:
        for i in range(args.repeat):
            print(f"== run {i + 1} of {args.repeat}: {len(rows)} questions", flush=True)
            runs.append(run_once(client, args, rows, args.seed))
    base = [flat(r) for r in runs]
    diffs = {k: (abs(base[0][k] - base[1][k]) if len(base) > 1 and base[0][k] is not None
                 and base[1][k] is not None else None) for k in base[0]}
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    meta = {"label": args.label, "timestamp": stamp, "api": args.api, "n_questions": len(rows),
            "embed_model": args.embed_model, "judge_model": args.judge_model, "seed": args.seed,
            "batches": args.batches, "versions": args.versions}
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"suite-{args.label}-{stamp}.json"
    path.write_text(json.dumps({"meta": meta, "summary": base[0], "runs": runs,
                                "stochasticity": {"abs_difference_between_runs": diffs}}, indent=1))
    summary = markdown(meta, runs, diffs)
    path.with_suffix(".md").write_text(summary)
    print(summary)
    print(f"result file: {path}")
    return 1 if runs[0]["errors"] and not runs[0]["per_question"] else 0


if __name__ == "__main__":
    sys.exit(main())
