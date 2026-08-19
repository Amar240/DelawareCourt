"""Exact-match glossary lookup, with cosine-search fallback for everything else.

Semantic retrieval fails on definition questions in this corpus: "what does PFA
mean" embeds against ~50-definition prose chunks (the three glossary pages were
chunked like any other page — see `chunker.py` — so one chunk's embedding is the
average of every definition on it) and scores 0.234 against MISDEMEANOR instead
of the real answer, which sits in `data/glossary.jsonl` under
"PFA ORDER (PROTECTION FROM ABUSE ORDER)". A definition question has exactly one
correct answer or none; averaging embeddings cannot produce that, so this module
answers definition questions by exact lookup against the glossary entries
directly, and only asks `store.search` when there is no glossary entry to answer
from.

Three response modes, one shape (task item 3):

    {"mode": "definition" | "retrieval" | "abstain",
     "text": str,
     "citations": [{"url": str, "title": str, "court": str}],
     "confidence": float | None}

Citations are always read off the matched `GlossaryEntry.source_url` or the
retrieved chunk's own `url` field — nothing here ever asks a model to produce a
URL, so a citation can never point somewhere the corpus doesn't.
"""

from __future__ import annotations

import json
import re
import sys

import numpy as np

from . import embedder, store
from .config import CORPUS_PATH, GLOSSARY_PATH, VECTORS_PATH
from .embedder import EmbeddingError
from .models import GlossaryEntry

# Empirical, from a live test against this corpus (task notes): correct
# retrieval hits scored 0.53-0.56 cosine similarity; the wrong MISDEMEANOR hit
# for "what does PFA mean" scored 0.234. 0.40 sits between the two clusters, so
# a top score below it is treated as "no confident answer" rather than risking
# a wrong legal definition — the same reasoning that makes exact glossary
# lookup, not fuzzy matching, the right tool for task item 2.
SCORE_THRESHOLD = 0.40

DEFAULT_TOP_K = 5

_ABSTAIN_TEXT = (
    "I don't have a confident answer for that in the Delaware Courts self-help "
    "content."
)


# --- Term normalization -------------------------------------------------------

_PUNCT_RE = re.compile(r"[^\w\s]")
_WS_RE = re.compile(r"\s+")
_TRAILING_PAREN_RE = re.compile(r"^(?P<before>.*?)\((?P<inside>[^()]*)\)\s*$")


def normalize_term(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace to single spaces."""
    text = _PUNCT_RE.sub(" ", text.lower())
    return _WS_RE.sub(" ", text).strip()


def _split_parenthetical(term: str) -> tuple[str, str | None]:
    """`"PFA ORDER (PROTECTION FROM ABUSE ORDER)"` -> `("PFA ORDER", "PROTECTION FROM ABUSE ORDER")`.

    Only a *trailing* parenthetical counts as an alias — the glossary's own
    convention (`TERM (ALIAS)`), never one that opens mid-term. A term with no
    parenthetical returns it unchanged and `None`.
    """
    match = _TRAILING_PAREN_RE.match(term.strip())
    if not match:
        return term.strip(), None
    before = match.group("before").strip()
    inside = match.group("inside").strip()
    return before, (inside or None)


def _shared_trailing_word(before: str, inside: str) -> bool:
    """True when `before` and `inside` end in the same word, case-insensitive."""
    before_words = before.split()
    inside_words = inside.split()
    return bool(before_words and inside_words) and (
        before_words[-1].lower() == inside_words[-1].lower()
    )


def _index_keys(term: str) -> set[str]:
    """The full term, the text before any parenthetical, and the text inside it.

    This glossary's parenthetical aliases follow "ACRONYM SUFFIX (EXPANSION
    SUFFIX)" — "PFA ORDER (PROTECTION FROM ABUSE ORDER)" — where both halves
    repeat the same trailing classifier word. When that shared word is
    present, the halves with it stripped are indexed too, which is what makes
    the bare acronym "PFA" and the bare expansion "protection from abuse"
    exact keys rather than substrings of "pfa order" / "...abuse order". Still
    exact-match: these are precomputed keys, not a fuzzy comparison at lookup
    time.
    """
    before, inside = _split_parenthetical(term)
    keys = {normalize_term(term), normalize_term(before)}
    if inside:
        keys.add(normalize_term(inside))
        if _shared_trailing_word(before, inside):
            keys.add(normalize_term(" ".join(before.split()[:-1])))
            keys.add(normalize_term(" ".join(inside.split()[:-1])))
    keys.discard("")
    return keys


# --- Question framing ---------------------------------------------------------

# Order matters: the "a/an" form of "what is" has to be tried before the plain
# form, or "what is a PFA order" would capture "a PFA order" instead of
# "PFA order". A bare term with no wrapper falls through every pattern and is
# returned unchanged.
_QUESTION_PATTERNS = [
    re.compile(r"^what does\s+(?P<term>.+?)\s+mean\??$", re.IGNORECASE),
    re.compile(r"^what is an?\s+(?P<term>.+?)\??$", re.IGNORECASE),
    re.compile(r"^what is\s+(?P<term>.+?)\??$", re.IGNORECASE),
    re.compile(r"^what's\s+(?P<term>.+?)\??$", re.IGNORECASE),
    re.compile(r"^definition of\s+(?P<term>.+?)\??$", re.IGNORECASE),
    re.compile(r"^define\s+(?P<term>.+?)\??$", re.IGNORECASE),
    re.compile(r"^(?P<term>.+?)\s+meaning\??$", re.IGNORECASE),
]


def strip_question_framing(query: str) -> str:
    """Strip a recognized question wrapper, leaving the bare term underneath."""
    text = query.strip()
    for pattern in _QUESTION_PATTERNS:
        match = pattern.match(text)
        if match:
            term = match.group("term").strip()
            if term:
                return term
    return text


# --- Term index ----------------------------------------------------------------

def load_glossary(path: str = GLOSSARY_PATH) -> list[GlossaryEntry]:
    """Read `glossary.jsonl` into `GlossaryEntry` objects, in file order.

    # PROTOTYPE: tolerant reader — a missing file or a bad line degrades to an
    # empty glossary (lookup_term then misses everything and answer() falls
    # back to retrieval) rather than crashing the whole lookup module on
    # import. A production version would want this loud, the way store.py's
    # loaders are.
    """
    entries: list[GlossaryEntry] = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for raw in handle:
                text = raw.strip()
                if not text:
                    continue
                try:
                    record = json.loads(text)
                    entries.append(
                        GlossaryEntry(
                            term=record["term"],
                            definition=record["definition"],
                            court=record["court"],
                            source_url=record["source_url"],
                        )
                    )
                except (json.JSONDecodeError, KeyError, TypeError) as exc:
                    print(
                        f"[lookup] skipping unreadable glossary line in {path!r}: {exc}",
                        file=sys.stderr,
                    )
    except OSError as exc:
        print(f"[lookup] could not read glossary at {path!r}: {exc}", file=sys.stderr)
    return entries


def build_index(entries: list[GlossaryEntry]) -> dict[str, list[GlossaryEntry]]:
    """Normalized term -> every `GlossaryEntry` reachable under that key.

    On collision across courts, every entry is kept: the same term can mean
    something different in the CCP, Family, and JP glossaries, and dropping one
    in favor of another would silently pick a court for the caller.
    """
    index: dict[str, list[GlossaryEntry]] = {}
    for entry in entries:
        for key in _index_keys(entry.term):
            index.setdefault(key, []).append(entry)
    return index


# Process-lifetime cache, keyed by path. # PROTOTYPE: no invalidation — fine for
# a demo process that loads the glossary once; a long-lived server rewriting
# glossary.jsonl mid-run would need a way to bust this.
_index_cache: dict[str, dict[str, list[GlossaryEntry]]] = {}


def term_index(path: str = GLOSSARY_PATH) -> dict[str, list[GlossaryEntry]]:
    """The term index for `path`, built on first use and cached after that."""
    if path not in _index_cache:
        _index_cache[path] = build_index(load_glossary(path))
    return _index_cache[path]


def lookup_term(query: str, path: str = GLOSSARY_PATH) -> list[GlossaryEntry]:
    """Exact-match glossary lookup. Returns `[]` on any miss.

    No fuzzy matching, no edit distance, no substring matching (task item 2): a
    near-miss here hands back a real-looking but wrong legal definition, which
    is worse than admitting there is no answer. "PFAA" and "prothonotry" — one
    letter off from real terms — both miss on purpose.
    """
    term = strip_question_framing(query)
    key = normalize_term(term)
    if not key:
        return []
    return list(term_index(path).get(key, []))


# --- Response shapes -----------------------------------------------------------

def _citation(url: str, title: str, court: str) -> dict:
    return {"url": url, "title": title, "court": court}


def _definition_text(entries: list[GlossaryEntry]) -> str:
    """One paragraph per entry. Multi-court hits are prefixed by court so the
    caller can tell CCP's definition from Family's without reading citations."""
    if len(entries) == 1:
        return entries[0].definition
    return "\n\n".join(f"[{entry.court}] {entry.definition}" for entry in entries)


def _definition_response(entries: list[GlossaryEntry]) -> dict:
    return {
        "mode": "definition",
        "text": _definition_text(entries),
        "citations": [
            _citation(entry.source_url, entry.term, entry.court) for entry in entries
        ],
        "confidence": None,
    }


def _abstain_response() -> dict:
    return {"mode": "abstain", "text": _ABSTAIN_TEXT, "citations": [], "confidence": None}


def _retrieval_response(chunk: dict, score: float) -> dict:
    return {
        "mode": "retrieval",
        "text": chunk["text"],
        "citations": [_citation(chunk["url"], chunk["title"], chunk["court"])],
        "confidence": score,
    }


# --- Routing ---------------------------------------------------------------

def answer(
    query: str,
    top_k: int = DEFAULT_TOP_K,
    threshold: float = SCORE_THRESHOLD,
    glossary_path: str = GLOSSARY_PATH,
    corpus_path: str = CORPUS_PATH,
    vectors_path: str = VECTORS_PATH,
    model_id: str | None = None,
) -> dict:
    """Route a question to an exact glossary definition, or semantic retrieval.

    `lookup_term` runs first (task item 3): an exact glossary hit is
    definitionally correct, so it always wins over a similarity search that
    can only ever be an approximation. Only a glossary miss reaches
    `store.search`, via `embedder.embed_one_with_backoff`.

    Abstention (mode="abstain") is a normal return value, not an error — the
    caller always gets the same three-key shape back, whichever mode fired.

    `model_id` defaults to `embedder.discover_model()`'s result; passing one in
    (as the CLI and tests do) skips that Bedrock control-plane call.
    """
    entries = lookup_term(query, path=glossary_path)
    if entries:
        return _definition_response(entries)

    if model_id is None:
        model_id = embedder.discover_model()

    try:
        query_vector = embedder.embed_one_with_backoff(query, model_id)
    except EmbeddingError as exc:
        # PROTOTYPE: a query that fails to embed abstains rather than raising,
        # so a live demo degrades to "no answer" instead of a stack trace on a
        # transient Bedrock error. Logged so the failure is not silent.
        print(f"[lookup] query embedding failed: {exc}", file=sys.stderr)
        return _abstain_response()

    # Defensive guard (task item 4): a zero-norm query has no direction, so
    # cosine similarity against it is undefined — there is nothing to rank.
    # Checked here, before the vector ever reaches store.search, rather than
    # relying on that function's own zero-norm handling.
    query_norm = float(np.linalg.norm(np.asarray(query_vector, dtype=store.VECTOR_DTYPE)))
    if query_norm == 0.0:
        return _abstain_response()

    corpus_lines, vectors = store.load_corpus_and_vectors(corpus_path, vectors_path)
    hits = store.search(query_vector, top_k=top_k, vectors=vectors)
    if not hits:
        return _abstain_response()

    row_index, score = hits[0]
    if score < threshold:
        return _abstain_response()

    return _retrieval_response(corpus_lines[row_index], score)


def retrieve(
    query: str,
    top_k: int = DEFAULT_TOP_K,
    corpus_path: str = CORPUS_PATH,
    vectors_path: str = VECTORS_PATH,
    model_id: str | None = None,
) -> list[dict]:
    """The top `top_k` corpus chunks for `query`, each with its cosine `score`.

    `answer()` returns the single best chunk, which is the right shape for
    "answer this question" and the wrong shape for "decide whether the corpus
    supports this claim at all". F1's practical and ADA rules need the latter:
    they have to see whether several retrieved records agree, whether they
    describe different courthouses, and whether any of them actually contains
    the requested topic rather than merely scoring near it.

    Deliberately NOT threshold-filtered. The caller decides what counts as
    support — `guardrails.practical` requires a record to contain topic
    evidence, which is a stricter and more honest test than a similarity floor,
    and applying the floor here first would discard records before that test
    could run.

    Returns `[]` on any failure — a missing model, an embedding error, a
    zero-norm query, an unreadable corpus. Same posture as `answer()`: a
    retrieval problem degrades to "nothing found", never to an exception on a
    live request.
    """
    if model_id is None:
        try:
            model_id = embedder.discover_model()
        except Exception as exc:  # noqa: BLE001 - degrade, do not raise
            print(f"[lookup] model discovery failed: {exc}", file=sys.stderr)
            return []

    try:
        query_vector = embedder.embed_one_with_backoff(query, model_id)
    except EmbeddingError as exc:
        print(f"[lookup] query embedding failed: {exc}", file=sys.stderr)
        return []

    query_norm = float(np.linalg.norm(np.asarray(query_vector, dtype=store.VECTOR_DTYPE)))
    if query_norm == 0.0:
        return []

    try:
        corpus_lines, vectors = store.load_corpus_and_vectors(corpus_path, vectors_path)
    except SystemExit as exc:
        # `load_corpus_and_vectors` treats a row misalignment as fatal, which is
        # right for `python -m ingest` and wrong inside a request. Caught here
        # rather than left to `guardrails.pipeline`, so a practical-topic query
        # degrades to an abstention like any other unsupported one instead of
        # surfacing as a service outage.
        print(f"[lookup] corpus unusable: {exc}", file=sys.stderr)
        return []

    return [
        {**corpus_lines[row_index], "score": float(score)}
        for row_index, score in store.search(query_vector, top_k=top_k, vectors=vectors)
    ]


# --- CLI -----------------------------------------------------------------------

def _format_citation(citation: dict) -> str:
    label = f" ({citation['title']})" if citation.get("title") else ""
    court = f" [{citation['court']}]" if citation.get("court") else ""
    return f"{citation['url']}{label}{court}"


def main(argv: list[str] | None = None) -> int:
    """`python -m ingest.lookup "your question"` — print mode, answer, citations.

    One process, one query, human-readable output: this is the command run live
    in the demo (task item 6).
    """
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print('usage: python -m ingest.lookup "your question"', file=sys.stderr)
        return 2

    query = " ".join(args)
    result = answer(query)

    print(f"mode: {result['mode']}")
    print(f"answer: {result['text']}")
    if result["citations"]:
        print("citations:")
        for citation in result["citations"]:
            print(f"  - {_format_citation(citation)}")
    else:
        print("citations: none")
    if result["confidence"] is not None:
        print(f"confidence: {result['confidence']:.3f}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
