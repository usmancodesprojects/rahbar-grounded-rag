#!/usr/bin/env python3
"""Entry point of the evaluation Job: run the suite, then apply the release gate.

MODE=baseline   run the suite on the live API and record it as the baseline (exit 0)
MODE=candidate  run the suite on the candidate API and gate it against the baseline (exit 0/1)
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

RESULTS = Path(os.environ.get("RESULTS_DIR", "/results/eval"))
HERE = Path(__file__).resolve().parent


def main() -> int:
    RESULTS.mkdir(parents=True, exist_ok=True)
    mode, label = os.environ.get("MODE", "baseline"), os.environ.get("LABEL", "run")
    cmd = [sys.executable, str(HERE / "suite.py"), "--api", os.environ["API_URL"],
           "--ollama", os.environ.get("OLLAMA_URL", ""), "--embed-model", os.environ.get("EMBED_MODEL", "nomic-embed-text:v1.5"),
           "--judge-model", os.environ.get("JUDGE_MODEL", "llama3.2:1b"), "--label", label,
           "--batches", os.environ.get("BATCHES", "A"), "--versions", os.environ.get("GOLDEN_VERSIONS", "v1"),
           "--out-dir", str(RESULTS)]
    if os.environ.get("NO_JUDGE"):
        cmd.append("--no-judge")
    rc = subprocess.call(cmd)
    produced = sorted(RESULTS.glob(f"suite-{label}-*.json"))
    if rc != 0 or not produced:
        print("suite failed", file=sys.stderr)
        return 2
    latest = produced[-1]
    shutil.copy(latest, RESULTS / f"latest-{label}.json")
    if mode == "baseline":
        shutil.copy(latest, RESULTS / "baseline.json")
        print(f"baseline recorded: {RESULTS / 'baseline.json'}")
        return 0
    baseline = RESULTS / "baseline.json"
    if not baseline.exists():
        print("no baseline.json: run the baseline Job first", file=sys.stderr)
        return 2
    gate = subprocess.call([sys.executable, str(HERE / "gate.py"), "--candidate", str(latest),
                            "--baseline", str(baseline), "--config", os.environ.get("GATE_CONFIG", "/config/gate.yaml"),
                            "--out", str(RESULTS / f"gate-{label}.json")])
    return gate


if __name__ == "__main__":
    sys.exit(main())
