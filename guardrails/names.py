"""Personal-name and address detection — F2 steps 5 and 6.

The other PII types are shapes: a phone number looks like a phone number, an SSN
looks like an SSN, a case number looks like `CR24-1234`. A name looks like a
capitalised word, and so does "Chancery".

That is the whole problem, and it is not academic here. The redacted string is
what gets embedded, so a false positive does not merely over-redact — it deletes
the search term. "How do I appeal to the Court of Common Pleas" redacted to "how
do I appeal to the [PERSON_NAME]" retrieves nothing, and the user gets an
abstention on a question the corpus answers well. A naive capitalised-token rule
would do this to a large share of the questions this system exists to serve.

So there is no bare capitalisation rule anywhere in this module. Two detectors,
both of which have to be *asked* for a name rather than guessing at one:

  cue-anchored regex   "my name is X", "Judge X", "my landlord X", "versus X".
                       Offline, deterministic, no credentials. Misses any name
                       that appears without a cue — which is the honest cost of
                       not breaking retrieval.

  Amazon Comprehend    `detect_pii_entities`, opt-in via `config.NAME_DETECTION`.
                       Real NER, so it catches the uncued cases. Needs
                       credentials, and per requirement 1.4 a detector error
                       fails the request closed rather than degrading quietly.

Both run when Comprehend is enabled; `redact.py` reconciles their spans with the
regex detectors' the same way it reconciles any other overlap.

Only NAME and ADDRESS are taken from Comprehend even though it also returns
PHONE, EMAIL and SSN. Those three already have deterministic patterns, and
preferring Comprehend's version would mean the same query redacts differently
depending on whether the network was reachable.
"""

from __future__ import annotations

import logging
import re

from . import config

logger = logging.getLogger("guardrails.names")


class NameDetectionError(RuntimeError):
    """Comprehend was asked and could not answer. The caller fails closed."""


_CUE_RES = tuple(re.compile(p, re.IGNORECASE) for p in config.NAME_CUE_PATTERNS)

# Case-sensitive on purpose. These are capitalised proper nouns; matching
# case-insensitively would let "against may" (the month pattern) suppress a
# legitimate detection of someone actually surnamed May.
_PROTECTED_RE = re.compile(
    "|".join(f"(?:{term})" for term in config.NAME_PROTECTED_TERMS)
)

# Cheap guards on a captured span before it is trusted.
_MIN_NAME_CHARS = 2
_MAX_NAME_CHARS = 60


def _protected_spans(raw: str) -> list:
    """Character ranges of every protected phrase in the ORIGINAL text.

    Computed over the whole query rather than over each captured span, and that
    distinction is what fixes the case that caught me: "can I bring my dog to
    the Leonard L. Williams Justice Center" made the title pattern fire on
    "Justice" and capture "Center". Checking "Center" on its own finds nothing
    protected — it is a perfectly ordinary capitalised word. Checking it against
    the query shows it sitting inside "Leonard L. Williams Justice Center",
    which is a building.

    A protected phrase always wins over an overlapping name capture. Names are
    the one PII type where a false positive costs the user their answer, so a
    tie goes to leaving the text alone.
    """
    return [m.span() for m in _PROTECTED_RE.finditer(raw or "")]


def _overlaps_protected(start: int, end: int, protected: list) -> bool:
    return any(start < p_end and p_start < end for p_start, p_end in protected)


def detect_regex(raw: str) -> list:
    """Cue-anchored name spans as `(start, end, kind)` tuples. Never raises.

    Only group 1 is returned — the cue that introduced the name stays in the
    text. "My name is [PERSON_NAME]" keeps the sentence shape the privacy guards
    route on; redacting the cue along with the name would leave a bare
    placeholder and lose it.
    """
    out = []
    if not raw:
        return out
    protected = _protected_spans(raw)
    for pattern in _CUE_RES:
        for match in pattern.finditer(raw):
            start, end = match.span(1)
            if start < 0 or end <= start:
                continue
            # The cue patterns allow trailing whitespace inside the capture
            # ("{1,3}" of "word + optional space"). Trimming it here keeps the
            # substitution tight: "my name is [PERSON_NAME] and I live..." rather
            # than "[PERSON_NAME]and I live...".
            captured = raw[start:end].rstrip()
            end = start + len(captured)
            if not (_MIN_NAME_CHARS <= len(captured) <= _MAX_NAME_CHARS):
                continue
            if _overlaps_protected(start, end, protected):
                continue
            out.append((start, end, "NAME"))
    return out


def _comprehend_client():
    """A Comprehend client with timeouts inside the redaction budget.

    Imported lazily so that `NAME_DETECTION = "regex"` — the default — needs
    neither boto3 configuration nor a credential lookup at import time.
    """
    import boto3
    from botocore.config import Config

    return boto3.client(
        "comprehend",
        config=Config(
            connect_timeout=config.NAME_DETECTION_TIMEOUT,
            read_timeout=config.NAME_DETECTION_TIMEOUT,
            # One retry, not the default several. Requirement 1.3 gives the
            # whole redaction five seconds; three retries at a three-second
            # read timeout would blow that budget and the request would fail on
            # a deadline instead of on a clean detector error.
            retries={"max_attempts": 1, "mode": "standard"},
        ),
    )


def detect_comprehend(raw: str, client=None) -> list:
    """NAME and ADDRESS spans from Comprehend. Raises `NameDetectionError`.

    Raising rather than returning `[]` is the point. An empty list is
    indistinguishable from "there were no names", and treating a failed call as
    a clean result is exactly how a fail-closed boundary quietly stops being
    one. The caller decides what to do; `redact.py` fails the request.
    """
    if not raw or not raw.strip():
        return []

    try:
        client = client if client is not None else _comprehend_client()
        response = client.detect_pii_entities(Text=raw, LanguageCode="en")
    except Exception as exc:  # noqa: BLE001 - every failure is one failure here
        raise NameDetectionError(f"{type(exc).__name__}: {exc}") from exc

    out = []
    protected = _protected_spans(raw)
    for entity in response.get("Entities", []) or []:
        kind = config.COMPREHEND_KIND_MAP.get(entity.get("Type"))
        if kind is None:
            continue
        if float(entity.get("Score", 0.0)) < config.NAME_CONFIDENCE_MIN:
            continue
        start = int(entity.get("BeginOffset", -1))
        end = int(entity.get("EndOffset", -1))
        if start < 0 or end <= start or end > len(raw):
            continue
        # The protected-term check applies to Comprehend too. It is a general
        # NER model with no idea that "Chancery" is a court in this corpus, and
        # it does label court names as people often enough to matter.
        if kind == "NAME" and _overlaps_protected(start, end, protected):
            continue
        out.append((start, end, kind))
    return out


def detect(raw: str, mode: str | None = None, client=None) -> list:
    """Every name/address span, from whichever detectors this deployment uses.

    Raises `NameDetectionError` only when Comprehend was enabled and failed. In
    `regex` mode this function cannot fail, which is what makes that mode the
    safe default for a demo.
    """
    mode = mode if mode is not None else config.NAME_DETECTION
    spans = detect_regex(raw)

    if mode == "comprehend":
        # Deliberately not wrapped in a try/except that falls back to the regex
        # result. A silent downgrade from "real NER" to "cue patterns only" is
        # a privacy regression the operator would never see, and requirement
        # 1.4 says a redaction error emits no redacted query at all.
        spans.extend(detect_comprehend(raw, client=client))
    elif mode != "regex":
        logger.warning("unknown NAME_DETECTION mode %r; using regex only", mode)

    return spans
