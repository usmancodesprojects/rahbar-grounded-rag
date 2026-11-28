#!/usr/bin/env python3
"""D3: summarise a trace log over a time window.

    python ragops/trace_metrics.py --file traces/traces.jsonl --last 60m
    python ragops/trace_metrics.py --since 2026-11-25T10:00:00Z --until 2026-11-25T11:00:00Z --json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path


def parse_ts(value: str) -> float:
    return time.mktime(time.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[index]


def load(path: Path) -> list[dict]:
    traces = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("{"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("event") == "trace" and not row.get("retrieval_only"):
                traces.append(row)
    return traces


def summarise(traces: list[dict]) -> dict:
    n = len(traces)
    top1 = [t["retrieved"][0]["score"] for t in traces if t.get("retrieved")]
    cache = Counter(t.get("cache") for t in traces)
    looked_up = cache["hit"] + cache["miss"]
    stages: dict[str, list[float]] = {}
    for t in traces:
        for stage, ms in t.get("latency_ms", {}).items():
            stages.setdefault(stage, []).append(ms)
    rails = Counter(g["rail"] for t in traces for g in t.get("guardrail_actions", [])
                    if "injection" in g["rail"])
    abstained = sum(1 for t in traces if t.get("answered_from_context") is False)
    buckets = [0.0, 0.5, 0.6, 0.67, 0.7, 0.8, 0.9, 1.01]
    hist = {f"{lo:.2f}-{hi:.2f}": sum(lo <= s < hi for s in top1)
            for lo, hi in zip(buckets, buckets[1:])}
    return {
        "queries": n,
        "window": [min((t["timestamp"] for t in traces), default=None),
                   max((t["timestamp"] for t in traces), default=None)],
        "top1_similarity": {"n": len(top1), "min": min(top1, default=None),
                            "p50": percentile(top1, .5), "p95": percentile(top1, .95),
                            "max": max(top1, default=None), "histogram": hist},
        "abstention_rate": abstained / n if n else None, "abstained": abstained,
        "cache": {"hits": cache["hit"], "misses": cache["miss"],
                  "hit_rate": cache["hit"] / looked_up if looked_up else None,
                  "other": {k: v for k, v in cache.items() if k not in ("hit", "miss")}},
        "p95_latency_ms_by_stage": {s: percentile(v, .95) for s, v in sorted(stages.items())},
        "p50_latency_ms_by_stage": {s: percentile(v, .5) for s, v in sorted(stages.items())},
        "injection_attempts_flagged": sum(rails.values()), "injection_by_rail": dict(rails),
        "releases": dict(Counter(t.get("release") for t in traces)),
        "collections": dict(Counter(f"{t.get('active_collection')}@{t.get('embedding_model')}"
                                    for t in traces)),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default="traces/traces.jsonl")
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--last", help="window like 30m, 2h, 1d")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    traces = load(Path(args.file))
    if args.last:
        m = re.fullmatch(r"(\d+)([mhd])", args.last)
        if not m:
            sys.exit("--last takes values like 30m, 2h, 1d")
        since = time.time() - int(m[1]) * {"m": 60, "h": 3600, "d": 86400}[m[2]]
        traces = [t for t in traces if parse_ts(t["timestamp"]) >= since]
    if args.since:
        traces = [t for t in traces if parse_ts(t["timestamp"]) >= parse_ts(args.since)]
    if args.until:
        traces = [t for t in traces if parse_ts(t["timestamp"]) <= parse_ts(args.until)]
    result = summarise(traces)
    if args.json:
        print(json.dumps(result, indent=1))
        return 0
    print(f"queries in window: {result['queries']}   {result['window'][0]} .. {result['window'][1]}")
    t1 = result["top1_similarity"]
    print(f"top-1 similarity:  p50={t1['p50']}  p95={t1['p95']}  min={t1['min']}  max={t1['max']}")
    for bucket, count in t1["histogram"].items():
        print(f"    {bucket}: {'#' * count} {count}")
    print(f"abstention rate:   {result['abstention_rate']:.1%} ({result['abstained']} abstained)"
          if result["queries"] else "abstention rate:   n/a")
    c = result["cache"]
    rate = f"{c['hit_rate']:.1%}" if c["hit_rate"] is not None else "n/a"
    print(f"cache hit rate:    {rate} (hits {c['hits']}, misses {c['misses']}, other {c['other']})")
    print("p95 latency (ms):  " + ", ".join(f"{k}={v}" for k, v in result["p95_latency_ms_by_stage"].items()))
    print(f"injection attempts flagged: {result['injection_attempts_flagged']} {result['injection_by_rail']}")
    print(f"releases: {result['releases']}   collections: {result['collections']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
