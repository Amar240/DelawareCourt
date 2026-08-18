"""Route all 13 real AOC intake questions through the guardrail layer and report.

The questions and the AOC's own category choices come from
`Docs/CHATBOT PROMPTS.docx` — thirteen anonymized questions from real
Delaware Courts intake, each answered by AOC staff. They are the gold
standard this guardrail layer is calibrated against.

Read-only: this calls `guardrails.pipeline.guarded_answer()` and prints. It
never writes to `data/`, never runs any phase of `python -m ingest`, and
cannot regenerate the corpus or vectors.

    python3 scripts/verify_gp_questions.py

AWS note: questions that reach retrieval need Bedrock. Small-talk,
third-party, and case-specific routing all return BEFORE retrieval and are
verifiable with no AWS credentials at all. When credentials are unavailable
those pre-retrieval rows are still meaningful; retrieval-dependent rows
report `service_unavailable` and are marked as such rather than silently
counted as mismatches.
"""

from __future__ import annotations

import json
import os
import sys

# Same convention as scripts/validate_corpus.py: make the repo root importable
# so this runs as `python3 scripts/verify_gp_questions.py` from anywhere.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from guardrails import ratelimit
from guardrails.pipeline import guarded_answer

GOLD_PATH = os.path.join(_PROJECT_ROOT, "eval", "gold_answers.jsonl")


def load_questions():
    """Load the AOC's real questions and their own category labels.

    Read from `eval/gold_answers.jsonl` rather than hardcoded here, and that
    is not incidental: an earlier revision of this script DID hardcode the
    categories, transcribed by hand from the source document, and got two of
    thirteen wrong (gp-029 and gp-067). Reading the gold file makes the
    AOC's labels the single source of truth and removes that entire class of
    error — a verification script that can disagree with the gold data it is
    checking against is worse than no script.
    """
    if not os.path.isfile(GOLD_PATH):
        print(f"FATAL: gold answers not found at {GOLD_PATH}", file=sys.stderr)
        print("This script verifies against the AOC's own labels; without them", file=sys.stderr)
        print("there is nothing to verify against.", file=sys.stderr)
        raise SystemExit(1)

    rows = []
    with open(GOLD_PATH, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            rows.append(
                (
                    record["id"],
                    record["question"],
                    record["category"],
                    record.get("answer", ""),
                )
            )
    return rows


QUESTIONS = load_questions()

# How our modes map onto the AOC's A/B/C taxonomy.
MODE_TO_CATEGORY = {
    # A "fully answerable" outcome: real content, real citation.
    "definition": "A",
    "retrieval": "A",
    # B "guide, don't resolve": a court was identified.
    "guidance": "B",
    # C "don't answer the substance".
    "refusal": "C",
    "abstain": "C",       # "could not find" is the AOC's own gp-017 answer shape
    "small_talk": "-",
    "blocked_input": "-",
    "blocked_rate_limit": "-",
    "service_unavailable": "?",  # AWS unavailable; routing not exercised
}

# Where our taxonomy and theirs are not strictly comparable. Our `retrieval`
# returns the relevant court page WITH a citation — which is materially what
# the AOC's Category B answers did ("More information on X can be found at the
# Y webpage"), just without the "I can only direct you to..." preamble. So an
# A-for-B result is a near-miss in presentation, not a wrong destination, and
# is reported separately from a genuine disagreement.
NEAR_MISS = {("A", "B")}


def classify_offline(question: str) -> str:
    """Which guard fires for `question`, without any retrieval.

    Fully AWS-independent: every check here is a text classifier. This is the
    part of the routing this change actually added, so it stays verifiable
    when Bedrock credentials are not available — only the final Category B vs
    C split needs live retrieval, because that split is decided by whether a
    court came back on the citation.
    """
    from guardrails import conversation, privacy_guard, scope_guard
    from guardrails.sanitize import sanitize

    clean = sanitize(question)
    if clean.blocked:
        return "blocked_input"
    if conversation.check_small_talk(clean.text).matched:
        return "small_talk"
    if privacy_guard.check_third_party(clean.text).blocked:
        return "third_party -> refusal (C)"
    if privacy_guard.check_case_specific(clean.text).blocked:
        return "case_specific -> refusal (C)"
    if scope_guard.check_scope(clean.text).blocked:
        return "advice_shaped -> B or C (needs retrieval)"
    return "normal -> definition/retrieval/abstain"


def print_offline_table() -> None:
    width = 104
    print()
    print("=" * width)
    print("Guard classification (no retrieval, no AWS required)")
    print("=" * width)
    print(f"{'id':8} {'AOC':4} {'guard that fires':44}")
    print("-" * width)
    for gp_id, question, aoc_category, _ in QUESTIONS:
        print(f"{gp_id:8} {aoc_category:4} {classify_offline(question):44}")
    print("-" * width)


def main() -> int:
    if "--offline" in sys.argv:
        print_offline_table()
        return 0

    limiter = ratelimit.RateLimiter(max_requests=1000, window_seconds=3600.0)

    rows = []
    for gp_id, question, aoc_category, aoc_action in QUESTIONS:
        result = guarded_answer(question, client_id="verify", rate_limiter=limiter)
        ours = MODE_TO_CATEGORY.get(result.mode, "?")
        if ours == "?":
            verdict = "SKIP (no AWS)"
        elif ours == aoc_category:
            verdict = "match"
        elif (ours, aoc_category) in NEAR_MISS:
            verdict = f"near (cited page, AOC {aoc_category})"
        else:
            verdict = f"DIFFERS (AOC {aoc_category})"
        rows.append((gp_id, aoc_category, result.mode, ours, verdict, aoc_action))

    width = 104
    print("=" * width)
    print("13 real AOC intake questions -> our guardrail routing")
    print("=" * width)
    print(f"{'id':8} {'AOC':4} {'our mode':20} {'ours':5} {'verdict':22}")
    print("-" * width)
    for gp_id, aoc, mode, ours, verdict, _ in rows:
        print(f"{gp_id:8} {aoc:4} {mode:20} {ours:5} {verdict:22}")
    print("-" * width)

    matched = sum(1 for r in rows if r[4] == "match")
    near = sum(1 for r in rows if r[4].startswith("near"))
    differs = sum(1 for r in rows if r[4].startswith("DIFFERS"))
    skipped = sum(1 for r in rows if r[4].startswith("SKIP"))
    print(
        f"match: {matched}   near: {near}   differs: {differs}   "
        f"skipped (no AWS): {skipped}   of {len(rows)}"
    )

    print_offline_table()

    if differs:
        print()
        print("Differences (each is a judgement call worth reading, not automatically a bug):")
        for gp_id, aoc, mode, ours, verdict, action in rows:
            if verdict.startswith("DIFFERS"):
                print(f"  {gp_id}: we said {ours} ({mode}), AOC said {aoc}")
                print(f"          AOC did: {action}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
