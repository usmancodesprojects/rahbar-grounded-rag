#!/usr/bin/env python3
"""Release gate (Part C2): compare a candidate result file with the baseline.

    python eval/gate.py --candidate eval/results/suite-cand-*.json --baseline eval/results/suite-base-*.json \
        --config eval/gate.yaml

Exit code 0 = release, 1 = reject. Thresholds live in the config file (a ConfigMap on Kubernetes).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml


def load(path: str) -> dict:
    return json.loads(Path(path).read_text())["summary"]


def evaluate(cand: dict, base: dict, cfg: dict) -> list[dict]:
    def get(side: dict, key: str) -> float | None:
        return side.get(key)

    checks = []

    def add(name: str, ok: bool | None, detail: str) -> None:
        checks.append({"rule": name, "result": "PASS" if ok else ("SKIP" if ok is None else "FAIL"),
                       "detail": detail})

    c5, b5 = get(cand, "component.recall@5"), get(base, "component.recall@5")
    if c5 is not None and b5 is not None:
        add("recall@5 drop", b5 - c5 <= cfg["recall5_max_drop"] + 1e-9,
            f"baseline {b5:.4f} -> candidate {c5:.4f} (drop {b5 - c5:+.4f}, limit {cfg['recall5_max_drop']})")
    cm, bm = get(cand, "component.mrr"), get(base, "component.mrr")
    if cm is not None and bm is not None:
        add("MRR drop", bm - cm <= cfg["mrr_max_drop"] + 1e-9,
            f"baseline {bm:.4f} -> candidate {cm:.4f} (limit {cfg['mrr_max_drop']})")
    f = get(cand, "e2e.faithfulness_extractive")
    add("faithfulness floor", None if f is None else f >= cfg["faithfulness_min"],
        f"candidate {f} (min {cfg['faithfulness_min']})")
    v = get(cand, "e2e.citation_validity")
    add("citation validity floor", None if v is None else v >= cfg["citation_validity_min"],
        f"candidate {v} (min {cfg['citation_validity_min']})")
    ca, ba = get(cand, "e2e.abstention_correctness"), get(base, "e2e.abstention_correctness")
    if ca is not None and ba is not None:
        add("abstention correctness", ca >= ba - cfg["abstention_min_vs_baseline"] - 1e-9,
            f"baseline {ba:.4f} -> candidate {ca:.4f}")
    cf, bf = get(cand, "e2e.false_abstention_rate"), get(base, "e2e.false_abstention_rate")
    if cf is not None and bf is not None:
        add("false abstention rise", cf - bf <= cfg["false_abstention_max_rise"] + 1e-9,
            f"baseline {bf:.4f} -> candidate {cf:.4f} (limit +{cfg['false_abstention_max_rise']})")
    p95 = get(cand, "e2e.latency_p95_ms")
    add("p95 latency ceiling", None if p95 is None else p95 <= cfg["p95_latency_max_ms"],
        f"candidate {p95} ms (max {cfg['p95_latency_max_ms']} ms)")
    return checks


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--config", default=str(Path(__file__).with_name("gate.yaml")))
    ap.add_argument("--out")
    args = ap.parse_args()
    cfg = yaml.safe_load(Path(args.config).read_text())
    checks = evaluate(load(args.candidate), load(args.baseline), cfg)
    width = max(len(c["rule"]) for c in checks)
    print(f"RELEASE GATE  candidate={Path(args.candidate).name}  baseline={Path(args.baseline).name}")
    print(f"thresholds from {args.config}: {json.dumps(cfg)}")
    for c in checks:
        print(f"  [{c['result']}] {c['rule']:{width}}  {c['detail']}")
    failed = [c for c in checks if c["result"] == "FAIL"]
    verdict = "REJECT" if failed else "RELEASE"
    print(f"DECISION: {verdict}" + (f" ({len(failed)} rule(s) failed)" if failed else ""))
    if args.out:
        Path(args.out).write_text(json.dumps({"decision": verdict, "checks": checks, "config": cfg}, indent=1))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
