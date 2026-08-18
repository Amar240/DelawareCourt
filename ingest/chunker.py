"""Token-bounded splitting: turn page content into 500-800 token chunks with ~100 token overlap and attached citations.

This module owns the token budget for the whole pipeline. Two documented
exceptions to the 500-800 window exist and are relied on by the token-bounds
property test (design Property 3):

1. The final chunk of a page may fall below `MIN_CHUNK_TOKENS` — there is simply
   nothing left to pad it with.
2. A chunk holding a table too large to fit the window may exceed
   `MAX_CHUNK_TOKENS`, because the table is emitted oversized rather than cut.

Extraction hands us plain text where every block sits on its own line and tables
are pipe-delimited rows (see `extractor._render_table`), so line structure is the
only structure this module needs.

Tables are atomic (Req 12.3): `split_by_headings()` groups a run of consecutive
pipe-delimited rows into one block, and `_expand_block()` / `_slice_to_fit()`
refuse to cut such a block. A table therefore either fits a chunk whole or gets
an oversized chunk to itself. The one case where an oversized table chunk carries
other content is when the table arrives while the chunk in progress is still
under `MIN_CHUNK_TOKENS`: the table joins it, since exception 2 above is allowed
anywhere on a page while exception 1 is allowed only at the end of one.

Two layers: `split_page()` produces `ChunkDraft` objects — text plus the nearest
preceding heading plus a token count — and `attach_citations()` maps those drafts
onto the 15-field `Chunk` schema, where a chunk without a `url` or `title` is
fatal (Req 13.2). `chunk_all()` runs both over every page.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from hashlib import sha1
from typing import NoReturn

import tiktoken

from .config import (
    MAX_CHUNK_TOKENS,
    MIN_CHUNK_TOKENS,
    OVERLAP_TOKENS,
    SCRAPED_BY,
    TIKTOKEN_ENCODING,
)
from .models import Chunk, PageRecord, chunk_id_for, page_id_for

# Built once at import: `get_encoding` reads (and on a cold cache downloads) the
# BPE vocabulary, which is far too expensive to repeat per page.
_ENCODER = tiktoken.get_encoding(TIKTOKEN_ENCODING)

# Joining blocks with newlines costs a few tokens that no per-block count can
# predict, so oversized blocks are sliced a little under the theoretical ceiling.
_JOIN_SLACK_TOKENS = 4

# A block longer than this is sliced by tokens, because after carrying ~100
# tokens of overlap forward there is no room left inside MAX for a bigger one:
# OVERLAP_TOKENS + _MAX_BLOCK_TOKENS + slack == MAX_CHUNK_TOKENS.
_MAX_BLOCK_TOKENS = MAX_CHUNK_TOKENS - OVERLAP_TOKENS - _JOIN_SLACK_TOKENS

# PROTOTYPE: table detection is a line-shape heuristic, not a parser. It keys off
# the one shape both extraction paths produce — `| cell | cell |` rows plus an
# optional `|---|---|` header separator, which is what trafilatura's
# `include_tables` output and `extractor._render_table` both emit. A table the
# extractor could only recover as running prose (trafilatura degrades to one cell
# per line when a page's HTML has no whitespace between cells) is invisible here
# and gets chunked as ordinary text. Good enough for 60 known pages whose fee
# tables are well-formed; not a general table parser.
_TABLE_LINE_MIN_PIPES = 2


def _is_table_line(line: str) -> bool:
    """True when `line` looks like a rendered table row or header separator."""
    stripped = line.strip()
    return stripped.startswith("|") and stripped.count("|") >= _TABLE_LINE_MIN_PIPES


def _is_table_block(block: str) -> bool:
    """True when every non-empty line of `block` is a table row (Req 12.3).

    Blocks are built by `split_by_headings`, so a multi-line block reaching here
    is a grouped table run; single-row tables also qualify, harmlessly.
    """
    lines = [line for line in block.split("\n") if line.strip()]
    return bool(lines) and all(_is_table_line(line) for line in lines)


# --- Intermediate records ----------------------------------------------------

@dataclass
class Section:
    """A heading and the text blocks that follow it, in document order.

    `heading` is empty for the run of content before the page's first heading.
    The heading line itself is kept as the section's first block: retrieval reads
    better when the chunk text still says what the section is called.
    """

    heading: str
    blocks: list[str] = field(default_factory=list)


@dataclass
class ChunkDraft:
    """A chunk's content before `attach_citations()` adds the citation metadata."""

    text: str
    heading: str
    token_estimate: int


# --- Token counting ----------------------------------------------------------

def count_tokens(text: str) -> int:
    """Exact `cl100k_base` token count for `text` (Req 12.1)."""
    if not text:
        return 0
    return len(_ENCODER.encode(text))


# --- Splitting ---------------------------------------------------------------

def split_by_headings(text: str, headings: list[str]) -> list[Section]:
    """Group `text` into sections keyed by the page's cleaned headings (Req 12.2).

    A line starts a new section when it matches one of `headings` exactly after
    trimming — that list comes from the extractor's own h1/h2 cleaning, so
    matching against it avoids guessing which lines are headings. Text before the
    first heading becomes a section with an empty heading.

    A run of consecutive table rows becomes a *single* block (Req 12.3). That is
    what makes a table indivisible downstream: the accumulator only ever splits
    between blocks, and `_expand_block` refuses to cut a table block. A blank
    line or any non-row line closes the run, so two tables separated by prose
    stay separate blocks.
    """
    known = {heading.strip() for heading in headings if heading and heading.strip()}

    sections: list[Section] = []
    current = Section(heading="")
    table_rows: list[str] = []

    def flush_table() -> None:
        nonlocal table_rows
        if table_rows:
            current.blocks.append("\n".join(table_rows))
            table_rows = []

    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            flush_table()
            continue
        if stripped in known:
            flush_table()
            if current.blocks:
                sections.append(current)
            current = Section(heading=stripped, blocks=[stripped])
            continue
        if _is_table_line(stripped):
            table_rows.append(stripped)
            continue
        flush_table()
        current.blocks.append(stripped)

    flush_table()
    if current.blocks:
        sections.append(current)
    return sections


def token_split(sections: list[Section]) -> list[ChunkDraft]:
    """Accumulate section blocks into 500-800 token drafts with ~100 token overlap.

    The window is filled greedily: blocks are appended until one more would cross
    `MAX_CHUNK_TOKENS`, at which point the chunk is emitted and the next one
    starts with the previous chunk's trailing ~`OVERLAP_TOKENS` tokens (Req 12.1).

    At a heading boundary the chunk is emitted early if it already holds at least
    `MIN_CHUNK_TOKENS`, so chunks stop spanning two headings once the token
    window allows it (Req 12.2). When the window is *not* yet satisfied the
    accumulator keeps going across the boundary: the 500-800 range and the
    overlap take priority over heading alignment.

    A table block is never cut (Req 12.3). It either fits the chunk in progress,
    closes it and starts the next chunk, or — when it cannot fit at all — is
    emitted as an oversized chunk of its own.
    """
    drafts: list[ChunkDraft] = []

    blocks: list[str] = []          # blocks in the chunk being built, overlap included
    tokens = 0                      # token count of "\n".join(blocks)
    heading: str | None = None      # nearest preceding heading for the chunk being built
    fresh = 0                       # blocks added since the last emit

    def emit() -> None:
        nonlocal blocks, tokens, heading, fresh

        # Carried overlap on its own is not a chunk — it would duplicate the
        # previous chunk's tail and nothing else.
        if fresh:
            text = _join(blocks)
            drafts.append(
                ChunkDraft(text=text, heading=heading or "", token_estimate=count_tokens(text))
            )
            blocks = _overlap_tail(blocks)
        else:
            blocks = []

        tokens = count_tokens(_join(blocks)) if blocks else 0
        heading = None
        fresh = 0

    for section in sections:
        for block in section.blocks:
            pending = _expand_block(block)
            while pending:
                piece = pending.pop(0)
                candidate_tokens = count_tokens(_join(blocks + [piece]))

                if blocks and candidate_tokens > MAX_CHUNK_TOKENS:
                    # When emitting here would publish a chunk under
                    # MIN_CHUNK_TOKENS, top it up with as much of the incoming
                    # piece as fits and push the remainder back for the next
                    # chunk instead.
                    head, rest = (None, piece)
                    if tokens < MIN_CHUNK_TOKENS:
                        head, rest = _slice_to_fit(
                            piece, MAX_CHUNK_TOKENS - tokens - _JOIN_SLACK_TOKENS
                        )
                    if head is None:
                        # A table cannot be sliced to top up a short chunk, so the
                        # two ways out are an under-MIN chunk mid-page or a chunk
                        # over the ceiling. Property 3 tolerates the ceiling
                        # (oversized table chunks) but allows a short chunk only at
                        # the end of a page, so the table joins the short chunk and
                        # takes it oversized (Req 12.1, 12.3).
                        if tokens >= MIN_CHUNK_TOKENS or not _is_table_block(piece):
                            emit()
                            # The table gets the chunk to itself: carrying overlap
                            # into an already-oversized chunk only pushes it
                            # further past the ceiling for no retrieval benefit.
                            if blocks and count_tokens(_join(blocks + [piece])) > MAX_CHUNK_TOKENS:
                                blocks = []
                                tokens = 0
                    else:
                        piece = head
                        if rest:
                            pending.insert(0, rest)
                    candidate_tokens = count_tokens(_join(blocks + [piece]))

                blocks.append(piece)
                tokens = candidate_tokens
                fresh += 1
                if heading is None:
                    heading = section.heading

        if tokens >= MIN_CHUNK_TOKENS:
            emit()

    # Whatever is left is the page's final chunk and may sit below MIN_CHUNK_TOKENS.
    emit()
    return drafts


def split_page(page: PageRecord) -> list[ChunkDraft]:
    """Split one page's extracted text into token-bounded drafts.

    `attach_citations()` turns these into `Chunk` records carrying `chunk_id`,
    citation fields, and `content_sha1`.
    """
    text = (page.text or "").strip()
    if not text:
        return []
    return token_split(split_by_headings(text, page.headings or []))


# --- Citations ---------------------------------------------------------------

def attach_citations(page: PageRecord, drafts: list[ChunkDraft]) -> list[Chunk]:
    """Map `drafts` onto `Chunk` records carrying `page`'s citation data (Req 13.1).

    `chunk_id` is `{page_id}-{NNN}` with a 0-based sequence numbered per page, so
    the first chunk of page `9816bc39121d` is `9816bc39121d-000`. Sequence is
    positional within `drafts`, which is document order.

    Identity and citation deliberately come from *different* URLs:

    - `page_id` hashes `page.url`, the URL as assigned (contract §1). Hashing the
      assigned URL keeps page identity stable across a host rewrite, so the one
      `dev.courts.state.de.us` entry in the assigned list keeps the same id no
      matter what host actually served it, and re-runs stay idempotent.
    - `url` cites `page.canonical_url or page.url`, the URL that is actually
      served. A citation is a link a member of the public will click, so it must
      never point at a dev host; `corpus.jsonl` carries the production URL even
      though the id behind it was derived from the assigned one. Pages with no
      rewrite have `canonical_url == url`, so this is a no-op for 59 of the 60.

    `title`, `court`, `section`, `topic`, `page_type`, `language`, and
    `fetched_at` are
    inherited verbatim from the `PageRecord` — the chunker never derives metadata
    of its own, so every chunk of a page agrees with the page and with every
    other chunk. `heading` comes from the draft (the nearest preceding heading,
    empty for content before the page's first heading), `content_sha1` hashes the
    chunk's own text rather than the page's, and `scraped_by` is stamped from
    config so a format problem traces to a person (contract §1).

    A chunk with a blank `url` or `title` is fatal (Req 13.2): a chunk that
    cannot be cited is worse than no chunk, because retrieval would surface it
    with nothing to link to. The message names the offending `chunk_id`.
    """
    # page_id is deterministic from the URL, so a PageRecord that arrived without
    # one still gets the id it would have had — the alternative is a chunk_id like
    # "-000" that no downstream consumer can trace.
    page_id = page.page_id or page_id_for(page.url or "")

    url = ((page.canonical_url or "").strip() or (page.url or "").strip())
    title = (page.title or "").strip()

    chunks: list[Chunk] = []
    for seq, draft in enumerate(drafts):
        chunk_id = chunk_id_for(page_id, seq)

        if not url or not title:
            missing = " and ".join(
                name for name, value in (("url", url), ("title", title)) if not value
            )
            _fatal(
                f"chunk {chunk_id!r} is missing citation data ({missing}). "
                f"Source page: url={page.url!r}, title={page.title!r}. Every "
                f"chunk must be citable, so the run cannot continue."
            )

        chunks.append(
            Chunk(
                chunk_id=chunk_id,
                page_id=page_id,
                url=url,
                title=title,
                heading=draft.heading,
                court=page.court,
                section=page.section,
                topic=page.topic,
                page_type=page.page_type,
                language=page.language,
                text=draft.text,
                token_estimate=draft.token_estimate,
                content_sha1=sha1(draft.text.encode("utf-8")).hexdigest(),
                scraped_by=SCRAPED_BY,
                fetched_at=page.fetched_at,
            )
        )

    return chunks


def chunk_all(pages: list[PageRecord]) -> list[Chunk]:
    """Split every page into citation-carrying chunks, in page then document order.

    Only pages that survived fetching and extraction reach here, so soft-404
    content never becomes a chunk (Req 17.6). A page whose text is empty
    contributes nothing and is skipped silently — the extractor already flagged
    it as suspect (Req 10.1).
    """
    chunks: list[Chunk] = []
    for page in pages:
        chunks.extend(attach_citations(page, split_page(page)))
    return chunks


def _fatal(message: str) -> NoReturn:
    """Print a descriptive message to stderr and exit non-zero (Req 13.2).

    The one fatal error this module owns is a chunk that cannot be cited. Every
    other chunking oddity — an oversized table chunk, a short final chunk — is
    expected and documented, not an error.
    """
    print(f"FATAL [chunk]: {message}", file=sys.stderr)
    raise SystemExit(1)


# --- Internals ---------------------------------------------------------------

def _join(blocks: list[str]) -> str:
    """Rejoin blocks the way extraction separated them: one block per line."""
    return "\n".join(blocks)


def _expand_block(block: str) -> list[str]:
    """Return `block` as splittable pieces, each within `_MAX_BLOCK_TOKENS`.

    Most blocks pass through untouched. A block too large to ever fit a chunk
    alongside its overlap is sliced into fixed token windows — without this a
    single runaway paragraph would blow the 800 token ceiling.

    A table block is the exception: it is returned whole however large it is, and
    `token_split` then emits it as its own oversized chunk (Req 12.3). Splitting a
    fee table would strand dollar amounts in a chunk whose header row lives
    somewhere else, which is worse than an oversized chunk.
    """
    if _is_table_block(block):
        return [block]

    token_ids = _ENCODER.encode(block)
    if len(token_ids) <= _MAX_BLOCK_TOKENS:
        return [block]
    return [
        _ENCODER.decode(token_ids[start:start + _MAX_BLOCK_TOKENS])
        for start in range(0, len(token_ids), _MAX_BLOCK_TOKENS)
    ]


def _slice_to_fit(piece: str, budget: int) -> tuple[str | None, str]:
    """Cut `piece` at `budget` tokens, returning `(head, remainder)`.

    Returns `(None, piece)` when the piece cannot usefully be cut, which tells
    the caller to close the current chunk instead. A table block always answers
    `(None, piece)` so it is never sliced mid-row (Req 12.3).
    """
    if budget <= 0 or _is_table_block(piece):
        return None, piece

    token_ids = _ENCODER.encode(piece)
    if len(token_ids) <= budget:
        return piece, ""
    return _ENCODER.decode(token_ids[:budget]), _ENCODER.decode(token_ids[budget:])


def _overlap_tail(blocks: list[str]) -> list[str]:
    """Return the trailing blocks worth roughly `OVERLAP_TOKENS` tokens (Req 12.1).

    Whole blocks are preferred so the overlap starts on a clean line. When even
    the last block alone is over budget, its trailing tokens are sliced instead —
    a partial line of overlap is better than none, since the overlap exists to
    stop a fact from being orphaned at a chunk boundary.
    """
    if not blocks:
        return []

    tail: list[str] = []
    for block in reversed(blocks):
        candidate = [block] + tail
        if count_tokens(_join(candidate)) > OVERLAP_TOKENS:
            break
        tail = candidate

    if tail:
        return tail

    token_ids = _ENCODER.encode(blocks[-1])
    return [_ENCODER.decode(token_ids[-OVERLAP_TOKENS:])]
