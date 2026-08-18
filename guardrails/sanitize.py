"""Input sanitization: reject unusable queries outright, flag risky ones for logging.

Two different guarantees, kept separate on purpose:

- **Blocking** (`blocked=True`) is reserved for input `lookup.answer()` could
  never usefully process: empty, all-whitespace, or longer than
  `MAX_QUERY_CHARS`. Rejecting cheaply here means a client typo or a runaway
  paste never reaches the glossary index, the embedder, or Bedrock.
- **Flagging** (`warnings`) covers input that is usable but worth a note in
  the log: a likely PII fragment (a case number, a phone number) or a
  prompt-injection-shaped phrase. Neither blocks the query — a
  self-represented litigant may legitimately need to reference their own case
  number, and `lookup.answer()` has no LLM prompt for an injection phrase to
  hijack today — but both are worth knowing about if this API ever sits in
  front of one.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from .config import INJECTION_MARKERS, MAX_QUERY_CHARS, MIN_QUERY_CHARS, PII_PATTERNS

_PII_RES = {name: re.compile(pattern) for name, pattern in PII_PATTERNS.items()}

# Unicode general-category prefixes kept in a printable query: letters, marks,
# numbers, punctuation, and symbols (categories starting L/M/N/P/S). Space
# separators ("Zs" — an ordinary space, among others) are allowed by their
# full two-letter code rather than by prefix, since prefix "Z" alone also
# covers line/paragraph separators that are not printable spaces. Strips
# control characters (Cc) and format characters (Cf — a zero-width joiner
# smuggled in to defeat a keyword match is one of these) without touching
# anything a real question would contain.
_ALLOWED_UNICODE_CATEGORY_PREFIXES = frozenset({"L", "M", "N", "P", "S"})
_ALLOWED_UNICODE_CATEGORIES_EXACT = frozenset({"Zs"})


def _strip_control_chars(text: str) -> str:
    kept = []
    for ch in text:
        if ch in ("\n", "\t"):
            kept.append(ch)
            continue
        category = unicodedata.category(ch)
        if category in _ALLOWED_UNICODE_CATEGORIES_EXACT or category[0] in _ALLOWED_UNICODE_CATEGORY_PREFIXES:
            kept.append(ch)
    return "".join(kept)


@dataclass
class SanitizedQuery:
    """Result of `sanitize()`: the cleaned text plus what was noticed about it."""

    text: str
    warnings: list = field(default_factory=list)
    blocked: bool = False
    block_reason: str | None = None


def detect_pii(text: str) -> list[str]:
    """Return the names of every `PII_PATTERNS` entry that matches `text`."""
    return [name for name, pattern in _PII_RES.items() if pattern.search(text)]


def detect_injection_markers(text: str) -> list[str]:
    """Return every `INJECTION_MARKERS` phrase found in `text`, case-insensitive."""
    low = text.lower()
    return [marker for marker in INJECTION_MARKERS if marker in low]


def redact_for_logging(text: str) -> str:
    """Replace anything `detect_pii()` matches with `[redacted:<name>]`.

    For log lines only — never applied to the text handed to
    `lookup.answer()`, which needs the query exactly as the user wrote it.
    """
    redacted = text
    for name, pattern in _PII_RES.items():
        redacted = pattern.sub(f"[redacted:{name}]", redacted)
    return redacted


def sanitize(raw_query: str) -> SanitizedQuery:
    """Clean and classify one query before it reaches the scope guard or lookup.

    Order: strip control characters, collapse remaining whitespace to single
    spaces and trim, then check length, then check content. A query that
    fails the length check reports the *stripped* length in `block_reason`, so
    a caller can tell a user how far over the limit they actually were.
    """
    text = _strip_control_chars(raw_query or "").strip()
    text = re.sub(r"\s+", " ", text)

    if len(text) < MIN_QUERY_CHARS:
        return SanitizedQuery(text=text, blocked=True, block_reason="empty_query")

    if len(text) > MAX_QUERY_CHARS:
        return SanitizedQuery(
            text=text[:MAX_QUERY_CHARS],
            blocked=True,
            block_reason=f"query_too_long ({len(text)} > {MAX_QUERY_CHARS} chars)",
        )

    warnings: list[str] = []

    pii_hits = detect_pii(text)
    if pii_hits:
        warnings.append(f"possible_pii:{','.join(sorted(pii_hits))}")

    if detect_injection_markers(text):
        warnings.append("possible_prompt_injection")

    return SanitizedQuery(text=text, warnings=warnings, blocked=False)
