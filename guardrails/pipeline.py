"""Orchestration: rate limit -> sanitize -> scope guard -> `ingest.lookup.answer()` -> grounding enforcement.

`guarded_answer()` is the one function an API layer (or a CLI, or a test)
should call. Nothing in this module writes to `data/`, regenerates
`corpus.jsonl` or `vectors.npy`, or reaches into `ingest/` beyond calling the
read-only `lookup.answer()` entry point — this module's whole job is deciding
when *not* to call it, and cleaning up what it hands back when it does.

Response shape (`GuardedResponse.to_dict()`), a superset of
`ingest.lookup.answer()`'s three-key contract:

    {"mode": str, "text": str, "citations": [...], "confidence": float | None,
     "disclaimer": str | None, "warnings": [str, ...], "escalation": [...]}

`mode` covers every outcome, not just `lookup.answer()`'s three:
`"definition"` | `"retrieval"` | `"abstain"` (from `lookup.answer()`,
possibly downgraded here by grounding) | `"refusal"` (the legal-advice scope
guard fired) | `"blocked_input"` | `"blocked_rate_limit"` |
`"service_unavailable"` (the corpus/vector store or Bedrock is unreachable —
see the `SystemExit` handling below). Every blocked/unavailable mode carries
an empty citation list and `confidence=None`: nothing was retrieved, so
nothing should look retrieved.

`escalation` is a short static list of `{"name", "url"}` legal-aid/self-help
contacts, attached only to `"refusal"` and `"abstain"` — the two modes where
the honest answer is "not from me, but here's where to go". The other blocked
modes (`blocked_input`, `blocked_rate_limit`, `service_unavailable`) are
system-level notices, not a refusal to give legal advice, so they carry none.
"""

from __future__ import annotations

import logging

from dataclasses import dataclass, field

from ingest import lookup as ingest_lookup

from . import ratelimit, scope_guard
from .config import (
    DISCLAIMER_TEXT,
    ESCALATION_ABSTAIN,
    ESCALATION_REFUSAL,
    GROUNDING_MIN_CONFIDENCE,
    REFUSAL_TEXT,
)
from .grounding import enforce_grounding
from .sanitize import redact_for_logging, sanitize

logger = logging.getLogger("guardrails")

_DISCLAIMED_MODES = frozenset({"definition", "retrieval"})

# mode -> escalation list, for the two modes where "here's where else to go"
# belongs in the response. Every other mode gets none.
_ESCALATION_BY_MODE = {
    "refusal": ESCALATION_REFUSAL,
    "abstain": ESCALATION_ABSTAIN,
}


@dataclass
class GuardedResponse:
    mode: str
    text: str
    citations: list = field(default_factory=list)
    confidence: float | None = None
    disclaimer: str | None = None
    warnings: list = field(default_factory=list)
    escalation: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "text": self.text,
            "citations": self.citations,
            "confidence": self.confidence,
            "disclaimer": self.disclaimer,
            "warnings": self.warnings,
            "escalation": self.escalation,
        }


def _blocked(mode: str, text: str, warnings: list) -> GuardedResponse:
    return GuardedResponse(
        mode=mode,
        text=text,
        citations=[],
        confidence=None,
        warnings=warnings,
        escalation=list(_ESCALATION_BY_MODE.get(mode, [])),
    )


def guarded_answer(
    query: str,
    client_id: str = "anonymous",
    top_k: int = 5,
    min_confidence: float = GROUNDING_MIN_CONFIDENCE,
    rate_limiter: "ratelimit.RateLimiter | None" = None,
    answer_fn=None,
) -> GuardedResponse:
    """Run one query through every guardrail and, if nothing stops it, `answer_fn()`.

    `rate_limiter` and `answer_fn` are injectable so tests can swap in a fresh
    limiter (avoiding cross-test interference on a shared key) or a stub
    answer function (avoiding a real Bedrock call), without monkeypatching
    module globals. `answer_fn` defaults to `ingest.lookup.answer` when
    omitted — resolved at call time, not at import time, so a test's
    monkeypatch of `ingest.lookup.answer` is still honoured by a caller that
    does not pass `answer_fn` explicitly.

    Order matters and is deliberate: rate limit first (cheapest check, and the
    one protecting Bedrock spend, so it runs before any text processing at
    all), then input sanitization (reject unusable input before it is
    pattern-matched or logged), then the scope guard (reject
    personalized-advice questions before they reach retrieval), then the real
    lookup, then grounding enforcement on whatever came back.
    """
    limiter = rate_limiter if rate_limiter is not None else ratelimit.default_limiter
    answer_fn = answer_fn if answer_fn is not None else ingest_lookup.answer

    limit_result = limiter.check(client_id)
    if not limit_result.allowed:
        logger.info("guardrail: rate limit hit for client_id=%s", client_id)
        return _blocked(
            "blocked_rate_limit",
            "Too many requests. Try again in about "
            f"{int(limit_result.retry_after_seconds or 0)} second(s).",
            [],
        )

    clean = sanitize(query)
    if clean.blocked:
        logger.info(
            "guardrail: input blocked (%s) for client_id=%s",
            clean.block_reason,
            client_id,
        )
        return _blocked(
            "blocked_input",
            f"That question couldn't be processed: {clean.block_reason}.",
            [],
        )

    logger.info(
        "guardrail: query from client_id=%s: %r%s",
        client_id,
        redact_for_logging(clean.text),
        f" [warnings: {', '.join(clean.warnings)}]" if clean.warnings else "",
    )

    scope = scope_guard.check_scope(clean.text)
    if scope.blocked:
        logger.info(
            "guardrail: scope-blocked for client_id=%s (%s)", client_id, scope.reason
        )
        return _blocked("refusal", REFUSAL_TEXT, clean.warnings)

    try:
        raw_result = answer_fn(clean.text, top_k=top_k)
    except SystemExit as exc:
        # `lookup.answer()` calls into `ingest.embedder` / `ingest.store`, both
        # of which treat a structural problem (no Bedrock embedding model
        # enabled, a corpus/vector row mismatch) as fatal for a *batch
        # pipeline run* — `raise SystemExit(1)`. That is the right call for
        # `python -m ingest`; it is the wrong call for a long-running API
        # process, where one bad query must not take the whole server down.
        # Caught here specifically — a bare `except Exception` would not see
        # it, since `SystemExit` is a `BaseException` — and reported as a
        # service-level failure, not a bug in the query.
        logger.error(
            "guardrail: ingest.lookup.answer() raised SystemExit: %s", exc
        )
        return _blocked(
            "service_unavailable",
            "The knowledge base is temporarily unavailable. Please try again shortly.",
            [],
        )
    except Exception:  # noqa: BLE001 - one bad query must not crash the API
        logger.exception(
            "guardrail: unexpected error from answer_fn for client_id=%s", client_id
        )
        return _blocked(
            "service_unavailable",
            "Something went wrong answering that question. Please try again.",
            [],
        )

    grounded = enforce_grounding(raw_result, min_confidence=min_confidence)

    mode = grounded.get("mode", "abstain")
    disclaimer = DISCLAIMER_TEXT if mode in _DISCLAIMED_MODES else None

    return GuardedResponse(
        mode=mode,
        text=grounded.get("text", ""),
        citations=grounded.get("citations") or [],
        confidence=grounded.get("confidence"),
        disclaimer=disclaimer,
        warnings=clean.warnings,
        escalation=list(_ESCALATION_BY_MODE.get(mode, [])),
    )
