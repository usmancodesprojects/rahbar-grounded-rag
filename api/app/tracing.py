"""One JSON trace line per query (RAGOps Table 2: observability and traceability).

A trace goes to standard output (``kubectl logs``) and is appended to ``TRACE_PATH`` on a
volume, so report scripts can read it. The prompt is stored in full, which lets
``ragops/trace_tool.py`` rebuild exactly what the model saw.
"""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
import uuid
from contextvars import ContextVar
from typing import Any

_current: ContextVar[dict[str, Any] | None] = ContextVar("trace", default=None)
_lock = threading.Lock()


def start(query: str, settings: Any) -> dict[str, Any]:
    trace: dict[str, Any] = {
        "event": "trace", "trace_id": uuid.uuid4().hex,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() * 1000) % 1000:03d}Z",
        "query": query, "rewritten_query": None,
        "embedding_model": settings.embed_model, "embedding_dimension": None,
        "collection": settings.collection, "active_collection": None,
        "collection_generation": None, "release": settings.release,
        "retrieved": [], "filters": None, "reranker": "none", "reranked_order": [],
        "prompt_hash": None, "prompt": None,
        "llm": {"provider": settings.llm_provider, "model": settings.llm_model,
                "temperature": settings.temperature, "seed": settings.llm_seed},
        "response": None, "citations": [], "answered_from_context": None,
        "guardrail_actions": [], "latency_ms": {}, "cache": "disabled",
    }
    _current.set(trace)
    return trace


def current() -> dict[str, Any] | None:
    return _current.get()


def note_prompt(messages: Any, params: dict[str, Any] | None = None) -> None:
    trace = _current.get()
    if trace is None:
        return
    text = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    trace["prompt"] = messages
    trace["prompt_hash"] = hashlib.sha256(text.encode()).hexdigest()[:16]
    if params:
        trace["llm"]["params"] = params


def guard(rail: str, action: str, **detail: Any) -> None:
    trace = _current.get()
    if trace is not None:
        trace["guardrail_actions"].append({"rail": rail, "action": action, **detail})


def emit(trace: dict[str, Any], path: str) -> None:
    line = json.dumps(trace, ensure_ascii=False, default=str)
    with _lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
        if path:
            try:
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError:
                pass  # tracing must never break answering
