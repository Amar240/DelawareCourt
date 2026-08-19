"""Read-only analysis of the corpus, for F3's content-health dashboard.

Everything here answers a question an operator at the Administrative Office of
the Courts would actually ask about their own website:

    what did we index, and how much of it       -> corpus_stats()
    which courts and topics are thin            -> facet_counts()
    what is stale                               -> stale_pages()
    what is dead                                -> broken_links()
    do we explain the words we use              -> term_coverage(), watchlist_gaps()

None of it needs an LLM, a query, or a network call. It is arithmetic over
`data/corpus.jsonl` and `data/glossary.jsonl`, which is why it can run on every
dashboard load without a budget conversation.

**Never raises.** Same contract as `api.main._safe_line_count()`, for the same
reason: a dashboard whose job is to report that an artifact is broken must not
crash trying to read the broken artifact. Every loader here returns empty on
failure and logs it. Callers get a truthful "nothing" rather than a traceback.

**Read-only.** Nothing in this module opens a file for writing, and nothing
imports a pipeline phase. It reads the same two artifacts `ingest.lookup` reads,
and it does not assert row alignment against `vectors.npy` — that is `/health`'s
job, and duplicating the check here would give two places to disagree.
"""

from __future__ import annotations

import csv
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from .config import (
    BROKEN_LINKS_PATH,
    CORPUS_PATH,
    GLOSSARY_PATH,
    GLOSSARY_WATCHLIST,
    WATCHLIST_MIN_PAGES,
)

logger = logging.getLogger("ingest.audit")

# Word-boundary match with an optional trailing plural or possessive. `%s` takes
# the escaped term (or an alternation of them); group 1 is always the term
# itself, so a match on "bonds" keys back to "bond".
_PLURAL = r"\b(%s)(?:'s|s|es)?\b"

# --- loaders (never raise) ----------------------------------------------------

def load_corpus(path: str = CORPUS_PATH) -> list:
    """Every chunk record. Malformed lines are skipped, not fatal."""
    out = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError as exc:
        logger.warning("audit: corpus unreadable (%s)", exc)
    return out


def load_glossary(path: str = GLOSSARY_PATH) -> list:
    """Every glossary entry. Malformed lines are skipped, not fatal."""
    out = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("term"):
                    out.append(rec)
    except OSError as exc:
        logger.warning("audit: glossary unreadable (%s)", exc)
    return out


def broken_links(path: str = BROKEN_LINKS_PATH) -> list:
    """Pages the crawler could not use, with the reason it gave.

    These are soft-404s as often as real ones: courts.delaware.gov returns HTTP
    200 with a "no longer available" body, so the crawler classifies on body
    text rather than status code. Surfacing them is the point — a dead page on a
    live site is invisible to the people who own it.
    """
    rows = []
    try:
        with open(path, "r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("url"):
                    rows.append({"url": row.get("url"),
                                 "reason": row.get("reason"),
                                 "timestamp": row.get("timestamp")})
    except (OSError, csv.Error) as exc:
        logger.warning("audit: broken-links file unreadable (%s)", exc)
    return rows


# --- shape of what was indexed ------------------------------------------------

def corpus_stats(corpus: list | None = None, path: str = CORPUS_PATH) -> dict:
    """Headline numbers: pages, chunks, tokens, and the two quality rates.

    `contextual_prefix_pct` is the share of chunks whose text opens with their
    page title. That is the no-LLM contextual-retrieval property — a chunk that
    does not carry where it came from is a chunk the embedder saw out of
    context. It was 14.1% before the rebuild and should read ~100% now; a drop
    means someone changed the chunker.

    `uncitable_chunks` should be zero, always. A chunk with no URL can be
    retrieved and shown but not attributed, which in a system whose whole claim
    is "every word is quoted from a citable page" is a correctness bug, not a
    cosmetic one.
    """
    corpus = load_corpus(path) if corpus is None else corpus
    if not corpus:
        return {"pages": 0, "chunks": 0, "total_tokens": 0, "mean_tokens": None,
                "max_tokens": None, "table_chunks": 0, "uncitable_chunks": 0,
                "contextual_prefix_pct": None, "glossary_entries": 0}

    toks = [c.get("token_estimate") or 0 for c in corpus]
    with_prefix = sum(
        1 for c in corpus
        if (c.get("title") or "")[:28].lower() in (c.get("text") or "")[:220].lower()
        and c.get("title")
    )
    return {
        "pages": len({c.get("page_id") for c in corpus if c.get("page_id")}),
        "chunks": len(corpus),
        "total_tokens": sum(toks),
        "mean_tokens": round(sum(toks) / len(corpus), 1),
        "max_tokens": max(toks),
        "table_chunks": sum(1 for c in corpus if "|" in (c.get("text") or "")),
        "uncitable_chunks": sum(1 for c in corpus if not c.get("url")),
        "contextual_prefix_pct": round(100 * with_prefix / len(corpus), 1),
    }


def facet_counts(field: str, corpus: list | None = None, path: str = CORPUS_PATH) -> list:
    """Distinct PAGES per value of a facet — `court`, `section`, `topic`, `page_type`.

    Pages, not chunks. A long page produces more chunks than a short one, so
    chunk counts would report "coverage" that is really just verbosity, and a
    thin topic with one rambling page would look well covered.
    """
    corpus = load_corpus(path) if corpus is None else corpus
    seen: dict = {}
    for c in corpus:
        value = c.get(field) or "unknown"
        seen.setdefault(value, set()).add(c.get("page_id"))
    rows = [{"value": v, "pages": len(ids)} for v, ids in seen.items()]
    rows.sort(key=lambda r: (-r["pages"], r["value"]))
    return rows


def stale_pages(days: int = 180, corpus: list | None = None,
                path: str = CORPUS_PATH) -> list:
    """Pages not fetched within `days`, oldest first.

    Court fees and forms change. A page indexed two years ago is still answered
    from confidently, and the confidence is the problem — this list is what
    turns "our answers might be old" into a specific set of URLs to re-crawl.
    """
    corpus = load_corpus(path) if corpus is None else corpus
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    by_page: dict = {}
    for c in corpus:
        pid = c.get("page_id")
        if not pid or pid in by_page:
            continue
        raw = c.get("fetched_at") or ""
        try:
            when = datetime.fromisoformat(raw) if raw else None
        except (ValueError, TypeError):
            when = None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        # An unparseable or missing timestamp counts as stale. The alternative
        # is to silently exclude the pages we know least about, which is the
        # wrong way round for a staleness report.
        if when is None or when < cutoff:
            by_page[pid] = {"url": c.get("url"), "title": c.get("title"),
                            "court": c.get("court"), "fetched_at": raw or None}
    rows = list(by_page.values())
    rows.sort(key=lambda r: (r["fetched_at"] or ""))
    return rows


# --- do we explain the words we use ------------------------------------------
#
# The claim these functions support is narrow on purpose:
#
#     "N indexed pages use this word, and nothing in the indexed corpus
#      explains it."
#
# NOT "courts.delaware.gov never explains it". This corpus is the 306-page slice
# assigned to one operator, not the whole site, so a term with no explainer here
# may well have one on a page nobody on this team was assigned. Every verdict
# below is scoped to what was indexed, and the dashboard says so. Overstating it
# would be the same failure mode the retrieval side abstains to avoid.


def _verdict(mentions: int, has_glossary_entry: bool, titled: int,
             min_pages: int) -> str:
    """`explained` | `unexplained` | `rare`, from three signals.

    "unexplained" is a precise, checkable statement and nothing more: this term
    is used on at least `min_pages` indexed pages, has no glossary entry, and no
    indexed page is named after it. It is a candidate for an operator to review,
    not a confirmed defect — "filing fee" lands here even though a fee schedule
    plainly covers it, because the page is titled "Justice of the Peace Court
    Fees" and the phrase never reaches a title. Calling the output a "gap list"
    would claim more than the evidence supports.

    Two ways a word counts as explained, and they are not the same thing:

      * a glossary entry — the Courts wrote a definition for it
      * a page NAMED after it — "Interpreter Services" explains what an
        interpreter is by being a page about interpreters, even with no
        glossary entry

    The second signal is what keeps this list honest. Without it, "divorce"
    (11 pages, no glossary entry) reads as a content gap, which would be
    absurd — and it is exactly the sort of false positive that gets a
    dashboard ignored. "Prothonotary" survives both checks: 18 pages send
    people to one, no glossary entry, and no page is about the office.
    """
    if has_glossary_entry or titled > 0:
        return "explained"
    return "unexplained" if mentions >= min_pages else "rare"


def term_coverage(term: str, corpus: list | None = None, glossary: list | None = None,
                  corpus_path: str = CORPUS_PATH, glossary_path: str = GLOSSARY_PATH,
                  sample: int = 5, min_pages: int = WATCHLIST_MIN_PAGES) -> dict:
    """How many indexed pages USE a word, versus whether anything EXPLAINS it.

    The generalized form of the "prothonotary" finding: the word appears on 18
    indexed pages, is one of the site's worst-converting search terms, and
    nothing indexed defines it or is about the office. A visitor who does not
    already know what a prothonotary is cannot learn it from the pages that keep
    telling them to go see one.

    Matching is word-boundary and case-insensitive, with a trailing plural or
    possessive allowed: "bond" matches "bonds" and "bond's" but not "bonding",
    and "file" does not match "filed". The plural is not a nicety — without it
    the page titled "Bail and Bail Bonds" fails the title check for "bond", and
    a term with an obvious explainer page is reported as unexplained. Everything
    beyond a plural is left alone, because a looser stem match inflates the
    mention count and manufactures gaps that are not there.

    Multi-word terms match as phrases.
    """
    corpus = load_corpus(corpus_path) if corpus is None else corpus
    glossary = load_glossary(glossary_path) if glossary is None else glossary

    needle = (term or "").strip()
    if not needle:
        return {"term": term, "pages_mentioning": 0, "pages_titled": 0,
                "glossary_entry": False, "definition": None,
                "definition_source": None, "verdict": "rare", "sample_pages": []}

    pattern = re.compile(_PLURAL % re.escape(needle), re.IGNORECASE)
    pages: dict = {}
    titled: set = set()
    for c in corpus:
        pid = c.get("page_id")
        if not pid:
            continue
        if pattern.search((c.get("title") or "") + " " + (c.get("heading") or "")):
            titled.add(pid)
        if pid not in pages and pattern.search(c.get("text") or ""):
            pages[pid] = {"url": c.get("url"), "title": c.get("title"),
                          "court": c.get("court")}

    entry = next((g for g in glossary
                  if (g.get("term") or "").strip().lower() == needle.lower()), None)

    return {
        "term": needle,
        "pages_mentioning": len(pages),
        "pages_titled": len(titled),
        "glossary_entry": entry is not None,
        "definition": (entry or {}).get("definition"),
        "definition_source": (entry or {}).get("source_url"),
        "verdict": _verdict(len(pages), entry is not None, len(titled), min_pages),
        "sample_pages": list(pages.values())[:sample],
    }


def watchlist_gaps(corpus: list | None = None, glossary: list | None = None,
                   corpus_path: str = CORPUS_PATH, glossary_path: str = GLOSSARY_PATH,
                   watchlist=GLOSSARY_WATCHLIST, min_pages: int = WATCHLIST_MIN_PAGES,
                   include_explained: bool = False) -> list:
    """Run the whole plain-language watchlist, gaps first.

    One combined alternation regex, scanned once per chunk, rather than 69
    separate passes. At ~730 chunks the naive version took about two and a half
    seconds — fine in a script, not fine on a dashboard load that also renders
    four other panels.

    Longest-first alternation matters: `re` takes the first alternative that
    matches at a position, so with "court of chancery" ahead of "chancery" the
    phrase wins where both could match. Reversed, every phrase would be
    shadowed by its shortest component and the counts would silently be wrong.

    See `ingest.config.GLOSSARY_WATCHLIST` for why the term list is curated
    rather than discovered.
    """
    corpus = load_corpus(corpus_path) if corpus is None else corpus
    glossary = load_glossary(glossary_path) if glossary is None else glossary
    terms = [t.strip().lower() for t in watchlist if t and t.strip()]
    if not corpus or not terms:
        return []

    alternation = "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True))
    # Group 1 is the term without its plural suffix, so a hit on "bonds" still
    # keys back to the watchlist entry "bond".
    pattern = re.compile(_PLURAL % ("(?:" + alternation + ")"), re.IGNORECASE)

    mentions: dict = {t: set() for t in terms}
    titled: dict = {t: set() for t in terms}
    samples: dict = {t: [] for t in terms}

    for c in corpus:
        pid = c.get("page_id")
        if not pid:
            continue
        for m in pattern.finditer((c.get("title") or "") + " " + (c.get("heading") or "")):
            titled[m.group(1).lower()].add(pid)
        for m in pattern.finditer(c.get("text") or ""):
            hit = m.group(1).lower()
            if pid not in mentions[hit]:
                mentions[hit].add(pid)
                if len(samples[hit]) < 5:
                    samples[hit].append({"url": c.get("url"), "title": c.get("title"),
                                         "court": c.get("court")})

    by_term = {(g.get("term") or "").strip().lower(): g for g in glossary}

    rows = []
    for t in terms:
        entry = by_term.get(t)
        verdict = _verdict(len(mentions[t]), entry is not None, len(titled[t]), min_pages)
        if verdict != "unexplained" and not include_explained:
            continue
        rows.append({
            "term": t,
            "pages_mentioning": len(mentions[t]),
            "pages_titled": len(titled[t]),
            "glossary_entry": entry is not None,
            "verdict": verdict,
            "sample_pages": samples[t],
        })

    rows.sort(key=lambda r: (-r["pages_mentioning"], r["term"]))
    return rows


# --- one call for the dashboard ----------------------------------------------

def content_health(corpus_path: str = CORPUS_PATH, glossary_path: str = GLOSSARY_PATH,
                   broken_path: str = BROKEN_LINKS_PATH, stale_days: int = 180) -> dict:
    """Everything the health panel shows, from a single corpus read.

    Loaded once and threaded through, because each individual function loads on
    demand and the dashboard calls five of them — five reads of a 2 MB file per
    page load is a self-inflicted latency problem.
    """
    corpus = load_corpus(corpus_path)
    glossary = load_glossary(glossary_path)

    stats = corpus_stats(corpus)
    stats["glossary_entries"] = len(glossary)

    return {
        "stats": stats,
        "by_court": facet_counts("court", corpus),
        "by_section": facet_counts("section", corpus),
        "by_page_type": facet_counts("page_type", corpus),
        "broken_links": broken_links(broken_path),
        "stale_pages": stale_pages(stale_days, corpus)[:25],
        "stale_days": stale_days,
        "watchlist_gaps": watchlist_gaps(corpus=corpus, glossary=glossary),
    }
