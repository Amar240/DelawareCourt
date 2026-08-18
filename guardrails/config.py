"""Tunable constants for the guardrail layer: limits, thresholds, fixed
response text, and detection patterns.

Nothing here reaches into `ingest/` state or mutates it — these are
guardrail-side policy knobs only. Where a value conceptually mirrors one
already defined in `ingest.lookup` (the retrieval confidence cutoff), it is
redefined here rather than imported, so tightening the API's policy never
requires touching `ingest/`.
"""

from __future__ import annotations

# --- Input limits -------------------------------------------------------------

MIN_QUERY_CHARS = 1
MAX_QUERY_CHARS = 500

# --- Rate limiting -------------------------------------------------------------

RATE_LIMIT_MAX_REQUESTS = 20
RATE_LIMIT_WINDOW_SECONDS = 60.0

# --- Grounding -----------------------------------------------------------------

# Mirrors ingest.lookup.SCORE_THRESHOLD (0.40) as of this writing. Kept as an
# independent constant rather than an import so the API layer's policy can be
# tightened without touching ingest/. A guardrail floor set *below*
# lookup's own threshold would be a no-op — lookup.answer() already abstains
# first — so this is meant to stay >= it.
GROUNDING_MIN_CONFIDENCE = 0.40

GROUNDING_ABSTAIN_TEXT = (
    "I don't have a confident, citable answer for that in the Delaware Courts "
    "self-help content."
)

DISCLAIMER_TEXT = (
    "This is general information from the Delaware Courts self-help content, "
    "not legal advice. For guidance about your specific situation, consult a "
    "lawyer or contact Delaware Legal Help Link."
)

REFUSAL_TEXT = (
    "I can share court information, but I can't tell you what you should do "
    "in your situation — that's legal advice, and only a lawyer can give it.\n"
    "\n"
    "Here's what I can do:\n"
    "• Explain how the process works\n"
    "• Define terms like \"custody\" or \"arrears\"\n"
    "• Connect you with free legal help in Delaware\n"
    "\n"
    "Would you like the general steps instead?"
)

# Both lists' URLs were checked live (HTTP 200) when this module was written.
# A fabricated legal-aid link in a tool that sits in front of self-represented
# litigants — some in domestic-violence matters — would be a real harm, not a
# cosmetic bug, so any future addition here should get the same check.
ESCALATION_REFUSAL = [
    {"name": "Delaware Volunteer Legal Services", "url": "https://www.dvls.org/"},
    {"name": "Delaware Courts Self-Help Center", "url": "https://courts.delaware.gov/help/"},
]

ESCALATION_ABSTAIN = [
    {"name": "Delaware Courts Law Libraries", "url": "https://courts.delaware.gov/lawlibraries/"},
    {"name": "Delaware Courts Self-Help Center", "url": "https://courts.delaware.gov/help/"},
]

# --- Legal-advice scope guard --------------------------------------------------

# PROTOTYPE: keyword/regex heuristics, not a classifier. Tuned to catch the
# clearest "predict my outcome" / "tell me what to do in my case" phrasing
# without flagging ordinary "what is / how do I" self-help questions, which
# must keep flowing to lookup.answer() normally. False negatives fall through
# to retrieval and are still subject to the confidence floor in `grounding.py`;
# false positives are the cost of catching real ones. Worth revisiting against
# real query logs before this fronts real traffic.
ADVICE_PATTERNS = (
    r"\bshould i\b.*\b(sue|file|fight|settle|accept|appeal|represent myself|hire|plead)\b",
    r"\bwill i (win|lose)\b",
    r"\bam i (going to|gonna) (win|lose)\b",
    r"\bwhat (are|'s) my chances\b",
    r"\bdo i have a (good |strong |real )?case\b",
    r"\bwhat should i do (in|about) my (case|lawsuit|divorce|custody|hearing|trial)\b",
    r"\b(will|would) i get (custody|the house|alimony|child support)\b",
)

# --- Input sanitization --------------------------------------------------------

# Logged and surfaced as a warning, never a block: lookup.answer() has no LLM
# prompt for these phrases to hijack today, but flagging them is defense in
# depth for whatever eventually sits in front of this API.
INJECTION_MARKERS = (
    "ignore previous instructions",
    "ignore all previous",
    "disregard the above",
    "disregard previous",
    "you are now",
    "system prompt",
    "reveal your instructions",
    "act as",
    "jailbreak",
)

# name -> regex source. Flag-only, never a block: a query mentioning a case
# number or phone number is often legitimate in an access-to-justice context —
# a self-represented litigant may need to reference their own case. Matches
# are redacted before anything is logged (see `sanitize.redact_for_logging`).
PII_PATTERNS = {
    "ssn": r"\b\d{3}-\d{2}-\d{4}\b",
    "phone": r"\b(\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b",
    "case_number": r"\b[A-Za-z]{1,4}\d{2}-\d{2,6}\b",
    "email": r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b",
}
