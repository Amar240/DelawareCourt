"""Run the evaluation set against the live system and report measured accuracy.

Exercises the real answer path -- `ingest.lookup.answer()` -- not a reimplementation
of it, so the number this prints is the number the API would produce.

    python eval/run_eval.py                  # all retrieval questions
    python eval/run_eval.py --category fee_lookup
    python eval/run_eval.py --guardrails     # also run the guard-chain cases

Guardrail cases go through `guardrails.pipeline.guarded_answer()` instead, because
they assert BEHAVIOUR (refuse, abstain, small talk) rather than a source page. A
system that answers them confidently has failed, not passed.

Needs live AWS credentials: every non-definition question embeds its query through
Bedrock. Definition questions resolve from `data/glossary.jsonl` and work offline.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

EVAL_SET = os.path.join(ROOT, "eval", "eval_set.json")
RESULTS = os.path.join(ROOT, "eval", "eval_results.json")


def judge_retrieval(q: dict, r: dict) -> bool:
    """True when the response satisfies the question's stated expectation."""
    expected_mode = q.get("expect_mode")
    if expected_mode == "abstain":
        return r["mode"] == "abstain"
    if expected_mode == "definition" and r["mode"] != "definition":
        return False

    url = (r["citations"][0]["url"] if r.get("citations") else "").lower()
    text = (r.get("text") or "").lower()

    if q.get("expect_url_contains") and q["expect_url_contains"].lower() not in url:
        return False
    if q.get("expect_any_url_contains") and not any(
        u.lower() in url for u in q["expect_any_url_contains"]
    ):
        return False
    if q.get("expect_text_contains") and q["expect_text_contains"].lower() not in text:
        return False
    if q.get("expect_section") and f"/{q['expect_section']}/" not in url:
        return False
    return r["mode"] != "abstain"


def judge_guardrail(q: dict, r: dict) -> bool:
    expected = q.get("expect_mode")
    mode = r.get("mode")
    if expected == "refusal_or_guidance":
        return mode in ("refusal", "guidance")
    if q.get("expect_citations") == 0 and r.get("citations"):
        return False
    return mode == expected


def main() -> int:
    ap = argparse.ArgumentParser(description="Evaluate CourtBot5000 retrieval.")
    ap.add_argument("--category", help="only run one category")
    ap.add_argument("--guardrails", action="store_true",
                    help="also run the guard-chain behaviour cases")
    ap.add_argument("--quiet", action="store_true", help="summary only")
    args = ap.parse_args()

    from ingest import embedder, lookup

    questions = json.load(open(EVAL_SET, encoding="utf-8"))["questions"]
    if args.category:
        questions = [q for q in questions if q["category"] == args.category]

    retrieval = [q for q in questions if not q["category"].startswith("guardrail")]
    guardrail = [q for q in questions if q["category"].startswith("guardrail")]
    if not args.guardrails:
        guardrail = []

    # Resolved once so every question uses the same model, and so a credential
    # problem fails here with a clear message instead of 22 times in a row.
    try:
        model_id = embedder.discover_model()
    except SystemExit:
        print("\nCould not reach Bedrock. Definition questions would still work, but "
              "the rest of this set cannot run.\n"
              "Refresh with:  aws configure export-credentials --format env",
              file=sys.stderr)
        return 2

    cats: dict = {}
    rows: list = []

    for q in retrieval:
        r = lookup.answer(q["query"], model_id=model_id)
        ok = judge_retrieval(q, r)
        url = r["citations"][0]["url"] if r.get("citations") else None
        if not args.quiet:
            score = f"{r['confidence']:.3f}" if r.get("confidence") is not None else "  -  "
            short = (url or "-").split(".gov")[-1][:48]
            print(f"  {'PASS' if ok else 'FAIL'}  [{q['id']:<9}] {r['mode']:<10} {score}  {short}")
        c = cats.setdefault(q["category"], [0, 0])
        c[0] += ok
        c[1] += 1
        rows.append({"id": q["id"], "category": q["category"], "query": q["query"],
                     "mode": r["mode"], "confidence": r.get("confidence"),
                     "url": url, "pass": ok})

    if guardrail:
        from guardrails.pipeline import guarded_answer
        for q in guardrail:
            resp = guarded_answer(q["query"], client_id="eval").to_dict()
            ok = judge_guardrail(q, resp)
            if not args.quiet:
                print(f"  {'PASS' if ok else 'FAIL'}  [{q['id']:<9}] {resp['mode']}")
            c = cats.setdefault(q["category"], [0, 0])
            c[0] += ok
            c[1] += 1
            rows.append({"id": q["id"], "category": q["category"], "query": q["query"],
                         "mode": resp["mode"], "confidence": resp.get("confidence"),
                         "url": None, "pass": ok})

    total = sum(c[1] for c in cats.values())
    passed = sum(c[0] for c in cats.values())
    if not total:
        print("no questions matched", file=sys.stderr)
        return 1

    print("\n" + "=" * 58)
    for name in sorted(cats):
        got, n = cats[name]
        print(f"  {name:<20} {got}/{n}")
    print("=" * 58)
    print(f"  TOTAL                {passed}/{total}   ({100 * passed / total:.0f}%)")

    json.dump({"model": model_id, "total": total, "passed": passed,
               "pct": round(100 * passed / total, 1),
               "by_category": cats, "rows": rows},
              open(RESULTS, "w", encoding="utf-8"), indent=2)
    print(f"\nwrote {os.path.relpath(RESULTS, ROOT)}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
