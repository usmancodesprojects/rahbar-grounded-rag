#!/usr/bin/env python3
"""D2: print the exact context and prompt that produced an answer.

    python ragops/trace_tool.py <trace-id-or-prefix> [--file traces/traces.jsonl]
    python ragops/trace_tool.py --last [--file ...]       # newest trace
"""
from __future__ import annotations

import argparse
import json
import sys
import textwrap
from pathlib import Path


def find(path: Path, wanted: str | None) -> dict | None:
    found = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip().startswith("{"):
            continue
        try:
            trace = json.loads(line)
        except ValueError:
            continue
        if trace.get("event") != "trace":
            continue
        if wanted is None or trace["trace_id"].startswith(wanted):
            found = trace
            if wanted:
                break
    return found


def show(trace: dict) -> str:
    out = [f"TRACE {trace['trace_id']}   {trace['timestamp']}   release={trace.get('release')}",
           f"query:            {trace['query']}"]
    if trace.get("rewritten_query"):
        out.append(f"rewritten query:  {trace['rewritten_query']}")
    out += [f"embedding model:  {trace['embedding_model']} (dim {trace.get('embedding_dimension')})",
            f"collection:       {trace.get('collection')} -> {trace.get('active_collection')} "
            f"(generation {trace.get('collection_generation')})",
            f"filters:          {json.dumps(trace.get('filters'))}",
            f"cache:            {trace.get('cache')}",
            f"llm:              {json.dumps(trace['llm'])}",
            "", "RETRIEVED (rank, score, chunk, document, version, source / section, page):"]
    for rank, r in enumerate(trace["retrieved"], 1):
        out.append(f"  {rank}. {r['score']:.4f}  {r['chunk_id'][:12]}  doc={r.get('doc_id')}  "
                   f"v={r.get('doc_version')}  {r['source']} / {r['section']}  p.{r.get('page')}")
    out.append(f"reranked order:   {[c[:8] for c in trace.get('reranked_order', [])]} "
               f"(reranker: {trace.get('reranker')})")
    out.append(f"guardrail actions: {json.dumps(trace.get('guardrail_actions'))}")
    out += ["", "CONTEXT (chunk text given to retrieval, before the model's own shortlist):"]
    for chunk in trace.get("context_chunks", []):
        out.append(f"--- {chunk['chunk_id'][:12]}")
        out.append(textwrap.fill(chunk["text"], 110))
    out += ["", f"PROMPT (sha256[:16] = {trace.get('prompt_hash')}):"]
    prompt = trace.get("prompt")
    if prompt is None:
        out.append("  (no model call: abstained before generation, or served from cache)")
    else:
        for message in prompt:
            out.append(f"[{message['role']}]")
            content = message["content"]
            try:
                content = json.dumps(json.loads(content), indent=2, ensure_ascii=False)
            except ValueError:
                pass
            out.append(textwrap.indent(content, "  "))
    out += ["", f"RESPONSE (answered_from_context={trace.get('answered_from_context')}): "
            f"{trace.get('response')}", f"citations: {json.dumps(trace.get('citations'))}",
            f"latency ms: {json.dumps(trace.get('latency_ms'))}"]
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("trace_id", nargs="?")
    parser.add_argument("--file", default="traces/traces.jsonl")
    parser.add_argument("--last", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    trace = find(Path(args.file), None if args.last else args.trace_id)
    if trace is None:
        print("trace not found", file=sys.stderr)
        return 1
    print(json.dumps(trace, indent=1, ensure_ascii=False) if args.json else show(trace))
    return 0


if __name__ == "__main__":
    sys.exit(main())
