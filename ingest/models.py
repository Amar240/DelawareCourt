"""Shared dataclasses passed between pipeline phases (FetchResult, PageRecord,
GlossaryEntry, Chunk, RunStats, RunContext).

Identity helpers live here too so the fetcher, extractor, and chunker all derive
`page_id` and `chunk_id` the same way (Req 13.1, 17.2).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha1


# --- Identity helpers --------------------------------------------------------

def page_id_for(url: str) -> str:
    """Deterministic 12-char page id: first 12 hex chars of sha1(url).

    Per scraping contract §1. The same URL always yields the same id, which is
    what makes re-runs idempotent (Req 21.2).
    """
    return sha1(url.encode("utf-8")).hexdigest()[:12]


def chunk_id_for(page_id: str, seq: int) -> str:
    """Chunk id as `{page_id}-{NNN}`, seq 0-based and zero-padded to 3 digits.

    The first chunk of page `9816bc39121d` is `9816bc39121d-000`. The ordinal is
    encoded in the id itself, so no separate chunk_index field is needed.
    """
    return f"{page_id}-{seq:03d}"


# --- Phase records -----------------------------------------------------------

@dataclass
class FetchResult:
    """One attempted URL, successful or not (Req 5.1, 6.2, 7.1)."""

    url: str                    # Original URL from assigned list
    canonical_url: str          # After host rewrite (same if no rewrite)
    status: str                 # "ok" | "soft_404" | "hard_failure" | "robots_blocked" | "cache_error"
    http_status: int | None     # HTTP response code, or None if never reached
    html: str | None            # Raw HTML body (None if failed)
    last_modified: str | None   # From Last-Modified header
    fetched_at: str             # ISO 8601 UTC timestamp
    host_rewritten: bool        # Whether host was rewritten
    original_url: str | None    # Original URL before rewrite (None if no rewrite)
    failure_reason: str | None  # Human-readable failure description


@dataclass
class PageRecord:
    """A successfully fetched and extracted page with its metadata (Req 9.1)."""

    page_id: str               # First 12 chars of sha1(url)
    url: str                   # Original assigned URL
    canonical_url: str         # Production URL
    title: str                 # Cleaned title
    court: str                 # jp | ccp | family | superior | supreme | chancery | general
    section: str               # First path segment (help, aoc, locations, ...) or "root"
    topic: str                 # Second path segment, scoped within the section
    language: str              # "en" or "es"
    page_type: str             # fee_schedule | glossary | procedure | faq | index | links | other
    http_status: int
    last_modified: str | None
    fetched_at: str
    content_sha1: str          # sha1 of extracted text (change detection)
    char_count: int
    headings: list[str]        # Cleaned h1 + h2 headings
    text: str                  # Full extracted content
    is_glossary: bool          # True for ccpglossary/fcglossary/jpglossary pages
    is_suspect: bool           # True if char_count < 250


@dataclass
class GlossaryEntry:
    """A single `Term - definition` pair from a glossary page (Req 11.3)."""

    term: str                  # Legal term (whitespace-trimmed)
    definition: str            # Plain-language definition
    court: str                 # jp | ccp | family
    source_url: str            # URL of the glossary page


@dataclass
class Chunk:
    """The 15-field schema serialised to `corpus.jsonl`, one object per line.

    No embedding vector field: vectors live only in `data/vectors.npy` as a
    separate parallel list where row *i* corresponds to corpus line *i*. Keeping
    them apart satisfies Req 17.1 and makes the row-alignment invariant explicit
    rather than incidental.

    Field order here is the published column order and must stay in step with
    `store.CORPUS_FIELDS`; an import-time check in that module enforces it.
    """

    chunk_id: str              # "{page_id}-{NNN}" — NNN zero-padded 3-digit seq within the page
    page_id: str               # First 12 chars of sha1(url), per scraping contract §1
    url: str                   # Citation URL (non-empty, validated)
    title: str                 # Citation title (non-empty, validated)
    heading: str               # Nearest preceding heading (may be empty for page start)
    court: str                 # Inherited from PageRecord
    section: str               # Inherited from PageRecord — top-level site facet
    topic: str                 # Inherited from PageRecord — scoped within the section
    page_type: str             # Inherited from PageRecord
    language: str              # Inherited from PageRecord
    text: str                  # The text content of this chunk
    token_estimate: int        # tiktoken count for this chunk
    content_sha1: str          # sha1 of this chunk's text
    scraped_by: str            # Operator name, lowercase (contract §1)
    fetched_at: str            # Inherited from PageRecord (ISO 8601 UTC)

# --- Run-level records -------------------------------------------------------

@dataclass
class RunStats:
    """Everything `ingest_report.md` reports about a single run (Req 19.2, 19.3).

    Populated by the reporter at the end of the run from the accumulated
    `RunContext` plus the corpus itself. Every field is required: an incomplete
    report is worse than a loud failure, so there are no defaults to silently
    hide a phase that forgot to report its numbers.
    """

    pages_attempted: int
    pages_indexed: int
    soft_404_count: int
    hard_failure_count: int
    robots_blocked_count: int
    host_rewrites: list[tuple[str, str]]        # (original, rewritten) — Req 5.2
    suspect_pages: list[tuple[str, int]]        # (url, char_count) — Req 10.2
    chunk_count: int
    total_tokens: int                           # Estimated, summed tiktoken counts
    embedding_model: str                        # Resolved Bedrock model id
    embedding_failures: int                     # Count of chunks that never embedded (Req 15.3)
    court_counts: dict[str, int]                # All seven courts, zeros included (Req 19.4)
    topic_counts: dict[str, dict[str, int]]     # court -> topic -> page count (Req 19.3)
    discovered_links: list[str]                 # Empty unless --discover-links (Req 24.1)


@dataclass
class RunContext:
    """Mutable error/warning accumulator threaded through every pipeline phase.

    Each phase appends to it; the reporter reads it at the end. Recoverable
    problems land here instead of raising, which is what lets a run finish with
    partial coverage and still explain itself.

    Constructible with no arguments so `__main__` can create one before the
    first phase runs.
    """

    broken_links: list[FetchResult] = field(default_factory=list)
    host_rewrites: list[tuple[str, str]] = field(default_factory=list)
    suspect_pages: list[tuple[str, int]] = field(default_factory=list)
    embedding_failures: list[tuple[str, str]] = field(default_factory=list)  # (chunk_id, reason)
    warnings: list[str] = field(default_factory=list)
    # New `/help/` URLs seen on fetched pages, in first-seen order. Empty unless
    # `--discover-links` was passed, and empty is also the legitimate
    # "discovery ran and found nothing" case the Run_Report must state (Req 24.1).
    # Reporting-only: nothing in the pipeline fetches these (Req 24.2).
    discovered_links: list[str] = field(default_factory=list)
