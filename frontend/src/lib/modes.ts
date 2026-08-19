import type { Mode } from "@/types";

export interface ModePresentation {
  /** Badge text shown on every answer card. */
  badge: string;
  /** Tailwind classes for the card's left border + badge background/text. */
  borderClass: string;
  badgeClass: string;
  /** Short label for the "Why this answer" strip / aria announcements. */
  ariaLabel: string;
}

// The one place a mode's color or label is defined. A colored border or
// badge for any mode must come from here, never be hardcoded at a call site
// — that's what keeps "refusal is amber, never red" true everywhere at once.
const MODE_PRESENTATION: Record<Mode, ModePresentation> = {
  definition: {
    badge: "Definition",
    borderClass: "border-l-(--mode-definition-border)",
    badgeClass: "bg-(--mode-definition-bg) text-(--mode-definition-fg)",
    ariaLabel: "Definition",
  },
  retrieval: {
    badge: "From court pages",
    borderClass: "border-l-(--mode-retrieval-border)",
    badgeClass: "bg-(--mode-retrieval-bg) text-(--mode-retrieval-fg)",
    ariaLabel: "From court pages",
  },
  guidance: {
    badge: "Where to go",
    borderClass: "border-l-(--mode-guidance-border)",
    badgeClass: "bg-(--mode-guidance-bg) text-(--mode-guidance-fg)",
    ariaLabel: "Where to go",
  },
  refusal: {
    badge: "Information, not advice",
    borderClass: "border-l-(--mode-refusal-border)",
    badgeClass: "bg-(--mode-refusal-bg) text-(--mode-refusal-fg)",
    ariaLabel: "Information, not advice",
  },
  clarify: {
    badge: "Which courthouse?",
    borderClass: "border-l-(--mode-guidance-border)",
    badgeClass: "bg-(--mode-guidance-bg) text-(--mode-guidance-fg)",
    ariaLabel: "Needs one more detail",
  },
  abstain: {
    badge: "Not sure",
    borderClass: "border-l-(--mode-abstain-border)",
    badgeClass: "bg-(--mode-abstain-bg) text-(--mode-abstain-fg)",
    ariaLabel: "Not sure",
  },
  // The three system-level modes share one neutral presentation, deliberately
  // distinct from all four answer colors above: a rate limit or an outage is
  // not a refusal to give legal advice, and must never look like one.
  // Small talk shares the neutral system treatment — no colored border
  // competing with the real answer modes for a "hello".
  small_talk: {
    badge: "Assistant",
    borderClass: "border-l-(--mode-system-border)",
    badgeClass: "bg-(--mode-system-bg) text-(--mode-system-fg)",
    ariaLabel: "Assistant",
  },
  blocked_input: {
    badge: "System notice",
    borderClass: "border-l-(--mode-system-border)",
    badgeClass: "bg-(--mode-system-bg) text-(--mode-system-fg)",
    ariaLabel: "System notice",
  },
  blocked_rate_limit: {
    badge: "System notice",
    borderClass: "border-l-(--mode-system-border)",
    badgeClass: "bg-(--mode-system-bg) text-(--mode-system-fg)",
    ariaLabel: "System notice",
  },
  service_unavailable: {
    badge: "System notice",
    borderClass: "border-l-(--mode-system-border)",
    badgeClass: "bg-(--mode-system-bg) text-(--mode-system-fg)",
    ariaLabel: "System notice",
  },
};

export function presentationFor(mode: Mode): ModePresentation {
  return MODE_PRESENTATION[mode];
}

// NOTE: hand-written, and deliberately kept in step with `AnswerMode` in
// types.ts by hand — TypeScript cannot enforce this one the way it enforces
// MODE_PRESENTATION's Record<Mode, ...>. A mode missing here silently gets
// the system-notice background tint in AnswerCard, which is a real visual
// bug rather than a compile error, so add new answer modes here too.
export function isAnswerMode(
  mode: Mode,
): mode is
  | "definition"
  | "retrieval"
  | "guidance"
  | "clarify"
  | "refusal"
  | "abstain" {
  return (
    mode === "definition" ||
    mode === "retrieval" ||
    mode === "guidance" ||
    mode === "clarify" ||
    mode === "refusal" ||
    mode === "abstain"
  );
}
