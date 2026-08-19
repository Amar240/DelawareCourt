"""Orchestration: rate limit -> sanitize -> scope guard -> `ingest.lookup.answer()` -> grounding enforcement.

`guarded_answer()` is the one function an API layer (or a CLI, or a test)
should call. Nothing in this module writes to `data/`, regenerates
`corpus.jsonl` or `vectors.npy`, or reaches into `ingest/` beyond calling the
read-only `lookup.answer()` entry point — this module's whole job is deciding
when *not* to call it, and cleaning up what it hands back when it does.

Response shape (`GuardedResponse.to_dict()`), a superset of
`ingest.lookup.answer()`'s three-key contract:

    {"mode": str, "text": str, "citations": [...], "confidence": float | None,
     "disclaimer": str | None, "warnings": [str, ...], "escalation": [...]}

`mode` covers every outcome, not just `lookup.answer()`'s three:
`"definition"` | `"retrieval"` | `"abstain"` (from `lookup.answer()`,
possibly downgraded here by grounding) | `"guidance"` (Category B — a court
was identified, so the response guides without resolving) | `"refusal"`
(Category C — legal advice with no identifiable court, or a
privacy/case-access limit) | `"small_talk"` (an ordinary conversational
message, answered without retrieval) | `"blocked_input"` |
`"blocked_rate_limit"` | `"service_unavailable"` (the corpus/vector store or
Bedrock is unreachable — see the `SystemExit` handling below). Every
blocked/unavailable mode carries an empty citation list and
`confidence=None`: nothing was retrieved, so nothing should look retrieved.

Routing order, each check stopping the chain (AOC spec sections 3, 4, 8, 9):

    1. rate limit / sanitize      (unchanged)
    2. small talk                 -> "small_talk", no retrieval, no citation
    3. named third party          -> "refusal", case-specific text, NOT embedded
    4. case-specific request      -> "refusal", case-specific text, NOT embedded
    5. advice-shaped              -> retrieve, then: court identified
                                     -> "guidance"; otherwise -> "refusal"
    6. otherwise                  -> definition / retrieval / abstain as before

Steps 3 and 4 return before `answer_fn` is ever called, so a query naming a
real person is never sent to the embedding API. Step 5 calls it exactly once,
the same call step 6 would have made — an advice-shaped query costs no more
than an ordinary one.

`escalation` is a short static list of `{"name", "url"}` legal-aid/self-help
contacts, attached only to `"refusal"` and `"abstain"` — the two modes where
the honest answer is "not from me, but here's where to go". The other blocked
modes (`blocked_input`, `blocked_rate_limit`, `service_unavailable`) are
system-level notices, not a refusal to give legal advice, so they carry none.
"""

from __future__ import annotations

import logging
import posixpath

from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

from ingest import lookup as ingest_lookup

from . import (
    conversation,
    gaps,
    practical,
    privacy_guard,
    questionlog,
    ratelimit,
    redact,
    scope_guard,
)
from .config import (
    PRACTICAL_TOPICS,
    CASE_SPECIFIC_REFUSAL_TEXT,
    TOPIC_COURT_FALLBACK,
    DISCLAIMER_TEXT,
    ESCALATION_ABSTAIN,
    ESCALATION_REFUSAL,
    GROUNDING_MIN_CONFIDENCE,
    REDACTION_FAILURE_TEXT,
    SSN_WARNING_TEXT,
    REFUSAL_TEXT,
)
from .grounding import enforce_grounding
from .sanitize import sanitize
from .summarize import summarize_for_display

logger = logging.getLogger("guardrails")

# Which modes carry the legal-advice disclaimer.
#
# `definition` deliberately dropped it (spec section 19: do not provide
# lengthy disclaimers unless necessary; state the limitation only when it
# matters). Nobody acts on a dictionary entry — "affidavit means a written
# statement of facts" carries no risk of being read as advice about the
# reader's own situation, so a disclaimer under it is noise that trains
# people to skip disclaimers everywhere.
#
# `retrieval` keeps it, unchanged. That is where the misread risk actually
# lives: a real procedural answer, often with a fee table, is exactly the
# thing someone can reasonably take as the court telling them what to do.
#
# `guidance` gets it, for the same reason — it is a response about the user's
# own situation that stops deliberately short of resolving it.
_DISCLAIMED_MODES = frozenset({"retrieval", "guidance"})

# mode -> escalation list, for the modes where "here's where else to go"
# belongs in the response. Every other mode gets none.
#
# `guidance` is absent on purpose, and it is not an oversight: a guidance
# response's own citation IS its navigation help — it names a court and links
# the page. Stacking a generic legal-aid list underneath a specific, correct
# court referral buries the useful answer under boilerplate.
_ESCALATION_BY_MODE = {
    "refusal": ESCALATION_REFUSAL,
    "abstain": ESCALATION_ABSTAIN,
}

# `court` values that do not identify a court. Per Docs/PIPELINE.md, `general`
# is the correct value for the ~206 indexed pages belonging to the
# Administrative Office of the Courts or the site as a whole — it is a real
# facet value, not a null, but it cannot answer "which court handles this".
_NO_COURT_IDENTIFIED = frozenset({"general", ""})

# The modes that carry real grounded retrieval behind them. Mirrors
# `grounding._GROUNDED_MODES` — redefined rather than imported for the same
# reason config.py redefines the confidence floor: this layer's routing policy
# should not shift because another module's internal set changed.
_GROUNDED_MODES = frozenset({"definition", "retrieval"})

# Court code -> the court's official name, for guidance copy. The corpus
# stores the short facet code (ingest/config.py::COURT_MAP); nobody arriving
# at a court website in a hurry knows what "ccp" is. Mirrors the frontend's
# `lib/courts.ts`, which does the same mapping for citation display.
#
# `general` is deliberately absent: it is not a court, and a guidance response
# is only ever built when `_identified_court()` found something that is.
COURT_DISPLAY_NAMES = {
    "jp": "Justice of the Peace Court",
    "ccp": "Court of Common Pleas",
    "family": "Family Court",
    "superior": "Superior Court",
    "supreme": "Supreme Court",
    "chancery": "Court of Chancery",
}


@dataclass
class GuardedResponse:
    mode: str
    text: str
    citations: list = field(default_factory=list)
    confidence: float | None = None
    disclaimer: str | None = None
    warnings: list = field(default_factory=list)
    escalation: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "text": self.text,
            "citations": self.citations,
            "confidence": self.confidence,
            "disclaimer": self.disclaimer,
            "warnings": self.warnings,
            "escalation": self.escalation,
        }


def _blocked(mode: str, text: str, warnings: list) -> GuardedResponse:
    return GuardedResponse(
        mode=mode,
        text=text,
        citations=[],
        confidence=None,
        warnings=warnings,
        escalation=list(_ESCALATION_BY_MODE.get(mode, [])),
    )


def _guarded_answer(
    ctx: dict,
    query: str,
    client_id: str = "anonymous",
    top_k: int = 5,
    min_confidence: float = GROUNDING_MIN_CONFIDENCE,
    rate_limiter: "ratelimit.RateLimiter | None" = None,
    answer_fn=None,
    retrieve_fn=None,
) -> GuardedResponse:
    """Run one query through every guardrail and, if nothing stops it, `answer_fn()`.

    `rate_limiter` and `answer_fn` are injectable so tests can swap in a fresh
    limiter (avoiding cross-test interference on a shared key) or a stub
    answer function (avoiding a real Bedrock call), without monkeypatching
    module globals. `answer_fn` defaults to `ingest.lookup.answer` when
    omitted — resolved at call time, not at import time, so a test's
    monkeypatch of `ingest.lookup.answer` is still honoured by a caller that
    does not pass `answer_fn` explicitly.

    Order matters and is deliberate: rate limit first (cheapest check, and the
    one protecting Bedrock spend, so it runs before any text processing at
    all), then input sanitization (reject unusable input before it is
    pattern-matched or logged), then the scope guard (reject
    personalized-advice questions before they reach retrieval), then the real
    lookup, then grounding enforcement on whatever came back.
    """
    limiter = rate_limiter if rate_limiter is not None else ratelimit.default_limiter
    answer_fn = answer_fn if answer_fn is not None else ingest_lookup.answer

    limit_result = limiter.check(client_id)
    if not limit_result.allowed:
        logger.info("guardrail: rate limit hit for client_id=%s", client_id)
        return _blocked(
            "blocked_rate_limit",
            "Too many requests. Try again in about "
            f"{int(limit_result.retry_after_seconds or 0)} second(s).",
            [],
        )

    clean = sanitize(query)
    if clean.blocked:
        logger.info(
            "guardrail: input blocked (%s) for client_id=%s",
            clean.block_reason,
            client_id,
        )
        return _blocked(
            "blocked_input",
            f"That question couldn't be processed: {clean.block_reason}.",
            [],
        )

    # --- PII redaction (F2) --------------------------------------------------
    # Everything below this point sees `query_text`, never `clean.text`. That
    # single substitution is the whole guarantee: the embedding model cannot
    # receive a case number, phone number, email address, or SSN, because the
    # only string ever handed to `answer_fn` is the redacted one.
    #
    # Before this, redaction existed but applied only to the log line, so any
    # query that tripped no guard was embedded verbatim — "how do I file for
    # divorce, my number is 302-555-1234" is not third-party, not case-specific,
    # and not advice-shaped, so the phone number went to Bedrock.
    #
    # Placeholders are typed rather than deleted because the shape of the
    # question is what routes it: "who posted bail for [NAME]" still matches the
    # investigative patterns, where a deletion would destroy that signal.
    #
    # Fail closed. A detector error rejects the request rather than passing the
    # raw text through — a half-redacted query is worse than a refused one,
    # because it looks safe.
    redacted = redact.redact(clean.text)
    if not redacted.ok:
        logger.error(
            "guardrail: redaction failed (%s) for client_id=%s",
            redacted.error,
            client_id,
        )
        return _blocked("blocked_input", REDACTION_FAILURE_TEXT, clean.warnings)

    query_text = redacted.text
    entity_kinds = redact.kinds(redacted)

    # Requirement 4.7: an SSN earns an explicit warning, not just a silent
    # substitution. The number is already gone by the time this is shown — the
    # point of saying so is that the user stops sending it. Appended to the
    # sanitizer's own warnings so it rides the existing response field and needs
    # no new wire contract.
    warnings = list(clean.warnings)
    if "SSN" in entity_kinds:
        warnings.append(SSN_WARNING_TEXT)

    ctx["query"] = query_text
    ctx["pii_kinds"] = entity_kinds

    # The question text is NOT logged here, and that omission is deliberate.
    #
    # This line carries client_id. The question log (guardrails/questionlog.py)
    # carries the question. Neither carries both, and they share no join key --
    # not a request id, not a timestamp precise enough to pair them.
    #
    # Redaction already removed names, numbers and addresses, but a redacted
    # question is not an anonymous one: "how do I get a PFA against my husband"
    # identifies a situation, and attached to a client_id it identifies a
    # person in it. The two stores are split so that no single log, subpoena or
    # breach reconstructs the pair.
    logger.info(
        "guardrail: request from client_id=%s [pii: %s]%s",
        client_id,
        redact.summary(redacted),
        f" [warnings: {', '.join(clean.warnings)}]" if clean.warnings else "",
    )

    # --- Small talk (spec section 3) -----------------------------------------
    # Answered directly, with no retrieval and no citation. Runs before every
    # content guard below because a greeting is not a Delaware Courts request
    # at all — routing "hello" through the advice or privacy patterns would be
    # asking the wrong question of it.
    small_talk = conversation.check_small_talk(query_text)
    if small_talk.matched:
        logger.info(
            "guardrail: small talk (%s) for client_id=%s", small_talk.trigger, client_id
        )
        return GuardedResponse(
            mode="small_talk",
            text=small_talk.response or "",
            citations=[],
            confidence=None,
            disclaimer=None,
            warnings=warnings,
            escalation=[],
        )

    # --- Third party / case-specific (spec sections 8 and 9) ------------------
    # Highest-priority content guards, ahead of the advice check, because
    # these are a different kind of limit: not "I won't advise you" but "I
    # don't have that record and shouldn't go looking". The AOC refused
    # gp-004 and gp-009 on exactly this basis, and neither question contains
    # any advice marker the scope guard looks for.
    #
    # Both paths return BEFORE `answer_fn` — the query is never embedded.
    # Sending a query naming a real person to the embedding API to hunt for
    # "the relevant court" would be a small version of the investigation spec
    # section 9 prohibits, and the fixed response text makes no claim to have
    # searched anything (spec section 8's forbidden phrasings).
    third_party = privacy_guard.check_third_party(query_text)
    if third_party.blocked:
        logger.info(
            "guardrail: third-party privacy block for client_id=%s (%s)",
            client_id,
            third_party.reason,
        )
        return _blocked("refusal", CASE_SPECIFIC_REFUSAL_TEXT, warnings)

    case_specific = privacy_guard.check_case_specific(query_text, entity_kinds=entity_kinds)
    if case_specific.blocked:
        logger.info(
            "guardrail: case-specific block for client_id=%s (%s)",
            client_id,
            case_specific.reason,
        )
        return _blocked("refusal", CASE_SPECIFIC_REFUSAL_TEXT, warnings)

    # --- Advice-shaped (spec sections 4 and 5) --------------------------------
    # No longer a short-circuit. Spec section 4's closing rule is explicit:
    # "Never simply refuse without giving available navigation help." The AOC
    # followed it — five of their thirteen real answers (gp-001, gp-026,
    # gp-028, gp-034, gp-059) were advice-shaped questions they answered by
    # naming the right court and pointing at it, rather than refusing.
    #
    # So an advice-shaped query still runs the SAME retrieval call the normal
    # path would, and the response is decided by what comes back. `answer_fn`
    # is still called at most once per query either way — this branch and the
    # normal path below are mutually exclusive.
    scope = scope_guard.check_scope(query_text)

    # --- Practical / ADA / interpreter basics (F1, requirements 13-15) -------
    # Runs only when the scope guard did NOT fire. "Should I wear a suit so the
    # judge believes me" is advice-shaped first and a dress-code question
    # second; letting F1 claim it would answer the clothing question and ignore
    # the part that needed refusing.
    #
    # `_practical_answer` returns None for any query F1 has no opinion on, which
    # is almost all of them, and that costs one regex sweep. When it does claim
    # a query it answers it entirely and `answer_fn` is never called — F1 does
    # its own retrieval, because deciding whether the corpus supports a claim
    # needs several records and `answer_fn` returns one.
    if not scope.blocked:
        practical_response = _practical_answer(
            ctx, query_text, top_k=top_k, retrieve_fn=retrieve_fn,
            warnings=warnings, client_id=client_id,
        )
        if practical_response is not None:
            return practical_response

    try:
        raw_result = answer_fn(query_text, top_k=top_k)
    except SystemExit as exc:
        # `lookup.answer()` calls into `ingest.embedder` / `ingest.store`, both
        # of which treat a structural problem (no Bedrock embedding model
        # enabled, a corpus/vector row mismatch) as fatal for a *batch
        # pipeline run* — `raise SystemExit(1)`. That is the right call for
        # `python -m ingest`; it is the wrong call for a long-running API
        # process, where one bad query must not take the whole server down.
        # Caught here specifically — a bare `except Exception` would not see
        # it, since `SystemExit` is a `BaseException` — and reported as a
        # service-level failure, not a bug in the query.
        logger.error(
            "guardrail: ingest.lookup.answer() raised SystemExit: %s", exc
        )
        return _blocked(
            "service_unavailable",
            "The knowledge base is temporarily unavailable. Please try again shortly.",
            [],
        )
    except Exception:  # noqa: BLE001 - one bad query must not crash the API
        logger.exception(
            "guardrail: unexpected error from answer_fn for client_id=%s", client_id
        )
        return _blocked(
            "service_unavailable",
            "Something went wrong answering that question. Please try again.",
            [],
        )

    grounded = enforce_grounding(raw_result, min_confidence=min_confidence)

    mode = grounded.get("mode", "abstain")
    citations = grounded.get("citations") or []
    text = grounded.get("text", "")

    # --- Advice-shaped: Category B (guidance) or Category C (refusal) ---------
    if scope.blocked:
        court = _identified_court(citations)
        if mode in _GROUNDED_MODES and court is not None:
            # Category B. A court was identified from the retrieved citation's
            # own `court` facet — real grounded data, not a hand-written
            # keyword-to-jurisdiction guess. The citation rides along, so the
            # user gets the specific page rather than a generic list.
            logger.info(
                "guardrail: advice-shaped -> guidance for client_id=%s (court=%s)",
                client_id,
                court,
            )
            return GuardedResponse(
                mode="guidance",
                text=_guidance_text(court),
                citations=citations,
                confidence=grounded.get("confidence"),
                disclaimer=DISCLAIMER_TEXT,
                warnings=warnings,
                escalation=[],
            )

        # Category C. Either retrieval abstained, or every citation came back
        # `general` — no court to name. This is the AOC's own gp-029 outcome:
        # they wrote "it's unclear which Court would have jurisdiction over
        # your matter" rather than guessing one. If they would not route it,
        # neither will we.
        logger.info(
            "guardrail: advice-shaped -> refusal for client_id=%s (no court identified)",
            client_id,
        )
        return _blocked("refusal", REFUSAL_TEXT, warnings)

    # --- Normal path ----------------------------------------------------------
    # Spec section 19: roughly 2-6 short sentences, and do not reproduce whole
    # webpages. Applied to retrieval text only — a `definition` is already a
    # short verbatim glossary entry, and shortening it could cut a definition
    # in half. Extractive: `summarize_for_display` only ever re-emits
    # sentences already present in the chunk (see summarize.py).
    if mode == "retrieval":
        text = summarize_for_display(query_text, text)

    disclaimer = DISCLAIMER_TEXT if mode in _DISCLAIMED_MODES else None

    return GuardedResponse(
        mode=mode,
        text=text,
        citations=citations,
        confidence=grounded.get("confidence"),
        disclaimer=disclaimer,
        warnings=warnings,
        escalation=list(_ESCALATION_BY_MODE.get(mode, [])),
    )


def guarded_answer(
    query: str,
    client_id: str = "anonymous",
    top_k: int = 5,
    min_confidence: float = GROUNDING_MIN_CONFIDENCE,
    rate_limiter: "ratelimit.RateLimiter | None" = None,
    answer_fn=None,
    retrieve_fn=None,
) -> GuardedResponse:
    """Run one query through the guardrails, then record it to the question log.

    The public entry point. Signature and return value are unchanged from
    before the log existed, so no caller had to move.

    The recording happens HERE rather than inside `_guarded_answer()` because
    that function has eleven return paths -- rate limit, blocked input, failed
    redaction, small talk, two privacy refusals, guidance, refusal, two service
    failures, and the normal path. Logging at each one is eleven chances to
    forget, and the one that gets forgotten in a later edit will be a new
    branch, which is exactly the branch worth seeing. Logging around the call
    is one place that cannot miss a case.

    `ctx` is how the redacted text comes back out. The wrapper must not redact
    the query itself: the guards routed on a specific redaction, and a second
    pass here could produce different text, so the log would describe a
    question the system never actually processed.

    Nothing is recorded for a request that never got past sanitize or the rate
    limiter -- there is no redacted text to record, and a malformed or
    throttled request is not evidence of content demand.
    """
    # One id for this request, generated before anything runs so every store
    # that needs one gets the same value. Random per request rather than derived
    # from the caller: requirement 15.4 forbids a person-linkable identifier in a
    # content gap, and an id computed from client_id would be exactly that.
    ctx: dict = {"event_id": gaps.new_event_id()}
    response = _guarded_answer(
        ctx,
        query,
        client_id=client_id,
        top_k=top_k,
        min_confidence=min_confidence,
        rate_limiter=rate_limiter,
        answer_fn=answer_fn,
        retrieve_fn=retrieve_fn,
    )

    if "query" in ctx:
        # Fails soft by contract (see questionlog.py): a log write must never
        # cost someone the answer they came for.
        questionlog.record(
            query_redacted=ctx["query"],
            mode=response.mode,
            confidence=response.confidence,
            citations=response.citations,
            pii_kinds=ctx.get("pii_kinds") or (),
        )

    return response


def _practical_answer(ctx, query_text, top_k, retrieve_fn, warnings, client_id):
    """F1's whole decision, or None if this is not an F1 question.

    Separated from `_guarded_answer` because it is the only branch that does its
    own retrieval, and because requirement 15's gap reporting has to happen on
    exactly the abstention paths — keeping that in one function makes "did every
    abstention log a gap" answerable by reading twenty lines instead of
    auditing the whole router.
    """
    if practical.classify(query_text) is None:
        return None

    retrieve = retrieve_fn if retrieve_fn is not None else ingest_lookup.retrieve
    try:
        records = retrieve(query_text, top_k=max(top_k, 8))
    except Exception:  # noqa: BLE001 - a retrieval failure is an abstention here
        logger.exception("guardrail: practical retrieval failed for client_id=%s",
                         client_id)
        records = []

    result = practical.evaluate(query_text, records)
    if result.decision == "not_practical":
        return None

    ctx["practical_topic"] = result.topic

    if result.decision == "answer":
        logger.info(
            "guardrail: practical answer (%s) for client_id=%s (court=%s)",
            result.topic, client_id, result.court,
        )
        return GuardedResponse(
            mode="retrieval",
            text=result.text,
            citations=result.citations,
            confidence=result.confidence,
            disclaimer=DISCLAIMER_TEXT,
            warnings=warnings,
            escalation=[],
        )

    if result.decision == "clarify":
        # Requirement 13.4. Not an answer and not a refusal — a question back,
        # because the honest response to "what are the hours" with no courthouse
        # named is that it depends on which building.
        logger.info(
            "guardrail: practical clarify (%s) for client_id=%s", result.topic, client_id
        )
        return GuardedResponse(
            mode="clarify",
            text=result.text,
            citations=result.citations,
            confidence=None,
            disclaimer=None,
            warnings=warnings,
            escalation=[],
        )

    # Abstention. Requirement 15.2: exactly one gap per event, and 15.9: a
    # failed gap write leaves this response exactly as it is — `gaps.record`
    # returns False rather than raising, and nothing below reads its result.
    gaps.record(
        event_id=ctx.get("event_id") or gaps.new_event_id(),
        broad_topic=PRACTICAL_TOPICS[result.topic]["label"],
        redacted_query=query_text,
        gap_reason=result.gap_reason or "no_supporting_source",
        route_category=result.family or "practical",
        searched_courts=result.searched_courts,
        identified_court=result.court,
    )
    logger.info(
        "guardrail: practical abstain (%s/%s) for client_id=%s",
        result.topic, result.gap_reason, client_id,
    )
    return GuardedResponse(
        mode="abstain",
        text=result.text,
        citations=result.citations,
        confidence=None,
        disclaimer=None,
        warnings=warnings,
        escalation=list(_ESCALATION_BY_MODE.get("abstain", [])),
    )


def _topic_from_url(url: str) -> str:
    """The topic segment of a citation URL — the second path segment, extension
    stripped.

    Mirrors `ingest.extractor.derive_topic()`'s rule rather than importing it,
    for the same reason `config.GROUNDING_MIN_CONFIDENCE` restates the
    confidence floor: this layer's policy should not shift because an
    `ingest/` internal changed. `/help/landlordtenant/` -> `landlordtenant`,
    `/help/fees/jpfees.aspx` -> `fees`.

    The citation dict carries only `url`, `title`, and `court`
    (`ingest.lookup._citation()`), so the topic has to come from the URL —
    it is not a field this layer can read directly.
    """
    try:
        path = urlparse((url or "").strip()).path
    except (ValueError, TypeError):
        return ""
    segments = [segment for segment in unquote(path).split("/") if segment]
    if len(segments) < 2:
        return ""
    return posixpath.splitext(segments[1])[0].casefold()


def _identified_court(citations: list) -> str | None:
    """The first citation that names a court, or None if none does.

    `court` is already on every citation `ingest.lookup.answer()` returns —
    `_citation()` takes it as a required argument on both the glossary and
    retrieval paths — so this reads data the pipeline already had rather than
    deriving jurisdiction independently. That matters: freely guessing a court
    from keywords would be a legal-navigation claim this layer has no grounds
    to make.

    One narrow fallback. `ingest.extractor.derive_court()` reads the court
    from a filename prefix, so a directory-style URL like
    `/help/landlordtenant/` has nothing to read and comes back `general` —
    which is why the landlord/tenant questions the AOC answered by naming the
    Justice of the Peace Court could not be routed. When (and only when) a
    citation is already `general`, its topic is looked up in
    `TOPIC_COURT_FALLBACK`, a table whose every entry is a jurisdiction the
    AOC stated themselves in `eval/gold_answers.jsonl`. A court the pipeline
    actually derived is never overridden.

    Returns None when no citation yields a court either way — the honest
    "we cannot route this" signal, and gp-029's real outcome: the AOC wrote
    "it's unclear which Court would have jurisdiction" rather than guessing.
    """
    # Pass 1: a court the pipeline itself derived always wins.
    for citation in citations:
        court = ((citation or {}).get("court") or "").strip().lower()
        if court and court not in _NO_COURT_IDENTIFIED:
            return court

    # Pass 2: only now, the AOC-sourced topic fallback for `general` rows.
    for citation in citations:
        topic = _topic_from_url((citation or {}).get("url") or "")
        fallback = TOPIC_COURT_FALLBACK.get(topic)
        if fallback:
            return fallback

    return None


def _guidance_text(court: str) -> str:
    """Category B copy: what we can't do, what we can, where to go next.

    Built from the AOC's own three-part shape (gp-001, gp-026, gp-028,
    gp-034, gp-059): open with the limit, name the court that has
    jurisdiction, then hand off to the resource. The citation the caller
    attaches supplies the "where to go" link, so this text never invents a
    URL, a phone number, or a form name — spec section 6's grounding rule.
    """
    return (
        f"{REFUSAL_TEXT} "
        f"The {COURT_DISPLAY_NAMES.get(court, court)} has jurisdiction over matters "
        f"like this one. The resource below has more information on these matters."
    )
