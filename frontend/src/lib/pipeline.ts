import type { QueryResponse } from "@/types";

// Human-readable pipeline classification for "Behind the scenes" (stage 7),
// built to match the REAL order guardrails/pipeline.py::guarded_answer()
// runs in: rate limit -> input sanitization -> legal-advice scope guard ->
// ingest.lookup.answer() -> grounding enforcement. Every string below
// corresponds to an actual branch in that function, not a guess dressed up
// as one — this panel exists so an evaluator can check the system's own
// account of what happened, so it has to be traceable to real code.
//
// One line NOT shown here on purpose: a numeric "grounding_override_reason"
// (missing_citation / below_grounding_confidence_floor) that grounding.py
// computes internally. `guarded_answer()` never copies that field onto the
// response it returns — GuardedResponse has no field for it — so it does not
// reach the API and this module has nothing real to report for it. Currently
// the two guardrail-layer and ingest-layer confidence floors are equal
// (both 0.40), so lookup.answer() itself already abstains before grounding's
// own check would ever fire; showing a reason for a branch that cannot
// currently be reached would be more confusing than showing none.
export function guardrailClassification(response: QueryResponse): string {
  switch (response.mode) {
    case "blocked_rate_limit":
      return "Stopped at rate limiting — before input reached sanitization, the scope guard, or retrieval.";
    case "blocked_input":
      return "Stopped at input sanitization — before the scope guard or retrieval ran.";
    case "refusal":
      return "Stopped by a guardrail — either a privacy/case-access limit (no retrieval attempted, spec sections 8-9), or an advice-shaped question where retrieval could not identify a specific court (Category C).";
    case "service_unavailable":
      return "ingest.lookup.answer() raised before returning — corpus/vector store or Bedrock unreachable. No guardrail verdict on content.";
    case "small_talk":
      return "Recognized as an ordinary conversational message (spec section 3) — answered directly, with no retrieval and no citation.";
    case "guidance":
      return "Advice-shaped question, but retrieval identified a specific court — so it guides toward that court's resource without resolving the legal question (Category B).";
    case "definition":
      return "Passed every guardrail. Exact glossary term match — no retrieval or confidence score involved.";
    case "retrieval":
      return "Passed every guardrail, including the 0.40 grounding floor (independently re-checked here from ingest.lookup's own).";
    case "abstain":
      return "Passed rate limit, input check, and the scope guard. No citable chunk reached the 0.40 grounding floor, so the system abstained rather than guess.";
    default:
      return `Unrecognized mode "${response.mode}".`;
  }
}

// "Retrieval score vs the 0.40 abstain threshold" (spec bullet 1). Only
// `retrieval` mode carries a real confidence number end to end — definition
// is an exact lookup with nothing to score, and every blocked/abstained mode
// intentionally carries `confidence: null` (guardrails/pipeline.py's
// `_blocked()` and grounding's `_abstain_from()` both set it, and
// ingest.lookup's own abstain path does too) precisely so nothing downstream
// mistakes "no answer" for "a low-confidence answer".
const GROUNDING_FLOOR = 0.4;

export function scoreLine(response: QueryResponse): string {
  if (response.mode === "retrieval" && response.confidence !== null) {
    const score = response.confidence.toFixed(4);
    return `${score} vs floor ${GROUNDING_FLOOR.toFixed(2)} — above, retrieved`;
  }
  if (response.mode === "definition") {
    return "n/a — exact glossary match, no similarity score computed";
  }
  if (response.mode === "guidance" && response.confidence !== null) {
    const score = response.confidence.toFixed(4);
    return `${score} — retrieval identified a court; answer guides rather than resolves`;
  }
  if (response.mode === "abstain") {
    return `no chunk reached ${GROUNDING_FLOOR.toFixed(2)} (or no citable match at all)`;
  }
  return "n/a — no retrieval attempted for this mode";
}
