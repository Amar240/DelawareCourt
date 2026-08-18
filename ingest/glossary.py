"""Glossary page parsing: turn court glossary HTML into `Term - definition` entries.

The three glossary pages (`ccpglossary`, `fcglossary`, `jpglossary`) are the
highest-value content in the corpus — they are how the assistant answers
`pfa meaning`, `prothonotary`, and `arraignment meaning` (contract §5), three of
the highest-volume, worst-converting queries in the Courts' search data. So this
module parses the markup directly rather than reusing the general text
extraction: the bold term markup is the most reliable boundary signal on the
page and trafilatura throws it away.

Every page groups entries under single-letter headings and marks each entry as a
bold term followed by a separator and a definition:

    <h2 id="A">A</h2>
    <p><strong>Affidavit</strong> - a written statement of facts sworn to ...</p>

Contract §5 gives the canonical text form as `Term - definition`, split on the
**first** ` - ` only, because definitions contain further dashes. The live pages
also use a colon form (`<strong>ACQUITTAL:</strong> A finding of not guilty`) on
the Family Court and Court of Common Pleas glossaries, so the parser takes the
bold element as the term boundary when one is present and falls back to the
first-` - ` text split when it is not. Both paths keep the contract's guarantee
that a separator inside a definition is never treated as the split point.

Requirements 11.1, 11.2, 11.3.
"""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urlparse

from bs4 import BeautifulSoup, NavigableString, Tag

from ingest.config import GLOSSARY_IDENTIFIERS
from ingest.models import GlossaryEntry, RunContext

# Warning name emitted when a glossary page parses to nothing (Req 11.2). Named
# so the report can be grepped: a silent empty glossary is the worst outcome here.
ZERO_PAIRS_WARNING = "GLOSSARY_ZERO_PAIRS"

# Canonical separator (contract §5) plus the en/em dash variants the CMS emits.
_DASH_SEPARATORS = (" - ", " \u2013 ", " \u2014 ")

# Separator characters allowed between a bold term and its definition.
_LEADING_SEPARATORS = ":-\u2013\u2014"

# Non-content elements. Nav and menu markup contains pipe-delimited A|B|C letter
# jump lists that otherwise parse into garbage entries.
_STRIP_TAGS = ["script", "style", "noscript", "nav", "header", "footer", "form"]

# A single-letter section heading: "A", "XYZ", "U - V", "W - Z".
_LETTER_HEADING = re.compile(r"^[A-Z](\s*[-\u2013/,&]?\s*[A-Z])*$")

_BLOCK_TAGS = ["p", "li", "dd"]
_HEADING_TAGS = ["h1", "h2", "h3", "h4"]
_BOLD_TAGS = ["strong", "b"]

# PROTOTYPE: sanity bound on a term. Real terms on these pages top out near 40
# characters ("Alias Request for Service"); anything longer is a mis-split.
_MAX_TERM_CHARS = 80


def is_glossary_page(url: str) -> bool:
    """True when the URL path contains a `GLOSSARY_IDENTIFIERS` value (Req 11.1)."""
    path = urlparse(url).path.lower()
    return any(identifier in path for identifier in GLOSSARY_IDENTIFIERS)


def parse_glossary(
    html: str,
    court: str,
    source_url: str,
    ctx: Optional[RunContext] = None,
) -> list[GlossaryEntry]:
    """Parse a glossary page into `term`/`definition` pairs (Req 11.2, 11.3).

    Blocks before the first single-letter heading are ignored so the letter jump
    navigation never becomes an entry. A page that yields nothing appends a
    named warning to `ctx.warnings` and returns an empty list rather than
    raising — a broken glossary must be loud in the report but must not take the
    rest of the run down with it.
    """
    entries: list[GlossaryEntry] = []
    seen: set = set()

    for term, definition in _iter_pairs(html):
        key = (term.lower(), definition.lower())
        if key in seen:
            continue
        seen.add(key)
        entries.append(
            GlossaryEntry(
                term=term,
                definition=definition,
                court=court,
                source_url=source_url,
            )
        )

    if not entries and ctx is not None:
        ctx.warnings.append(
            "{name}: {url} produced zero term/definition pairs".format(
                name=ZERO_PAIRS_WARNING, url=source_url
            )
        )

    return entries


# --- Internals ---------------------------------------------------------------

def _iter_pairs(html: str):
    """Yield `(term, definition)` from every entry block, in document order."""
    soup = _soup(html)
    if soup is None:
        return

    for tag in soup.find_all(_STRIP_TAGS):
        tag.decompose()

    elements = soup.find_all(_HEADING_TAGS + _BLOCK_TAGS)

    # Pass 1 skips everything before the first letter heading. If the page has
    # no letter headings the structure is not what the contract describes, so
    # pass 2 scans every block instead of reporting an empty glossary.
    for require_heading in (True, False):
        found_any = False
        started = not require_heading
        for element in elements:
            if element.name in _HEADING_TAGS:
                if require_heading and _is_letter_heading(element):
                    started = True
                continue
            if not started:
                continue
            pair = _parse_block(element)
            if pair is not None:
                found_any = True
                yield pair
        if found_any or not require_heading:
            return


def _soup(html: str) -> Optional[BeautifulSoup]:
    if not html or not html.strip():
        return None
    # lxml closes an unclosed <p> the way a browser does, which matters: the
    # Family Court page nests <p> inside <p>, and html.parser would report the
    # outer block's text twice.
    for parser in ("lxml", "html.parser"):
        try:
            return BeautifulSoup(html, parser)
        except Exception:  # pragma: no cover - missing parser only
            continue
    return None


def _is_letter_heading(heading: Tag) -> bool:
    text = _normalize(heading.get_text())
    return bool(text) and len(text) <= 8 and bool(_LETTER_HEADING.match(text))


def _parse_block(block: Tag):
    """Return `(term, definition)` for one entry block, or None to skip it."""
    bold = _leading_bold(block)
    if bold is not None:
        raw_after = _text_after(bold, block)
        bold_text = _normalize(bold.get_text())
        remainder = _normalize(raw_after)
        term = bold_text.rstrip(_LEADING_SEPARATORS).strip()
        definition = _strip_leading_separator(remainder)
        separators = tuple(_LEADING_SEPARATORS)
        # The separator sits either inside the bold element ("ACQUITTAL:") or
        # right after it ("Acquit</strong> - to clear"). Either is trustworthy.
        clean = bold_text.rstrip().endswith(separators) or remainder[:1] in separators
        if term and definition and clean:
            return term, definition
        # The bold element stops short of the real separator — the Justice of the
        # Peace page has `<strong>Supreme Court (Delaware</strong>) - the ...`.
        # The contract's text form recovers the intended boundary.
        pair = _split_on_dash(bold.get_text() + raw_after)
        if pair is not None:
            return pair
        if term and definition:
            return term, definition
        return None

    # No bold term: use the contract's text form. Nested blocks are skipped here
    # because their text belongs to the inner block, not this one.
    if block.find(_BLOCK_TAGS) is not None:
        return None
    return _split_on_dash(_normalize(block.get_text()))


def _split_on_dash(text: str):
    """Split `Term - definition` on the **first** separator only (contract §5)."""
    text = _normalize(text)
    for separator in _DASH_SEPARATORS:
        head, found, tail = text.partition(separator)  # partition = first only
        if not found:
            continue
        term = head.strip()
        definition = tail.strip()
        if not term or not definition or len(term) > _MAX_TERM_CHARS:
            return None
        if "|" in term:  # letter jump navigation, not an entry
            return None
        return term, definition
    return None


def _leading_bold(block: Tag) -> Optional[Tag]:
    """The bold element opening the block, or None if text comes first."""
    for node in block.children:
        if isinstance(node, NavigableString):
            if _normalize(str(node)):
                return None
            continue
        if not isinstance(node, Tag):
            continue
        if node.name in _BOLD_TAGS:
            return node
        return None
    return None


def _text_after(bold: Tag, block: Tag) -> str:
    """Text between the bold term and the end of its block.

    Stops at a nested block element so a `<p>` opened inside this one does not
    donate its definition to this entry.
    """
    parts = []
    for sibling in bold.next_siblings:
        if isinstance(sibling, Tag):
            if sibling.name in _BLOCK_TAGS:
                break
            parts.append(sibling.get_text())
        elif isinstance(sibling, NavigableString):
            parts.append(str(sibling))
    text = "".join(parts)
    if text.strip():
        return text
    # Bold wrapped the whole line: reuse the block text minus the term.
    remainder = _normalize(block.get_text())
    term = _normalize(bold.get_text())
    if remainder.startswith(term):
        return remainder[len(term):]
    return ""


def _strip_leading_separator(text: str) -> str:
    text = text.lstrip()
    if text[:1] in _LEADING_SEPARATORS:
        text = text[1:]
    return text.strip()


def _normalize(text: str) -> str:
    """Collapse HTML indentation, newlines, and non-breaking spaces to spaces."""
    return re.sub(r"\s+", " ", text.replace("\u00a0", " ")).strip()
