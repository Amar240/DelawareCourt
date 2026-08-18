"""Legal-advice scope guard: keep predictive/personalized-advice questions out of retrieval.

`ingest.lookup.answer()` answers *definitional and procedural* self-help
questions correctly by design — "what does PFA mean", "how do I file a small
claims case". It has no honest way to answer "will I win my case": there is
no right chunk in this corpus for that question, and letting it fall through
to `store.search()` risks returning a confident-sounding chunk about someone
else's procedure, dressed up as an answer to a question about the caller's
own case. This guard catches the clearest phrasing of that mistake before
`lookup.answer()`, the embedder, or Bedrock ever see the query — cheaper and
safer than trusting the 0.40 similarity threshold to catch it downstream.

PROTOTYPE: regex heuristics tuned against the phrasing in
`config.ADVICE_PATTERNS`, not a classifier. See that module's docstring for
the false-positive/false-negative tradeoff this accepts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import ADVICE_PATTERNS

_ADVICE_RES = tuple(
    (re.compile(pattern, re.IGNORECASE), pattern) for pattern in ADVICE_PATTERNS
)


@dataclass
class ScopeResult:
    blocked: bool
    reason: str | None = None
    matched_pattern: str | None = None


def check_scope(query: str) -> ScopeResult:
    """Return `blocked=True` when `query` reads as a request for personalized
    or predictive legal advice rather than self-help information."""
    for compiled, source in _ADVICE_RES:
        if compiled.search(query):
            return ScopeResult(
                blocked=True,
                reason="personalized_legal_advice_request",
                matched_pattern=source,
            )
    return ScopeResult(blocked=False)
