#!/usr/bin/env python3
"""Validate the published knowledge base artifacts before anyone trusts them.

`SCRAPING_CONTRACT.md` §7 ships a nine-line validator that reads one pages file
and prints `PASS`/`FAIL`. This is that validator, extended to the artifacts this
pipeline actually publishes — a chunk corpus plus a row-aligned vector array plus
a glossary plus a broken-links deliverable — and to the four §8 "definition of
done" items the original script cannot see:

- corpus line count equals `vectors.npy` row count (Req 17.4), because the row
  index is the only join key between the two files and a mismatch attaches every
  citation to the wrong text;
- every fee page whose source HTML shows a fee carries one in its chunks
  (contract §4), because fee pages are almost entirely tables and extraction that
  drops tables looks like success. A fee page with no dollar amount in its source
  HTML either lost nothing and is reported as a non-failing note;
- each of the three glossary pages produced at least one term/definition pair
  (Req 11.2), because those pages answer the highest-volume, worst-converting
  queries in the Courts' search data (contract §5);
- every assigned URL is accounted for in `corpus.jsonl` or `broken_links.csv`,
  with none silently missing (contract §8).

The contract's own checks are kept and adapted to the chunk schema: every
required field present on every line (Req 17.2), `court` inside its seven-value
enum, `section` inside the known-sections enum, `page_type` inside its
seven-value enum, non-empty `text`, and non-empty `url` and `title` — the last
because a chunk without both cannot be cited at all (Req 13.1, 13.2).

The one §7 check with no equivalent here is `char_count < 250`. That threshold is
a property of a *page* (Req 10.1), and the pipeline already flags short pages in
`ingest_report.md`; a short *chunk* is normal, since the last chunk of any page
is whatever text was left over.

Usage:

    python scripts/validate_corpus.py                    # validate data/
    python scripts/validate_corpus.py --data-dir /tmp/x  # validate a fixture set
    python scripts/validate_corpus.py --corpus other.jsonl

Every check runs even after an earlier one fails, so one run tells an operator
everything that is wrong rather than the first thing. Output is one line per
check plus a final `PASS` or `FAIL`; the exit status is 0 on PASS and 1 on FAIL,
so this can gate a commit or a run script.

Requirements 7.1, 8.2, 9.1, 11.2, 13.1, 17.2, 17.4, 19.4.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from dataclasses import dataclass, field
from urllib.parse import urlparse

# Run as a script (`python scripts/validate_corpus.py`), Python puts `scripts/`
# on the import path, not the project root, so `import ingest` would fail. The
# artifact paths, the court map, the glossary identifiers, and both file schemas
# are all defined in the package — re-typing any of them here would let this
# validator drift from the code that writes the files, which is the one thing a
# validator must never do.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import numpy as np  # noqa: E402 - imported after the path bootstrap above

from ingest.config import (  # noqa: E402 - same
    BROKEN_LINKS_PATH,
    CORPUS_PATH,
    COURT_MAP,
    GLOSSARY_IDENTIFIERS,
    GLOSSARY_PATH,
    PRODUCTION_HOST,
    SECTIONS,
    URL_LIST_PATH,
    VECTORS_PATH,
)
from ingest.fetcher import CacheReadError, cache_path, read_cache  # noqa: E402 - same
from ingest.store import CORPUS_FIELDS, GLOSSARY_FIELDS  # noqa: E402 - same

# --- The two enums the contract pins -----------------------------------------

# The seven court values (contract §1, Req 9.3, 9.4, 19.4). Derived from the
# extractor's own prefix map plus the `general` fallback, so a court added to the
# pipeline cannot fail validation for being unknown to this file.
COURTS = frozenset(COURT_MAP.values()) | {"general"}
if len(COURTS) != 7:
    # Loud at import: the contract, the report's court table, and this enum are
    # all written against seven values, so a change here is a change to the
    # deliverable format and has to be made deliberately in all three places.
    raise RuntimeError(
        "expected 7 court values, derived {count} from COURT_MAP: {courts}. "
        "SCRAPING_CONTRACT.md §1 and Req 19.4 both pin the enum at seven; "
        "update them together.".format(count=len(COURTS), courts=sorted(COURTS))
    )

# The seven `page_type` values (contract §1, Req 9.5). Written out literally
# rather than derived: unlike `court`, there is no map in the package to derive
# them from, and this is the published vocabulary.
PAGE_TYPES = frozenset(
    {"fee_schedule", "glossary", "procedure", "faq", "index", "links", "other"}
)

# The site sections, taken from the package rather than retyped so the enum this
# validator enforces is the same one `derive_section()` checks against.
#
# `derive_section()` deliberately returns an unrecognised first path segment
# verbatim instead of bucketing it as "other", which makes this check the place a
# new section surfaces: the assigned list gaining a `/probation/` page fails here
# with the real name attached, and the fix is to add it to `config.SECTIONS` on
# purpose. That is why the enum is closed even though the site will keep growing.
SECTION_VALUES = frozenset(SECTIONS)

# A dollar *amount*, not a bare dollar sign: contract §4 warns that a fee page
# with no dollar amounts means table extraction is broken, and a stray `$` in
# prose ("filing fees vary") would satisfy a naive `"$" in text` test while the
# fee table itself was silently dropped. Allows `$45`, `$ 45`, `$1,000.00`.
DOLLAR_AMOUNT = re.compile(r"\$\s*\d")

# The same rule applied to raw HTML, which may spell the dollar sign as an entity.
# Only the source side needs this: an entity-encoded `&#36;45` in the HTML would
# read as "this page has no fees at all" under the bare pattern, which would
# downgrade a genuine extraction failure to a harmless note — the exact mistake
# this check exists to catch.
SOURCE_DOLLAR_AMOUNT = re.compile(r"(?:\$|&#0*36;|&#x0*24;|&dollar;)\s*\d", re.I)

# `<script>` and `<style>` bodies are removed from the HTML before the dollar test.
# Without this the check is worthless on this site: every page loads jQuery, whose
# `$(...)` calls and `$.ajax(` idioms sit in inline scripts, and `$1` appears in
# regex replacements — a page with no fees anywhere would still "have a dollar
# amount" in its source. Non-greedy per element so two scripts do not swallow the
# markup between them.
_SCRIPT_OR_STYLE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\s*\1\s*>", re.IGNORECASE | re.DOTALL
)

# An unterminated `<script>` (truncated page, or a `</script>` inside a JS string
# literal that the pattern above already consumed) would leave the whole tail of
# the document in play. Dropping from the opening tag to end-of-document is the
# conservative reading: worst case a fee table below a broken script tag is
# ignored, which reports the page as fee-less rather than inventing an amount.
_UNCLOSED_SCRIPT_OR_STYLE = re.compile(r"<(script|style)\b.*", re.IGNORECASE | re.DOTALL)

# `page_type` whose pages must carry dollar amounts.
FEE_PAGE_TYPE = "fee_schedule"

# Path fragment identifying an assigned fee page, used only to tell "this corpus
# has no fee pages" from "this corpus has fee pages classified as something else".
FEE_PATH_FRAGMENT = "/help/fees"

# Comment prefix in the assigned URL list, matching `fetcher.load_urls()`.
_COMMENT_PREFIX = "#"

# How many offending items to name per failing check. Enough to start fixing,
# short enough that ten broken checks still fit on one screen.
DETAIL_LIMIT = 10

PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"

# A check that found nothing wrong with the *pipeline* but did find something a
# human should read — currently only a fee page that carries no fees anywhere,
# including in its source HTML. Non-failing: `NOTE` never changes the exit status,
# because a finding about the Courts' content is not a defect in this run.
NOTE = "NOTE"


# --- Check results -----------------------------------------------------------

@dataclass
class CheckResult:
    """One named check: its verdict, a one-line summary, and offending items.

    `SKIP` exists for checks whose input never loaded — a missing corpus makes
    the schema checks unanswerable, and reporting them as `FAIL` would invent
    nine failures out of one. A skipped check never turns a run green: the check
    that failed to load the artifact is itself a `FAIL`.
    """

    name: str
    status: str
    summary: str
    details: list = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return self.status == FAIL

    @property
    def clean(self) -> bool:
        """True when this check found no defect — `PASS` or `NOTE`.

        Kept separate from `failed` so the exit status stays driven by `FAIL`
        alone, while the tally can report "everything passed" honestly for a run
        whose only finding was a note.
        """
        return self.status in (PASS, NOTE)


def _result(
    name: str,
    problems: list,
    ok_summary: str,
    fail_summary: str,
) -> CheckResult:
    """Build a `CheckResult` from a list of problem strings.

    `fail_summary` is formatted with `{count}` so each check can phrase its own
    failure ("3 line(s) outside the enum") without repeating the plumbing.
    """
    if problems:
        return CheckResult(
            name=name,
            status=FAIL,
            summary=fail_summary.format(count=len(problems)),
            details=problems,
        )
    return CheckResult(name=name, status=PASS, summary=ok_summary)


def _skipped(name: str, reason: str) -> CheckResult:
    return CheckResult(name=name, status=SKIP, summary=reason)


# --- Loading (never fatal: a load failure is a check result) ------------------

def _load_corpus(path: str):
    """Read `corpus.jsonl` into `[(line_number, record), ...]`.

    Returns `(records, error)` where exactly one is meaningful. Nothing here
    exits: `ingest.store._fatal()` is right for the pipeline, which cannot
    continue past a broken corpus, but wrong for a validator whose whole job is
    to report every problem in one pass.

    Order and line numbers are preserved because the line number *is* the vector
    row index — an offending line has to be nameable.
    """
    if not os.path.isfile(path):
        return None, (
            "not found. Run `python -m ingest` to build the corpus, or pass "
            "--corpus/--data-dir to validate a different set of artifacts."
        )

    records = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for number, raw in enumerate(handle, start=1):
                text = raw.strip()
                if not text:
                    # The writer never emits a blank line, and skipping one here
                    # would renumber every following chunk against the vectors.
                    return None, (
                        f"line {number} is blank; every line must hold exactly "
                        f"one JSON object, because the line number is the vector "
                        f"row index."
                    )
                try:
                    record = json.loads(text)
                except json.JSONDecodeError as exc:
                    return None, f"line {number} is not valid JSON: {exc}."
                if not isinstance(record, dict):
                    return None, (
                        f"line {number} is a {type(record).__name__}, not a JSON "
                        f"object; each line must be one chunk."
                    )
                records.append((number, record))
    except OSError as exc:
        return None, f"could not be read: {exc}."

    if not records:
        return None, (
            "is empty. An empty corpus is not a passing run — every assigned URL "
            "would be unaccounted for and nothing is searchable."
        )

    return records, None


def _load_vector_rows(path: str):
    """Return `(row_count, error)` for `vectors.npy`.

    Loaded through an open handle to mirror `store._save_matrix`, so `path` is
    used verbatim instead of gaining an implicit `.npy`. `allow_pickle=False`
    keeps a tampered artifact from executing code inside a validator.
    """
    if not os.path.isfile(path):
        return None, (
            "not found. The corpus and vectors are published as a pair; without "
            "the array no citation can be resolved from a search hit."
        )

    try:
        with open(path, "rb") as handle:
            matrix = np.load(handle, allow_pickle=False)
    except OSError as exc:
        return None, f"could not be read: {exc}."
    except ValueError as exc:
        return None, (
            f"could not be loaded as a numpy array: {exc}. The file is truncated "
            f"or was not written by write_vectors()."
        )

    if matrix.ndim != 2:
        # `shape[0]` would still be a number for a 1-D array, but it would be the
        # embedding dimension, and a row-count comparison built on it is noise.
        return None, (
            f"must be a 2-D array of embeddings, got {matrix.ndim} dimension(s) "
            f"with shape {matrix.shape}."
        )

    return int(matrix.shape[0]), None


def _load_glossary(path: str):
    """Read `glossary.jsonl` into `[(line_number, entry), ...]`.

    An empty file is a valid parse and a failing glossary: `write_glossary()`
    always creates the file, so zero lines means the run found no pairs at all.
    That distinction belongs in the check, not here.
    """
    if not os.path.isfile(path):
        return None, (
            "not found. The three glossary pages are the highest-value content "
            "in the corpus (contract §5); the pipeline always writes this file, "
            "so a missing one means the run never reached the store phase."
        )

    entries = []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for number, raw in enumerate(handle, start=1):
                text = raw.strip()
                if not text:
                    continue
                try:
                    entry = json.loads(text)
                except json.JSONDecodeError as exc:
                    return None, f"line {number} is not valid JSON: {exc}."
                if not isinstance(entry, dict):
                    return None, (
                        f"line {number} is a {type(entry).__name__}, not a JSON "
                        f"object; each line must be one term/definition pair."
                    )
                entries.append((number, entry))
    except OSError as exc:
        return None, f"could not be read: {exc}."

    return entries, None


def _load_broken_link_urls(path: str):
    """Return `(urls, error)` from the `url` column of `broken_links.csv`.

    A missing file is reported but does not stop the coverage check: the question
    that check answers is whether any assigned URL vanished, and a corpus holding
    all 60 answers it on its own.
    """
    if not os.path.isfile(path):
        return None, "not found"

    urls = []
    try:
        with open(path, "r", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                url = (row.get("url") or "").strip()
                if url:
                    urls.append(url)
    except OSError as exc:
        return None, f"could not be read: {exc}"
    except csv.Error as exc:
        return None, f"is not valid CSV: {exc}"

    return urls, None


def _load_assigned_urls(path: str):
    """Read the assigned URL list, applying `fetcher.load_urls()` rules.

    Blank lines and whole-line `#` comments are dropped; a `#` inside a line is
    a legitimate fragment delimiter and is left alone. Read here rather than
    through `fetcher.load_urls()` because that function exits the process on a
    missing file — correct for a run with no input, wrong for a validator that
    still has nine other checks to report.
    """
    if not os.path.isfile(path):
        return None, (
            "not found, so coverage cannot be checked. Pass --urls to point at "
            "the assigned list."
        )

    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError as exc:
        return None, f"could not be read: {exc}"

    urls = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(_COMMENT_PREFIX):
            continue
        urls.append(stripped)

    if not urls:
        return None, "contains no URLs (only blank lines or comments)"

    return urls, None


# --- Contract §7 schema checks, adapted to the chunk schema ------------------

def _text_of(record: dict, field_name: str) -> str:
    """A record field as a string, or `""` when it is missing or not a string."""
    value = record.get(field_name)
    return value if isinstance(value, str) else ""


def check_corpus_schema(records: list) -> CheckResult:
    """Every line carries exactly the published fields (Req 17.2).

    Both directions matter. A missing field is the contract §7 check. An
    *unexpected* field is the Req 17.1 check: the one field that must never
    appear here is an embedding vector, and a corpus that grew a `vector` column
    has quietly doubled in size and stopped being the metadata-only artifact
    downstream consumers were promised.
    """
    expected = set(CORPUS_FIELDS)
    problems = []
    for number, record in records:
        missing = [name for name in CORPUS_FIELDS if name not in record]
        unexpected = sorted(set(record) - expected)
        if missing:
            problems.append(f"L{number}: missing {missing}")
        if unexpected:
            problems.append(f"L{number}: unexpected field(s) {unexpected}")
    return _result(
        f"corpus schema ({len(CORPUS_FIELDS)} fields)",
        problems,
        f"every line carries exactly the {len(CORPUS_FIELDS)} published fields",
        "{count} field problem(s); every line must carry exactly the "
        + f"{len(CORPUS_FIELDS)} fields in CORPUS_FIELDS",
    )


def check_court_enum(records: list) -> CheckResult:
    """`court` is one of the seven allowed values (contract §7, Req 9.3, 9.4)."""
    problems = [
        f"L{number}: bad court {record.get('court')!r}"
        for number, record in records
        if record.get("court") not in COURTS
    ]
    return _result(
        "court enum",
        problems,
        "every court value is one of " + ", ".join(sorted(COURTS)),
        "{count} line(s) with a court outside the seven allowed values ("
        + ", ".join(sorted(COURTS))
        + ")",
    )


def check_section_enum(records: list) -> CheckResult:
    """`section` is present, non-empty, and one of the known sections.

    `section` is the corpus's top-level facet and the only usable one across the
    flat sections, where `topic` degenerates to a per-page slug — all 40
    `/locations/` pages carry a distinct topic, so filtering those by topic is no
    better than filtering by URL. If `section` is wrong, two-thirds of the corpus
    loses its only working filter, which is the problem the field was added to
    solve.

    Emptiness is checked separately from enum membership so the failure says which
    it is: a missing field means the extractor never derived one, while an
    unrecognised value means the site grew a section the pipeline has not been
    told about.
    """
    problems = []
    for number, record in records:
        value = record.get("section")
        if not isinstance(value, str) or not value.strip():
            problems.append(
                f"L{number}: missing or empty section (chunk_id "
                f"{record.get('chunk_id')!r})"
            )
        elif value not in SECTION_VALUES:
            problems.append(f"L{number}: unknown section {value!r}")
    return _result(
        "section enum",
        problems,
        f"every section value is one of the {len(SECTION_VALUES)} known sections",
        "{count} line(s) with a missing or unknown section; known sections are "
        + ", ".join(sorted(SECTION_VALUES))
        + ". Add a genuinely new section to config.SECTIONS deliberately.",
    )


def check_page_type_enum(records: list) -> CheckResult:
    """`page_type` is one of the seven allowed values (Req 9.5)."""
    problems = [
        f"L{number}: bad page_type {record.get('page_type')!r}"
        for number, record in records
        if record.get("page_type") not in PAGE_TYPES
    ]
    return _result(
        "page_type enum",
        problems,
        "every page_type value is one of " + ", ".join(sorted(PAGE_TYPES)),
        "{count} line(s) with a page_type outside the seven allowed values ("
        + ", ".join(sorted(PAGE_TYPES))
        + ")",
    )


def check_non_empty_text(records: list) -> CheckResult:
    """`text` holds something (contract §7).

    A chunk with no text still occupies a vector row, so it can be returned as a
    search hit and cited with nothing to show.
    """
    problems = [
        f"L{number}: empty text (chunk_id {record.get('chunk_id')!r})"
        for number, record in records
        if not _text_of(record, "text").strip()
    ]
    return _result(
        "non-empty text",
        problems,
        "every chunk carries text",
        "{count} line(s) with empty text; an empty chunk still occupies a "
        "vector row and can be returned as a hit",
    )


def check_citation_fields(records: list) -> CheckResult:
    """Every chunk has a non-empty `url` and `title` (Req 13.1, 13.2).

    The pipeline already treats this as fatal at chunk time, which is exactly why
    it is re-checked here: this is the invariant that lets the assistant put a
    working link under every answer, and a corpus that violated it would send a
    self-represented litigant to a citation that does not exist.
    """
    problems = []
    for number, record in records:
        missing = [
            name for name in ("url", "title") if not _text_of(record, name).strip()
        ]
        if missing:
            problems.append(
                f"L{number}: chunk_id {record.get('chunk_id')!r} has empty "
                f"{' and '.join(missing)}"
            )
    return _result(
        "citation fields (url, title)",
        problems,
        "every chunk can be cited: url and title are both present",
        "{count} chunk(s) missing citation data; every chunk needs a url and a "
        "title or its answer cannot be sourced",
    )


# --- Row alignment (Req 17.4) ------------------------------------------------

def check_row_alignment(line_count: int, row_count: int) -> CheckResult:
    """Corpus line count equals vector row count.

    The two files are joined by position and nothing else, so a difference of one
    row silently re-points every citation after the gap at the wrong chunk. Both
    counts are named in the failure because which number is wrong is what tells
    an operator whether the corpus or the array is the stale one (Req 17.5).
    """
    if line_count == row_count:
        return CheckResult(
            "corpus/vector row alignment",
            PASS,
            f"{line_count} corpus line(s) = {row_count} vector row(s)",
        )
    return CheckResult(
        "corpus/vector row alignment",
        FAIL,
        f"{line_count} corpus line(s) but {row_count} vector row(s)",
        [
            "The two artifacts are joined by row index only, so a differing "
            "count means one of them is stale or truncated, and every citation "
            "past the first gap points at the wrong text. Re-run the pipeline "
            "to rebuild both together."
        ],
    )


# --- Fee pages carry dollar amounts (contract §4) -----------------------------

def _page_key(record: dict) -> str:
    """Group chunks back into their source page.

    `page_id` is `sha1(url)[:12]` and is the intended key; `url` is the fallback
    for a record that lost it, so a malformed line lands in its own group and is
    reported by URL rather than silently merging with another page.
    """
    return _text_of(record, "page_id") or _text_of(record, "url") or "?"


def _strip_scripts_and_styles(html: str) -> str:
    """HTML with `<script>` and `<style>` contents removed.

    Mandatory before any dollar test on raw HTML — see `_SCRIPT_OR_STYLE`.
    """
    stripped = _SCRIPT_OR_STYLE.sub(" ", html)
    return _UNCLOSED_SCRIPT_OR_STYLE.sub(" ", stripped)


def _source_has_dollar_amount(url: str):
    """Does this page's *source HTML* contain a dollar amount?

    Returns `(found, detail)`. `found` is True or False when the cached HTML could
    be read, and None when it could not — a missing or corrupt cache entry means
    the question is unanswerable, which is a different verdict from either answer.

    The cache is the only copy of the source available offline, and it is keyed on
    the canonical post-rewrite URL by `fetcher.cache_key()` — the same URL the
    corpus records — so no re-fetch and no network access is needed here.
    """
    path = cache_path(url)

    if not os.path.isfile(path):
        return None, f"no cache entry at {path}"

    try:
        html = read_cache(url)
    except CacheReadError as exc:
        return None, str(exc)

    return bool(SOURCE_DOLLAR_AMOUNT.search(_strip_scripts_and_styles(html))), path


def check_fee_dollar_amounts(records: list) -> CheckResult:
    """Every fee page whose source HTML shows a fee carries one in its chunks.

    Contract §4: fee pages are almost entirely tables, and `trafilatura` without
    `include_tables=True` returns the surrounding prose and drops the table. That
    failure produces a corpus that looks complete — right URLs, right titles,
    plausible text — and answers "how much is a JP civil filing fee?" with no
    number. A missing dollar amount is the only cheap signal for it.

    But "no dollar amount in the chunks" has two causes, and only one of them is
    a pipeline defect. `/help/fees/familyfiling.aspx` carries no dollar amount in
    its *source HTML* at all: its one table is "Matter | Number of Copies for
    Filing", and the only `$` characters on the page are jQuery calls inside a
    `<script>`. Extraction did not lose anything there — the page simply lists no
    fees. Failing on it is a false positive that trains an operator to ignore this
    check, which is worse than not having it.

    So the two are separated by consulting the cached source HTML:

    - chunks have no amount, source HTML does     -> FAIL, extraction dropped it;
    - chunks have no amount, source HTML has none -> a non-failing note. The page
      lives under `/help/fees/` and lists no fees, which is a finding for the
      Courts' web team, not a defect in this pipeline;
    - no readable cache entry                     -> FAIL, because the two cases
      above are indistinguishable without the source, and passing on "don't know"
      would quietly retire the check.

    Checked per page rather than per chunk: a fee page's fee-waiver instructions
    are a legitimate chunk with no figures in it. Requiring every chunk to carry
    one would fail on correct extraction.
    """
    pages = {}
    for _, record in records:
        if record.get("page_type") != FEE_PAGE_TYPE:
            continue
        key = _page_key(record)
        page = pages.setdefault(
            key,
            {"url": _text_of(record, "url") or key, "amounts": 0, "dollars": 0},
        )
        text = _text_of(record, "text")
        if DOLLAR_AMOUNT.search(text):
            page["amounts"] += 1
        if "$" in text:
            page["dollars"] += 1

    if not pages:
        # Vacuous success is the wrong answer when the corpus plainly holds fee
        # pages that were classified as something else — that is a page_type
        # derivation bug, and it would hide this check permanently.
        misfiled = sorted(
            {
                _text_of(record, "url")
                for _, record in records
                if FEE_PATH_FRAGMENT in urlparse(_text_of(record, "url")).path.lower()
            }
        )
        if misfiled:
            return CheckResult(
                "fee pages carry dollar amounts",
                FAIL,
                f"{len(misfiled)} page(s) under {FEE_PATH_FRAGMENT}/ are in the "
                f"corpus but none is classified {FEE_PAGE_TYPE}",
                misfiled
                + [
                    "page_type derivation is broken, so this check has nothing "
                    "to inspect and fee coverage is unverifiable."
                ],
            )
        return CheckResult(
            "fee pages carry dollar amounts",
            PASS,
            f"no {FEE_PAGE_TYPE} pages in this corpus, nothing to check",
        )

    problems = []
    notes = []
    for key in sorted(pages, key=lambda k: pages[k]["url"]):
        page = pages[key]
        if page["amounts"]:
            continue

        source_has_amount, detail = _source_has_dollar_amount(page["url"])

        if source_has_amount is None:
            problems.append(
                f"{page['url']}: no dollar amount in any chunk, and the source "
                f"HTML could not be consulted ({detail}), so a dropped fee table "
                f"cannot be told apart from a page that lists no fees. Failing on "
                f"the unknown: re-run without --use-cache to repopulate the cache, "
                f"then validate again."
            )
        elif source_has_amount:
            dollars_note = (
                " Chunks do contain a bare '$' with no amount after it, so prose "
                "survived and the table did not."
                if page["dollars"]
                else ""
            )
            problems.append(
                f"{page['url']}: the source HTML contains a dollar amount but no "
                f"chunk does — extraction dropped the fee table. Extract with "
                f"include_tables=True (contract §4).{dollars_note}"
            )
        else:
            notes.append(
                f"{page['url']}: no dollar amount in the chunks and none in the "
                f"source HTML either, so nothing was lost — this page genuinely "
                f"lists no fees. Worth reporting to the Courts' web team as a "
                f"content finding, since it sits under {FEE_PATH_FRAGMENT}/."
            )

    priced = len(pages) - len(problems) - len(notes)

    if problems:
        return CheckResult(
            "fee pages carry dollar amounts",
            FAIL,
            f"{len(problems)} of {len(pages)} {FEE_PAGE_TYPE} page(s) are missing "
            f"a dollar amount their source HTML has (or could not be checked); "
            f"{priced} carry amounts, {len(notes)} legitimately list no fees",
            problems + notes,
        )

    if notes:
        # Distinct from PASS on purpose: nothing is wrong with the pipeline, but a
        # fee page with no fees on it is a fact somebody should see rather than a
        # green line to scroll past.
        return CheckResult(
            "fee pages carry dollar amounts",
            NOTE,
            f"{priced} of {len(pages)} {FEE_PAGE_TYPE} page(s) carry dollar "
            f"amounts; {len(notes)} page(s) list no fees in the source HTML either",
            notes,
        )

    return CheckResult(
        "fee pages carry dollar amounts",
        PASS,
        f"all {len(pages)} {FEE_PAGE_TYPE} page(s) carry dollar amounts",
    )


# --- Glossary pairs (Req 11.2, 11.3, contract §5) ----------------------------

def check_glossary_pairs(entries: list) -> CheckResult:
    """Each of the three glossary pages produced at least one pair.

    These three pages answer `pfa meaning`, `prothonotary`, and
    `arraignment meaning` — three of the highest-volume, worst-converting queries
    in the Courts' search data (contract §5). A parser that silently returns
    nothing for one of them is the most expensive quiet failure in the pipeline,
    which is why zero pairs for any single page fails the whole run.

    The published five-field schema is checked in the same pass: a pair with no
    term or no definition is not a usable pair.
    """
    problems = []

    for number, entry in entries:
        missing = [name for name in GLOSSARY_FIELDS if name not in entry]
        if missing:
            problems.append(f"L{number}: missing {missing}")
        empty = [
            name
            for name in ("term", "definition")
            if not _text_of(entry, name).strip()
        ]
        if empty:
            problems.append(f"L{number}: empty {' and '.join(empty)}")

    counts = {identifier: 0 for identifier in GLOSSARY_IDENTIFIERS}
    for _, entry in entries:
        path = urlparse(_text_of(entry, "source_url")).path.lower()
        for identifier in GLOSSARY_IDENTIFIERS:
            if identifier in path:
                counts[identifier] += 1

    for identifier, count in counts.items():
        if count == 0:
            problems.append(
                f"{identifier}: 0 pairs. If the page soft-404ed it will be in "
                f"broken_links.csv and the site changed; otherwise the glossary "
                f"parser is broken (contract §5)."
            )

    tally = ", ".join(
        f"{identifier} {counts[identifier]}" for identifier in GLOSSARY_IDENTIFIERS
    )
    return _result(
        "glossary pairs (3 pages)",
        problems,
        f"{len(entries)} pair(s): {tally}",
        "{count} glossary problem(s); pairs found: " + tally,
    )


# --- Assigned URL coverage (contract §8) -------------------------------------

def _url_key(url: str) -> str:
    """A comparison key that survives the host rewrite and IIS case-folding.

    Three things make a raw string compare too strict. One assigned URL points at
    `dev.courts.state.de.us` and is rewritten to the production host before it is
    fetched (contract §3), so the original and the fetched form must compare
    equal. This server is IIS, so path case carries no meaning. And a fragment
    never reaches the server at all.

    Everything else — trailing slash included — is preserved: `/help/fees/` and
    `/help/fees` are different entries in the assigned list, and folding them
    together would let one hide the other's absence.
    """
    parts = urlparse(url.strip())
    host = (parts.hostname or "").lower()
    if host and host != PRODUCTION_HOST:
        # Not a normalisation of convenience: after `rewrite_host()` the corpus
        # may hold either form, and this check is about whether the *page* was
        # covered, not which hostname it was reached under.
        host = PRODUCTION_HOST
    return f"{host}{parts.path.lower()}{('?' + parts.query) if parts.query else ''}"


def check_url_coverage(
    assigned: list,
    corpus_records,
    broken_urls,
    broken_error,
) -> CheckResult:
    """Every assigned URL appears in the corpus or the broken-links CSV.

    This is the check that catches a URL that fell out of the run without
    anybody noticing — an exception swallowed mid-phase, a filtered list, a typo
    in a path. Either outcome is acceptable: indexed, or reported to the Courts'
    web team as broken. Neither is not.

    A robots-blocked URL is deliberately in *neither* file — nothing is wrong
    with a page we were asked not to fetch, so it is reported in
    `ingest_report.md` only (Req 2.2, 7.1) — and would surface here. The failure
    detail says so, because that case needs a human decision rather than a code
    change.
    """
    accounted = set()
    for _, record in corpus_records or []:
        url = _text_of(record, "url")
        if url:
            accounted.add(_url_key(url))
    for url in broken_urls or []:
        accounted.add(_url_key(url))

    missing = [url for url in assigned if _url_key(url) not in accounted]

    problems = list(missing)
    if problems:
        problems.append(
            "Each URL above is in neither corpus.jsonl nor broken_links.csv. A "
            "URL blocked by robots.txt is reported in ingest_report.md only "
            "(Req 2.2, 7.1) and lands here legitimately; anything else is a "
            "page that vanished from the run."
        )
    if broken_error is not None:
        # Worth saying either way: with the CSV absent, "accounted for" was
        # decided by the corpus alone, and Req 7.1 wants the file to exist.
        problems.append(f"broken_links.csv {broken_error} (Req 7.1 requires it).")

    indexed = len(assigned) - len(missing)
    return _result(
        "assigned URL coverage",
        problems,
        f"all {len(assigned)} assigned URL(s) accounted for in corpus.jsonl or "
        f"broken_links.csv",
        "{count} problem(s): "
        + f"{indexed}/{len(assigned)} assigned URL(s) accounted for",
    )


# --- Orchestration -----------------------------------------------------------

@dataclass
class Paths:
    """Where the five inputs live. Overridable so fixtures never touch `data/`."""

    corpus: str = CORPUS_PATH
    vectors: str = VECTORS_PATH
    glossary: str = GLOSSARY_PATH
    broken_links: str = BROKEN_LINKS_PATH
    urls: str = URL_LIST_PATH


# Checks that cannot run without a readable corpus, in report order.
_CORPUS_DEPENDENT = (
    f"corpus schema ({len(CORPUS_FIELDS)} fields)",
    "court enum",
    "section enum",
    "page_type enum",
    "non-empty text",
    "citation fields (url, title)",
    "corpus/vector row alignment",
    "fee pages carry dollar amounts",
    "assigned URL coverage",
)


def validate(paths: Paths) -> list:
    """Run every check and return the results in report order.

    Nothing short-circuits. An operator fixing a run wants the whole list in one
    pass, and the checks are independent enough that a later one is still
    meaningful after an earlier one fails — a corpus with a bad `court` value can
    still be perfectly row-aligned.
    """
    results = []

    corpus_records, corpus_error = _load_corpus(paths.corpus)
    if corpus_error is not None:
        results.append(
            CheckResult(
                "corpus file",
                FAIL,
                f"{paths.corpus} {corpus_error}",
            )
        )
    else:
        results.append(
            CheckResult(
                "corpus file",
                PASS,
                f"{len(corpus_records)} line(s) of valid JSON in {paths.corpus}",
            )
        )

    if corpus_records is None:
        results.extend(
            _skipped(name, f"not checked: {paths.corpus} did not load")
            for name in _CORPUS_DEPENDENT
        )
        # The glossary is a standalone artifact — nothing in it is row-aligned to
        # the corpus — so it is still worth checking when the corpus is missing.
        results.append(_glossary_result(paths))
        return results

    results.append(check_corpus_schema(corpus_records))
    results.append(check_court_enum(corpus_records))
    results.append(check_section_enum(corpus_records))
    results.append(check_page_type_enum(corpus_records))
    results.append(check_non_empty_text(corpus_records))
    results.append(check_citation_fields(corpus_records))

    row_count, vectors_error = _load_vector_rows(paths.vectors)
    if vectors_error is not None:
        results.append(
            CheckResult(
                "corpus/vector row alignment",
                FAIL,
                f"{paths.vectors} {vectors_error}",
            )
        )
    else:
        results.append(check_row_alignment(len(corpus_records), row_count))

    results.append(check_fee_dollar_amounts(corpus_records))
    results.append(_glossary_result(paths))

    assigned, urls_error = _load_assigned_urls(paths.urls)
    if urls_error is not None:
        results.append(
            CheckResult(
                "assigned URL coverage",
                FAIL,
                f"{paths.urls} {urls_error}",
            )
        )
    else:
        broken_urls, broken_error = _load_broken_link_urls(paths.broken_links)
        results.append(
            check_url_coverage(assigned, corpus_records, broken_urls, broken_error)
        )

    return results


def _glossary_result(paths: Paths) -> CheckResult:
    """Load the glossary and check it, reporting a load failure as the check."""
    entries, error = _load_glossary(paths.glossary)
    if error is not None:
        return CheckResult(
            "glossary pairs (3 pages)",
            FAIL,
            f"{paths.glossary} {error}",
        )
    return check_glossary_pairs(entries)


# --- Output ------------------------------------------------------------------

def render(results: list, paths: Paths) -> str:
    """Format the per-check breakdown and the final verdict.

    One line per check, aligned so the status column can be skimmed, with
    offending items indented under any check that failed. Detail lists are capped
    at `DETAIL_LIMIT` items: forty bad lines are forty instances of one bug, and
    burying the other nine checks under them makes the report less useful.
    """
    width = max(len(result.name) for result in results)
    failures = [result for result in results if result.failed]
    skipped = [result for result in results if result.status == SKIP]
    noted = [result for result in results if result.status == NOTE]
    passed = [result for result in results if result.clean]

    lines = [
        "Corpus validation — Delaware Courts knowledge base",
        f"  corpus:        {paths.corpus}",
        f"  vectors:       {paths.vectors}",
        f"  glossary:      {paths.glossary}",
        f"  broken links:  {paths.broken_links}",
        f"  assigned URLs: {paths.urls}",
        "",
    ]

    for result in results:
        lines.append(
            f"[{result.status}] {result.name.ljust(width)}  {result.summary}"
        )
        for detail in result.details[:DETAIL_LIMIT]:
            lines.append(f"         - {detail}")
        remaining = len(result.details) - DETAIL_LIMIT
        if remaining > 0:
            lines.append(f"         ... and {remaining} more")

    lines.append("")
    verdict = FAIL if failures else PASS
    tally = f"{len(passed)}/{len(results)} check(s) passed"
    if noted:
        tally += f", {len(noted)} with notes"
    if skipped:
        tally += f", {len(skipped)} skipped"
    if failures:
        tally += f", {len(failures)} failed"
    lines.append(f"{verdict}  ({tally})")

    if failures:
        lines.append(
            "Fix the failures above and re-run. The corpus should not be "
            "committed or uploaded while any check fails."
        )

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface: five path overrides plus `--data-dir`."""
    parser = argparse.ArgumentParser(
        prog="python scripts/validate_corpus.py",
        description=(
            "Validate the published knowledge base artifacts: corpus schema, "
            "corpus/vector row alignment, fee-page dollar amounts, glossary "
            "pairs, and assigned URL coverage. Extends the SCRAPING_CONTRACT.md "
            "§7 validator to the artifacts this pipeline publishes."
        ),
        epilog=(
            "Exits 0 on PASS and 1 on FAIL, so this can gate a commit. Defaults "
            "read the artifacts in data/; --data-dir points the whole set "
            "somewhere else, which is how fixtures are validated without "
            "touching a real run."
        ),
    )
    parser.add_argument(
        "--data-dir",
        metavar="DIR",
        help=(
            "Directory holding all five artifacts under their standard file "
            "names. Individual overrides below win over this."
        ),
    )
    parser.add_argument("--corpus", metavar="PATH", help=f"default: {CORPUS_PATH}")
    parser.add_argument("--vectors", metavar="PATH", help=f"default: {VECTORS_PATH}")
    parser.add_argument("--glossary", metavar="PATH", help=f"default: {GLOSSARY_PATH}")
    parser.add_argument(
        "--broken-links", metavar="PATH", help=f"default: {BROKEN_LINKS_PATH}"
    )
    parser.add_argument("--urls", metavar="PATH", help=f"default: {URL_LIST_PATH}")
    return parser


def paths_from_args(args: argparse.Namespace) -> Paths:
    """Resolve `--data-dir` and the individual overrides into a `Paths`.

    `--data-dir` is applied by taking each default's *basename*, so a fixture
    directory only has to use the standard file names. An explicit override
    always wins, which is what makes a mixed set possible: real assigned URLs
    against a fixture corpus.
    """
    defaults = Paths()

    def resolve(explicit, default: str) -> str:
        if explicit:
            return explicit
        if args.data_dir:
            return os.path.join(args.data_dir, os.path.basename(default))
        return default

    return Paths(
        corpus=resolve(args.corpus, defaults.corpus),
        vectors=resolve(args.vectors, defaults.vectors),
        glossary=resolve(args.glossary, defaults.glossary),
        broken_links=resolve(args.broken_links, defaults.broken_links),
        urls=resolve(args.urls, defaults.urls),
    )


def main(argv=None) -> int:
    """Validate, print the breakdown, and return the exit status."""
    args = build_parser().parse_args(argv)
    paths = paths_from_args(args)
    results = validate(paths)
    print(render(results, paths))
    return 1 if any(result.failed for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
