"""Small-talk detection: answer ordinary conversational messages without retrieval.

Spec section 3 is explicit that not every message requires Delaware Courts
information, and that small talk does NOT require a source citation. Two
things follow, and both are the point of this module existing at all:

- A greeting must never reach `ingest.lookup.answer()`. Embedding "hello"
  costs a real Bedrock call and can only produce a nonsense citation stapled
  to a friendly sentence — the exact "confident-sounding answer to a question
  nobody asked" failure the rest of this layer exists to prevent.
- The reply text is the AOC's own, verbatim from spec section 3's examples
  (see `config.SMALL_TALK_RESPONSES`). Nothing here composes or varies a
  response; it selects one.

PROTOTYPE: anchored regex matching, not intent classification. The patterns
are anchored to the whole stripped query (`^...$`) rather than searched
inside it, which is the load-bearing detail — "hi" is a greeting, but "hi,
how do I file a small claims case" must reach retrieval like any other
question. Anything that is not *entirely* small talk falls through.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import SMALL_TALK_PATTERNS, SMALL_TALK_RESPONSES

# Compiled once at import, in a fixed order. Order matters: "thanks" is
# checked before "greeting" so "ok, thanks" cannot be caught by a looser
# greeting pattern first, and the more specific question forms
# ("who are you", "what can you do") are checked before both.
_TRIGGER_ORDER = ("how_are_you", "who_are_you", "what_can_you_do", "thanks", "greeting")

_COMPILED = tuple(
    (trigger, re.compile(pattern, re.IGNORECASE))
    for trigger in _TRIGGER_ORDER
    for pattern in SMALL_TALK_PATTERNS[trigger]
)


@dataclass
class SmallTalkResult:
    """Whether a query is small talk, and the reply to use if it is.

    Shaped like `scope_guard.ScopeResult` — a boolean plus the reason it
    fired — so `pipeline.guarded_answer()` reads the same way for every guard
    it runs.
    """

    matched: bool
    trigger: str | None = None
    response: str | None = None


def check_small_talk(query: str) -> SmallTalkResult:
    """Return the matching small-talk reply for `query`, or `matched=False`.

    The query is stripped and internal whitespace collapsed before matching,
    since `sanitize()` has already done both by the time the pipeline calls
    this — doing it again here keeps the function correct when called
    directly (as the tests do).
    """
    text = re.sub(r"\s+", " ", (query or "").strip())
    if not text:
        return SmallTalkResult(matched=False)

    for trigger, pattern in _COMPILED:
        if pattern.match(text):
            return SmallTalkResult(
                matched=True,
                trigger=trigger,
                response=SMALL_TALK_RESPONSES[trigger],
            )

    return SmallTalkResult(matched=False)
