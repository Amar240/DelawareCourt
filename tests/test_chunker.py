"""Property test for the token budget in `ingest.chunker` (Req 12.1, 12.2, 12.3).

**Property 3: Token Bounds**

**Validates: Requirements 12.1, 12.2, 12.3**

Every chunk holds between `MIN_CHUNK_TOKENS` and `MAX_CHUNK_TOKENS` tokens, with
exactly the two exceptions the chunker's module docstring documents:

1. The final chunk of a page may fall *below* the minimum — there is nothing left
   on the page to pad it with. A short chunk anywhere else is a bug, because it
   means the accumulator published a window it could still have filled.
2. A chunk carrying a table too large for the window may run *over* the maximum,
   because Req 12.3 makes a table indivisible and the chunker emits it oversized
   rather than cut it.

Two nuances worth stating, because they are what the assertions are shaped
around:

- An oversized chunk is guaranteed to *contain* a table, not to consist *only* of
  one. When a table arrives while the chunk in progress is still under the
  minimum, the table joins it (an under-minimum chunk mid-page is not an allowed
  exception, an oversized one is), so the oversized chunk carries prose too. The
  assertion is therefore "every oversized chunk contains a table".
- "Never split" means no table is ever *cut apart*: some chunk always holds the
  table whole. A table sitting at the tail of a chunk is also carried forward as
  that chunk's ~100 token overlap, so table rows can legitimately appear in two
  chunks. That is duplication by design (Req 12.1), not a split.

Generation is seeded and randomised in the style of `tests/test_fetcher_ratelimit.py`
rather than using hypothesis, which is listed in `requirements.txt` but not
installed. Each seed builds a whole synthetic page — headings, prose blocks of
varying length, fee-style tables both small and oversized — in the pipe-delimited
shape `extractor._render_table` emits, since that shape is the only structure the
chunker reads.

No test here touches the network or AWS: the chunker is pure text in, chunks out.
"""

import random
import re

import pytest

from ingest.chunker import (
    _is_table_block,
    _is_table_line,
    attach_citations,
    chunk_all,
    count_tokens,
    split_page,
)
from ingest.config import (
    MAX_CHUNK_TOKENS,
    MIN_CHUNK_TOKENS,
    OVERLAP_TOKENS,
)
from ingest.models import PageRecord, page_id_for

# Prose vocabulary drawn from the corpus's actual subject matter, so token counts
# per word are representative of real court help pages rather than of lorem ipsum.
WORDS = (
    "filing petition complaint defendant plaintiff summons service process fee "
    "schedule court clerk prothonotary magistrate commissioner judgment appeal "
    "hearing motion order continuance mediation arbitration eviction landlord "
    "tenant custody visitation support guardianship protective abuse notice "
    "affidavit certified copy transcript record docket case number county "
    "newcastle kent sussex wilmington dover georgetown business day calendar "
    "deadline response answer counterclaim jurisdiction venue small claims "
    "debt collection replevin possession writ execution garnishment exempt"
).split()

SERVICES = (
    "Civil complaint",
    "Debt action",
    "Summary possession",
    "Replevin",
    "Writ of execution",
    "Certified copy",
    "Transcript request",
    "Subpoena",
    "Appeal bond",
    "Jury demand",
)

HEADINGS = (
    "Filing Fees",
    "How to File",
    "Service of Process",
    "After You File",
    "Appeals",
    "Contact the Court",
    "Forms and Instructions",
)


# --- Fixture builders --------------------------------------------------------

def prose(rng, approx_tokens):
    """A paragraph of roughly `approx_tokens` tokens on one line.

    One line matters: extraction hands the chunker one block per line, so a
    paragraph spread over several lines would be several blocks and the size
    being generated would not be the size the accumulator sees.
    """
    words = []
    while count_tokens(" ".join(words)) < approx_tokens:
        words.extend(rng.choice(WORDS) for _ in range(8))
    return " ".join(words) + "."


def fee_table(rng, rows):
    """A fee table in `extractor._render_table`'s shape: header, separator, rows.

    Dollar amounts are what make fee pages worth indexing at all (contract §7),
    so the fixture carries them — a table whose amounts got stranded in another
    chunk is precisely the failure Req 12.3 exists to prevent.
    """
    lines = ["| Service | Fee |", "|---|---|"]
    for index in range(rows):
        service = rng.choice(SERVICES)
        lines.append(f"| {service} number {index} | ${rng.randint(5, 500)}.00 |")
    return "\n".join(lines)


def oversized_table(rng):
    """A table that cannot fit the window, so it must be emitted oversized."""
    table = fee_table(rng, rows=90)
    while count_tokens(table) <= MAX_CHUNK_TOKENS:
        table += "\n" + fee_table(rng, rows=30).split("\n", 2)[2]
    return table


def make_page(blocks, headings, url="https://courts.delaware.gov/help/fees/jpfees.aspx"):
    """A `PageRecord` carrying `blocks` as its text, blank-line separated.

    Blank lines between blocks keep two adjacent tables from being grouped into
    one block by `split_by_headings`, which would make "this table was kept
    whole" ambiguous.
    """
    text = "\n\n".join(blocks)
    return PageRecord(
        page_id=page_id_for(url),
        url=url,
        canonical_url=url,
        title="Justice of the Peace Court Fees",
        court="jp",
        section="help",
        topic="fees",
        language="en",
        page_type="fee_schedule",
        http_status=200,
        last_modified=None,
        fetched_at="2026-04-01T12:00:00Z",
        content_sha1="0" * 40,
        char_count=len(text),
        headings=list(headings),
        text=text,
        is_glossary=False,
        is_suspect=False,
    )


def generate_page(rng):
    """Build one random page, returning it alongside the table blocks it contains.

    The shape varies deliberately: how many sections, how much prose per section,
    whether a section carries a small table, an oversized one, or a runaway
    paragraph over `_MAX_BLOCK_TOKENS`. The tables are returned so a test can
    assert each survived whole.
    """
    blocks = []
    headings = []
    tables = []

    for _ in range(rng.randint(1, 5)):
        heading = rng.choice(HEADINGS)
        headings.append(heading)
        blocks.append(heading)

        for _ in range(rng.randint(1, 4)):
            blocks.append(prose(rng, rng.randint(20, 350)))

        roll = rng.random()
        if roll < 0.30:
            table = fee_table(rng, rows=rng.randint(2, 25))
            tables.append(table)
            blocks.append(table)
        elif roll < 0.45:
            table = oversized_table(rng)
            tables.append(table)
            blocks.append(table)
        elif roll < 0.55:
            # A single paragraph too big to ever fit a chunk beside its overlap:
            # the chunker slices it by tokens, and the ceiling must still hold.
            blocks.append(prose(rng, rng.randint(900, 1600)))

    return make_page(blocks, headings), tables


# --- Assertions --------------------------------------------------------------

def contains_table(text):
    """True when any line of `text` is a table row (Req 12.3's exception marker)."""
    return any(_is_table_line(line) for line in text.split("\n"))


def assert_token_bounds(chunks, label=""):
    """Property 3 over one page's chunks, in page order.

    **Validates: Requirements 12.1, 12.2, 12.3**
    """
    for index, chunk in enumerate(chunks):
        tokens = count_tokens(chunk.text)
        is_final = index == len(chunks) - 1
        where = f"{label}chunk {chunk.chunk_id} ({index + 1} of {len(chunks)})"

        assert chunk.token_estimate == tokens, (
            f"{where} reports token_estimate={chunk.token_estimate} but its text "
            f"encodes to {tokens} tokens"
        )

        if tokens > MAX_CHUNK_TOKENS:
            # Exception 2: only a chunk holding an indivisible table may exceed
            # the ceiling. It need not hold *only* the table.
            assert contains_table(chunk.text), (
                f"{where} is {tokens} tokens, over the {MAX_CHUNK_TOKENS} ceiling, "
                f"and contains no table — the only sanctioned reason to run over "
                f"is an atomic table (Req 12.3). Text starts: {chunk.text[:200]!r}"
            )

        if tokens < MIN_CHUNK_TOKENS:
            # Exception 1: a short chunk is allowed only where the page ran out.
            assert is_final, (
                f"{where} is {tokens} tokens, under the {MIN_CHUNK_TOKENS} floor, "
                f"and is not the page's final chunk (Req 12.1). "
                f"Text starts: {chunk.text[:200]!r}"
            )


# --- Property 3: Token Bounds ------------------------------------------------

@pytest.mark.parametrize("seed", range(30))
def test_property_token_bounds(seed):
    """Every chunk of a randomly generated page respects the window or an exception.

    **Validates: Requirements 12.1, 12.2, 12.3**
    """
    rng = random.Random(seed)
    page, _tables = generate_page(rng)

    chunks = attach_citations(page, split_page(page))

    assert chunks, "a page with content produced no chunks"
    assert_token_bounds(chunks, label=f"seed {seed} ")


@pytest.mark.parametrize("seed", range(10))
def test_property_token_bounds_across_multiple_pages(seed):
    """The bounds hold per page when `chunk_all` runs over several pages at once.

    The "short chunk only at the end" half of the property is per *page*, not per
    run, so this drives the real entry point and then regroups by `page_id` to
    check each page's own final chunk.

    **Validates: Requirements 12.1, 12.2, 12.3**
    """
    rng = random.Random(1000 + seed)

    pages = []
    for index in range(rng.randint(2, 4)):
        url = f"https://courts.delaware.gov/help/fees/page{index}.aspx"
        page, _ = generate_page(rng)
        pages.append(make_page(page.text.split("\n\n"), page.headings, url=url))

    chunks = chunk_all(pages)
    assert chunks

    by_page = {}
    for chunk in chunks:
        by_page.setdefault(chunk.page_id, []).append(chunk)

    assert len(by_page) == len(pages), "a page contributed no chunks"
    for page_id, page_chunks in by_page.items():
        assert_token_bounds(page_chunks, label=f"seed {seed} page {page_id} ")


@pytest.mark.parametrize("seed", range(30))
def test_property_tables_are_never_split(seed):
    """Every table on a random page survives whole inside at least one chunk.

    Table rows may *also* appear in the next chunk as overlap (Req 12.1); what
    Req 12.3 forbids is the table being cut apart so that no chunk holds it all.

    **Validates: Requirements 12.3**
    """
    rng = random.Random(seed)
    page, tables = generate_page(rng)

    chunks = attach_citations(page, split_page(page))

    for table in tables:
        assert any(table in chunk.text for chunk in chunks), (
            f"seed {seed}: a {count_tokens(table)} token table was split across "
            f"chunk boundaries — no single chunk contains it whole (Req 12.3). "
            f"First row: {table.splitlines()[0]!r}"
        )


# --- The two documented exceptions, pinned individually ----------------------

def test_fee_table_fixture_is_kept_whole_and_intact():
    """A realistic JP fee table lands in one chunk with every dollar amount intact.

    Fee pages are almost entirely tables, and a fee chunk without its amounts is
    worse than no chunk at all (contract §7), so this pins the concrete case
    rather than only the generated one.
    """
    rng = random.Random(7)
    table = fee_table(rng, rows=18)
    amounts = re.findall(r"\$\d+\.00", table)

    page = make_page(
        [
            "Filing Fees",
            prose(rng, 300),
            table,
            prose(rng, 300),
        ],
        headings=["Filing Fees"],
    )

    chunks = attach_citations(page, split_page(page))
    holders = [chunk for chunk in chunks if table in chunk.text]

    assert holders, "the fee table was split across chunks (Req 12.3)"
    for amount in amounts:
        assert amount in holders[0].text, (
            f"dollar amount {amount} did not survive into the chunk holding the table"
        )


def test_oversized_table_is_emitted_over_the_ceiling_rather_than_cut():
    """A table larger than the window becomes an oversized chunk, not two chunks.

    **Validates: Requirements 12.3**
    """
    rng = random.Random(11)
    table = oversized_table(rng)
    assert count_tokens(table) > MAX_CHUNK_TOKENS, "fixture is not actually oversized"
    assert _is_table_block(table), "fixture is not detected as a table block"

    page = make_page(
        ["Filing Fees", prose(rng, 550), table, prose(rng, 550)],
        headings=["Filing Fees"],
    )

    chunks = attach_citations(page, split_page(page))
    holders = [chunk for chunk in chunks if table in chunk.text]

    assert len(holders) >= 1, "the oversized table was cut apart (Req 12.3)"
    assert count_tokens(holders[0].text) > MAX_CHUNK_TOKENS, (
        "the chunk holding an oversized table should itself be oversized"
    )
    assert_token_bounds(chunks)


def test_final_chunk_of_a_page_may_fall_below_the_minimum():
    """A page with less than one window of content yields one short chunk (Req 12.1).

    This is exception 1 in isolation: the shortfall is allowed, and it is allowed
    only because there is no more page.
    """
    page = make_page(
        ["Contact the Court", prose(random.Random(3), 60)],
        headings=["Contact the Court"],
    )

    chunks = attach_citations(page, split_page(page))

    assert len(chunks) == 1
    assert count_tokens(chunks[0].text) < MIN_CHUNK_TOKENS
    assert_token_bounds(chunks)


def test_a_short_chunk_never_appears_mid_page():
    """Only the last chunk of a multi-chunk page is allowed under the floor.

    A page of steady prose long enough for several chunks: every chunk but the
    last must be inside the window, which is what stops the accumulator from
    publishing half-full windows at heading boundaries (Req 12.1, 12.2).
    """
    rng = random.Random(5)
    blocks = []
    headings = []
    for _ in range(6):
        heading = rng.choice(HEADINGS)
        headings.append(heading)
        blocks.append(heading)
        blocks.append(prose(rng, 320))

    page = make_page(blocks, headings)
    chunks = attach_citations(page, split_page(page))

    assert len(chunks) >= 3, "fixture did not produce enough chunks to be meaningful"
    for chunk in chunks[:-1]:
        tokens = count_tokens(chunk.text)
        assert MIN_CHUNK_TOKENS <= tokens <= MAX_CHUNK_TOKENS, (
            f"mid-page chunk {chunk.chunk_id} is {tokens} tokens, outside the "
            f"{MIN_CHUNK_TOKENS}-{MAX_CHUNK_TOKENS} window with no exception to claim"
        )


def test_consecutive_prose_chunks_overlap():
    """Each chunk after the first opens with content the previous one ended on.

    Req 12.1's ~100 token overlap is what keeps a fact from being orphaned at a
    boundary. Checked on a table-free page, because the oversized-table path
    deliberately drops the overlap rather than push an already-oversized chunk
    further past the ceiling.
    """
    rng = random.Random(13)
    page = make_page([prose(rng, 400) for _ in range(8)], headings=[])

    chunks = attach_citations(page, split_page(page))
    assert len(chunks) >= 3

    for previous, current in zip(chunks, chunks[1:]):
        carried = current.text.split("\n", 1)[0]
        assert carried in previous.text, (
            f"chunk {current.chunk_id} does not begin with content carried over "
            f"from {previous.chunk_id}; the ~{OVERLAP_TOKENS} token overlap is missing"
        )


# --- Table detection, the heuristic everything above rests on ----------------

def test_table_block_detection_matches_the_extractor_output_shape():
    """`_is_table_block` recognises rendered tables and rejects prose (Req 12.3).

    Every exception granted above is gated on this heuristic, so if it stops
    recognising `extractor._render_table`'s output the bounds assertions would
    quietly start excusing oversized prose chunks.
    """
    assert _is_table_block("| Service | Fee |\n|---|---|\n| Civil complaint | $45.00 |")
    assert _is_table_block("| Certified copy | $10.00 |")

    assert not _is_table_block("Filing a civil complaint costs $45.00 in JP Court.")
    assert not _is_table_block("- Civil complaint: $45.00\n- Certified copy: $10.00")
    assert not _is_table_block("")
    # Prose mixed with rows is not an atomic table: the chunker may split it.
    assert not _is_table_block("| Service | Fee |\nSee the fee schedule below.")
