"""Property test for citation integrity in `ingest.chunker` (Req 13.1, 13.2, 17.2).

**Property 1: Citation Integrity**

**Validates: Requirements 13.1, 13.2, 17.2**

Every chunk that reaches `corpus.jsonl` must be citable. Concretely:

1. `url` and `title` are non-empty on every chunk, and match the source page's
   own values after trimming (Req 13.1). The citation `url` resolves to
   `canonical_url or url` — identity is hashed from the assigned URL, but the
   citation has to be the URL that is actually served, so a host rewrite never
   leaves a dev link in the corpus.
2. `chunk_id` matches `^[0-9a-f]{12}-\\d{3}$` — the 12-hex `page_id` from the
   scraping contract plus a zero-padded, 0-based sequence that is positional
   within the page, so citations are traceable back to a page and an ordinal.
3. All 14 corpus fields are populated, and the seven inherited ones (`url`,
   `title`, `court`, `topic`, `page_type`, `language`, `fetched_at`) come from
   the `PageRecord` verbatim, so every chunk of a page agrees with the page and
   with every other chunk of it (Req 17.2).
4. A page with a blank or whitespace-only `url` or `title` halts the run with a
   non-zero exit and a message naming the offending `chunk_id` (Req 13.2).

The property is checked over many randomly generated pages rather than a handful
of fixtures: the citation fields have to survive whatever shape the splitter
produces, including pages that split into a dozen chunks, pages with no headings
at all, pages whose content starts before the first heading, and pages carrying
oversized atomic tables. Generation is seeded (see `tests/test_fetcher_ratelimit.py`)
so a failure reproduces exactly.

Nothing here touches the network or the filesystem: the chunker is a pure
function from `PageRecord` to `list[Chunk]`.
"""

import random
import re
from dataclasses import fields
from hashlib import sha1

import pytest

from ingest.chunker import attach_citations, chunk_all, count_tokens, split_page
from ingest.config import MAX_CHUNK_TOKENS, SCRAPED_BY
from ingest.models import Chunk, PageRecord, chunk_id_for, page_id_for

# The chunk_id shape required by task 6.5: 12 hex chars of sha1(url), a hyphen,
# and a 3-digit sequence.
CHUNK_ID_PATTERN = re.compile(r"^[0-9a-f]{12}-\d{3}$")

# The 15 fields of the corpus schema, in the order Req 17.2 lists them. Retyped
# here rather than imported from `store` on purpose: this is the published
# schema, and a test that asserts against the same tuple the code builds from
# could not catch the code changing it.
CORPUS_FIELDS = (
    "chunk_id",
    "page_id",
    "url",
    "title",
    "heading",
    "court",
    "section",
    "topic",
    "page_type",
    "language",
    "text",
    "token_estimate",
    "content_sha1",
    "scraped_by",
    "fetched_at",
)

# `heading` is the one field allowed to be empty: content before a page's first
# heading has no preceding heading to name (Req 13.1).
ALWAYS_POPULATED_FIELDS = tuple(name for name in CORPUS_FIELDS if name != "heading")

# Fields the chunker must copy off the PageRecord rather than derive itself.
INHERITED_FIELDS = (
    "url",
    "title",
    "court",
    "section",
    "topic",
    "page_type",
    "language",
    "fetched_at",
)

# Realistic metadata pools. Values come from the pipeline's own vocabularies
# (config.COURT_MAP, the seven page_type values, observed /help/{topic}/ segments)
# so the generated pages look like what the extractor actually emits.
COURTS = ["jp", "ccp", "family", "superior", "supreme", "chancery", "general"]
TOPICS = ["fees", "proceedings", "changename", "judgments", "landlordtenant", "links", "general"]
SECTIONS = ["help", "aoc", "locations", "childadvocate", "lawlibraries", "root"]
PAGE_TYPES = ["fee_schedule", "glossary", "procedure", "faq", "index", "links", "other"]
LANGUAGES = ["en", "es"]

HEADING_POOL = [
    "Filing Fees",
    "How to File a Complaint",
    "Frequently Asked Questions",
    "Court Locations",
    "Servicio de Traduccion",
    "Related Links",
    "Fee Schedule Effective July 1",
    "Contact the Prothonotary",
]

WORD_POOL = [
    "court", "filing", "fee", "complaint", "defendant", "plaintiff", "judgment",
    "summons", "hearing", "clerk", "justice", "peace", "landlord", "tenant",
    "rent", "notice", "appeal", "record", "docket", "service", "process",
    "petition", "county", "Delaware", "Sussex", "Kent", "Wilmington", "form",
    "fianza", "demanda", "audiencia", "traduccion",
]

TITLE_POOL = [
    "Justice of the Peace Court Fees",
    "Court of Common Pleas - Civil Filing Fees",
    "How to Change Your Name",
    "Landlord/Tenant Proceedings",
    "Preguntas Frecuentes",
    "Fees \u2013 Superior Court",
]

# The fatal-path cases Req 13.2 covers: absent, empty, and whitespace-only.
BLANK_VALUES = ["", " ", "   ", "\t", "\n", " \t\n ", None]


# --- Page generation ---------------------------------------------------------

def random_paragraph(rng):
    """A prose block of roughly 25-110 tokens, one line as extraction emits it."""
    sentences = []
    for _ in range(rng.randint(2, 7)):
        words = rng.choices(WORD_POOL, k=rng.randint(5, 14))
        sentences.append(" ".join(words).capitalize() + ".")
    return " ".join(sentences)


def random_table(rng):
    """A pipe-delimited table block, the shape `extractor._render_table` emits.

    `oversized=True` builds a table too large for the 800 token window, which is
    the documented exception that gets a chunk to itself — a chunk whose citation
    fields must still be intact.
    """
    rows = ["| Service | Fee |", "| --- | --- |"]
    for index in range(rng.randint(3, 9)):
        rows.append(f"| {rng.choice(WORD_POOL)} filing {index} | ${rng.randint(5, 400)}.00 |")
    return "\n".join(rows)


def oversized_table(rng):
    """A single table block guaranteed to exceed `MAX_CHUNK_TOKENS` on its own."""
    rows = ["| Service | Fee | Statute |", "| --- | --- | --- |"]
    while count_tokens("\n".join(rows)) <= MAX_CHUNK_TOKENS:
        rows.append(
            f"| {' '.join(rng.choices(WORD_POOL, k=6))} "
            f"| ${rng.randint(5, 400)}.00 | 10 Del. C. \u00a7 {rng.randint(1000, 9999)} |"
        )
    return "\n".join(rows)


def random_page(rng, index, title=None, url=None):
    """Build one `PageRecord` with randomised text, headings, and metadata.

    `index` keeps the URL (and therefore the `page_id`) distinct across a run so
    chunk-id uniqueness is a meaningful assertion. `title` and `url` can be
    overridden to drive the Req 13.2 fatal path.
    """
    topic = rng.choice(TOPICS)
    court = rng.choice(COURTS)
    if url is None:
        url = f"https://courts.delaware.gov/help/{topic}/{court}page{index}.aspx"

    headings = rng.sample(HEADING_POOL, k=rng.randint(0, 6))

    lines = []
    # A page whose content starts before its first heading exercises the
    # empty-heading case; one that starts on a heading exercises the other.
    if not headings or rng.random() < 0.4:
        for _ in range(rng.randint(1, 3)):
            lines.append(random_paragraph(rng))
            lines.append("")

    for heading in headings:
        lines.append(heading)
        for _ in range(rng.randint(2, 8)):
            lines.append(random_paragraph(rng))
            lines.append("")
        if rng.random() < 0.3:
            lines.append(random_table(rng))
            lines.append("")

    if rng.random() < 0.15:
        lines.append(oversized_table(rng))
        lines.append("")

    text = "\n".join(lines).strip()

    if title is None:
        title = rng.choice(TITLE_POOL)
        # Untrimmed titles reach the chunker in practice; the chunker trims.
        if rng.random() < 0.25:
            title = f"  {title}\t"

    return PageRecord(
        page_id=page_id_for(url) if url else "",
        url=url,
        canonical_url=url,
        title=title,
        court=court,
        section=rng.choice(SECTIONS),
        topic=topic,
        language=rng.choice(LANGUAGES),
        page_type=rng.choice(PAGE_TYPES),
        http_status=200,
        last_modified=None,
        fetched_at="2026-04-15T12:00:00Z",
        content_sha1=sha1((text or "").encode("utf-8")).hexdigest(),
        char_count=len(text),
        headings=headings,
        text=text,
        is_glossary=False,
        is_suspect=len(text) < 250,
    )


# --- Assertions --------------------------------------------------------------

def blank_citation_url(page, value):
    """Blank the page's citation URL, whichever field the chunker would read.

    The citation resolves to `canonical_url or url`, so leaving `canonical_url`
    populated would leave the page perfectly citable. Both fields go together.
    """
    page.url = value
    page.canonical_url = value


def blank_citation_field(page, field_name, value):
    """Blank `field_name` on `page` so the chunker's fatal check should fire."""
    if field_name == "url":
        blank_citation_url(page, value)
    else:
        setattr(page, field_name, value)


def assert_citation_integrity(page, chunks):
    """Every invariant Property 1 claims about one page's chunks."""
    allowed_headings = {h.strip() for h in (page.headings or [])} | {""}
    expected = {
        # Citation comes from the URL that is served; identity (below) from the
        # assigned one.
        "url": ((page.canonical_url or "").strip() or (page.url or "").strip()),
        "title": (page.title or "").strip(),
        "court": page.court,
        "topic": page.topic,
        "page_type": page.page_type,
        "language": page.language,
        "fetched_at": page.fetched_at,
    }

    for seq, chunk in enumerate(chunks):
        where = f"chunk {seq} of {page.url!r}"

        # Req 13.1 / task 6.5: citable and traceable.
        assert chunk.url, f"{where} has an empty url"
        assert chunk.title, f"{where} has an empty title"
        assert CHUNK_ID_PATTERN.match(chunk.chunk_id), (
            f"{where} has chunk_id {chunk.chunk_id!r}, which does not match "
            f"{CHUNK_ID_PATTERN.pattern}"
        )
        assert chunk.chunk_id == chunk_id_for(page.page_id, seq), (
            f"{where} has chunk_id {chunk.chunk_id!r}; sequence is positional "
            f"within the page, so it should be {chunk_id_for(page.page_id, seq)!r}"
        )
        assert chunk.page_id == page.page_id == page_id_for(page.url)
        assert chunk.chunk_id.startswith(chunk.page_id + "-")

        # Req 17.2: all 15 fields present, and none of them empty except heading.
        for name in ALWAYS_POPULATED_FIELDS:
            value = getattr(chunk, name)
            assert value not in (None, ""), f"{where} has empty {name}"

        # Req 13.1 / 17.2: inherited verbatim from the page, never re-derived.
        for name, want in expected.items():
            assert getattr(chunk, name) == want, (
                f"{where} has {name}={getattr(chunk, name)!r}, but its page says {want!r}"
            )

        # The heading is the nearest *preceding* heading, so it is either one of
        # the page's own cleaned headings or empty at the page start.
        assert chunk.heading in allowed_headings, (
            f"{where} claims heading {chunk.heading!r}, which is not one of the "
            f"page's headings {sorted(allowed_headings)}"
        )

        # Per-chunk (not per-page) hash and token count, and the operator stamp.
        assert chunk.content_sha1 == sha1(chunk.text.encode("utf-8")).hexdigest(), (
            f"{where} hashes something other than its own text"
        )
        assert chunk.token_estimate == count_tokens(chunk.text) > 0
        assert chunk.scraped_by == SCRAPED_BY == SCRAPED_BY.lower()


# --- Property 1: Citation Integrity ------------------------------------------

@pytest.mark.parametrize("seed", range(30))
def test_property_citation_integrity(seed):
    """Every chunk of every randomly generated page is fully citable.

    Each seed builds a fresh set of pages varying in heading count, section
    length, table presence, language, and title whitespace, then checks the
    invariant against every chunk `chunk_all` produces.

    **Validates: Requirements 13.1, 13.2, 17.2**
    """
    rng = random.Random(seed)
    pages = [random_page(rng, index) for index in range(rng.randint(2, 6))]

    chunks = chunk_all(pages)
    assert chunks, "generated pages produced no chunks at all"

    by_page = {page.page_id: page for page in pages}
    assert len(by_page) == len(pages), "generated pages collided on page_id"

    grouped = {}
    for chunk in chunks:
        grouped.setdefault(chunk.page_id, []).append(chunk)

    for page_id, page_chunks in grouped.items():
        assert page_id in by_page, f"chunk claims unknown page_id {page_id!r}"
        assert_citation_integrity(by_page[page_id], page_chunks)

    # Chunk ids identify a chunk, so they must be unique across the whole corpus.
    ids = [chunk.chunk_id for chunk in chunks]
    assert len(set(ids)) == len(ids), "duplicate chunk_id in the corpus"

    # Every page with text contributes chunks; document order is preserved.
    assert [chunk.chunk_id for chunk in chunks] == [
        chunk_id_for(page.page_id, seq)
        for page in pages
        for seq in range(len(split_page(page)))
    ]


@pytest.mark.parametrize("seed", range(10))
def test_property_citation_integrity_survives_single_and_many_chunk_pages(seed):
    """The invariant holds at both extremes: a one-chunk page and a long one.

    A short page emits a single under-MIN chunk and a long one emits many with
    overlap carried between them. Both paths run through `attach_citations`, and
    the sequence numbering has to stay contiguous either way.

    **Validates: Requirements 13.1, 17.2**
    """
    rng = random.Random(1000 + seed)

    short = random_page(rng, 0)
    short.text = random_paragraph(rng)
    short.headings = []
    short_chunks = attach_citations(short, split_page(short))
    assert len(short_chunks) == 1
    assert_citation_integrity(short, short_chunks)

    long_page = random_page(rng, 1)
    long_page.headings = list(HEADING_POOL)
    lines = []
    for heading in long_page.headings:
        lines.append(heading)
        for _ in range(6):
            lines.append(random_paragraph(rng))
            lines.append("")
    long_page.text = "\n".join(lines).strip()

    long_chunks = attach_citations(long_page, split_page(long_page))
    assert len(long_chunks) > 3, "long page did not split into multiple chunks"
    assert_citation_integrity(long_page, long_chunks)


def test_corpus_schema_is_exactly_the_published_fields():
    """`Chunk` carries the fields Req 17.2 names, in order, and no embedding vector.

    Pinned here because Property 1 is only as strong as the schema it checks: a
    field silently added or dropped would slip past the per-chunk assertions.

    **Validates: Requirements 17.2**
    """
    assert tuple(field.name for field in fields(Chunk)) == CORPUS_FIELDS
    assert not any("embed" in field.name or "vector" in field.name for field in fields(Chunk))


def test_host_rewrite_cites_the_served_url_but_keeps_the_assigned_identity():
    """A rewritten page cites `canonical_url` while `page_id` hashes `url`.

    The one `dev.courts.state.de.us` entry in the assigned list is the case that
    forces the split. Its citation has to be the production link a member of the
    public can open, but its identity has to stay keyed to the assigned URL so
    the id survives the rewrite and re-runs remain idempotent (contract §1).

    **Validates: Requirements 13.1, 17.2**
    """
    assigned = "https://dev.courts.state.de.us/help/proceedings/ccp_nonjurytrial.aspx"
    served = "https://courts.delaware.gov/help/proceedings/ccp_nonjurytrial.aspx"

    rng = random.Random(23)
    page = random_page(rng, 0, url=assigned)
    page.canonical_url = served

    chunks = attach_citations(page, split_page(page))
    assert chunks

    for chunk in chunks:
        assert chunk.url == served, "a dev host must never reach the corpus as a citation"
        assert chunk.page_id == page_id_for(assigned), (
            "page identity is hashed from the assigned URL, not the served one"
        )
        assert chunk.chunk_id.startswith(page_id_for(assigned) + "-")

    # And a page with no rewrite is unaffected: the two URLs agree.
    plain = random_page(rng, 1)
    assert plain.canonical_url == plain.url
    for chunk in attach_citations(plain, split_page(plain)):
        assert chunk.url == plain.url.strip()


def test_missing_canonical_url_falls_back_to_the_assigned_url():
    """An absent `canonical_url` is not fatal: the assigned URL still cites.

    Nothing in the pipeline should emit a `PageRecord` without a
    `canonical_url` — the fetcher always sets it — but a citation is too
    important to lose to a missing optional field.

    **Validates: Requirements 13.1, 13.2**
    """
    rng = random.Random(29)
    page = random_page(rng, 0)
    page.canonical_url = ""

    chunks = attach_citations(page, split_page(page))
    assert chunks
    assert all(chunk.url == page.url.strip() for chunk in chunks)


# --- Req 13.2: an uncitable chunk is fatal -----------------------------------

@pytest.mark.parametrize("blank", BLANK_VALUES)
@pytest.mark.parametrize("missing", ["title", "url"])
def test_blank_citation_field_exits_non_zero(missing, blank, capsys):
    """A blank or whitespace-only `url` or `title` halts the run (Req 13.2).

    The message must name the offending `chunk_id`, otherwise an operator has no
    way to find the page at fault in a 60-page run.

    **Validates: Requirements 13.2**
    """
    rng = random.Random(7)
    page = random_page(rng, 0)
    drafts = split_page(page)
    assert drafts, "fixture page produced no chunks, so the fatal path is untested"

    # page_id survives a blank url: it is stamped by the extractor from the URL
    # that was fetched, so the message can still name a traceable chunk.
    expected_id = chunk_id_for(page.page_id, 0)
    blank_citation_field(page, missing, blank)

    with pytest.raises(SystemExit) as exc:
        attach_citations(page, drafts)

    assert exc.value.code != 0, "an uncitable chunk must exit non-zero"
    stderr = capsys.readouterr().err
    assert "FATAL [chunk]" in stderr
    assert expected_id in stderr, (
        f"the fatal message must name the offending chunk_id {expected_id!r}; got: {stderr!r}"
    )
    assert missing in stderr, f"the fatal message should say which field is missing: {stderr!r}"


@pytest.mark.parametrize("seed", range(10))
def test_property_no_random_page_can_lose_its_citation_silently(seed):
    """Blanking `url` or `title` on any generated page is always fatal (Req 13.2).

    The complement of Property 1: the chunker must never fall back to a derived
    or empty citation. Checked on the same randomised pages, so the guarantee
    does not depend on one fixture's shape.

    **Validates: Requirements 13.2**
    """
    rng = random.Random(2000 + seed)

    for field_name in ("url", "title"):
        page = random_page(rng, 0)
        drafts = split_page(page)
        assert drafts

        blank_citation_field(page, field_name, rng.choice(BLANK_VALUES))
        with pytest.raises(SystemExit) as exc:
            attach_citations(page, drafts)
        assert exc.value.code != 0

        # And the same page routed through the top-level entry point.
        with pytest.raises(SystemExit) as exc:
            chunk_all([page])
        assert exc.value.code != 0


def test_both_citation_fields_blank_names_both(capsys):
    """When `url` and `title` are both blank the message names both (Req 13.2)."""
    rng = random.Random(11)
    page = random_page(rng, 0, title="  ", url="")
    assert page.page_id == "", "fixture should also exercise the missing page_id path"

    with pytest.raises(SystemExit) as exc:
        attach_citations(page, split_page(page))

    assert exc.value.code != 0
    stderr = capsys.readouterr().err
    assert "url and title" in stderr, stderr
    # Even with no page_id on the record the message names a well-formed chunk_id
    # rather than "-000", which nothing downstream could trace.
    fallback_id = chunk_id_for(page_id_for(""), 0)
    assert CHUNK_ID_PATTERN.match(fallback_id)
    assert fallback_id in stderr, stderr


def test_page_without_text_contributes_no_chunks():
    """An empty page yields no chunks, so there is nothing uncitable to reject.

    Req 13.2 constrains chunks, not pages: a page whose extraction produced no
    text is skipped silently (the extractor already flagged it suspect under
    Req 10.1), and a skipped page cannot violate citation integrity even with a
    blank title.

    **Validates: Requirements 13.2**
    """
    rng = random.Random(13)
    page = random_page(rng, 0, title="   ")
    page.text = "   \n\n  "

    assert split_page(page) == []
    assert chunk_all([page]) == []
