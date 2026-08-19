"""FastAPI app fronting `guardrails.pipeline.guarded_answer()`.

Read-only by construction: every request either answers from the glossary
index built in `ingest.lookup` or reads `data/corpus.jsonl` / `data/vectors.npy`
through `ingest.store.search()`. Nothing in this module writes to `data/`,
calls any phase of `python -m ingest`, or has a code path that could
regenerate the corpus or the vector store — that pipeline is a separate,
explicit, offline step this API assumes has already run and produced a
matched pair of artifacts.

Run it:

    uvicorn api.main:app --reload          # dev, from the repo root
    python -m api                          # same idea, via api/__main__.py

Config is environment-driven, all optional:

    API_HOST, API_PORT, API_LOG_LEVEL, API_RELOAD,
    API_CORS_ORIGINS (comma-separated, default "*" — a demo default, not a
    production one; set it to the real frontend origin(s) before this goes
    anywhere but localhost)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os

import numpy as np
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from guardrails import retention
from guardrails.pipeline import guarded_answer
from ingest.config import CORPUS_PATH, GLOSSARY_PATH, VECTORS_PATH

from . import dashboard
from .dashboard import router as dashboard_router
from .schemas import HealthResponse, QueryRequest, QueryResponse

logging.basicConfig(level=os.environ.get("API_LOG_LEVEL", "INFO"))
logger = logging.getLogger("api")

@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    """Enforce the retention window, at startup and then daily.

    Without this the privacy notice is inaccurate: it tells the user a question
    is deleted no more than 720 hours after it was asked, and until this hook
    existed nothing called `purge_expired()` outside the tests.

    The startup sweep is synchronous and runs before the first request is
    served, so a container coming back after a long outage does not serve
    expired records in the meantime. The background task covers the case a
    startup-only sweep misses entirely: a server that stays up for months.

    Neither can prevent the app from starting. A retention window measured in
    weeks is not worth taking a public self-help service offline for.
    """
    retention.sweep()
    task = asyncio.create_task(retention.sweep_forever())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


app = FastAPI(
    lifespan=lifespan,
    title="Delaware Courts Self-Help Lookup",
    description=(
        "Guardrailed API over ingest.lookup.answer(): exact glossary "
        "definitions with a cosine-search fallback, both grounded in "
        "citations from the ingestion pipeline's corpus."
    ),
    version="0.1.0",
)

_cors_origins = [
    origin.strip()
    for origin in os.environ.get("API_CORS_ORIGINS", "*").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _client_id(request: Request) -> str:
    """The rate limiter's key for this request: client host, or "anonymous"."""
    if request.client is None:
        return "anonymous"
    return request.client.host or "anonymous"


@app.post("/query", response_model=QueryResponse)
def query(payload: QueryRequest, request: Request) -> QueryResponse:
    """Answer one question through every guardrail, then `ingest.lookup.answer()`.

    Always 200: a blocked, rate-limited, or abstained outcome is a normal
    response shape (`mode` says which), not an HTTP error. The one exception
    is a malformed request body — an empty or over-length `query`, or a
    `top_k` outside `[1, 20]` — which pydantic rejects with 422 before this
    function runs at all.
    """
    result = guarded_answer(
        payload.query,
        client_id=_client_id(request),
        top_k=payload.top_k,
    )
    return QueryResponse(**result.to_dict())


@app.post("/api/query", response_model=QueryResponse, include_in_schema=False)
def query_api_alias(payload: QueryRequest, request: Request) -> QueryResponse:
    """Same handler, `/api`-prefixed.

    In development Vite proxies `/api/*` here and strips the prefix, so the
    frontend's `/api/query` arrives as `/query`. In production this app serves
    the frontend itself from the same origin, there is no proxy, and
    `/api/query` arrives verbatim.

    Registering both paths means one frontend build works in both places and
    `lib/api.ts` needs no environment-dependent base URL. Hidden from the
    OpenAPI schema so the docs show one canonical route rather than two.
    """
    return query(payload, request)


def _safe_line_count(path: str) -> "int | None":
    """Count non-blank lines in a JSONL file without the fatal loaders in `ingest.store`.

    `ingest.store.load_corpus_and_vectors()` is the right way to load the
    corpus for *retrieval* — it asserts row alignment and calls
    `SystemExit(1)` on a mismatch, which is exactly right for a one-shot
    pipeline run. It is exactly wrong for a health check inside a
    long-running server: a missing or misaligned artifact should make
    `/health` report unhealthy, not take down the process that is trying to
    report it. So this reads the file directly and returns `None` on any
    problem instead of raising.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return sum(1 for line in handle if line.strip())
    except OSError:
        return None


def _safe_vector_rows(path: str) -> "int | None":
    """Row count of `vectors.npy`, or `None` on any read problem. Never raises."""
    try:
        with open(path, "rb") as handle:
            matrix = np.load(handle, allow_pickle=False)
    except (OSError, ValueError):
        return None
    return int(matrix.shape[0]) if matrix.ndim == 2 else None


def _safe_distinct_page_count(path: str) -> "int | None":
    """Distinct `page_id` count in `corpus.jsonl`, or `None` on any read problem.

    `corpus_lines` counts *chunks* (616 as of this writing); "Behind the
    scenes" wants *pages* (305) for "Grounded in N of 305 indexed pages" —
    several chunks share a page. Malformed lines are skipped rather than
    treated as fatal, matching this endpoint's never-raise contract; a
    corpus this check can't fully parse is exactly the "degraded" case
    `/health` exists to surface, not a reason to 500.
    """
    try:
        page_ids: set = set()
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                page_id = record.get("page_id") if isinstance(record, dict) else None
                if page_id:
                    page_ids.add(page_id)
        return len(page_ids)
    except OSError:
        return None


@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    """Report whether the read-only artifacts this API depends on look usable.

    Deliberately does not call `ingest.store.load_corpus_and_vectors()` (see
    `_safe_line_count`) — this endpoint's job is to say the artifacts are
    broken, not to crash trying to check.
    """
    corpus_lines = _safe_line_count(CORPUS_PATH)
    vector_rows = _safe_vector_rows(VECTORS_PATH)
    glossary_entries = _safe_line_count(GLOSSARY_PATH)
    pages_indexed = _safe_distinct_page_count(CORPUS_PATH)

    row_aligned = (
        corpus_lines is not None
        and vector_rows is not None
        and corpus_lines == vector_rows
    )
    healthy = row_aligned and bool(glossary_entries)

    return HealthResponse(
        status="ok" if healthy else "degraded",
        corpus_path=CORPUS_PATH,
        vectors_path=VECTORS_PATH,
        glossary_path=GLOSSARY_PATH,
        corpus_lines=corpus_lines,
        vector_rows=vector_rows,
        glossary_entries=glossary_entries,
        pages_indexed=pages_indexed,
        row_aligned=row_aligned,
        detail=(
            None
            if healthy
            else "corpus/vector artifacts missing, empty, or misaligned; see counts above"
        ),
    )


@app.get("/api/health", response_model=HealthResponse, include_in_schema=False)
def health_api_alias() -> HealthResponse:
    """`/api`-prefixed alias of `/health`. See `query_api_alias` for why."""
    return health()


@app.get("/privacy-notice")
def privacy_notice(lang: str = "en") -> dict:
    """The privacy notice (F2 requirement 4), built from live configuration.

    Public and unauthenticated, unlike the dashboard: this is the notice the
    person typing the question is entitled to read, and putting it behind
    anything would defeat it.

    Served from here rather than written into the frontend because every clause
    is a claim about backend behaviour — the retention window, what is stored,
    what happens to a domestic-violence question. Copy that lives next to the
    code it describes cannot quietly stop being true when a setting changes.
    """
    from guardrails.config import PRIVACY_NOTICE_LOCALES, _privacy_notice

    return _privacy_notice(lang if lang in PRIVACY_NOTICE_LOCALES else "en")


@app.get("/api/privacy-notice", include_in_schema=False)
def privacy_notice_api_alias(lang: str = "en") -> dict:
    """`/api`-prefixed alias. See `query_api_alias` for why both exist."""
    return privacy_notice(lang)


# --- Operator dashboard (F3) --------------------------------------------------
#
# Registered before the static mount for the same reason /query and /health are:
# a mount at "/" matches every path beneath it, and Starlette resolves routes in
# registration order.
app.include_router(dashboard_router, prefix=dashboard.PREFIX)
app.include_router(dashboard_router, prefix=dashboard.DEV_PREFIX,
                   include_in_schema=False)


# --- Frontend ----------------------------------------------------------------
#
# In production the built React app is served by this same process, from the same
# origin. That removes CORS from the picture entirely rather than configuring it:
# there is no cross-origin request to permit, so the permissive `*` default above
# stops mattering once UI_DIST_DIR is present.
#
# Mounted LAST and deliberately so. A mount at "/" swallows every path beneath
# it, so registering it before /query and /health would shadow the API. Starlette
# matches routes in registration order.
#
# `html=True` serves index.html for directory requests, which is what a
# single-page app needs on a cold load of "/".
#
# Absent in development: `npm run dev` serves the UI on :5173 and proxies /api
# here, so there is nothing to mount and the block is skipped.
_UI_DIST = os.environ.get(
    "UI_DIST_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "frontend", "dist"),
)

if os.path.isdir(_UI_DIST) and os.path.isfile(os.path.join(_UI_DIST, "index.html")):
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=_UI_DIST, html=True), name="ui")
    logger.info("serving frontend from %s", _UI_DIST)
else:
    logger.info(
        "no frontend build at %s; API-only mode (run `npm run build` to bundle the UI)",
        _UI_DIST,
    )
