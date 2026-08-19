"""F3: the operator dashboard's read-only API.

Two halves, and they answer different questions:

    what did people ASK, and could we answer it   -> guardrails.questionlog
    what do we HAVE, and is it any good           -> ingest.audit

The interesting panel is the intersection. A question that abstains repeatedly
is demand; a watchlist term nothing explains is missing supply; when the same
word shows up in both, that is a content gap with evidence on either side of it
rather than a hunch.

**Read-only, like the rest of the API.** No route here writes to `data/`, and
none of them can trigger a crawl, a re-chunk or a re-embed. The one route that
mutates anything at all is the retention purge, which is deliberately NOT
exposed: `questionlog.purge_expired()` is a scheduled job, because a purge
served from a request makes one unlucky visitor wait for everyone's cleanup.

**Access.** Set `DASHBOARD_TOKEN` and every route below requires it in an
`X-Dashboard-Token` header. Leave it unset and the routes are open, which is a
demo default and is logged as a warning at startup, not a recommendation.

The exposure if it is left open is bounded by construction rather than by
policy: the question log carries no client id, no session, no IP and no raw
text (see `guardrails/questionlog.py`), so the worst case is that someone reads
aggregate, already-redacted questions and public page statistics. That is a
weaker guarantee than authentication and not a substitute for it — it is the
reason an unauthenticated demo is defensible rather than reckless.
"""

from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse

from guardrails import gaps, questionlog
from ingest import audit
from ingest.config import CORPUS_PATH

logger = logging.getLogger("api.dashboard")

# No prefix here: `api/main.py` mounts this router twice, at /api/dashboard and
# at /dashboard. Both are needed and neither is redundant. In production the
# frontend is served from this same origin and its /api/dashboard/* fetches
# arrive verbatim; in development the Vite proxy forwards them here with the
# /api prefix stripped, so the same fetch arrives as /dashboard/*. Registering
# both means one frontend build works in both places, which is the same reason
# /query has an /api/query alias.
router = APIRouter(tags=["dashboard"])

# Where the routes actually live, in the order main.py mounts them. The dev
# alias is hidden from the OpenAPI schema so the docs show one canonical path.
PREFIX = "/api/dashboard"
DEV_PREFIX = "/dashboard"

_TOKEN = os.environ.get("DASHBOARD_TOKEN", "").strip()
if not _TOKEN:
    logger.warning(
        "DASHBOARD_TOKEN is unset: /api/dashboard/* is open. Set it before "
        "exposing this beyond localhost."
    )


def require_token(x_dashboard_token: str = Header(default="")) -> None:
    """Gate every dashboard route, when a token is configured.

    Compared with `secrets.compare_digest`-style constant-time semantics in
    mind: Python's `==` on short strings short-circuits, which leaks length and
    prefix through timing. For a hackathon dashboard that is not the threat, but
    writing the weaker comparison and calling it authentication would be worse
    than writing the stronger one.
    """
    if not _TOKEN:
        return
    import secrets

    if not secrets.compare_digest(x_dashboard_token or "", _TOKEN):
        raise HTTPException(status_code=401, detail="dashboard token required")


# `content_health()` re-reads and re-scans a 2 MB corpus, which is about half a
# second. The corpus only changes when the offline pipeline reruns, so the cache
# key is the file's (mtime, size): a rebuild invalidates it automatically, and
# nothing else can. A plain TTL would either serve a stale corpus after a
# rebuild or re-scan on a timer for a file that had not changed.
_health_cache: dict = {}


def _corpus_fingerprint(path: str | None = None):
    # `CORPUS_PATH` is read here rather than bound as a default argument, for
    # the same reason `guardrails.questionlog` reads its config at call time: a
    # default freezes the value at import, so a test could not point this at a
    # fixture corpus and the cache would key on a path nobody was reading.
    path = path or CORPUS_PATH
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _content_health() -> dict:
    key = _corpus_fingerprint()
    cached = _health_cache.get("value")
    if cached is not None and _health_cache.get("key") == key:
        return cached
    value = audit.content_health()
    _health_cache["key"] = key
    _health_cache["value"] = value
    return value


# --- routes -------------------------------------------------------------------

@router.get("/overview", dependencies=[Depends(require_token)])
def overview() -> dict:
    """The single call the dashboard's landing view makes.

    Deliberately not a composition of the other three routes over HTTP — the
    corpus scan is shared, and three round trips to reassemble one screen would
    pay for it three times.
    """
    health = _content_health()
    log = questionlog.summary()
    unmet = questionlog.unmet_demand(limit=10)

    return {
        "questions": log,
        "top_unmet": unmet,
        "corpus": health["stats"],
        "unexplained_terms": health["watchlist_gaps"][:10],
        "broken_links": len(health["broken_links"]),
        "stale_pages": len(health["stale_pages"]),
        "gaps": gaps.summary(),
        "top_gaps": gaps.report_rows(limit=10),
        # Stated on every response rather than in the UI copy, so the caveat
        # travels with the data. This corpus is one operator's assigned slice of
        # courts.delaware.gov, not the whole site: "nothing explains this" means
        # nothing INDEXED explains it.
        "scope_note": (
            f"All counts are over the {health['stats']['pages']} indexed pages "
            "assigned to this operator, not the whole courts.delaware.gov site."
        ),
    }


@router.get("/questions", dependencies=[Depends(require_token)])
def questions(limit: int = Query(50, ge=1, le=500)) -> dict:
    """What people asked that the system could not answer, most frequent first.

    Every row is already redacted and carries no identifier — that is a property
    of the store, not of this endpoint (see `guardrails/questionlog.py`).
    """
    return {
        "summary": questionlog.summary(),
        "unmet_demand": questionlog.unmet_demand(limit=limit),
        "notice": _notice(),
    }


@router.get("/health", dependencies=[Depends(require_token)])
def content_health() -> dict:
    """Corpus health: coverage by facet, stale pages, dead links, unexplained terms.

    Distinct from `/health` on the main app, which answers "can this process
    serve a query at all" (are corpus and vectors row-aligned). This one answers
    "is the content any good", and a degraded answer here is a content problem
    for a person to fix, not an outage.
    """
    return _content_health()


@router.get("/gaps", dependencies=[Depends(require_token)])
def content_gaps(limit: int = Query(200, ge=1, le=1000)) -> dict:
    """F1's Content_Gap_Report (requirement 15.5, 15.6).

    Practical, ADA and interpreter questions the corpus could not support,
    grouped by topic, reason and safe question text, most frequent first.

    Distinct from `/questions`, which counts every unanswered question. A row
    here is narrower and more actionable: it names a topic, says why the answer
    was refused, and lists which courts were searched before it was. That is a
    work item for whoever writes the pages.

    Rows whose question came from a domestic-violence query carry the withheld
    marker instead of the text (15.8) — the topic and the count survive, which
    is the whole finding.
    """
    return {
        "summary": gaps.summary(),
        "rows": gaps.report_rows(limit=limit),
        "columns": list(gaps.EXPORT_COLUMNS),
    }


@router.get("/gaps.csv", dependencies=[Depends(require_token)],
            response_class=PlainTextResponse)
def content_gaps_csv(limit: int = Query(200, ge=1, le=1000)) -> PlainTextResponse:
    """The same report as a download (15.7).

    Built from the same `report_rows()` output and the same `EXPORT_COLUMNS`
    tuple the JSON route reports, so the file cannot drift from the table the
    operator was looking at when they clicked export.
    """
    return PlainTextResponse(
        gaps.export_csv(limit=limit),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="content_gaps.csv"'},
    )


@router.get("/term", dependencies=[Depends(require_token)])
def term(q: str = Query(..., min_length=2, max_length=80)) -> dict:
    """How many indexed pages use one word, and whether anything explains it.

    The interactive form of the "prothonotary" finding — type a word, get the
    evidence. Free-text, because the curated watchlist cannot anticipate what an
    operator wants to check, and this is the query that made the watchlist worth
    having in the first place.
    """
    return audit.term_coverage(q)


def _notice() -> str:
    from guardrails.config import QUESTION_LOG_NOTICE

    return QUESTION_LOG_NOTICE
