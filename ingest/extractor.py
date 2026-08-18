"""Content extraction: strip boilerplate, extract text preserving tables and
lists, clean titles/headings, derive page metadata, and assemble the
`PageRecord` per successfully fetched page.

Glossary pages are detected here and parsed by `ingest.glossary`.
"""

from __future__ import annotations

import posixpath
import re
from hashlib import sha1
from urllib.parse import unquote, urlparse

import trafilatura
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from .config import (
    COURT_MAP,
    GENERAL_TOPIC,
    GLOSSARY_IDENTIFIERS,
    JUNK_HEADINGS,
    MIN_CHAR_COUNT,
    ROOT_SECTION,
    SECTIONS,
    TITLE_STRIP_PATTERNS,
)
from .glossary import is_glossary_page, parse_glossary
from .models import FetchResult, GlossaryEntry, PageRecord, RunContext, page_id_for

# --- Boilerplate -------------------------------------------------------------

# CSS selectors removed before fallback extraction (Req 8.1). `nav`/`header`/
# `footer` cover the semantic markup; the attribute-substring selectors cover
# this site's older .aspx markup, which wraps the same chrome in divs named
# `breadcrumb`, `MainMenu`, `sidebar`, and similar. Substring matching is
# deliberately broad: over-stripping chrome is cheaper than polluting every
# chunk with the site menu.
BOILERPLATE_SELECTORS = (
    "script",
    "style",
    "noscript",
    "template",
    "iframe",
    "nav",
    "header",
    "footer",
    "[role=navigation]",
    "[role=banner]",
    "[role=contentinfo]",
    "[role=search]",
    '[class*="breadcrumb" i]',
    '[id*="breadcrumb" i]',
    '[class*="nav" i]',
    '[id*="nav" i]',
    '[class*="menu" i]',
    '[id*="menu" i]',
    '[class*="sidebar" i]',
    '[id*="sidebar" i]',
    '[class*="skip" i]',
    '[class*="footer" i]',
    '[id*="footer" i]',
    '[class*="header" i]',
    '[id*="header" i]',
)

# Content roots tried in order before falling back to <body> (Req 8.1).
CONTENT_ROOT_SELECTORS = (
    "main",
    "[role=main]",
    "#content",
    "#mainContent",
    "#MainContent",
    '[class*="maincontent" i]',
    '[class*="content" i]',
    "article",
)

_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")

# Blocks whose text is emitted whole rather than recursed into.
_TEXT_BLOCK_TAGS = _HEADING_TAGS + ("p", "pre", "blockquote", "dt", "dd", "caption", "figcaption")

# Never contribute text, even if boilerplate stripping missed them.
_SKIP_TAGS = ("script", "style", "noscript", "template", "iframe", "svg", "select", "option", "button")

# --- Title and headings ------------------------------------------------------

# Only h1 + h2 land in `headings` (contract §4). h3-h6 are section-internal and
# would swamp the list.
_KEPT_HEADING_TAGS = ("h1", "h2")

# Junk headings are compared case-folded, so a site rendering "Menu" instead of
# "MENU" is still dropped.
_JUNK_HEADINGS_FOLDED = frozenset(entry.strip().casefold() for entry in JUNK_HEADINGS)

# PROTOTYPE: heuristic detection of the site's missing-space defect
# ("Justiceof the Peace Court"). Matches a capitalised word glued to a following
# short function word. This is a *reporting* signal only — contract §4 forbids
# repairing the text — so a false positive costs one warning line and nothing
# else. Good enough for 60 known pages, not a general word segmenter.
_MISSING_SPACE_RE = re.compile(r"\b[A-Z][a-z]{3,}(?:of|the|and|for|with)\b")

# Real English words the regex above would otherwise flag.
_MISSING_SPACE_ALLOWLIST = frozenset(
    {
        "proof",
        "aloof",
        "understand",
        "command",
        "demand",
        "husband",
        "thousand",
        "island",
        "breathe",
        "clothe",
        "soothe",
    }
)


# --- Metadata constants ------------------------------------------------------

# Court prefixes tried longest-first so a longer key always wins over a shorter
# one that happens to share its opening characters. Matching is case-folded.
_COURT_PREFIXES = tuple(sorted(COURT_MAP, key=len, reverse=True))

_GLOSSARY_STEMS = tuple(identifier.casefold() for identifier in GLOSSARY_IDENTIFIERS)

# PROTOTYPE: page_type keyword sets, tuned against the 60 assigned URLs.
# They classify this corpus correctly; they are not a general classifier.
_PROCEDURE_TOPICS = frozenset(
    {
        "proceedings",
        "judgments",
        "changename",
        "garagekeeper",
        "landlordtenant",
        "licensesregistrations",
    }
)

_FEE_KEYWORDS = ("fee schedule", "filing fee", "court costs", "fees and filings")
_FAQ_KEYWORDS = ("frequently asked question", "faqs")
_PROCEDURE_KEYWORDS = (
    "you must file",
    "how to",
    "step ",
    "procedure",
    "hearing",
    "trial",
    "complaint",
    "petition",
    "deadline",
    "appeal",
)


def _warn(context: RunContext | None, message: str) -> None:
    """Record a recoverable extraction problem for the Run_Report (Req 8.4).

    Extraction never raises on a single page: a page with partial content is
    more useful than an aborted run, and the warning is what makes the
    degradation visible instead of silent.
    """
    if context is not None:
        context.warnings.append(message)


def _collapse(text: str) -> str:
    """Collapse all whitespace runs (including \\r\\n) to single spaces and trim."""
    return " ".join(text.split())


# --- Public API --------------------------------------------------------------

def extract_content(
    html: str,
    url: str | None = None,
    context: RunContext | None = None,
) -> str:
    """Return the page's meaningful text, boilerplate removed (Req 8.1, 8.2).

    Primary path is `trafilatura.extract(html, include_tables=True,
    include_links=False)` exactly as scraping contract §4 specifies — fee pages
    are almost entirely tables, so `include_tables` is not optional. When
    trafilatura returns nothing (it discards pages whose real content sits
    inside the layout tables this site still uses), fall back to a manual
    BeautifulSoup pass that keeps table and list structure.

    Failures are recorded on `context.warnings` and never raised (Req 8.4).
    """
    if not html or not html.strip():
        _warn(context, f"empty HTML passed to extractor: {url or '<unknown url>'}")
        return ""

    text = ""
    try:
        extracted = trafilatura.extract(html, include_tables=True, include_links=False)
        text = (extracted or "").strip()
    except Exception as exc:  # trafilatura raising is a page-level problem, not a run-level one
        _warn(context, f"trafilatura extraction failed for {url or '<unknown url>'}: {exc}")

    if text:
        return text

    _warn(
        context,
        f"trafilatura returned no content for {url or '<unknown url>'}; "
        "used BeautifulSoup fallback extraction",
    )
    return fallback_extract(html, url=url, context=context)


def fallback_extract(
    html: str,
    url: str | None = None,
    context: RunContext | None = None,
) -> str:
    """Manual extraction with the `lxml` parser, preserving tables and lists.

    Strips nav/header/footer/breadcrumb/script/style first (Req 8.1), then walks
    the content root in document order so headings stay attached to the text
    that follows them — the chunker relies on that ordering.
    """
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception as exc:
        _warn(context, f"HTML parse failed for {url or '<unknown url>'}: {exc}")
        return ""

    strip_boilerplate(soup, url=url, context=context)
    root = _content_root(soup)
    if root is None:
        _warn(context, f"no content root found for {url or '<unknown url>'}")
        return ""

    blocks: list[str] = []
    try:
        _render_node(root, blocks)
    except Exception as exc:
        # Keep whatever was collected before the failure (Req 8.4).
        _warn(
            context,
            f"fallback extraction stopped early for {url or '<unknown url>'}: {exc}; "
            "continuing with partial content",
        )

    return "\n".join(block for block in blocks if block).strip()


def strip_boilerplate(
    soup: BeautifulSoup,
    url: str | None = None,
    context: RunContext | None = None,
) -> int:
    """Remove chrome elements in place; return how many were removed (Req 8.1).

    Each selector is applied independently so one unsupported or malformed
    selector cannot cost us the rest of the cleaning (Req 8.4).
    """
    removed = 0
    for selector in BOILERPLATE_SELECTORS:
        try:
            for element in soup.select(selector):
                element.decompose()
                removed += 1
        except Exception as exc:
            _warn(
                context,
                f"boilerplate removal failed for selector {selector!r} on "
                f"{url or '<unknown url>'}: {exc}; continuing with partial content",
            )

    try:
        for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
            comment.extract()
    except Exception as exc:
        _warn(
            context,
            f"comment removal failed on {url or '<unknown url>'}: {exc}; "
            "continuing with partial content",
        )

    return removed


def clean_title(
    html: str | BeautifulSoup | Tag,
    url: str | None = None,
    context: RunContext | None = None,
) -> str:
    """Return the page title with site suffix and whitespace noise removed (Req 8.3).

    Titles arrive from this site wrapped across lines with a chained suffix, e.g.
    contract §4's example::

        "Fees and Filings for the Delaware Justice of the Peace Court - \\r\\n
            Help & Support\\r\\n        - Delaware Courts - State of Delaware"

    Collapse whitespace first — the suffix markers only become contiguous once
    the newlines are gone — then cut everything from the earliest
    `TITLE_STRIP_PATTERNS` match onward, leaving
    `"Fees and Filings for the Delaware Justice of the Peace Court"`.

    Falls back to the first `<h1>` when `<title>` is missing or reduces to
    nothing but suffix. Returns `""` when neither is available; the chunker
    treats a missing title as fatal (Req 13.2), so it is not this function's job
    to invent one.
    """
    soup = _ensure_soup(html, url=url, context=context)
    if soup is None:
        return ""

    title = ""
    try:
        title_tag = soup.title
    except Exception:  # malformed markup can make attribute access raise
        title_tag = None

    if title_tag is not None:
        title = _strip_title_suffix(_collapse(title_tag.get_text(" ")))

    if title:
        return title

    heading = _first_heading_text(soup)
    if heading:
        _warn(
            context,
            f"no usable <title> for {url or '<unknown url>'}; "
            "used first <h1> as title",
        )
        return heading

    _warn(context, f"no <title> or <h1> found for {url or '<unknown url>'}")
    return ""


def clean_headings(
    html: str | BeautifulSoup | Tag,
    url: str | None = None,
    context: RunContext | None = None,
) -> list[str]:
    """Return cleaned `h1` + `h2` heading text in document order (Req 8.3).

    Per contract §4: h1 and h2 only, whitespace collapsed, and any heading in
    `JUNK_HEADINGS` (`MENU`, `Navigation`, empty) dropped — those come from the
    site chrome, not the content. Exact duplicates are dropped as well, since
    repeated chrome headings add nothing to a citation.

    The site also ships headings with missing spaces (`"Justiceof the Peace
    Court"`). Contract §4 is explicit that this is a site defect and must NOT be
    repaired here — silently rewriting it would put words in the Courts' mouths.
    Detected occurrences produce a single warning per page and the text is
    emitted unchanged.
    """
    soup = _ensure_soup(html, url=url, context=context)
    if soup is None:
        return []

    try:
        found = soup.find_all(_KEPT_HEADING_TAGS)
    except Exception as exc:
        _warn(context, f"heading extraction failed for {url or '<unknown url>'}: {exc}")
        return []

    headings: list[str] = []
    seen: set[str] = set()
    for tag in found:
        text = _collapse(tag.get_text(" "))
        if text.casefold() in _JUNK_HEADINGS_FOLDED:
            continue
        if text in seen:
            continue
        seen.add(text)
        headings.append(text)

    defective = [text for text in headings if _has_missing_space_defect(text)]
    if defective:
        # One warning per page, not per heading (task 4.2).
        _warn(
            context,
            f"site missing-space defect in headings on {url or '<unknown url>'}: "
            f"{defective}; left unmodified per contract §4",
        )

    return headings


# --- Metadata derivation -----------------------------------------------------

def derive_section(url: str, context: RunContext | None = None) -> str:
    """Return the first path segment — the corpus's top-level facet.

    `/help/fees/jpfees.aspx` is `help`, `/aoc/ada.aspx` is `aoc`,
    `/locations/ccp_kt.aspx` is `locations`. The site root, which has no path
    segments at all, is `ROOT_SECTION` (`"root"`).

    An unrecognised segment is returned *verbatim* rather than bucketed as
    `other`. `SECTIONS` is the enum the validator enforces, so a URL from a
    section nobody has seen fails validation with its real name attached and gets
    added to the enum deliberately. Masking it would hide the one thing worth
    knowing: that the assigned list grew a section the pipeline was not written
    for.

    A root-level *file* (`/index.aspx` — a single segment carrying an extension)
    is also `root`: the page sits at the site root, and naming a section after a
    single file would invent a facet with one member. No assigned URL currently
    takes that shape.
    """
    segments = _path_segments(url)
    if not segments:
        return ROOT_SECTION

    first = segments[0]
    slug = _segment_slug(first)
    if not slug:
        return ROOT_SECTION

    if len(segments) == 1 and _has_extension(first):
        return ROOT_SECTION

    if slug not in SECTIONS:
        _warn(
            context,
            f"unknown section {slug!r} in {url or '<unknown url>'}; recorded as-is. "
            f"Add it to config.SECTIONS if the assigned list gained a new section.",
        )

    return slug


def derive_topic(url: str, context: RunContext | None = None) -> str:
    """Return the path segment *after* the section segment (Req 9.2).

    Topic is scoped within a section rather than being a global vocabulary: it is
    always the second path segment, whatever the first one is. So
    `/help/fees/jpfees.aspx` gives `fees` and `/aoc/ada.aspx` gives `ada`, where
    the older `/help/`-only rule collapsed every non-`/help/` page — 207 of the
    308 assigned URLs — into `general` and made topic filtering useless across
    two-thirds of the corpus.

    Any file extension is stripped, so a topic reads the same whether it comes
    from a directory segment or a filename: `/help/fees/` and `/aoc/fees.aspx`
    both give `fees`. That also fixes the old rule's rough edge on
    `/help/ccp_civil.aspx`, which used to yield the literal `ccp_civil.aspx`.

    Falls back to `GENERAL_TOPIC` when there is no second segment (`/help/`,
    `/aoc/`, `/rules/`), so `topic` is never empty in the corpus. That is the
    expected shape for a section root — 14 of the assigned URLs — and is
    deliberately not warned about.

    In flat sections every page sits directly under the section root, so topic
    degenerates to a per-page slug there (all 40 `/locations/` pages get a
    distinct topic). That is honest — those sections have no intermediate
    grouping to report — but it means `section` is the facet to filter on for
    them, and `topic` is closer to a page identifier.
    """
    segments = _path_segments(url)
    if len(segments) < 2:
        # Not warned: a section root (`/aoc/`, `/rules/`) legitimately has no
        # second segment, and 14 of the assigned URLs take that shape. Warning
        # on the documented normal case would put 14 lines of noise in every
        # Run_Report and train an operator to skip the warnings section.
        return GENERAL_TOPIC

    # Defensive: `_path_segments` already drops empty segments, and `splitext`
    # keeps a leading dot as part of the name (`.aspx` stays `.aspx`), so no real
    # segment normalises to nothing. The guard stays because "topic is never
    # empty" is an invariant the validator's enum check leans on, and a silent
    # empty string here would surface as a confusing enum failure instead.
    return _segment_slug(segments[1]) or GENERAL_TOPIC


def derive_court(url: str, context: RunContext | None = None) -> str:
    """Return the court code from a case-insensitive filename prefix (Req 9.3, 9.4).

    Court comes from the *filename*, not a path segment: `/help/fees/jpfees.aspx`
    is `jp` and `/help/judgments/ccp.aspx` is `ccp`, even though both sit under a
    topic directory shared by several courts.

    Prefixes are tried longest-first so `family` wins over a shorter competing
    key rather than depending on `COURT_MAP` iteration order.

    Returns `general` when no prefix matches (`garagerule.aspx`, `gov.aspx`,
    `natlinks.aspx`) or the URL is directory-style with no filename.
    """
    filename = _filename(url).casefold()
    if not filename:
        return "general"

    for prefix in _COURT_PREFIXES:
        if filename.startswith(prefix):
            return COURT_MAP[prefix]

    return "general"


def derive_page_type(url: str, text: str = "", context: RunContext | None = None) -> str:
    """Classify the page into one of the seven `page_type` values (Req 9.5, 9.6).

    Directory-style URLs (path ends with `/`) are `index` — on this site those
    are landing pages that link to the real content (Req 9.6).

    PROTOTYPE: everything below the `index` rule is keyword and URL-shape
    heuristics tuned against the 60 known assigned URLs. It is not a general
    classifier: it leans on this site's filename conventions (`*fees.aspx`,
    `*glossary.aspx`, `jp_faqs.aspx`) and on topic directories, and would need
    real work before pointing it at the wider courts.delaware.gov tree.
    """
    if is_directory_url(url):
        return "index"

    stem = _filename_stem(url).casefold()
    topic = derive_topic(url)
    body = (text or "").casefold()

    # PROTOTYPE: glossary first — these three pages are the highest-value
    # content in the corpus and must never be mistaken for a procedure page.
    if any(identifier in stem for identifier in _GLOSSARY_STEMS) or "glossary" in stem:
        return "glossary"

    # PROTOTYPE: fee pages are almost entirely dollar tables, so a filename
    # containing "fee", the `fees` topic, or a body dense with `$` all qualify.
    if topic == "fees" or "fee" in stem:
        return "fee_schedule"
    if body.count("$") >= 3 and any(keyword in body for keyword in _FEE_KEYWORDS):
        return "fee_schedule"

    # PROTOTYPE: link-directory pages (`links/gov.aspx`, `links/natlinks.aspx`).
    if topic == "links" or "links" in stem:
        return "links"

    # PROTOTYPE: `jp_faqs.aspx` by filename; other pages by a question-heavy body.
    if "faq" in stem:
        return "faq"
    if any(keyword in body for keyword in _FAQ_KEYWORDS) or body.count("?") >= 5:
        return "faq"

    # PROTOTYPE: the two big topic directories are procedural by construction;
    # otherwise require two distinct process keywords so a stray "hearing"
    # mention does not reclassify an unrelated page.
    if topic in _PROCEDURE_TOPICS:
        return "procedure"
    if sum(1 for keyword in _PROCEDURE_KEYWORDS if keyword in body) >= 2:
        return "procedure"

    return "other"


def derive_language(url: str, context: RunContext | None = None) -> str:
    """Return `es` when the filename contains `-spanish`, else `en` (Req 9.7).

    Only the `-spanish` marker counts, per the requirement. One assigned URL uses
    it: `fc_criminal-spanish.aspx`.
    """
    return "es" if "-spanish" in _filename(url).casefold() else "en"


def is_directory_url(url: str) -> bool:
    """True when the URL path ends with `/` and so carries no filename (Req 9.4, 9.6).

    PROTOTYPE: strictly trailing-slash, as the requirement states. A
    filename-less URL written without the trailing slash (`/help/fees`) is
    treated as a file here; none of the 60 assigned URLs takes that shape.
    """
    path = _url_path(url)
    return path == "" or path.endswith("/")


# --- Page assembly -----------------------------------------------------------

def content_sha1(text: str) -> str:
    """Full sha1 hex digest of the extracted text — the change-detection key.

    This server returns a null `Last-Modified` on every page in the assigned
    list, so the header cannot tell a re-run whether a page changed. The hash of
    the extracted text can: same text, same digest. It hashes the *extracted*
    text rather than the raw HTML deliberately — the site's markup carries
    per-request noise (session ids, rotating banner markup) that would make a
    raw-HTML hash differ on every fetch of an unchanged page.
    """
    return sha1(text.encode("utf-8")).hexdigest()


def extract_page(
    result: FetchResult,
    context: RunContext | None = None,
) -> tuple[PageRecord, list[GlossaryEntry]]:
    """Build the `PageRecord` for one successful fetch, plus any glossary entries.

    Captures every field Req 9.1 asks for: source URL, title, court, section,
    topic, page_type, language, `last_modified` (passed through from the header,
    `None` on this site), `fetched_at`, and `char_count`.

    `page_id` hashes `result.url` — the URL exactly as it appears in the assigned
    list, per contract §1 — not the canonical URL, so a host rewrite cannot
    change a page's identity between runs. Metadata is derived from the canonical
    URL because that is the path the production site serves; the rewrite only
    touches the host, so both URLs agree on topic, court, and language.

    The caller is responsible for skipping non-`ok` results (`extract_all` does).
    """
    url = result.url
    canonical_url = result.canonical_url or url
    html = result.html or ""

    text = extract_content(html, url=canonical_url, context=context)
    char_count = len(text)

    soup = _ensure_soup(html, url=canonical_url, context=context)
    if soup is None:
        title, headings = "", []
    else:
        # One parse feeds both: re-parsing the document per metadata field would
        # double the extractor's cost for no gain.
        title = clean_title(soup, url=canonical_url, context=context)
        headings = clean_headings(soup, url=canonical_url, context=context)

    court = derive_court(canonical_url, context=context)
    is_glossary = is_glossary_page(canonical_url) or is_glossary_page(url)
    page_type = derive_page_type(canonical_url, text, context=context)
    if is_glossary and page_type != "glossary":
        # `is_glossary` is the authority (Req 11.1): it matches a
        # GLOSSARY_IDENTIFIERS value anywhere in the path, while page_type's
        # filename-stem heuristic can miss a glossary that lives in a directory
        # (`/help/ccpglossary/default.aspx`). Keeping the two disagreeing would
        # let a glossary page be filtered as a `procedure` at retrieval time.
        page_type = "glossary"

    # Suspect pages are flagged and still indexed, never excluded (Req 10.1,
    # 10.3). A 40-character stub is usually a real page whose content moved, and
    # dropping it would silently shrink coverage; the Run_Report entry (Req 10.2)
    # is what gets it reviewed.
    is_suspect = char_count < MIN_CHAR_COUNT
    if is_suspect and context is not None:
        context.suspect_pages.append((url, char_count))

    http_status = result.http_status
    if http_status is None:
        _warn(context, f"missing http_status on successful fetch of {url}; recorded as 0")
        http_status = 0

    record = PageRecord(
        page_id=page_id_for(url),
        url=url,
        canonical_url=canonical_url,
        title=title,
        court=court,
        section=derive_section(canonical_url, context=context),
        topic=derive_topic(canonical_url, context=context),
        language=derive_language(canonical_url, context=context),
        page_type=page_type,
        http_status=http_status,
        last_modified=result.last_modified,
        fetched_at=result.fetched_at,
        content_sha1=content_sha1(text),
        char_count=char_count,
        headings=headings,
        text=text,
        is_glossary=is_glossary,
        is_suspect=is_suspect,
    )

    entries: list[GlossaryEntry] = []
    if is_glossary:
        # PROTOTYPE: the design's traceability matrix puts `parse_glossary` in
        # extractor.py; it lives in ingest/glossary.py instead because that
        # parser works off the raw bold-term markup this module has already
        # thrown away, and it is the corpus's highest-value content (contract
        # §5). extractor.py delegates rather than duplicating it.
        entries = parse_glossary(html, court, canonical_url, ctx=context)

    return record, entries


def extract_all(
    fetch_results: list[FetchResult],
    context: RunContext | None = None,
) -> tuple[list[PageRecord], list[GlossaryEntry]]:
    """Extract every successfully fetched page (Req 9.1, 10.1, 11.1).

    Any result whose `status` is not `"ok"` is skipped: soft-404s, hard failures,
    robots-blocked URLs, and cache errors carry no usable body (the fetcher
    drops the HTML at the point of soft-404 detection), and letting a
    "no longer available" page through would poison the corpus (Req 17.6).
    Those results are already recorded on the context by the fetcher, so
    skipping here loses no reporting.

    A page that raises during extraction is warned about and skipped rather than
    ending the run (Req 8.4) — 59 pages plus a loud warning beats no corpus.

    Returns `(pages, glossary_entries)` in input order.
    """
    pages: list[PageRecord] = []
    glossary_entries: list[GlossaryEntry] = []

    for result in fetch_results:
        if result.status != "ok":
            continue
        if not (result.html or "").strip():
            # The fetcher only emits `ok` with a body, so this means the two
            # phases disagree — worth a warning rather than an empty record.
            _warn(context, f"fetch result for {result.url} is ok but carries no HTML; skipped")
            continue

        try:
            record, entries = extract_page(result, context=context)
        except Exception as exc:
            _warn(context, f"extraction failed for {result.url}: {exc}; page skipped")
            continue

        pages.append(record)
        glossary_entries.extend(entries)

    return pages, glossary_entries


# --- Internals ---------------------------------------------------------------

def _ensure_soup(
    html: str | BeautifulSoup | Tag,
    url: str | None = None,
    context: RunContext | None = None,
) -> BeautifulSoup | Tag | None:
    """Accept raw HTML or an already-parsed tree; return None on unusable input.

    Callers in `extract_all` already hold a parsed tree, and re-parsing 60 pages
    per metadata field is waste; callers with just a string should not have to
    care about parsing.
    """
    if isinstance(html, (BeautifulSoup, Tag)):
        return html
    if not html or not html.strip():
        _warn(context, f"empty HTML passed to extractor: {url or '<unknown url>'}")
        return None
    try:
        return BeautifulSoup(html, "lxml")
    except Exception as exc:
        _warn(context, f"HTML parse failed for {url or '<unknown url>'}: {exc}")
        return None


def _strip_title_suffix(title: str) -> str:
    """Cut from the earliest `TITLE_STRIP_PATTERNS` match onward (contract §4).

    Earliest, not first-pattern-wins: the real titles chain both suffixes
    (`... - Help & Support - Delaware Courts - State of Delaware`) and only the
    leftmost cut removes the whole tail.
    """
    cut = len(title)
    for pattern in TITLE_STRIP_PATTERNS:
        index = title.find(pattern)
        if index != -1:
            cut = min(cut, index)
        # A page whose <title> is nothing but the suffix collapses to
        # "- Delaware Courts - ..." with the leading space gone, so the
        # space-prefixed pattern no longer matches. Anchor that one case at
        # position 0; keeping the leading space everywhere else is what stops
        # "Delaware Courts" inside a real title from truncating it.
        elif title.startswith(pattern.lstrip()):
            cut = 0
    # Trailing separators survive when the suffix was written as "Title -  - ...".
    return title[:cut].strip().rstrip("-|·").strip()


def _first_heading_text(soup: BeautifulSoup | Tag) -> str:
    """Collapsed text of the first non-junk `<h1>`, else `""` (Req 8.3)."""
    try:
        candidates = soup.find_all("h1")
    except Exception:
        return ""
    for tag in candidates:
        text = _collapse(tag.get_text(" "))
        if text and text.casefold() not in _JUNK_HEADINGS_FOLDED:
            return text
    return ""


def _has_missing_space_defect(text: str) -> bool:
    """True when `text` looks like it carries the site's missing-space defect."""
    for match in _MISSING_SPACE_RE.finditer(text):
        if match.group(0).casefold() not in _MISSING_SPACE_ALLOWLIST:
            return True
    return False


def _url_path(url: str) -> str:
    """Path component of `url`, percent-decoded, with query and fragment dropped.

    A malformed URL yields `""` rather than raising: metadata derivation degrades
    to `general`/`other` instead of taking down the page (Req 8.4).
    """
    if not url:
        return ""
    try:
        return unquote(urlparse(url.strip()).path)
    except Exception:
        return ""


def _path_segments(url: str) -> list[str]:
    """Non-empty path segments of `url` in order."""
    return [segment for segment in _url_path(url).split("/") if segment]


def _filename(url: str) -> str:
    """Last path segment, or `""` for a directory-style URL (path ends with `/`)."""
    path = _url_path(url)
    if not path or path.endswith("/"):
        return ""
    return posixpath.basename(path)


def _filename_stem(url: str) -> str:
    """Filename with its extension removed (`jp_faqs.aspx` → `jp_faqs`)."""
    return posixpath.splitext(_filename(url))[0]


def _has_extension(segment: str) -> bool:
    """True when `segment` looks like a filename rather than a directory name."""
    return bool(posixpath.splitext(segment)[1])


def _segment_slug(segment: str) -> str:
    """Normalise one path segment into a facet value: extension off, case-folded.

    `Appeals` → `appeals`, `ada.aspx` → `ada`, `about-us` → `about-us`. The
    assigned list spells the same directory both ways (`/help/Appeals/` and
    `/help/appeals/`), so case-folding here is what keeps them one topic instead
    of two.

    PROTOTYPE: `splitext` treats the last dot as an extension boundary, so a
    segment with a dot inside its name (`u.s.courts`) would lose its tail. No
    assigned URL has one; a general crawler would need a real extension list.
    """
    return posixpath.splitext(segment)[0].casefold()


def _content_root(soup: BeautifulSoup) -> Tag | None:
    """First non-empty content container, else <body>, else the document."""
    for selector in CONTENT_ROOT_SELECTORS:
        try:
            candidates = soup.select(selector)
        except Exception:
            continue
        for candidate in candidates:
            if candidate.get_text(strip=True):
                return candidate
    return soup.body or soup


def _render_node(node: Tag, blocks: list[str]) -> None:
    """Append text blocks for `node`'s children in document order."""
    for child in node.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            text = _collapse(str(child))
            if text:
                blocks.append(text)
            continue
        if not isinstance(child, Tag):
            continue

        name = (child.name or "").lower()
        if name in _SKIP_TAGS:
            continue
        if name == "table":
            blocks.append(_render_table(child))
            continue
        if name in ("ul", "ol"):
            blocks.append(_render_list(child))
            continue
        if name in ("br", "hr"):
            continue
        if name in _TEXT_BLOCK_TAGS:
            text = _collapse(child.get_text(" "))
            if text:
                blocks.append(text)
            continue
        _render_node(child, blocks)


def _render_table(table: Tag) -> str:
    """Render a table as pipe-delimited rows, one row per line (Req 8.2).

    Matches trafilatura's `include_tables` shape so downstream chunking sees the
    same structure whichever path produced the text. Dollar amounts on fee pages
    live in these cells, so an empty result here is a broken extraction.
    """
    rows: list[str] = []
    for tr in table.find_all("tr"):
        cells = tr.find_all(["th", "td"], recursive=False) or tr.find_all(["th", "td"])
        values = [_collapse(cell.get_text(" ")) for cell in cells]
        if not any(values):
            continue
        rows.append("| " + " | ".join(values) + " |")
        # Mirror trafilatura's header separator so both extraction paths hand the
        # chunker the same table shape.
        header_row = len(rows) == 1 and all((cell.name or "").lower() == "th" for cell in cells)
        if header_row:
            rows.append("|" + "---|" * len(values))

    if rows:
        return "\n".join(rows)
    return _collapse(table.get_text(" "))


def _render_list(list_tag: Tag) -> str:
    """Render `<ul>`/`<ol>` items one per line, numbered for `<ol>` (Req 8.2)."""
    ordered = (list_tag.name or "").lower() == "ol"
    items = [item for item in list_tag.find_all("li", recursive=False)] or list_tag.find_all("li")

    lines: list[str] = []
    for index, item in enumerate(items, start=1):
        text = _collapse(item.get_text(" "))
        if not text:
            continue
        lines.append(f"{index}. {text}" if ordered else f"- {text}")

    if lines:
        return "\n".join(lines)
    return _collapse(list_tag.get_text(" "))
