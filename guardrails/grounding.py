"""Grounding enforcement: no chunk of text leaves this layer without a real citation behind it.

`ingest.lookup.answer()` already abstains below its own confidence threshold
and only ever cites a `GlossaryEntry.source_url` or a corpus chunk's own
`url` — it cannot fabricate a citation (see that module's docstring). This is
the second, independent check on the way *out*, not a replacement for that
guarantee: it re-verifies the citation shape on every response and applies
the guardrail layer's own confidence floor (`config.GROUNDING_MIN_CONFIDENCE`,
independently tunable from `ingest.lookup.SCORE_THRESHOLD`), so tightening
this layer's policy never requires touching `ingest/`.
"""

from __future__ import annotations

from .config import GROUNDING_ABSTAIN_TEXT, GROUNDING_MIN_CONFIDENCE

_GROUNDED_MODES = frozenset({"definition", "retrieval"})


def _has_valid_citation(result: dict) -> bool:
    citations = result.get("citations") or []
    return any((citation or {}).get("url") for citation in citations)


def enforce_grounding(
    result: dict, min_confidence: float = GROUNDING_MIN_CONFIDENCE
) -> dict:
    """Downgrade `result` to an abstain shape if it fails the grounding check.

    Two ways a `definition`/`retrieval` result can fail:

    - no citation carries a non-empty `url` — an answer with nothing to link
      to is worse than admitting there is no answer, the same reasoning
      `ingest.chunker.attach_citations()` applies on the way in.
    - (`retrieval` only) `confidence` is `None` or below `min_confidence` — a
      second look at the same number `lookup.answer()` already checked,
      against a floor this layer owns independently.

    `abstain` (and any other mode this layer doesn't recognize) passes through
    unchanged; there is nothing to re-check on a result that already claims no
    answer.
    """
    mode = result.get("mode")
    if mode not in _GROUNDED_MODES:
        return result

    if not _has_valid_citation(result):
        return _abstain_from("missing_citation")

    if mode == "retrieval":
        confidence = result.get("confidence")
        if confidence is None or confidence < min_confidence:
            return _abstain_from("below_grounding_confidence_floor")

    return result


def _abstain_from(reason: str) -> dict:
    return {
        "mode": "abstain",
        "text": GROUNDING_ABSTAIN_TEXT,
        "citations": [],
        "confidence": None,
        "grounding_override_reason": reason,
    }
