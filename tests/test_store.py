"""Property test for corpus/vector row alignment in `ingest.store` (Req 17.1, 17.3, 17.4, 17.5).

**Property 7: Corpus/Vector Row Alignment**

**Validates: Requirements 17.3, 17.4, 17.5**

`corpus.jsonl` and `vectors.npy` are joined by nothing but position: row *i* of
the array is the embedding of the chunk on line *i* of the corpus. There is no id
column in the array, so a single row of drift does not fail loudly — it silently
attaches every later chunk's citation to some other chunk's text, which is the
one failure mode that corrupts every answer the retriever gives. That is why this
is checked as a property rather than with a fixture or two.

The invariant is exercised end to end, on many randomly generated
`(chunks, vectors)` batches whose `None` positions are random (a `None` is what
`embed_all()` returns for a chunk Bedrock never embedded):

1. `select_embedded()` drops a chunk and its vector *together*, and preserves the
   order of what it keeps.
2. `write_corpus_and_vectors()` filters once and writes both files from that one
   sequence, so the line count equals the row count (Req 17.3).
3. After `load_corpus_and_vectors()`, line *i*'s `chunk_id` is the chunk whose
   vector is row *i* — compared against the generated pairing, not against the
   writer's own output, so the two sides are independently checked (Req 17.4).
4. `search()` resolves a hit by using the row index directly as the corpus line
   index (Req 18.3), which only works if 3 holds.

Two more things the task calls out are checked alongside:

- No corpus line carries a vector or embedding key. Line schema is exactly the 14
  fields of Req 17.2 (Req 17.1).
- A deliberately truncated `vectors.npy` exits non-zero with **both** counts in
  the message (Req 17.5), in both directions of mismatch, so an operator can tell
  which artifact is the stale one.

Everything writes into pytest's `tmp_path`. Nothing here touches `data/` or the
network: the store is pure filesystem code and the defaults in `ingest.config`
are never used.
"""

import json
import random

import numpy as np
import pytest

from ingest import store
from ingest.config import SCRAPED_BY
from ingest.models import Chunk, chunk_id_for, page_id_for
from ingest.store import (
    CORPUS_FIELDS,
    VECTOR_DTYPE,
    load_corpus_and_vectors,
    search,
    select_embedded,
    write_corpus,
    write_corpus_and_vectors,
    write_vectors,
)

# Embedding width. Small enough to keep the arrays cheap, wide enough that two
# random rows never point the same direction, so a self-match query has exactly
# one best row and the search assertions are unambiguous.
DIMENSION = 16

COURTS = ["jp", "ccp", "family", "superior", "supreme", "chancery", "general"]
SECTIONS = ["help", "aoc", "locations", "childdeath", "publicguardian", "root"]
TOPICS = ["fees", "proceedings", "changename", "judgments", "landlordtenant", "links"]
PAGE_TYPES = ["fee_schedule", "glossary", "procedure", "faq", "index", "links", "other"]
LANGUAGES = ["en", "es"]

HEADINGS = ["Filing Fees", "How to File", "Preguntas Frecuentes", "Court Locations", ""]

# Text bodies that would break a naive line-per-chunk writer. A newline inside
# `text` has to be escaped by the writer or one chunk becomes two corpus lines
# and every following row shifts — the exact drift this property forbids.
TEXT_SHAPES = [
    "The filing fee for a civil complaint is $45.00.",
    "Line one\nline two\nline three",
    "Tabs\tand\ttabs, plus a trailing newline\n",
    'Quotes "inside" and a backslash \\ and a brace }',
    "Acentos: traducci\u00f3n, fianza, audiencia \u2014 curly \u201cquotes\u201d too",
    "| Service | Fee |\n| --- | --- |\n| Complaint | $45.00 |",
    "   leading and trailing spaces   ",
]


# --- Generation --------------------------------------------------------------

def random_chunk(rng, index):
    """One `Chunk` whose `chunk_id` is unique across the batch.

    `chunk_id` is the field the alignment assertions key on, so uniqueness is
    what makes "line i is the chunk whose vector is row i" a real claim rather
    than a coincidence of repeated ids.
    """
    url = f"https://courts.delaware.gov/help/{rng.choice(TOPICS)}/page{index}.aspx"
    page_id = page_id_for(url)
    return Chunk(
        chunk_id=chunk_id_for(page_id, index % 1000),
        page_id=page_id,
        url=url,
        title=f"Page {index} \u2013 Delaware Courts",
        heading=rng.choice(HEADINGS),
        court=rng.choice(COURTS),
        section=rng.choice(SECTIONS),
        topic=rng.choice(TOPICS),
        page_type=rng.choice(PAGE_TYPES),
        language=rng.choice(LANGUAGES),
        text=rng.choice(TEXT_SHAPES),
        token_estimate=rng.randint(1, 800),
        content_sha1="0" * 40,
        scraped_by=SCRAPED_BY,
        fetched_at="2026-04-15T12:00:00Z",
    )


def random_vector(rng):
    """A non-degenerate embedding: random direction, never the zero vector.

    Zero rows are a legitimate artifact state but score 0.0 against everything,
    which would make the search assertions meaningless. They get their own test.
    """
    while True:
        values = [rng.uniform(-1.0, 1.0) for _ in range(DIMENSION)]
        if np.linalg.norm(np.asarray(values, dtype=VECTOR_DTYPE)) > 0.1:
            return values


def random_batch(rng, count=None, failure_rate=None):
    """A `(chunks, vectors)` pair with `None` at random positions.

    Mirrors what the pipeline hands the store: `embed_all()` returns one entry per
    chunk, `None` where that chunk never embedded after all retries. The failure
    rate varies per batch, and the extremes (nothing failed, everything failed)
    come up on their own as well as in the explicit tests below.
    """
    if count is None:
        count = rng.randint(1, 40)
    if failure_rate is None:
        failure_rate = rng.choice([0.0, 0.1, 0.3, 0.5, 0.8, 1.0])

    chunks = [random_chunk(rng, index) for index in range(count)]
    vectors = [None if rng.random() < failure_rate else random_vector(rng) for _ in chunks]
    return chunks, vectors


def paths(tmp_path, name="store"):
    """Corpus and vector paths under `tmp_path`, never `data/`."""
    return (
        str(tmp_path / f"{name}_corpus.jsonl"),
        str(tmp_path / f"{name}_vectors.npy"),
    )


# --- Shared assertions -------------------------------------------------------

def assert_line_schema(line, where):
    """A corpus line is exactly the published fields of Req 17.2 — no vector (Req 17.1)."""
    assert set(line) == set(CORPUS_FIELDS), (
        f"{where} has keys {sorted(line)}, expected the "
        f"{len(CORPUS_FIELDS)} corpus fields {sorted(CORPUS_FIELDS)}"
    )
    for key in line:
        lowered = key.lower()
        assert "vector" not in lowered and "embed" not in lowered, (
            f"{where} carries {key!r}; embeddings belong in vectors.npy only (Req 17.1)"
        )
    # Nothing that looks like an embedding smuggled in under another name either.
    for key, value in line.items():
        assert not isinstance(value, list), (
            f"{where} has a list under {key!r}; no corpus field is a sequence"
        )


def assert_alignment(expected_pairs, corpus_lines, vectors, where=""):
    """Line *i* is the chunk whose vector is row *i* (Req 17.3, 17.4).

    `expected_pairs` is the `(chunk, vector)` sequence the *generator* built, so
    the loaded artifacts are checked against the intended pairing rather than
    against whatever the writer happened to emit.
    """
    assert len(corpus_lines) == vectors.shape[0], (
        f"{where}corpus has {len(corpus_lines)} line(s) but vectors have "
        f"{vectors.shape[0]} row(s)"
    )
    assert len(corpus_lines) == len(expected_pairs), (
        f"{where}expected {len(expected_pairs)} embedded chunk(s), got "
        f"{len(corpus_lines)} corpus line(s)"
    )
    assert vectors.dtype == VECTOR_DTYPE, f"{where}vectors are {vectors.dtype}, not float32"
    assert vectors.ndim == 2, f"{where}vectors are {vectors.ndim}-D, not 2-D"

    for index, (chunk, vector) in enumerate(expected_pairs):
        line = corpus_lines[index]
        assert_line_schema(line, f"{where}corpus line {index}")

        assert line["chunk_id"] == chunk.chunk_id, (
            f"{where}corpus line {index} is chunk {line['chunk_id']!r} but row "
            f"{index} of the vector array belongs to {chunk.chunk_id!r} — the "
            f"two artifacts have drifted"
        )
        # Every other field too, so a swap of two chunks with the same id shape
        # could not slip through on chunk_id alone.
        for name in CORPUS_FIELDS:
            assert line[name] == getattr(chunk, name), (
                f"{where}corpus line {index} has {name}={line[name]!r}, expected "
                f"{getattr(chunk, name)!r}"
            )

        np.testing.assert_allclose(
            vectors[index],
            np.asarray(vector, dtype=VECTOR_DTYPE),
            err_msg=(
                f"{where}row {index} is not the embedding generated for "
                f"{chunk.chunk_id!r}"
            ),
        )


def assert_search_resolves_by_row_index(corpus_lines, vectors, expected_pairs, rng):
    """A row's own vector, used as the query, returns that row (Req 18.3).

    The read side of the same invariant: `search()` hands back a row index and the
    caller resolves it as `corpus_lines[row_index]`. If the pair were misaligned
    by a row, this returns the wrong chunk while looking perfectly healthy.
    """
    if not expected_pairs:
        assert search([0.0] * DIMENSION, vectors=vectors) == []
        return

    for index in rng.sample(range(len(expected_pairs)), k=min(4, len(expected_pairs))):
        chunk, vector = expected_pairs[index]
        hits = search(vector, top_k=len(expected_pairs), vectors=vectors)

        assert hits, f"query built from row {index} returned no hits"
        row_index, score = hits[0]
        assert row_index == index, (
            f"a query equal to row {index} ranked row {row_index} first"
        )
        assert score == pytest.approx(1.0, abs=1e-5), (
            f"row {index} scored {score} against itself, expected 1.0"
        )
        assert corpus_lines[row_index]["chunk_id"] == chunk.chunk_id, (
            f"row index {row_index} resolves to corpus chunk "
            f"{corpus_lines[row_index]['chunk_id']!r}, expected {chunk.chunk_id!r}"
        )

        # Descending scores, and every index is a real corpus line.
        scores = [pair[1] for pair in hits]
        assert scores == sorted(scores, reverse=True), f"hits are not descending: {scores}"
        for row, _ in hits:
            assert 0 <= row < len(corpus_lines)


def read_raw_lines(path):
    """The corpus file as physical lines, to count them independently of the loader."""
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().split("\n")[:-1]  # writer always ends with "\n"


# --- Property 7: Corpus/Vector Row Alignment ---------------------------------

@pytest.mark.parametrize("seed", range(40))
def test_property_corpus_vector_row_alignment(seed, tmp_path):
    """Random batches with random embedding failures stay row-aligned end to end.

    Each seed builds a fresh `(chunks, vectors)` batch of a different size with a
    different proportion of `None` embeddings at different positions, writes both
    artifacts, loads them back, and checks that line *i* is the chunk whose vector
    the generator put on row *i*.

    **Validates: Requirements 17.3, 17.4, 17.5**
    """
    rng = random.Random(seed)
    chunks, vectors = random_batch(rng)
    corpus_path, vectors_path = paths(tmp_path)

    expected_pairs = [
        (chunk, vector) for chunk, vector in zip(chunks, vectors) if vector is not None
    ]

    written = write_corpus_and_vectors(chunks, vectors, corpus_path, vectors_path)
    assert written == len(expected_pairs), (
        f"write_corpus_and_vectors reported {written} row(s), expected "
        f"{len(expected_pairs)} after dropping {vectors.count(None)} failed embedding(s)"
    )

    # Physical line count, read without the loader: a `text` containing a newline
    # must not have become two lines.
    raw = read_raw_lines(corpus_path)
    assert len(raw) == len(expected_pairs)
    assert all(line.strip() for line in raw), "the writer emitted a blank corpus line"

    corpus_lines, loaded_vectors = load_corpus_and_vectors(corpus_path, vectors_path)
    assert_alignment(expected_pairs, corpus_lines, loaded_vectors)
    assert_search_resolves_by_row_index(corpus_lines, loaded_vectors, expected_pairs, rng)


@pytest.mark.parametrize("seed", range(15))
def test_property_alignment_holds_for_separately_written_artifacts(seed, tmp_path):
    """`select_embedded` then the two single writers gives the same aligned pair.

    `write_corpus_and_vectors()` is the entry point the pipeline uses, but the
    contract is that any caller filtering through `select_embedded()` first gets
    the same guarantee. Checked so the invariant lives in `select_embedded()`
    rather than in one convenience wrapper.

    **Validates: Requirements 17.3, 17.4**
    """
    rng = random.Random(500 + seed)
    chunks, vectors = random_batch(rng)
    corpus_path, vectors_path = paths(tmp_path)

    kept_chunks, kept_vectors = select_embedded(chunks, vectors)
    write_corpus(kept_chunks, corpus_path)
    write_vectors(kept_vectors, vectors_path)

    expected_pairs = [
        (chunk, vector) for chunk, vector in zip(chunks, vectors) if vector is not None
    ]
    corpus_lines, loaded_vectors = load_corpus_and_vectors(corpus_path, vectors_path)
    assert_alignment(expected_pairs, corpus_lines, loaded_vectors)


@pytest.mark.parametrize("seed", range(25))
def test_property_select_embedded_drops_pairs_together(seed):
    """`select_embedded` removes a chunk and its vector as a unit, order intact.

    The pure-function core of the property, checked without the filesystem: what
    survives is exactly the non-`None` positions, in their original relative
    order, with each chunk still holding its own vector.

    **Validates: Requirements 17.3**
    """
    rng = random.Random(900 + seed)
    chunks, vectors = random_batch(rng)

    kept_chunks, kept_vectors = select_embedded(chunks, vectors)

    assert len(kept_chunks) == len(kept_vectors)
    assert None not in kept_vectors

    survivors = [(chunk, vector) for chunk, vector in zip(chunks, vectors) if vector is not None]
    assert [chunk.chunk_id for chunk in kept_chunks] == [c.chunk_id for c, _ in survivors]
    assert kept_vectors == [vector for _, vector in survivors]

    # Order-preserving, and a subsequence of the input rather than a reshuffle.
    original_order = [chunk.chunk_id for chunk in chunks]
    kept_order = [chunk.chunk_id for chunk in kept_chunks]
    assert kept_order == [cid for cid in original_order if cid in set(kept_order)]

    # Nothing was invented and nothing was mutated.
    assert set(kept_order) <= set(original_order)
    assert len(kept_chunks) == len(chunks) - vectors.count(None)


@pytest.mark.parametrize(
    "failure_positions",
    [
        [],              # nothing failed
        [0],             # first row failed — every later row would shift by one
        [7],             # last row failed
        [0, 7],          # both ends
        [1, 2, 3, 4, 5, 6],  # only the ends survive
        list(range(8)),  # everything failed: an empty but valid store
    ],
)
def test_alignment_at_the_failure_position_extremes(failure_positions, tmp_path):
    """Alignment survives failures at the positions most likely to shift rows.

    Random batches cover these eventually; naming them makes the first-row and
    last-row cases non-negotiable, since a first-row drop is what an off-by-one
    filter would get wrong on every subsequent row.

    **Validates: Requirements 17.3, 17.4**
    """
    rng = random.Random(4242)
    chunks = [random_chunk(rng, index) for index in range(8)]
    vectors = [
        None if index in set(failure_positions) else random_vector(rng)
        for index in range(8)
    ]
    corpus_path, vectors_path = paths(tmp_path)

    written = write_corpus_and_vectors(chunks, vectors, corpus_path, vectors_path)
    assert written == 8 - len(failure_positions)

    expected_pairs = [
        (chunk, vector) for chunk, vector in zip(chunks, vectors) if vector is not None
    ]
    corpus_lines, loaded_vectors = load_corpus_and_vectors(corpus_path, vectors_path)
    assert_alignment(expected_pairs, corpus_lines, loaded_vectors)
    assert_search_resolves_by_row_index(corpus_lines, loaded_vectors, expected_pairs, rng)


# --- Req 17.1: no vector in the corpus ---------------------------------------

@pytest.mark.parametrize("seed", range(10))
def test_property_no_corpus_line_contains_a_vector_or_embedding_key(seed, tmp_path):
    """No corpus line carries an embedding, under any key or by any name (Req 17.1).

    Checked on the raw JSON text as well as the parsed dict: the whole reason the
    row-alignment invariant exists is that the vector is *not* in this file, so a
    stray field here would quietly make the array redundant and the invariant
    unenforced.

    **Validates: Requirements 17.1, 17.2**
    """
    rng = random.Random(700 + seed)
    chunks, vectors = random_batch(rng, failure_rate=0.2)
    corpus_path, vectors_path = paths(tmp_path)
    write_corpus_and_vectors(chunks, vectors, corpus_path, vectors_path)

    corpus_lines, _ = load_corpus_and_vectors(corpus_path, vectors_path)
    for index, line in enumerate(corpus_lines):
        assert_line_schema(line, f"corpus line {index}")
        # Field order is pinned too, so the published format is stable across runs.
        assert list(line) == list(CORPUS_FIELDS)

    for index, raw in enumerate(read_raw_lines(corpus_path)):
        assert "vector" not in raw.lower(), f"line {index} mentions a vector: {raw!r}"
        assert "embedding" not in raw.lower(), f"line {index} mentions an embedding: {raw!r}"
        # One JSON object per line, top-level (Req 17.1).
        assert isinstance(json.loads(raw), dict)


# --- Req 17.4, 17.5: a mismatch is fatal and names both counts ----------------

def truncate_vector_rows(vectors_path, keep):
    """Rewrite `vectors.npy` with only its first `keep` rows.

    Simulates the artifact going stale — the corpus was rebuilt and the vector
    file was not, or a partial write left rows behind. The file stays a perfectly
    valid `.npy`, which is the point: nothing but the count reveals the problem.
    """
    with open(vectors_path, "rb") as handle:
        matrix = np.load(handle, allow_pickle=False)
    with open(vectors_path, "wb") as handle:
        np.save(handle, matrix[:keep], allow_pickle=False)


@pytest.mark.parametrize("seed", range(15))
def test_property_truncated_vectors_exit_non_zero_naming_both_counts(seed, tmp_path, capsys):
    """Dropping vector rows is fatal, and the message reports both counts (Req 17.5).

    A random number of rows is removed from an otherwise valid artifact pair. The
    operator's only clue about which file is stale is the two numbers, so a bare
    "misaligned" is not good enough — both are asserted present.

    **Validates: Requirements 17.4, 17.5**
    """
    rng = random.Random(300 + seed)
    chunks, vectors = random_batch(rng, count=rng.randint(4, 20), failure_rate=0.0)
    corpus_path, vectors_path = paths(tmp_path)

    line_count = write_corpus_and_vectors(chunks, vectors, corpus_path, vectors_path)
    assert line_count >= 4

    row_count = rng.randrange(0, line_count)
    truncate_vector_rows(vectors_path, row_count)

    with pytest.raises(SystemExit) as exc:
        load_corpus_and_vectors(corpus_path, vectors_path)

    assert exc.value.code != 0, "a corpus/vector mismatch must exit non-zero"
    stderr = capsys.readouterr().err
    assert "FATAL [store]" in stderr, stderr
    assert f"{line_count} line" in stderr, (
        f"the message must report the corpus line count {line_count}; got: {stderr!r}"
    )
    assert f"{row_count} row" in stderr, (
        f"the message must report the vector row count {row_count}; got: {stderr!r}"
    )


@pytest.mark.parametrize("seed", range(10))
def test_property_truncated_corpus_exits_non_zero_naming_both_counts(seed, tmp_path, capsys):
    """The mismatch is fatal in the other direction too (Req 17.4, 17.5).

    A corpus shorter than the vector array is the same defect seen from the other
    side, and the check has to be symmetric or a stale corpus would load happily
    against a longer array and read every citation off the wrong row.

    **Validates: Requirements 17.4, 17.5**
    """
    rng = random.Random(600 + seed)
    chunks, vectors = random_batch(rng, count=rng.randint(4, 20), failure_rate=0.0)
    corpus_path, vectors_path = paths(tmp_path)

    row_count = write_corpus_and_vectors(chunks, vectors, corpus_path, vectors_path)

    line_count = rng.randrange(0, row_count)
    kept = read_raw_lines(corpus_path)[:line_count]
    with open(corpus_path, "w", encoding="utf-8", newline="\n") as handle:
        for line in kept:
            handle.write(line + "\n")

    with pytest.raises(SystemExit) as exc:
        load_corpus_and_vectors(corpus_path, vectors_path)

    assert exc.value.code != 0
    stderr = capsys.readouterr().err
    assert f"{line_count} line" in stderr, stderr
    assert f"{row_count} row" in stderr, stderr


def test_byte_truncated_vector_file_exits_non_zero(tmp_path, capsys):
    """A vector file cut off mid-payload is fatal, not silently short (Req 17.5).

    Distinct from dropping rows: the `.npy` header still claims the original shape
    while the data is gone, so `numpy` cannot produce an array at all. There are no
    two counts to report here — the array never loaded — so the message has to say
    the file is unusable instead.

    **Validates: Requirements 17.4, 17.5**
    """
    rng = random.Random(31)
    chunks, vectors = random_batch(rng, count=10, failure_rate=0.0)
    corpus_path, vectors_path = paths(tmp_path)
    write_corpus_and_vectors(chunks, vectors, corpus_path, vectors_path)

    with open(vectors_path, "rb") as handle:
        payload = handle.read()
    with open(vectors_path, "wb") as handle:
        handle.write(payload[: len(payload) // 2])

    with pytest.raises(SystemExit) as exc:
        load_corpus_and_vectors(corpus_path, vectors_path)

    assert exc.value.code != 0
    stderr = capsys.readouterr().err
    assert "FATAL [store]" in stderr, stderr
    assert "truncated" in stderr.lower(), stderr


def test_missing_artifact_is_fatal(tmp_path, capsys):
    """Neither file loads alone: a missing artifact exits non-zero (Req 17.4)."""
    rng = random.Random(17)
    chunks, vectors = random_batch(rng, count=5, failure_rate=0.0)
    corpus_path, vectors_path = paths(tmp_path)
    write_corpus_and_vectors(chunks, vectors, corpus_path, vectors_path)

    with pytest.raises(SystemExit) as exc:
        load_corpus_and_vectors(corpus_path, str(tmp_path / "absent.npy"))
    assert exc.value.code != 0
    assert "vectors not found" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        load_corpus_and_vectors(str(tmp_path / "absent.jsonl"), vectors_path)
    assert exc.value.code != 0
    assert "corpus not found" in capsys.readouterr().err


# --- Complementary unit cases ------------------------------------------------

def test_empty_store_round_trips(tmp_path):
    """A run that embedded nothing still writes both artifacts, aligned at zero.

    An empty pair is a legitimate state, and it has to compare equal rather than
    trip the alignment check: `write_vectors([])` keeps the array 2-D so
    `shape[0]` is a row count of 0 and not an error.
    """
    corpus_path, vectors_path = paths(tmp_path, "empty")

    assert write_corpus_and_vectors([], [], corpus_path, vectors_path) == 0

    corpus_lines, vectors = load_corpus_and_vectors(corpus_path, vectors_path)
    assert corpus_lines == []
    assert vectors.ndim == 2 and vectors.shape[0] == 0
    assert search([0.1] * DIMENSION, vectors=vectors) == []


def test_every_chunk_failing_to_embed_yields_an_empty_aligned_store(tmp_path):
    """All-`None` vectors drop every chunk from the corpus too, not just the array."""
    rng = random.Random(23)
    chunks = [random_chunk(rng, index) for index in range(6)]
    corpus_path, vectors_path = paths(tmp_path, "allfailed")

    assert write_corpus_and_vectors(chunks, [None] * 6, corpus_path, vectors_path) == 0

    corpus_lines, vectors = load_corpus_and_vectors(corpus_path, vectors_path)
    assert corpus_lines == []
    assert vectors.shape[0] == 0


def test_select_embedded_rejects_a_length_mismatch():
    """Unequal inputs raise rather than guess: the pairing itself is unknown."""
    rng = random.Random(29)
    chunks = [random_chunk(rng, index) for index in range(3)]

    with pytest.raises(ValueError) as exc:
        select_embedded(chunks, [random_vector(rng), random_vector(rng)])
    message = str(exc.value)
    assert "3" in message and "2" in message, message


def test_write_vectors_refuses_a_none_row(tmp_path):
    """A `None` embedding cannot be written as a row (Req 17.3).

    Writing a zero row instead would keep the counts equal while attaching a real
    citation to a meaningless vector — alignment preserved, meaning lost.
    """
    _, vectors_path = paths(tmp_path, "none")
    rng = random.Random(37)

    with pytest.raises(ValueError) as exc:
        write_vectors([random_vector(rng), None, random_vector(rng)], vectors_path)
    assert "select_embedded" in str(exc.value)


def test_write_vectors_refuses_ragged_rows(tmp_path):
    """Embeddings of differing width cannot form a 2-D array, so this is an error."""
    _, vectors_path = paths(tmp_path, "ragged")

    with pytest.raises(ValueError) as exc:
        write_vectors([[0.1, 0.2, 0.3], [0.4, 0.5]], vectors_path)
    assert "ragged" in str(exc.value)


def test_search_row_index_is_the_corpus_line_index(tmp_path):
    """A hit resolves as `corpus_lines[row_index]`, with no lookup table (Req 18.3)."""
    rng = random.Random(41)
    chunks = [random_chunk(rng, index) for index in range(5)]
    vectors = [random_vector(rng) for _ in chunks]
    corpus_path, vectors_path = paths(tmp_path, "search")
    write_corpus_and_vectors(chunks, vectors, corpus_path, vectors_path)

    corpus_lines, matrix = load_corpus_and_vectors(corpus_path, vectors_path)

    # Loading from disk inside search() must agree with the pre-loaded matrix.
    from_disk = search(vectors[2], top_k=5, corpus_path=corpus_path, vectors_path=vectors_path)
    from_memory = search(vectors[2], top_k=5, vectors=matrix)
    assert [row for row, _ in from_disk] == [row for row, _ in from_memory]

    assert from_disk[0][0] == 2
    assert corpus_lines[2]["chunk_id"] == chunks[2].chunk_id
    assert len(from_disk) == 5

    # top_k caps the result without disturbing the order.
    assert [row for row, _ in search(vectors[2], top_k=2, vectors=matrix)] == [
        row for row, _ in from_memory[:2]
    ]


def test_zero_row_scores_zero_and_still_holds_its_corpus_line(tmp_path):
    """A zero embedding keeps its row and its line; it just never ranks first.

    Dropping it would shift every later row, so the honest handling is to keep it
    aligned and let it score 0.0.
    """
    rng = random.Random(43)
    chunks = [random_chunk(rng, index) for index in range(3)]
    vectors = [random_vector(rng), [0.0] * DIMENSION, random_vector(rng)]
    corpus_path, vectors_path = paths(tmp_path, "zero")
    write_corpus_and_vectors(chunks, vectors, corpus_path, vectors_path)

    corpus_lines, matrix = load_corpus_and_vectors(corpus_path, vectors_path)
    assert len(corpus_lines) == 3 == matrix.shape[0]
    assert corpus_lines[1]["chunk_id"] == chunks[1].chunk_id

    hits = dict(search(vectors[0], top_k=3, vectors=matrix))
    assert hits[1] == pytest.approx(0.0)
    assert hits[0] == pytest.approx(1.0, abs=1e-5)


def test_default_paths_are_never_written_by_this_module_under_test(tmp_path):
    """Guard rail: the store's defaults point into `data/`, so tests must pass paths.

    Asserted rather than assumed, because a test that forgot a path argument would
    overwrite the real corpus and pass while doing it.
    """
    assert store.CORPUS_PATH.startswith("data/")
    assert store.VECTORS_PATH.startswith("data/")
    corpus_path, vectors_path = paths(tmp_path, "guard")
    assert not corpus_path.startswith("data/")
    assert not vectors_path.startswith("data/")
