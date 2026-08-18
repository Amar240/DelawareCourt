"""Post-ingestion spot-check: sample chunks, confirm their citations still resolve, and print them for human review."""

from __future__ import annotations

import json
import os
import random

import requests

from .config import CORPUS_PATH
from .fetcher import _HEADERS, _enforce_rate_limit, is_soft_404

# Req 20.2 asks whether a citation resolves *now*, at the end of a run. A slow
# page is a bad citation for an assistant to hand a self-represented litigant, so
# this uses a tighter timeout than the fetcher's 30s: nobody is waiting on a spot
# check, and a page that needs longer than 10s is a finding in itself.
VERIFY_TIMEOUT = 10  # seconds

# A 200 response whose body is at or under this length is treated as a failed
# verification even when no soft-404 marker matched. This server has been
# observed answering 200 with a near-empty shell, and a body this small cannot
# contain the chunk text that was cited from it. The threshold is deliberately
# generous — a real self-help page on this site runs into the tens of thousands
# of characters, so nothing legitimate lands near it.
MIN_LIVE_BODY_CHARS = 512

# How much chunk text to show per sample (Req 20.3). Enough to judge whether the
# text belongs to the cited page, short enough that five samples stay readable in
# a terminal.
TEXT_PREVIEW_CHARS = 500

_PREFIX = "VERIFY"


def _load_chunks(corpus_path: str) -> list[dict]:
    """Read `corpus.jsonl` into a list of dicts, one per line.

    Malformed lines are skipped with a warning rather than raising: verification
    is a spot check that runs *after* the artifacts are already on disk, so
    refusing to check anything because one line is unparseable would trade a
    partial answer for no answer. Blank lines are ignored.

    A missing corpus returns an empty list; `verify()` reports that as a skip.
    """
    if not os.path.isfile(corpus_path):
        return []

    chunks: list[dict] = []
    try:
        with open(corpus_path, "r", encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    print(
                        f"WARNING [{_PREFIX}]: {corpus_path} line {lineno} is not "
                        f"valid JSON ({exc}); skipped."
                    )
                    continue
                if isinstance(record, dict):
                    chunks.append(record)
                else:
                    print(
                        f"WARNING [{_PREFIX}]: {corpus_path} line {lineno} is not a "
                        f"JSON object; skipped."
                    )
    except OSError as exc:
        print(f"WARNING [{_PREFIX}]: {corpus_path} could not be read ({exc}).")
        return []

    return chunks


def sample_chunks(chunks: list[dict], sample_size: int = 5) -> list[dict]:
    """Randomly pick up to `sample_size` chunks, without replacement (Req 20.1).

    Returns every chunk when the corpus holds fewer than `sample_size` of them,
    which is the normal case for a single-page smoke run — `random.sample` would
    raise on that, and a spot check that crashes on a small corpus is worse than
    one that checks all four chunks it has.

    A non-positive `sample_size` yields nothing.
    """
    if sample_size <= 0 or not chunks:
        return []
    if len(chunks) <= sample_size:
        return list(chunks)
    return random.sample(chunks, sample_size)


def check_citation(url: str) -> str | None:
    """Return the reason this citation URL fails verification, or None if it holds.

    A citation passes only when the URL answers HTTP 200 with a body that is
    neither a soft-404 nor implausibly short (Req 20.2). Failure reasons, in the
    order they are checked:

    - `empty url` — nothing to request; a chunk should never reach the corpus
      without a citation (Property 1), so this is worth reporting loudly
    - `request failed (...)` — timeout, DNS, connection reset, malformed URL
    - `HTTP {code}` — any non-200 response, including redirects that resolved to
      an error and the 4xx a genuinely dead page returns
    - the matched soft-404 marker, or `empty_content` — the server's 200-with-a-
      dead-body behaviour (contract §3), detected with the same `is_soft_404()`
      the fetcher used, so verification cannot disagree with ingestion
    - `body too short ({n} chars)` — a 200 that carries no usable page

    Every request goes through `_enforce_rate_limit()` first and carries the
    pipeline User-Agent. These are live requests to a government web server, so
    the 1.0s courtesy interval applies here exactly as it does in the fetcher
    (Req 3.1); the AWS exemption is not relevant to this module.

    Returns a reason string on failure and None on success — the same shape as
    `is_soft_404()`, so callers can treat a truthy return as "broken, and here is
    why" in one call.
    """
    if not url or not url.strip():
        return "empty url"

    _enforce_rate_limit(url)

    try:
        response = requests.get(url, headers=_HEADERS, timeout=VERIFY_TIMEOUT)
    except requests.RequestException as exc:
        return f"request failed ({exc})"

    if response.status_code != 200:
        return f"HTTP {response.status_code}"

    # `requests` falls back to ISO-8859-1 when a text response declares no
    # charset, which mangles the curly apostrophe in "the page you're looking for
    # cannot be found" and can make a marker miss. Same guard as the fetcher.
    if response.encoding is None:
        response.encoding = response.apparent_encoding

    body = response.text or ""

    reason = is_soft_404(body)
    if reason is not None:
        return reason

    if len(body) <= MIN_LIVE_BODY_CHARS:
        return f"body too short ({len(body)} chars)"

    return None


def _print_sample(index: int, total: int, chunk: dict, reason: str | None) -> None:
    """Print one sampled chunk with its citation for human review (Req 20.3).

    Shows the citation triple (url, title, heading) and the chunk text truncated
    to `TEXT_PREVIEW_CHARS`, so a reviewer can see at a glance whether the text
    plausibly came from the page it points at. Missing fields print as
    `(missing)` rather than blank, which distinguishes a field the corpus never
    carried from one that is legitimately empty — `heading` is empty by design for
    a chunk at the start of a page.
    """
    text = str(chunk.get("text") or "")
    preview = text[:TEXT_PREVIEW_CHARS]
    truncated = " …[truncated]" if len(text) > TEXT_PREVIEW_CHARS else ""

    def field(name: str) -> str:
        value = chunk.get(name)
        if value is None:
            return "(missing)"
        value = str(value)
        return value if value else "(empty)"

    status = "OK" if reason is None else f"BROKEN — {reason}"

    print(f"\n--- sample {index}/{total}: {field('chunk_id')} [{status}] ---")
    print(f"  url:     {field('url')}")
    print(f"  title:   {field('title')}")
    print(f"  heading: {field('heading')}")
    print(f"  text:    {preview}{truncated}")


def verify(corpus_path: str = CORPUS_PATH, sample_size: int = 5) -> None:
    """Spot-check the corpus: sample chunks, confirm their citations resolve, print them.

    The last phase of a run and the only one aimed at a human rather than at a
    file. It randomly samples `sample_size` chunks (Req 20.1), requests each
    chunk's `url` and rejects anything that is not a live 200 (Req 20.2), prints
    the chunk text with its citation for review (Req 20.3), and warns per broken
    citation (Req 20.4) before a closing pass/fail line.

    Never raises and never exits: a failed citation is a finding to report, not a
    reason to fail a run whose artifacts are already written. An absent or empty
    corpus prints a skip notice — that is a problem the earlier phases and the
    Run_Report already own, and re-failing it here would only obscure them.

    Output goes to stdout in full, warnings included, so the whole spot check
    reads as one ordered block instead of interleaving across two streams.
    """
    chunks = _load_chunks(corpus_path)

    if not chunks:
        print(
            f"[{_PREFIX}] No chunks found in {corpus_path}; verification skipped."
        )
        return

    sample = sample_chunks(chunks, sample_size)
    total = len(sample)

    print(
        f"\n[{_PREFIX}] Spot-checking {total} of {len(chunks)} chunks from "
        f"{corpus_path} (timeout {VERIFY_TIMEOUT}s per citation)."
    )

    broken: list[tuple[dict, str]] = []

    for index, chunk in enumerate(sample, start=1):
        url = str(chunk.get("url") or "")
        reason = check_citation(url)
        _print_sample(index, total, chunk, reason)
        if reason is not None:
            broken.append((chunk, reason))

    # Req 20.4: one warning line per broken citation, grouped after the samples
    # so they are not lost in the review text above.
    for chunk, reason in broken:
        print(
            f"WARNING [{_PREFIX}]: broken citation in chunk "
            f"{chunk.get('chunk_id') or '(missing chunk_id)'} — "
            f"{chunk.get('url') or '(no url)'} ({reason})"
        )

    passed = total - len(broken)
    if broken:
        print(
            f"[{_PREFIX}] FAIL: {len(broken)} of {total} sampled citations "
            f"could not be verified ({passed} passed)."
        )
    elif total == 1:
        print(f"[{_PREFIX}] PASS: the 1 sampled citation resolves.")
    else:
        print(f"[{_PREFIX}] PASS: all {total} sampled citations resolve.")
