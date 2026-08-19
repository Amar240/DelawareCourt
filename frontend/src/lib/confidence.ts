// Qualitative confidence bands for the "Why this answer" strip.
//
// The strip shows a band, never the raw number. Research on lay users and
// numeric confidence is consistent: exact figures ("0.66") read as either
// false precision or noise, and a miscalibrated number actively damages
// trust. A litigant needs "the system is fairly sure" / "take this one with
// care", not two decimal places. The raw score still exists in the wire
// payload and will be surfaced verbatim in the "Behind the scenes" panel
// (stage 7), which is exactly where an evaluator — the one audience a raw
// number serves — will look for it.
//
// Band boundaries, and why they're these values:
//   >= 0.55        High    — empirically where correct retrieval hits cluster
//                            on this corpus (0.53–0.56 per ingest/lookup.py's
//                            own threshold notes).
//   0.40 – 0.55    Medium  — above the abstain floor but below the observed
//                            good-hit cluster.
//   < 0.40         (never rendered) — both ingest.lookup.SCORE_THRESHOLD and
//                            guardrails.config.GROUNDING_MIN_CONFIDENCE are
//                            0.40, so anything below it arrives as mode
//                            "abstain" with confidence null. The `null` return
//                            here exists for that case and for the three modes
//                            that never carry a score.
//
// Like Composer's MAX_QUERY_CHARS, the 0.40 floor is duplicated from the
// Python side rather than imported (different languages); if the backend
// tightens GROUNDING_MIN_CONFIDENCE, HIGH_BAND_MIN is the value to revisit.

export type ConfidenceBand = "high" | "medium";

export const HIGH_BAND_MIN = 0.55;
export const ABSTAIN_FLOOR = 0.4;

export function confidenceBand(confidence: number | null): ConfidenceBand | null {
  if (confidence === null || Number.isNaN(confidence)) return null;
  if (confidence >= HIGH_BAND_MIN) return "high";
  if (confidence >= ABSTAIN_FLOOR) return "medium";
  // Defensive: the backend abstains below the floor, so a scored answer
  // under 0.40 should be unreachable. If one ever arrives, showing no band
  // is more honest than inventing a "Low" the system's own policy says
  // should not have been answered at all.
  return null;
}

export function bandLabel(band: ConfidenceBand): string {
  return band === "high" ? "High" : "Medium";
}
