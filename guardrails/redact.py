"""PII redaction — the layer that sits between the user and everything downstream.

`sanitize.py` *detects* PII and attaches a warning; the query it returns still carries
whatever the user typed. That is enough to keep PII out of the log file, and not enough
to keep it out of Amazon Bedrock: any query that trips no guard is embedded verbatim.
"how do I file for divorce, my number is 302-555-1234" is not third-party, not
case-specific, and not advice-shaped, so today the phone number leaves the process.

This module closes that. `pipeline.guarded_answer()` redacts immediately after
sanitizing and passes the *redacted* string to every stage after it, including
`answer_fn`. The guarantee is structural rather than behavioural: the embedding model
cannot receive a case number, phone number, email address, or SSN, because the only
string handed to it is the one that came out of here.

**Typed placeholders, never deletion.** `[PERSON_NAME]`, `[CASE_NUMBER]` — not `""`. The
shape of the question is what routes it: "who posted bail for [PERSON_NAME]" still matches
`INVESTIGATIVE_LOOKUP_PATTERNS`, and deleting the name would destroy the very signal the
privacy guard needs. Redaction and the privacy guard are one mechanism, not two.

**Fail closed.** Every failure path returns `ok=False`, and the caller must reject the
request. A partially-applied redaction is worse than a rejected one, because it looks
safe. There is deliberately no path that returns `ok=True` with some spans applied and
others dropped.

PROTOTYPE: regex detection, and it is imperfect by construction. Novel formats and
unusual spellings will slip.

Personal names and street addresses come from `names.py` rather than from a pattern in
this module, because they are the two types a shape-based rule cannot do without
breaking retrieval — see that module's docstring. Requirement 4.1 requires the privacy
notice to say detection can both miss PII and misclassify non-PII, and that is an
accurate description of this module. Do not describe it as complete.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import names
from .config import REDACTION_PATTERNS, REDACTION_PLACEHOLDERS

# A redaction that balloons or collapses the text has gone wrong in a way no individual
# pattern would report. Cheap global sanity check, applied before anything is returned.
_MAX_GROWTH = 3.0
_MIN_SHRINK = 0.10

_COMPILED = tuple(
    (name, kind, re.compile(pattern, re.IGNORECASE))
    for name, (kind, pattern) in REDACTION_PATTERNS.items()
)


@dataclass(frozen=True)
class Entity:
    """One detected span. Carries offsets, never the value it replaced.

    The audit trail needs to record *that* a case number appeared at position N without
    storing the number, so nothing here holds the matched text.
    """

    kind: str          # CASE_NUMBER | DOCKET | PHONE | EMAIL | SSN
    placeholder: str   # "[CASE_NUMBER]", ...
    start: int         # offset into the ORIGINAL string
    end: int
    detector: str      # which REDACTION_PATTERNS key fired


@dataclass(frozen=True)
class Redacted:
    """Result of `redact()`.

    `ok=False` means the caller must reject the request. It never means "use the text
    anyway"; on the failure path `text` is deliberately empty.
    """

    text: str
    entities: tuple = field(default_factory=tuple)
    ok: bool = True
    error: str | None = None


def _fail(reason: str) -> Redacted:
    """Fail-closed result: no text, no entities, and a reason for the operator log."""
    return Redacted(text="", entities=(), ok=False, error=reason)


def _resolve_overlaps(spans: list) -> list:
    """Keep the longest span where several cover the same characters.

    A phone number inside an address would otherwise be substituted twice and produce
    `[ADDRESS][PHONE]`. Sort by start ascending then length descending, then drop any
    span that begins before the previous one ended.
    """
    spans.sort(key=lambda e: (e.start, -(e.end - e.start)))
    kept: list = []
    for span in spans:
        if kept and span.start < kept[-1].end:
            continue          # contained in, or overlapping, a longer earlier span
        kept.append(span)
    return kept


def redact(raw: str) -> Redacted:
    """Replace every detected PII span with its typed placeholder.

    Returns `ok=True` with `text == raw` and no entities when the query contains no PII —
    that is the normal path for almost every self-help question, and it means redaction
    costs nothing for the queries the system exists to answer.

    Any detector error, unresolvable overlap, or implausible size change returns
    `ok=False`. The caller rejects; it does not fall through.
    """
    if raw is None:
        return _fail("input was None")
    if not raw.strip():
        # An empty query is sanitize's problem, not a redaction failure. Pass it
        # through unchanged so the existing empty_query block is what reports it.
        return Redacted(text=raw, entities=(), ok=True)

    spans: list = []
    try:
        for name, kind, pattern in _COMPILED:
            placeholder = REDACTION_PLACEHOLDERS[kind]
            for match in pattern.finditer(raw):
                if match.start() == match.end():
                    continue          # zero-width match: a pattern bug, not a detection
                spans.append(
                    Entity(kind=kind, placeholder=placeholder,
                           start=match.start(), end=match.end(), detector=name)
                )
    except (re.error, KeyError, TypeError) as exc:
        return _fail(f"detector failure: {type(exc).__name__}: {exc}")

    # Names and addresses (F2 steps 5-6). Kept out of REDACTION_PATTERNS because
    # neither is a shape: see names.py for why there is no capitalised-token rule.
    #
    # A `NameDetectionError` means Comprehend was enabled and could not answer.
    # That fails the request closed (requirement 1.4) rather than falling back to
    # the cue patterns — a silent downgrade from real NER to eight regexes is a
    # privacy regression no operator would ever see.
    try:
        for start, end, kind in names.detect(raw):
            spans.append(
                Entity(kind=kind, placeholder=REDACTION_PLACEHOLDERS[kind],
                       start=start, end=end, detector=f"names:{kind.lower()}")
            )
    except names.NameDetectionError as exc:
        return _fail(f"name detector failure: {exc}")
    except KeyError as exc:
        return _fail(f"no placeholder configured for kind {exc}")

    if not spans:
        return Redacted(text=raw, entities=(), ok=True)

    try:
        kept = _resolve_overlaps(spans)
    except Exception as exc:  # noqa: BLE001 - reconciliation must never pass through
        return _fail(f"span reconciliation failed: {type(exc).__name__}: {exc}")

    # Post-condition: nothing overlaps. Asserted rather than assumed, because an
    # overlapping substitution corrupts every offset after it.
    for earlier, later in zip(kept, kept[1:]):
        if later.start < earlier.end:
            return _fail("overlapping spans survived reconciliation")

    # Right-to-left, so each substitution leaves every earlier offset valid.
    text = raw
    for entity in reversed(kept):
        text = text[:entity.start] + entity.placeholder + text[entity.end:]

    if len(text) > len(raw) * _MAX_GROWTH or len(text) < len(raw) * _MIN_SHRINK:
        return _fail(
            f"implausible size change after redaction: {len(raw)} -> {len(text)} chars"
        )

    return Redacted(text=text, entities=tuple(kept), ok=True)


def kinds(result: Redacted) -> frozenset:
    """The entity kinds present — the signal the privacy guards read.

    `{"CASE_NUMBER"}` is a stronger and cheaper case-specific signal than re-running the
    worded patterns over the text, and it catches the code form (`CR24-1234`) that the
    guard's own patterns never matched.
    """
    return frozenset(e.kind for e in result.entities)


def summary(result: Redacted) -> str:
    """Loggable description of what was found. Kinds and offsets only, never values."""
    if not result.ok:
        return f"redaction_failed({result.error})"
    if not result.entities:
        return "no_pii"
    return ",".join(f"{e.kind}@{e.start}" for e in result.entities)
