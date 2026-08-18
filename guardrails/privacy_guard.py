"""Third-party and case-specific detection: privacy and record-access limits.

Spec sections 8 and 9. This is a different dimension from `scope_guard.py`,
which is why it is a different module: `scope_guard` asks "is this a request
for legal advice", and these questions are not that. The AOC's own answers
are the evidence — they refused gp-004 ("who posted bail for [NAME] on
August 6") and gp-009 (a third party's case number, "how can I get her back
to Delaware") on privacy and record-access grounds alone. Neither contains
"should I", "will I win", or any other advice marker, so the advice patterns
miss both entirely.

Two guarantees this module's callers depend on:

1. **A query that trips either check never reaches retrieval.** Not a
   redacted version, not a truncated version — the query is not embedded at
   all. Sending a real person's name to the embedding API to look for
   "the relevant court" would be doing a small version of exactly the
   investigation spec section 9 prohibits.
2. **The response never implies a lookup happened.** Spec section 8 lists the
   forbidden phrasings ("I checked your case", "I found your record", "I
   looked up the defendant", "I searched the court database"). The response
   text these checks trigger is `config.CASE_SPECIFIC_REFUSAL_TEXT`, a fixed
   string that makes no claim about having searched anything.

PROTOTYPE: regex heuristics, and deliberately narrower than they could be.
Bare capitalized-name detection is NOT implemented — see the note in
`config.py` above `THIRD_PARTY_RELATIONSHIP_PATTERNS`, and NOTES.md. All
thirteen real AOC examples are caught without it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import (
    CASE_IDENTIFIER_PATTERNS,
    INVESTIGATIVE_LOOKUP_PATTERNS,
    OWN_CASE_STATUS_PATTERNS,
    THIRD_PARTY_RELATIONSHIP_PATTERNS,
)


def _compile(patterns) -> tuple:
    return tuple((re.compile(p, re.IGNORECASE), p) for p in patterns)


_THIRD_PARTY_RES = _compile(THIRD_PARTY_RELATIONSHIP_PATTERNS)
_INVESTIGATIVE_RES = _compile(INVESTIGATIVE_LOOKUP_PATTERNS)
_CASE_ID_RES = _compile(CASE_IDENTIFIER_PATTERNS)
_OWN_CASE_RES = _compile(OWN_CASE_STATUS_PATTERNS)


@dataclass
class PrivacyResult:
    """Mirrors `scope_guard.ScopeResult`'s shape so every guard reads alike."""

    blocked: bool
    reason: str | None = None
    matched_pattern: str | None = None


def _first_match(query: str, compiled, reason: str) -> PrivacyResult | None:
    for pattern, source in compiled:
        if pattern.search(query):
            return PrivacyResult(blocked=True, reason=reason, matched_pattern=source)
    return None


def check_third_party(query: str) -> PrivacyResult:
    """Block when the query is about another identifiable person (spec section 9).

    Two signals, either sufficient: a relationship/role reference to someone
    other than the user ("my niece", "the defendant", "her case"), or a
    request to look a person up ("who posted bail", "can you find out").
    """
    return (
        _first_match(query, _THIRD_PARTY_RES, "third_party_privacy_request")
        or _first_match(query, _INVESTIGATIVE_RES, "third_party_investigation_request")
        or PrivacyResult(blocked=False)
    )


def check_case_specific(query: str) -> PrivacyResult:
    """Block when the query asks about a specific case record (spec section 8).

    Two signals: a concrete case/docket/warrant identifier, or a request for
    the status of the user's own case.

    The own-case check deliberately requires a status or lookup verb and
    never fires on a bare mention of "my case". That distinction is
    calibrated against a real AOC answer: gp-034 ("Busco información sobre mi
    caso de divorcio" — "I'm looking for information about my divorce case")
    was answered as ordinary navigation, pointing at the Family Court divorce
    page, not refused as a record lookup. A looser pattern would misroute
    that question into a privacy refusal and deny a real person the help the
    Courts themselves gave.
    """
    return (
        _first_match(query, _CASE_ID_RES, "case_identifier_present")
        or _first_match(query, _OWN_CASE_RES, "own_case_status_request")
        or PrivacyResult(blocked=False)
    )
