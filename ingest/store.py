"""Persistence: write the row-aligned corpus.jsonl and vectors.npy plus glossary.jsonl, and enforce row alignment on load.

Two artifacts, one ordering. `corpus.jsonl` holds one JSON object per line with
the 15 `Chunk` fields and no vector (Req 17.1, 17.2); `vectors.npy` holds a 2-D
`float32` array where row *i* is the embedding of the chunk on line *i* of the
corpus (Req 17.3). The row index is the only join key — there is no id column in
the array, which is why the two files have to be produced from a single filtered
sequence rather than written independently.

That is what `select_embedded()` and `write_corpus_and_vectors()` are for: a
chunk whose embedding came back `None` (Bedrock failed for it after all retries)
is dropped from *both* files together, so the pair can never drift by one row.
Callers that write the two files separately are trusted to have filtered first.

`search()` is the read side of the same invariant (Req 18): it normalizes the
matrix rows and the query, takes the dot product, and returns row indices that
the caller looks up directly in `corpus.jsonl`. There is no index structure to
build or keep in sync — the array *is* the index.

Chunks derived from soft-404 pages never reach this layer (Req 17.6): the
fetcher marks those results `soft_404` and the extractor skips any result whose
status is not `ok`, so no `PageRecord` — and therefore no `Chunk` — exists for
them by the time anything here runs.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import fields as dataclass_fields
from typing import NoReturn

import numpy as np

from .config import CORPUS_PATH, GLOSSARY_PATH, SCRAPED_BY, VECTORS_PATH
from .models import Chunk, GlossaryEntry

# The corpus line schema, in order (Req 17.2). Written out literally rather than
# derived from the dataclass so the file format is pinned by this module: a field
# added to `Chunk` for internal bookkeeping must not silently change the
# published artifact. The import-time check below catches genuine drift.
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

# Vectors are stored at single precision (Req 17.3): the embedding model's own
# precision does not justify doubling the index size on disk.
VECTOR_DTYPE = np.float32

_CHUNK_FIELD_NAMES = tuple(f.name for f in dataclass_fields(Chunk))
if _CHUNK_FIELD_NAMES != CORPUS_FIELDS:
    # Loud at import rather than a corpus that quietly lost, gained, or reordered
    # a column. Order is compared, not just membership: `chunk_to_dict()` builds
    # each line in CORPUS_FIELDS order, so a divergence would silently change the
    # published column order of every future corpus.
    raise RuntimeError(
        "Chunk fields {chunk} do not match the corpus schema {corpus}; "
        "update CORPUS_FIELDS in ingest/store.py deliberately.".format(
            chunk=_CHUNK_FIELD_NAMES, corpus=CORPUS_FIELDS
        )
    )


# --- Shared helpers ----------------------------------------------------------

def _fatal(message: str) -> NoReturn:
    """Print a descriptive message to stderr and exit non-zero (Req 17.5).

    This module's fatal cases all mean the published artifacts cannot be trusted
    as a pair: a corpus line count that disagrees with the vector row count, a
    missing or unreadable artifact, a vector file that is not a 2-D array. None
    of those are recoverable by continuing — every citation the retriever would
    produce from a misaligned pair points at the wrong text.
    """
    print(f"FATAL [store]: {message}", file=sys.stderr)
    raise SystemExit(1)


def _ensure_parent_dir(path: str) -> None:
    """Create the output file's directory if it does not exist yet."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def chunk_to_dict(chunk: Chunk) -> dict:
    """One corpus line as a dict: exactly `CORPUS_FIELDS`, no vector (Req 17.1)."""
    return {name: getattr(chunk, name) for name in CORPUS_FIELDS}


def select_embedded(
    chunks: list[Chunk],
    vectors: list,
) -> tuple[list[Chunk], list]:
    """Keep only the `(chunk, vector)` pairs that actually have an embedding.

    `embed_all()` returns one entry per input chunk with `None` where a chunk
    never embedded. Dropping those from both sides here — once, before either
    file is written — is what makes the row-alignment invariant structural
    instead of something each caller has to remember.

    Raises ValueError when the two inputs are not the same length, because at
    that point the pairing itself is unknown and guessing would write a corpus
    whose citations point at the wrong text.
    """
    if len(chunks) != len(vectors):
        raise ValueError(
            "chunk/vector count mismatch: {chunks} chunks, {vectors} vectors".format(
                chunks=len(chunks), vectors=len(vectors)
            )
        )

    kept_chunks: list = []
    kept_vectors: list = []
    for chunk, vector in zip(chunks, vectors):
        if vector is None:
            continue
        kept_chunks.append(chunk)
        kept_vectors.append(vector)
    return kept_chunks, kept_vectors


def _is_row(vector) -> bool:
    """True when `vector` looks like one embedding rather than a bare number.

    A flat `list[float]` passed where a list of embeddings belongs is the easy
    mistake to make, and `numpy` would happily turn it into a 1-D array.
    """
    return not isinstance(vector, (str, bytes)) and hasattr(vector, "__len__")


def _as_matrix(vectors: list) -> "np.ndarray":
    """Validate `vectors` and return it as a 2-D float32 array.

    Built before anything touches the filesystem so a ragged or `None`-bearing
    batch fails with a readable message instead of leaving a written corpus
    beside a missing vector file.
    """
    if not vectors:
        # No rows, but still 2-D: `shape[0] == 0` keeps the load-time alignment
        # check (Req 17.4) comparing like with like on an empty run.
        return np.zeros((0, 0), dtype=VECTOR_DTYPE)

    missing = [i for i, vector in enumerate(vectors) if vector is None]
    if missing:
        raise ValueError(
            "vectors contains None at row(s) {rows}; filter with "
            "select_embedded() so the chunk is dropped from the corpus too".format(
                rows=missing[:10]
            )
        )

    scalars = [i for i, vector in enumerate(vectors) if not _is_row(vector)]
    if scalars:
        raise ValueError(
            "vectors must be a sequence of embeddings, one row per chunk; "
            "row(s) {rows} are not sequences".format(rows=scalars[:10])
        )

    widths = {len(vector) for vector in vectors}
    if len(widths) > 1:
        raise ValueError(
            "vectors are ragged: found row lengths {widths}; every embedding "
            "must have the same dimension".format(widths=sorted(widths))
        )

    matrix = np.asarray(vectors, dtype=VECTOR_DTYPE)
    if matrix.ndim != 2:
        raise ValueError(
            "vectors must be a 2-D sequence of embeddings, got {ndim} "
            "dimension(s) with shape {shape}".format(
                ndim=matrix.ndim, shape=matrix.shape
            )
        )
    return matrix


def _save_matrix(matrix: "np.ndarray", path: str) -> None:
    """`numpy.save` through an open handle so `path` is used verbatim.

    Passing a filename to `numpy.save` appends `.npy` when it is missing, which
    would put the array somewhere the loader is not looking whenever a caller
    (or a test) passes a path of its own.
    """
    with open(path, "wb") as handle:
        np.save(handle, matrix, allow_pickle=False)


# --- corpus.jsonl (Req 17.1, 17.2, 17.6) -------------------------------------

def write_corpus(chunks: list[Chunk], path: str = CORPUS_PATH) -> None:
    """Write chunk metadata to `corpus.jsonl`, one JSON object per line.

    No vector field: embeddings live only in `vectors.npy`, joined by row index.
    Line *i* of this file is row *i* of that array, so the caller must pass the
    same filtered sequence to both writers — `write_corpus_and_vectors()` does
    that for you.

    An empty `chunks` list produces an empty file rather than no file, so
    downstream consumers always find the artifact.
    """
    _ensure_parent_dir(path)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        for chunk in chunks:
            # json.dumps escapes any newline inside `text`, so one chunk stays
            # one physical line. ensure_ascii=False keeps accented names and
            # curly quotes readable to whoever opens the file by hand.
            handle.write(
                json.dumps(chunk_to_dict(chunk), ensure_ascii=False) + "\n"
            )


# --- vectors.npy (Req 17.3) --------------------------------------------------

def write_vectors(vectors: list, path: str = VECTORS_PATH) -> None:
    """Save `vectors` as a 2-D float32 array; row *i* ↔ corpus line *i*.

    Written with `numpy.save`, so the file carries its own shape and dtype and
    needs no sidecar metadata. Rejects a `None` entry outright: a failed
    embedding has to be removed from the corpus as well (see `select_embedded`),
    and silently writing a zero row here would attach a real citation to a
    meaningless vector.
    """
    matrix = _as_matrix(vectors)
    _ensure_parent_dir(path)
    _save_matrix(matrix, path)


def write_corpus_and_vectors(
    chunks: list[Chunk],
    vectors: list,
    corpus_path: str = CORPUS_PATH,
    vectors_path: str = VECTORS_PATH,
) -> int:
    """Write both artifacts from one filtered sequence and return the row count.

    The single entry point the pipeline should use. Chunks whose embedding is
    `None` are dropped from both files together (Req 17.3), and the vector
    matrix is validated before either file is opened so a bad batch cannot leave
    the two artifacts half-written and out of alignment.
    """
    kept_chunks, kept_vectors = select_embedded(chunks, vectors)
    matrix = _as_matrix(kept_vectors)

    write_corpus(kept_chunks, corpus_path)

    _ensure_parent_dir(vectors_path)
    _save_matrix(matrix, vectors_path)

    return len(kept_chunks)


# --- glossary.jsonl (Req 11.3, contract §5) ----------------------------------

# The glossary line schema, in order. `term`, `definition`, `court`, and
# `source_url` come off the `GlossaryEntry`; `scraped_by` is not a field on the
# dataclass and is stamped here from config so every published line carries the
# operator name the contract asks for.
GLOSSARY_ENTRY_FIELDS = ("term", "definition", "court", "source_url")
GLOSSARY_FIELDS = GLOSSARY_ENTRY_FIELDS + ("scraped_by",)

_GLOSSARY_ENTRY_FIELD_NAMES = tuple(f.name for f in dataclass_fields(GlossaryEntry))
if set(GLOSSARY_ENTRY_FIELDS) != set(_GLOSSARY_ENTRY_FIELD_NAMES):
    # Same reasoning as the corpus check: the published file format is pinned
    # here, so a field added to `GlossaryEntry` has to be adopted deliberately.
    raise RuntimeError(
        "GlossaryEntry fields {entry} do not match the glossary schema {schema}; "
        "update GLOSSARY_ENTRY_FIELDS in ingest/store.py deliberately.".format(
            entry=_GLOSSARY_ENTRY_FIELD_NAMES, schema=GLOSSARY_ENTRY_FIELDS
        )
    )


def glossary_entry_to_dict(entry: GlossaryEntry, scraped_by: str = SCRAPED_BY) -> dict:
    """One glossary line as a dict: the four entry fields plus `scraped_by`."""
    line = {name: getattr(entry, name) for name in GLOSSARY_ENTRY_FIELDS}
    line["scraped_by"] = scraped_by
    return line


def write_glossary(
    entries: list[GlossaryEntry],
    path: str = GLOSSARY_PATH,
    scraped_by: str = SCRAPED_BY,
) -> int:
    """Write glossary term/definition pairs to `glossary.jsonl` and return the count.

    One JSON object per line with `term`, `definition`, `court`, `source_url`,
    and `scraped_by` (Req 11.3, contract §5). Entries are written in the order
    the parser produced them, so re-running over the same cache yields a
    byte-identical file.

    An empty `entries` list still creates the file, with zero lines: a missing
    artifact looks like a pipeline that never ran, while an empty one correctly
    says the run found no pairs — which happens legitimately when all three
    glossary pages soft-404. Downstream consumers can therefore always open it.

    Note this is a standalone artifact, not part of the corpus/vector pair —
    nothing here is row-aligned to anything. Glossary pages also travel the
    normal chunking path (Req 11.4), so their text appears in `corpus.jsonl`
    independently of this file.
    """
    _ensure_parent_dir(path)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        for entry in entries:
            # ensure_ascii=False keeps accented terms and curly quotes legible
            # to anyone opening the file by hand; json.dumps still escapes any
            # newline inside a definition so one entry stays one physical line.
            handle.write(
                json.dumps(
                    glossary_entry_to_dict(entry, scraped_by), ensure_ascii=False
                )
                + "\n"
            )
    return len(entries)

# --- Loading and the row-alignment assertion (Req 17.4, 17.5) ----------------

def _load_corpus_lines(path: str = CORPUS_PATH) -> list[dict]:
    """Read `corpus.jsonl` into a list of dicts, one per line, order preserved.

    Order is the whole point: the returned list index *is* the join key into the
    vector array, so nothing here filters, sorts, or skips. A line that cannot
    be parsed is fatal rather than dropped — dropping one would silently shift
    every later chunk onto the wrong vector, which is exactly the failure the
    alignment check exists to catch.
    """
    if not os.path.isfile(path):
        _fatal(
            f"corpus not found at {path!r}. Run the pipeline to produce it "
            f"before loading the knowledge base."
        )

    lines: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for number, raw in enumerate(handle, start=1):
                text = raw.strip()
                if not text:
                    # The writer never emits a blank line, so one here means the
                    # file was edited or truncated by something else. Skipping it
                    # would renumber every following chunk.
                    _fatal(
                        f"corpus at {path!r} has a blank line at line {number}; "
                        f"every line must hold exactly one JSON object, because "
                        f"the line number is the vector row index."
                    )
                try:
                    record = json.loads(text)
                except json.JSONDecodeError as exc:
                    _fatal(
                        f"corpus at {path!r} is not valid JSONL: line {number} "
                        f"could not be parsed ({exc})."
                    )
                if not isinstance(record, dict):
                    _fatal(
                        f"corpus at {path!r} line {number} is a "
                        f"{type(record).__name__}, not a JSON object; each line "
                        f"must be one chunk object."
                    )
                lines.append(record)
    except OSError as exc:
        _fatal(f"corpus at {path!r} could not be read: {exc}")

    return lines


def _load_vectors(path: str = VECTORS_PATH) -> "np.ndarray":
    """Load `vectors.npy` as a 2-D float32 array, row *i* ↔ corpus line *i*.

    Read through an open handle to mirror `_save_matrix`, so `path` is used
    verbatim instead of gaining an implicit `.npy`. `allow_pickle=False` keeps a
    tampered artifact from executing code at load time; it also means an object
    array fails here, which is the correct outcome for a file that is supposed to
    hold plain floats.
    """
    if not os.path.isfile(path):
        _fatal(
            f"vectors not found at {path!r}. Run the pipeline to produce them "
            f"before loading the knowledge base."
        )

    try:
        with open(path, "rb") as handle:
            matrix = np.load(handle, allow_pickle=False)
    except OSError as exc:
        _fatal(f"vectors at {path!r} could not be read: {exc}")
    except ValueError as exc:
        # numpy raises ValueError for a truncated or non-.npy payload, and for a
        # pickled array while allow_pickle is off.
        _fatal(
            f"vectors at {path!r} could not be loaded as a numpy array: {exc}. "
            f"The file is truncated or was not written by write_vectors()."
        )

    if matrix.ndim != 2:
        # shape[0] would still return a number for a 1-D array, and it would be
        # the embedding dimension rather than a row count — a mismatch message
        # built from it would be nonsense.
        _fatal(
            f"vectors at {path!r} must be a 2-D array of embeddings, got "
            f"{matrix.ndim} dimension(s) with shape {matrix.shape}."
        )

    # No-op when the file already holds float32, which is what write_vectors
    # produces; a float64 artifact is still usable and is narrowed here so
    # downstream arithmetic sees one dtype.
    return np.asarray(matrix, dtype=VECTOR_DTYPE)


def load_corpus_and_vectors(
    corpus_path: str = CORPUS_PATH,
    vectors_path: str = VECTORS_PATH,
) -> tuple[list[dict], "np.ndarray"]:
    """Load both artifacts together and enforce row alignment (Req 17.4).

    Returns `(corpus_lines, vectors)` where `corpus_lines[i]` is the chunk whose
    embedding is `vectors[i]`. Every reader should come through here rather than
    opening either file alone: the pair is only meaningful when the counts agree,
    and this is the one place that is checked.

    On mismatch the run ends with a message naming both counts (Req 17.5) — the
    numbers are what tell an operator whether the corpus or the vector file is
    the stale one, so a bare "misaligned" would send them digging for it.
    """
    corpus_lines = _load_corpus_lines(corpus_path)
    vectors = _load_vectors(vectors_path)

    line_count = len(corpus_lines)
    row_count = int(vectors.shape[0])
    if line_count != row_count:
        _fatal(
            f"corpus/vector row mismatch: {corpus_path!r} has {line_count} "
            f"line(s) but {vectors_path!r} has {row_count} row(s). The two "
            f"artifacts are joined by row index, so a differing count means one "
            f"of them is stale or truncated; re-run the pipeline to rebuild both."
        )

    return corpus_lines, vectors


# --- Cosine similarity search (Req 18.1, 18.2, 18.3) -------------------------

def _l2_normalize_rows(matrix: "np.ndarray") -> "np.ndarray":
    """Return `matrix` with every row scaled to unit length.

    Once rows and query are both unit length, cosine similarity *is* the dot
    product, so the whole search reduces to one matrix-vector multiply (Req 18.2).

    A zero row would divide by zero, so its divisor is replaced with 1.0 and the
    row stays zero — it then scores 0.0 against every query and sorts below any
    row with real content, which is the honest answer for a vector that carries
    no direction. `write_vectors()` refuses `None` embeddings, so a zero row here
    means the embedding model returned one, not that a chunk lost its vector.
    """
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return matrix / np.where(norms == 0.0, np.asarray(1.0, dtype=norms.dtype), norms)


def search(
    query_vector: list,
    top_k: int = 5,
    vectors: "np.ndarray | None" = None,
    corpus_path: str = CORPUS_PATH,
    vectors_path: str = VECTORS_PATH,
) -> list:
    """Return the `top_k` closest rows as `(row_index, cosine_score)`, best first.

    `row_index` is the line index into `corpus.jsonl` — the array has no id
    column, so the position *is* the join key (Req 18.3). Resolving a hit is
    therefore `corpus_lines[row_index]`, with no lookup table in between.

    The design signature is `search(query_vector, top_k=5)`, and called that way
    this loads the store from disk on every call. The extra keyword arguments
    exist so that is not the only option:

    - `vectors` accepts an already-loaded matrix, which is how a service that
      answers many queries should use this — load once via
      `load_corpus_and_vectors()` (you need the corpus lines anyway to resolve
      hits) and pass the array back in. Normalization is redone per call, which
      is cheap next to the load, and it keeps a pre-normalized matrix passing
      through unchanged so callers cannot get it subtly wrong.
    - `corpus_path` / `vectors_path` point at a store other than the default.

    When `vectors` is not supplied the load goes through
    `load_corpus_and_vectors()`, not `_load_vectors()` alone: a row index is only
    meaningful against a corpus of the same length, so the alignment check
    (Req 17.4) has to run before any index is handed out. That is why
    `corpus_path` is a parameter of a function that returns no metadata.

    Returns fewer than `top_k` pairs when the store holds fewer rows, and an
    empty list when the store is empty. Ties are broken by ascending row index so
    repeated queries return the same order.

    Raises ValueError when `top_k` is below 1, when `query_vector` is not a flat
    sequence of finite numbers, or when its length differs from the matrix width
    — all caller errors, and all silent corruption of the ranking if waved
    through, unlike the artifact problems `_fatal` handles.

    A query whose norm is zero gets an empty list: cosine similarity is undefined
    for it, and no row is genuinely nearer than another, so there is nothing to
    rank. Callers see "no matches" rather than five arbitrary rows scored 0.0.
    """
    if top_k < 1:
        raise ValueError(f"top_k must be at least 1, got {top_k}")

    query = np.asarray(query_vector, dtype=VECTOR_DTYPE)
    if query.ndim != 1:
        raise ValueError(
            "query_vector must be a flat sequence of floats (one embedding), got "
            "{ndim} dimension(s) with shape {shape}".format(
                ndim=query.ndim, shape=query.shape
            )
        )
    if not np.all(np.isfinite(query)):
        # NaN compares false against everything, so a single one would scramble
        # the sort silently instead of ranking anything.
        raise ValueError(
            "query_vector contains NaN or infinity; cosine scores would be "
            "meaningless and the ranking undefined"
        )

    matrix = (
        load_corpus_and_vectors(corpus_path, vectors_path)[1]
        if vectors is None
        else np.asarray(vectors, dtype=VECTOR_DTYPE)
    )

    if matrix.shape[0] == 0:
        # An empty store is a legitimate state (a run that embedded nothing), and
        # the dimension check below would be meaningless: `_as_matrix()` gives an
        # empty matrix shape (0, 0), so every query would look mismatched.
        return []

    if matrix.ndim != 2:
        # Only reachable via a caller-supplied `vectors`; the loader already
        # rejects a non-2-D artifact.
        raise ValueError(
            "vectors must be a 2-D array of embeddings, got {ndim} "
            "dimension(s) with shape {shape}".format(
                ndim=matrix.ndim, shape=matrix.shape
            )
        )

    dimension = int(matrix.shape[1])
    if query.shape[0] != dimension:
        # Name the file only when this call loaded it; with a caller-supplied
        # matrix the path is just the unused default and would misdirect.
        store_description = (
            "the supplied matrix" if vectors is not None else repr(vectors_path)
        )
        raise ValueError(
            "query_vector has {got} dimension(s) but the vector store holds "
            "{expected}; the query must come from the same embedding model that "
            "built {store}".format(
                got=int(query.shape[0]), expected=dimension, store=store_description
            )
        )

    query_norm = float(np.linalg.norm(query))
    if query_norm == 0.0:
        return []

    scores = _l2_normalize_rows(matrix) @ (query / query_norm)

    # Negate and sort ascending for a descending ranking; `stable` leaves equal
    # scores in ascending row order, so the result is reproducible rather than
    # dependent on numpy's partitioning. A full sort over a corpus this size is
    # not worth optimizing away.
    order = np.argsort(-scores, kind="stable")[:top_k]

    # float32 arithmetic can land a hair outside [-1, 1] on a self-match; clip so
    # a caller filtering on a score threshold never sees an impossible 1.0000001.
    return [
        (int(row), float(np.clip(scores[row], -1.0, 1.0)))
        for row in order
    ]
