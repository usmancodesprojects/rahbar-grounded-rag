"""Coordinate retrieval, validation, abstention and shared cache."""
from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from typing import Any

from ..config import Settings
from ..logjson import request_id_var
from ..providers.llm.base import LLMProvider
from ..retrieval.base import Retriever
from ..retrieval.chroma import ChromaRetriever, version_filter
from .. import tracing
from ..routes.metrics import ABSTENTIONS, CACHE, FALLBACKS, INJECTIONS, STAGE, TOP1
from ..schemas import Answer, AskResponse, Passage, RetrievedRef
from .cache import FOLLOW_UP, Cache
from .grounding import INJECTION, abstention, grounded

log = logging.getLogger("rahbar.answer")


def generate(question: str, evidence: list[Passage], provider: LLMProvider) -> Answer:
    if not evidence or INJECTION.search(question):
        return abstention()
    retry = (1, 2)
    with STAGE.labels("generation").time():
        for attempt in retry:
            try:
                answer = Answer.model_validate(provider.generate(question, evidence), strict=True)
                verified = grounded(answer, evidence)
                if verified is not None:
                    return verified if verified.answered_from_context else abstention()
                raise ValueError("invalid grounding")
            except (ValueError, TypeError, KeyError, IndexError) as exc:
                tracing.guard("grounding", "rejected_generation", attempt=attempt,
                              kind=type(exc).__name__)
                log.warning("invalid generation", extra={"attempt": attempt, "kind": type(exc).__name__})
            except Exception as exc:
                log.warning("provider failed", extra={"kind": type(exc).__name__})
                break
    FALLBACKS.inc()
    return abstention("I could not verify an answer from the indexed evidence. Please try again.")


def report(response: AskResponse, settings: Settings) -> AskResponse:
    if not response.answered_from_context:
        ABSTENTIONS.inc()
    log.info("answered", extra={"provider": response.provider, "top_k": settings.top_k,
                               "chunk_ids": [p.chunk_id for p in response.retrieved],
                               "scores": [round(p.score, 4) for p in response.retrieved],
                               "abstention": not response.answered_from_context,
                               "cached": response.cached})
    return response


def answer_question(question: str, retriever: Retriever, provider: LLMProvider,
                    settings: Settings, cache: Cache | None = None,
                    session: str | None = None, bypass_cache: bool = False,
                    retrieval_only: bool = False, include_context: bool = False) -> AskResponse:
    rid = request_id_var.get()
    trace = tracing.start(question, settings)
    trace["retrieval_only"] = retrieval_only
    trace["bypass_cache"] = bypass_cache
    _TRACE_PATH.set(settings.trace_path)
    timing: dict[str, float] = trace["latency_ms"]
    began = time.perf_counter()
    follow_up = bool(FOLLOW_UP.search(question))
    query = question
    passages: list[Passage] = []
    vector: list[float] = []
    key = ""
    query_injection = bool(INJECTION.search(question))
    skip_cache = follow_up or query_injection
    answer = abstention()
    cached_hit: AskResponse | None = None
    try:
        if follow_up and cache and session:
            prior = cache.previous(session)
            if prior:
                query = f"{prior} Follow-up: {question}"[:1000]
                trace["rewritten_query"] = query
        if not follow_up or query != question:
            with STAGE.labels("retrieval").time():
                if isinstance(retriever, ChromaRetriever):
                    t0 = time.perf_counter()
                    collection: Any = retriever.snapshot()
                    timing["snapshot"] = round((time.perf_counter() - t0) * 1000, 1)
                    trace["embedding_dimension"] = collection.metadata["dimension"]
                    trace["active_collection"] = retriever.last_pointer.get("collection")
                    trace["collection_generation"] = retriever.last_pointer.get("generation")
                    t0 = time.perf_counter()
                    vector = retriever.embed(query, collection.metadata["dimension"])
                    timing["embed"] = round((time.perf_counter() - t0) * 1000, 1)
                    key = (f"rahbar:cache:{collection.id}:{trace['collection_generation']}:"
                           f"{settings.llm_provider}:{settings.llm_model}:{settings.top_k}:"
                           f"{settings.relevance_floor}")
                    trace["filters"] = version_filter(query)
                    if cache and not skip_cache and not bypass_cache:
                        cached_hit = cache.lookup(key, question, vector, settings.cache_threshold)
                        CACHE.labels("hit" if cached_hit else "miss").inc()
                        trace["cache"] = "hit" if cached_hit else "miss"
                        if cached_hit:
                            if session:
                                cache.remember(session, question, cached_hit)
                            hit = cached_hit.model_copy(update={
                                "request_id": rid, "cached": True, "trace_id": trace["trace_id"]})
                            _finish_trace(trace, hit, began, cached=True)
                            return report(hit, settings)
                    elif cache:
                        trace["cache"] = "bypassed" if bypass_cache else "skipped"
                    t0 = time.perf_counter()
                    passages = retriever.query(collection, query, vector, settings.top_k)
                    timing["search"] = round((time.perf_counter() - t0) * 1000, 1)
                else:
                    passages = retriever.retrieve(query, settings.top_k)
            if passages:
                TOP1.observe(passages[0].score)
            evidence = []
            floor_dropped = []
            for p in passages:
                if INJECTION.search(p.text):
                    INJECTIONS.labels("passage_injection").inc()
                    tracing.guard("passage_injection", "dropped", chunk_id=p.chunk_id,
                                  doc_id=p.doc_id, source=p.source, score=round(p.score, 4))
                elif p.score < settings.relevance_floor:
                    floor_dropped.append(p.chunk_id)
                else:
                    evidence.append(p)
            if floor_dropped:
                tracing.guard("relevance_floor", "dropped", chunk_ids=floor_dropped,
                              floor=settings.relevance_floor)
            if query_injection:
                INJECTIONS.labels("query_injection").inc()
                tracing.guard("query_injection", "abstained")
            t0 = time.perf_counter()
            answer = (abstention("Retrieval-only evaluation request.") if retrieval_only
                      else generate(query, evidence, provider))
            timing["generation"] = round((time.perf_counter() - t0) * 1000, 1)
    except Exception as exc:
        log.warning("query dependency failed", extra={"kind": type(exc).__name__})
        FALLBACKS.inc()
        tracing.guard("dependency_failure", "abstained", kind=type(exc).__name__)
        answer = abstention("The evidence service is temporarily unavailable. Please try again.")
    response = AskResponse(
        request_id=rid, answer=answer.answer, citations=answer.citations,
        answered_from_context=answer.answered_from_context, confidence=answer.confidence,
        retrieved=[RetrievedRef.model_validate(p.model_dump()) for p in passages],
        provider=provider.name, trace_id=trace["trace_id"],
    )
    trace["retrieved"] = [p.model_dump(exclude={"text"}) | {"text_preview": p.text[:160]}
                          for p in passages]
    trace["reranked_order"] = [p.chunk_id for p in passages]
    trace["context_chunks"] = [{"chunk_id": p.chunk_id, "text": p.text} for p in passages]
    if cache:
        try:
            if (key and not skip_cache and not retrieval_only and answer.answered_from_context
                    and provider.name != "stub"):
                cache.store(key, question, vector, response)
            if session and not follow_up and answer.answered_from_context:
                cache.remember(session, question, response)
        except Exception as exc:
            log.warning("cache write failed", extra={"kind": type(exc).__name__})
    _finish_trace(trace, response, began, cached=False)
    if include_context:
        response = response.model_copy(update={"context": trace["context_chunks"]})
    return report(response, settings)


def _finish_trace(trace: dict[str, Any], response: AskResponse, began: float, cached: bool) -> None:
    trace["response"] = response.answer
    trace["citations"] = [c.model_dump() for c in response.citations]
    trace["answered_from_context"] = response.answered_from_context
    trace["confidence"] = response.confidence
    if cached and not trace["retrieved"]:
        trace["retrieved"] = [r.model_dump() for r in response.retrieved]
        trace["reranked_order"] = [r.chunk_id for r in response.retrieved]
    trace["latency_ms"]["total"] = round((time.perf_counter() - began) * 1000, 1)
    tracing.emit(trace, _TRACE_PATH.get())


_TRACE_PATH: ContextVar[str] = ContextVar("trace_path", default="")
