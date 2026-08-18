"""Extractive response shortening: keep 2-6 real sentences, never generate new text.

Spec section 19: responses should normally be approximately 2-6 short
sentences, and must not reproduce entire webpages or dump large amounts of
retrieved context. Retrieval mode currently returns a raw corpus chunk
verbatim, which is how a question about a phone number came back with an
entire ADA page attached.

**This module is extractive, and that is an architectural guarantee rather
than an implementation detail.** This system makes zero generative-LLM calls
anywhere — the only ML component in the whole pipeline is the Bedrock
*embedding* model used to rank which existing chunk is most relevant
(`ingest/embedder.py`). Every word a user ever sees is either a fixed string
written by a human in `config.py` or text copied verbatim out of
`data/corpus.jsonl` / `data/glossary.jsonl`. Nothing paraphrases, and nothing
here breaks that: this selects whole sentences that already exist in the
retrieved chunk and re-emits them unchanged, in the order they appeared on
the page. See NOTES.md.

Two things are deliberately never shortened:

- **Tables.** A fee schedule *is* the answer to a cost question. Detection
  mirrors `ingest/chunker.py::_is_table_line` exactly (a line starting with
  `|` and carrying at least two pipes), the same rule
  `frontend/src/lib/text.ts::isTableLine` copies for the same reason: three
  layers that all decide what a table is must never disagree about it.
- **Anything already short, or anything selection can't handle coherently.**
  Below `MIN_SENTENCES_FOR_SUMMARY` the original text is returned untouched,
  and a selection that comes back empty or degenerate falls back to the full
  original rather than emitting a fragment. A truncated half-sentence about a
  filing deadline is worse than a long but complete one.
"""

from __future__ import annotations

import re

# Mirrors ingest/chunker.py::_TABLE_LINE_MIN_PIPES. Same rule, same reason.
_TABLE_LINE_MIN_PIPES = 2

# Below this many sentences there is nothing to select from — the chunk is
# already at or under the target length, so it is returned unchanged.
MIN_SENTENCES_FOR_SUMMARY = 3

# Spec section 19's "approximately 2-6 short sentences".
DEFAULT_MIN_SENTENCES = 2
DEFAULT_MAX_SENTENCES = 6

# PROTOTYPE: sentence splitting by terminator followed by whitespace and a
# capital/digit. Good enough for this corpus's prose; it will mis-split on
# "Del. C." style citations and on abbreviations generally. The cost of a
# mis-split here is a slightly odd sentence boundary in an extract, never a
# wrong fact, since the text itself is never altered.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")

# Words too common to signal relevance. Deliberately small — this is a
# stoplist for scoring, not linguistics.
_STOPWORDS = frozenset(
    """
    a an and are as at be been but by can could did do does for from get
    had has have how i if in into is it its me my of on or our so than that
    the their them then there these they this to was we were what when where
    which who will with would you your
    """.split()
)


def is_table_line(line: str) -> bool:
    """True when `line` looks like a rendered table row (chunker's rule)."""
    stripped = line.strip()
    return stripped.startswith("|") and stripped.count("|") >= _TABLE_LINE_MIN_PIPES


def contains_table(text: str) -> bool:
    """True when any line of `text` is a table row.

    Any table at all disables shortening for the whole chunk. Extracting
    prose sentences out of a chunk while dropping the fee table beneath them
    would strand the numbers that were the actual answer.
    """
    return any(is_table_line(line) for line in (text or "").split("\n"))


def split_sentences(text: str) -> list[str]:
    """Split `text` into sentences, preserving each one exactly as written."""
    if not text or not text.strip():
        return []
    # Split per line first so the corpus's own line structure (list items,
    # headings) survives as sentence boundaries rather than being glued
    # together into one run-on.
    sentences: list[str] = []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        sentences.extend(part.strip() for part in _SENTENCE_SPLIT_RE.split(line) if part.strip())
    return sentences


def _score(sentence: str, query_terms: set) -> int:
    """How many distinct query terms appear in `sentence`."""
    words = {w for w in re.findall(r"[a-z0-9']+", sentence.lower()) if w not in _STOPWORDS}
    return len(words & query_terms)


def select_relevant_sentences(
    query: str,
    text: str,
    min_n: int = DEFAULT_MIN_SENTENCES,
    max_n: int = DEFAULT_MAX_SENTENCES,
) -> list[str]:
    """Pick the `max_n` sentences most relevant to `query`, in document order.

    Relevance is distinct-query-term overlap. Ties, and the all-zero case
    where nothing overlaps, fall back to document order — which for a corpus
    chunk means the opening sentences, normally the ones that say what the
    page is about.

    The returned list is always restored to the order the sentences appear in
    the source, never relevance order: reading three sentences out of their
    original sequence is how an extract starts implying a procedure runs in an
    order the page never described.
    """
    sentences = split_sentences(text)
    if not sentences:
        return []

    query_terms = {
        w for w in re.findall(r"[a-z0-9']+", (query or "").lower()) if w not in _STOPWORDS
    }

    scored = [(_score(s, query_terms), -i, i, s) for i, s in enumerate(sentences)]
    # Sort by score desc, then by original position asc (via the negated index
    # as the secondary key) so ties keep document order rather than becoming
    # arbitrary.
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

    keep = scored[: max(min_n, min(max_n, len(sentences)))]
    keep.sort(key=lambda item: item[2])  # back into document order
    return [item[3] for item in keep]


def summarize_for_display(
    query: str,
    text: str,
    min_n: int = DEFAULT_MIN_SENTENCES,
    max_n: int = DEFAULT_MAX_SENTENCES,
) -> str:
    """Shorten a retrieved chunk to roughly 2-6 sentences, or return it unchanged.

    Returns the original text untouched when:

    - it contains a table (the table is usually the answer),
    - it has fewer than `MIN_SENTENCES_FOR_SUMMARY` sentences (already short),
    - or selection produced nothing usable.

    Never returns text that was not already present in `text`.
    """
    if not text or not text.strip():
        return text

    if contains_table(text):
        return text

    sentences = split_sentences(text)
    if len(sentences) < MIN_SENTENCES_FOR_SUMMARY:
        return text

    selected = select_relevant_sentences(query, text, min_n=min_n, max_n=max_n)
    if not selected:
        return text

    # Joined with newlines, not spaces. `split_sentences()` treats each source
    # line as its own boundary, so the corpus's line structure (headings, list
    # items) is part of what makes an extract readable. Joining with spaces
    # glues a heading with no terminal punctuation onto the sentence after it
    # and produces a run-on that appears nowhere on the real page. Newlines
    # also render correctly downstream: the frontend's `toBlocks()` turns each
    # line into its own paragraph.
    summary = "\n".join(selected).strip()
    if not summary:
        return text

    # A "shortened" result that is not actually shorter is not worth the
    # rewrite — hand back the original so the text stays byte-identical to
    # the corpus wherever shortening had no effect.
    if len(summary) >= len(text.strip()):
        return text

    return summary
