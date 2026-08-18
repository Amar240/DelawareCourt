"""CLI entry point: parse arguments and orchestrate the fetch, extract, chunk, embed, store, report, and verify phases.

One command runs everything (Req 21.1):

    python -m ingest [--use-cache] [--discover-links] [--embed-concurrency N]

The nine phases run in the design's order with no manual step in between
(Req 21.2), and a single `RunContext` is threaded through all of them so the
recoverable problems each phase records land in one place for the reporter.

Every phase prints a one-line banner before it starts and a one-line summary
after, so a hackathon run is legible from the terminal alone. The banners are
the reason the `robots` phase appears at all: it is a *deferred* phase, not a
skipped one. `fetcher.fetch_all()` calls `init_robots_parser()` lazily on the
first URL that actually needs the network, because robots.txt is itself an HTTP
request and fetching it up-front would break Req 16.3 — a fully cached run must
make zero outbound requests. The banner says so rather than leaving the gap in
the sequence unexplained.

Nothing here crawls. The work list is exactly `data/assigned_urls.txt`
(Req 1.1, 1.3); `--discover-links` only asks the fetcher to *report* the
`/help/` links it saw, and the default run performs no link extraction at all
(Req 24.3).

Exit codes (Req 21.2), from the design's error table:

* **0** — every phase completed. The recoverable problems do not change this:
  a page that would not fetch after four attempts (Req 4.2), a soft-404
  (Req 6.2), a robots-blocked URL (Req 2.2), a cache entry that could not be
  read (Req 16.4), a single chunk that would not embed (Req 15.3), a court with
  no pages (Req 19.5), a report that could not be written. Each is recorded in
  the `RunContext` by the phase that hit it, skipped, and reported at the end.
* **1** — a fatal error. The set is fixed: a missing or empty URL list
  (Req 1.2), a chunk with no citation data (Req 13.2), no embedding model
  enabled for the account (Req 14.3), more than half the chunks failing to
  embed (Req 15.5), a corpus/vector row mismatch (Req 17.5), and a failed AWS
  tag (Req 22.2). Each is detected by the module that owns it, which prints
  `FATAL [phase]: …` and raises `SystemExit(1)`.
* **1** — an unexpected exception inside a phase, which means a bug rather than
  a condition the design anticipated. Reported as `FATAL [phase]: unexpected …`
  with the raising location and the cause chain, because a hackathon operator
  needs a readable line, not a traceback.
* **2** — an argparse usage error. Raised by argparse and deliberately passed
  through untouched, message and code alike.
* **130** — Ctrl-C, by the 128 + SIGINT shell convention.

The phase wrapper is what makes the "name the failing phase" half of Req 21.2
the CLI's guarantee rather than a coincidence of where each check happens to
live: `_phase()` closes every failure with one `=== run failed during the
'<phase>' phase` line, the mirror of the `=== done in …` line a successful run
prints. It does not repeat the module's own `FATAL [phase]: …` diagnostic — that
message is already on stderr, already names the phase, and says more about the
cause than the wrapper knows.
"""

from __future__ import annotations

import argparse
import contextlib
import sys
import time
import traceback

from . import chunker, embedder, extractor, fetcher, reporter, store, verifier
from .config import (
    BROKEN_LINKS_PATH,
    CORPUS_PATH,
    EMBED_CONCURRENCY,
    GLOSSARY_PATH,
    REPORT_PATH,
    SCRAPED_BY,
    URL_LIST_PATH,
    VECTORS_PATH,
)
from .models import Chunk, PageRecord, RunContext, RunStats

# Phase names in execution order, used for the `[n/9] name` banners. Kept as one
# tuple so the numbering cannot drift from the sequence `main()` actually runs.
PHASES = (
    "load urls",
    "robots",
    "fetch",
    "extract",
    "chunk",
    "embed",
    "store",
    "report",
    "verify",
)

# Req 20.1 samples 5 chunks for the post-ingestion spot check.
VERIFY_SAMPLE_SIZE = 5

# Recoverable warnings echoed at the end of the run before the tail is summarised
# as a count. A 60-page run legitimately produces dozens (trafilatura falling
# back to the BeautifulSoup path is one per page), and a wall of them would bury
# the phase summaries this banner scheme exists to make readable.
WARNING_ECHO_LIMIT = 20


# --- Progress banners --------------------------------------------------------

def _banner(phase: str, detail: str = "") -> None:
    """Print the `[n/9] phase — detail` line that opens a phase.

    `phase` must be a member of `PHASES`; the index is derived rather than passed
    so a reordered sequence cannot leave a stale number behind.
    """
    step = PHASES.index(phase) + 1
    line = f"[{step}/{len(PHASES)}] {phase}"
    if detail:
        line = f"{line} — {detail}"
    print(f"\n=== {line}", flush=True)


def _detail(message: str) -> None:
    """Print the indented one-line result that closes a phase."""
    print(f"    {message}", flush=True)


# --- Fatal error handling ----------------------------------------------------

# The exit codes this module produces. 2 is absent on purpose: argparse owns it
# for a usage error and raises it before any phase runs.
SUCCESS_EXIT_CODE = 0
FATAL_EXIT_CODE = 1
INTERRUPT_EXIT_CODE = 130  # 128 + SIGINT, the shell convention for Ctrl-C

# How many `caused by` lines an unexpected exception may contribute. Enough to
# show a wrapped error's real origin, short enough to stay a message rather than
# a traceback.
CAUSE_CHAIN_LIMIT = 3


class _PhaseFailure(Exception):
    """A phase ended the run. Carries the phase name and the process exit code.

    Raised only by `_phase()` and caught only by `main()`, so the phase name
    travels with the failure instead of being reconstructed from wherever the
    error surfaced.

    `detail` is None when the failing module already printed its own
    `FATAL [phase]: …` line — the deliberate no-double-reporting case. It holds a
    ready-to-print message when the failure was an unexpected exception, or a
    `SystemExit` carrying a string, because then nothing else has said anything.
    """

    def __init__(self, phase: str, code: int, detail: str | None = None) -> None:
        super().__init__(f"{phase} phase failed with exit code {code}")
        self.phase = phase
        self.code = code
        self.detail = detail


def _exception_line(exc: BaseException) -> str:
    """`TypeError: bad thing`, or just `TypeError` when the message is empty."""
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _origin(exc: BaseException) -> str:
    """`path/to/module.py:120 in extract_all()` for the frame that raised.

    The innermost frame is the useful one and the only one printed: it points at
    the line to open without asking an operator to read a stack.
    """
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return ""
    frame = frames[-1]
    return f"{frame.filename}:{frame.lineno} in {frame.name}()"


def _unexpected_detail(exc: BaseException) -> str:
    """Turn an unexpected exception into the readable message a run should print.

    One headline naming the exception, then the raising location, then the cause
    chain — the parts of a traceback that identify the bug, without the frames in
    between. `__cause__` is preferred over `__context__` so an explicit
    `raise … from …` reads as intended, but an implicit context is followed too;
    swallowing it would hide the original error behind whatever replaced it.
    """
    lines = [
        f"unexpected {_exception_line(exc)}. This is a bug, not one of the "
        f"failure modes the pipeline plans for."
    ]

    origin = _origin(exc)
    if origin:
        lines.append(f"raised at {origin}")

    seen = {id(exc)}
    cause = exc.__cause__ or exc.__context__
    while cause is not None and id(cause) not in seen:
        if len(lines) - 1 >= CAUSE_CHAIN_LIMIT:
            lines.append("caused by ... (chain truncated)")
            break
        seen.add(id(cause))
        lines.append(f"caused by {_exception_line(cause)}")
        cause = cause.__cause__ or cause.__context__

    # Continuation lines are indented to sit under the `FATAL [phase]:` headline.
    return "\n    ".join(lines)


def _system_exit_failure(phase: str, exc: SystemExit) -> _PhaseFailure:
    """Translate a phase's `SystemExit` into a `_PhaseFailure`, code intact.

    Every fatal condition in the design's error table is raised this way by the
    module that detected it, so the code and the already-printed message are
    honoured rather than replaced. `SystemExit(0)` is not: a phase that stops the
    run mid-sequence has not succeeded, whatever it passed, so a falsy code
    becomes 1.
    """
    code = exc.code

    # bool is an int subclass, and `SystemExit(True)` means 1 either way.
    if isinstance(code, int) and not isinstance(code, bool):
        return _PhaseFailure(phase, code or FATAL_EXIT_CODE)

    if code is None or isinstance(code, bool):
        return _PhaseFailure(phase, FATAL_EXIT_CODE)

    # `SystemExit("message")`: the payload is the diagnostic and no module in
    # this package raises it that way, so print it here or it is lost.
    return _PhaseFailure(phase, FATAL_EXIT_CODE, str(code))


@contextlib.contextmanager
def _phase(name: str, detail: str = ""):
    """Open a phase with its banner and convert anything fatal into `_PhaseFailure`.

    Wraps the whole phase body, not just the call into the phase module, so the
    summary lines and the small amounts of glue between calls are covered by the
    same guarantee.

    Recoverable problems never reach this: the phases record them in the
    `RunContext` and return normally, which is what keeps a run going past a
    broken page or an unembeddable chunk.

    `KeyboardInterrupt` and `_PhaseFailure` pass through — the first is the
    operator's decision rather than a pipeline error, the second is already
    attributed to whichever phase raised it first.
    """
    _banner(name, detail)
    try:
        yield
    except _PhaseFailure:
        raise
    except SystemExit as exc:
        # `from None` because the module already reported the cause in prose;
        # chaining would put a traceback back on the screen.
        raise _system_exit_failure(name, exc) from None
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # noqa: BLE001 - readable message beats a traceback
        raise _PhaseFailure(name, FATAL_EXIT_CODE, _unexpected_detail(exc)) from None


def _report_failure(failure: _PhaseFailure, elapsed: float) -> None:
    """Print the failing phase and exit code to stderr, at most two lines.

    `failure.detail` is present only when nothing else has spoken; when the
    module printed its own `FATAL [phase]: …` this adds the closing line alone,
    so the operator sees the diagnosis once and the attribution once.
    """
    # stdout is block-buffered when the run is piped to a file, so the phase
    # output has to be flushed before stderr or the two streams interleave and
    # the failure appears above the phase it belongs to.
    sys.stdout.flush()

    if failure.detail:
        print(f"FATAL [{failure.phase}]: {failure.detail}", file=sys.stderr)

    print(
        f"\n=== run failed during the '{failure.phase}' phase after "
        f"{elapsed:.1f}s (exit {failure.code})",
        file=sys.stderr,
        flush=True,
    )


# --- Argument parsing --------------------------------------------------------

def _positive_int(value: str) -> int:
    """argparse type for `--embed-concurrency`: an integer of at least 1.

    Rejected here rather than in the embedder so a typo fails as a usage error
    before the pipeline spends a minute fetching. `embed_all()` also guards the
    value, since it is callable directly.
    """
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer")
    if number < 1:
        raise argparse.ArgumentTypeError(
            f"must be at least 1 in-flight request, got {number}"
        )
    return number


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface: `--use-cache`, `--discover-links`, `--embed-concurrency`."""
    parser = argparse.ArgumentParser(
        prog="python -m ingest",
        description=(
            "Build the Delaware Courts self-help knowledge base from the assigned "
            f"URL list ({URL_LIST_PATH}): fetch, extract, chunk, embed, store, "
            "report, and verify, in one command."
        ),
        epilog=(
            "Outputs: data/corpus.jsonl, data/vectors.npy, data/glossary.jsonl, "
            "data/broken_links.csv, data/ingest_report.md. "
            "AWS credentials are resolved ambiently (environment, IAM role, or "
            "profile) and are never read from this source tree."
        ),
    )
    parser.add_argument(
        "--use-cache",
        action="store_true",
        help=(
            "Serve any URL with a cache entry from data/cache/ instead of the "
            "network. A URL with no entry is still fetched and cached, so a "
            "fully cached run makes no outbound HTTP requests at all."
        ),
    )
    parser.add_argument(
        "--discover-links",
        action="store_true",
        help=(
            "Report courts.delaware.gov/help/ links found on fetched pages that "
            "are not already in the URL list. Reporting only: discovered links "
            "are never fetched during this run. Off by default, in which case no "
            "link extraction happens."
        ),
    )
    parser.add_argument(
        "--embed-concurrency",
        type=_positive_int,
        default=EMBED_CONCURRENCY,
        metavar="N",
        help=(
            "Maximum in-flight Bedrock embedding requests "
            f"(default: {EMBED_CONCURRENCY}). The 1.0s courtesy interval applies "
            "to the court web server only, never to AWS."
        ),
    )
    return parser


# --- Run statistics ----------------------------------------------------------

def _count_statuses(fetch_results: list) -> dict[str, int]:
    """Tally `FetchResult.status` values, so the fetch banner can report them."""
    counts: dict[str, int] = {}
    for result in fetch_results:
        counts[result.status] = counts.get(result.status, 0) + 1
    return counts


def stored_chunks(chunks: list[Chunk], vectors: list) -> list[Chunk]:
    """The chunks that actually reach `corpus.jsonl`: those with an embedding.

    `embed_all()` returns one slot per chunk with None where a chunk never
    embedded, and `store.write_corpus_and_vectors()` drops those from both
    artifacts together. Deriving the report's chunk and token totals from the
    same filter is what keeps the Run_Report describing the files on disk rather
    than the work that was attempted.
    """
    return [chunk for chunk, vector in zip(chunks, vectors) if vector is not None]


def indexed_pages(pages: list[PageRecord], kept: list[Chunk]) -> list[PageRecord]:
    """The pages with at least one chunk in the corpus, in extraction order.

    "Pages successfully indexed" (Req 19.2) means present in the corpus, not
    merely extracted: a page whose extracted text was empty produces no chunks,
    and a page whose every chunk failed to embed is dropped from the artifacts.
    Counting those as indexed would put a number in the report that the corpus
    cannot back up. Both cases are already visible elsewhere — as a suspect page
    (Req 10.2) and as an embedding failure (Req 15.3).
    """
    page_ids = {chunk.page_id for chunk in kept}
    return [page for page in pages if page.page_id in page_ids]


def court_counts(pages: list[PageRecord]) -> dict[str, int]:
    """Indexed page count per court, with all seven courts present (Req 19.4).

    Zeros are seeded here rather than left to the reporter so `RunStats` itself
    carries the complete picture; the reporter's own `COURT_ORDER` pass then has
    nothing to invent. An unexpected court value still lands in the mapping, so a
    change in the extractor's derivation shows up instead of being dropped.
    """
    counts = {court: 0 for court in reporter.COURT_ORDER}
    for page in pages:
        counts[page.court] = counts.get(page.court, 0) + 1
    return counts


def topic_counts(pages: list[PageRecord]) -> dict[str, dict[str, int]]:
    """Indexed page count per topic, grouped by court (Req 19.3).

    Only courts that actually have pages get an entry: an empty per-court table
    is what the reporter prints for the rest, from the court counts above.
    """
    counts: dict[str, dict[str, int]] = {}
    for page in pages:
        by_topic = counts.setdefault(page.court, {})
        by_topic[page.topic] = by_topic.get(page.topic, 0) + 1
    return counts


def build_stats(
    urls: list[str],
    fetch_results: list,
    pages: list[PageRecord],
    kept: list[Chunk],
    vectors: list,
    embedding_model: str,
    ctx: RunContext,
) -> RunStats:
    """Assemble the fully populated `RunStats` for the Run_Report (Req 19.2).

    Every field is required — `RunStats` has no defaults on purpose — so this is
    the one place that has to see the whole run. Counts come from the phase
    outputs (fetch statuses, stored chunks, indexed pages) and the narrative
    lists come from the `RunContext` the phases appended to.

    `embedding_failures` is counted from the None slots in `vectors` rather than
    from `len(ctx.embedding_failures)`: recording a failure in the context is
    deliberately allowed to fail silently (Req 15.4), so the vector list is the
    honest source for the number.
    """
    statuses = _count_statuses(fetch_results)
    reported = indexed_pages(pages, kept)

    return RunStats(
        pages_attempted=len(urls),
        pages_indexed=len(reported),
        soft_404_count=statuses.get("soft_404", 0),
        hard_failure_count=statuses.get("hard_failure", 0),
        robots_blocked_count=statuses.get("robots_blocked", 0),
        host_rewrites=list(ctx.host_rewrites),
        suspect_pages=list(ctx.suspect_pages),
        chunk_count=len(kept),
        total_tokens=sum(chunk.token_estimate for chunk in kept),
        embedding_model=embedding_model,
        embedding_failures=sum(1 for vector in vectors if vector is None),
        court_counts=court_counts(reported),
        topic_counts=topic_counts(reported),
        discovered_links=list(ctx.discovered_links),
    )


def _echo_warnings(ctx: RunContext) -> None:
    """Print the run's recoverable warnings to stderr, capped at a readable count.

    `RunStats` has no warnings field and the Run_Report's warning section is
    reserved for zero-court coverage (Req 19.5), so without this the per-page
    notes every phase accumulated — a trafilatura fallback, a skipped robots
    URL, a failed cache write — would end the run unseen.
    """
    if not ctx.warnings:
        return

    # The phases print their own output to stdout, which is block-buffered when
    # the run is piped to a file. Flushing first keeps these lines after the
    # phase they follow instead of ahead of it.
    sys.stdout.flush()

    print(f"\n--- {len(ctx.warnings)} recoverable warning(s)", file=sys.stderr)
    for warning in ctx.warnings[:WARNING_ECHO_LIMIT]:
        print(f"  - {warning}", file=sys.stderr)

    remaining = len(ctx.warnings) - WARNING_ECHO_LIMIT
    if remaining > 0:
        print(f"  ... and {remaining} more", file=sys.stderr)


# --- Orchestration -----------------------------------------------------------

def _run(args: argparse.Namespace, ctx: RunContext, started: float) -> int:
    """Run the nine phases in order and return 0 (Req 21.2).

    Every phase body sits inside a `_phase()` block, so the only ways out are a
    clean 0 or a `_PhaseFailure` naming the phase that stopped.

    `ctx` and `started` come from the caller rather than being created here,
    because both outlive a failure: the warnings collected before a fatal error
    are still worth echoing, and the closing line reports the elapsed time
    whether the run finished or stopped.
    """
    with _phase("load urls", f"reading {URL_LIST_PATH}"):
        # Fatal when the file is missing or holds no URLs (Req 1.2): the run has
        # no input, and an empty corpus would look like a successful one.
        urls = fetcher.load_urls(URL_LIST_PATH)
        _detail(f"{len(urls)} URL(s) to process, and only these (Req 1.1, 1.3)")

    with _phase(
        "robots",
        "deferred to the first network fetch, since robots.txt is itself a "
        "request and a fully cached run must make none (Req 2.1, 16.3)",
    ):
        _detail("no request made yet")

    with _phase(
        "fetch",
        "cache {cache}, link discovery {discovery}".format(
            cache="on" if args.use_cache else "off",
            discovery="on" if args.discover_links else "off",
        ),
    ):
        # Per-URL problems are recorded and skipped, never fatal: a hard failure
        # after four attempts (Req 4.2), a soft-404 (Req 6.2), a robots-blocked
        # URL (Req 2.2), an unreadable cache entry (Req 16.4). All of them land
        # in `ctx.broken_links` and the run continues with the pages that worked.
        fetch_results = fetcher.fetch_all(
            urls,
            use_cache=args.use_cache,
            ctx=ctx,
            discover_links=args.discover_links,
        )
        statuses = _count_statuses(fetch_results)
        _detail(
            "{total} result(s): {breakdown}".format(
                total=len(fetch_results),
                breakdown=", ".join(
                    f"{status} {count}" for status, count in sorted(statuses.items())
                )
                or "none",
            )
        )

    with _phase("extract", "content, metadata, and glossary term/definition pairs"):
        pages, glossary_entries = extractor.extract_all(fetch_results, context=ctx)
        _detail(
            f"{len(pages)} page(s) extracted, {len(glossary_entries)} glossary "
            f"entr{'y' if len(glossary_entries) == 1 else 'ies'}, "
            f"{len(ctx.suspect_pages)} suspect page(s)"
        )

    with _phase("chunk", "500-800 tokens with ~100 token overlap, tables kept whole"):
        # Fatal when a chunk has no url or title (Req 13.2): an uncitable chunk
        # would be surfaced by retrieval with nothing to link to.
        chunks = chunker.chunk_all(pages)
        _detail(
            f"{len(chunks)} chunk(s), "
            f"{sum(chunk.token_estimate for chunk in chunks):,} estimated token(s)"
        )

    with _phase(
        "embed",
        f"up to {args.embed_concurrency} in-flight Bedrock request(s)"
        if chunks
        else "no chunks to embed",
    ):
        if chunks:
            # Two fatal conditions live in here: no embedding model enabled for
            # the account (Req 14.3) and more than half the chunks failing
            # (Req 15.5), plus a failed resource tag (Req 22.2). A *single*
            # chunk failing is recorded and skipped (Req 15.3).
            model_id = embedder.discover_model()
            vectors = embedder.embed_all(
                chunks,
                model_id,
                concurrency=args.embed_concurrency,
                ctx=ctx,
            )
        else:
            # Nothing to embed means no reason to reach AWS at all — not even for
            # model discovery, which would make an empty run depend on Bedrock.
            model_id = ""
            vectors = []
            _detail("skipped Bedrock model discovery: there is nothing to embed")

    with _phase("store", f"{CORPUS_PATH}, {VECTORS_PATH}, {GLOSSARY_PATH}"):
        kept = stored_chunks(chunks, vectors)
        failures = len(chunks) - len(kept)

        rows = store.write_corpus_and_vectors(
            chunks, vectors, CORPUS_PATH, VECTORS_PATH
        )
        glossary_rows = store.write_glossary(glossary_entries, GLOSSARY_PATH, SCRAPED_BY)
        _detail(
            f"{rows} corpus line(s) and {rows} vector row(s) written, "
            f"{failures} chunk(s) dropped for a failed embedding, "
            f"{glossary_rows} glossary line(s)"
        )

        # Read the pair back through the one loader that checks alignment, which
        # is what makes the corpus/vector mismatch in the error table reachable
        # in a real run: the writers keep the two files in step by construction,
        # but the post-condition is about the bytes on disk, and a mismatch is
        # fatal with both counts named (Req 17.4, 17.5).
        corpus_lines, vectors_on_disk = store.load_corpus_and_vectors(
            CORPUS_PATH, VECTORS_PATH
        )
        _detail(
            f"alignment confirmed: {len(corpus_lines)} corpus line(s) ↔ "
            f"{int(vectors_on_disk.shape[0])} vector row(s)"
        )

    with _phase("report", f"{BROKEN_LINKS_PATH}, {REPORT_PATH}"):
        stats = build_stats(
            urls=urls,
            fetch_results=fetch_results,
            pages=pages,
            kept=kept,
            vectors=vectors,
            # `resolved_model_id()` is the fallback rather than the source so a
            # run that skipped the embed phase reports no model instead of one
            # left over from an earlier call in the same process.
            embedding_model=model_id or embedder.resolved_model_id() or "",
            ctx=ctx,
        )
        reporter.write_broken_links(ctx.broken_links, BROKEN_LINKS_PATH)
        # A report that cannot be written is recoverable: `write_report()` prints
        # to stderr and returns, so the artifacts already on disk still stand.
        reporter.write_report(stats, REPORT_PATH)
        _detail(
            f"{len(ctx.broken_links)} broken link row(s), "
            f"{stats.pages_indexed}/{stats.pages_attempted} page(s) indexed, "
            f"{len(stats.discovered_links)} discovered link(s)"
        )

    with _phase(
        "verify",
        f"spot-checking up to {VERIFY_SAMPLE_SIZE} citation(s) live against the "
        "court host",
    ):
        # A citation that will not resolve is reported, not fatal — `verify()`
        # owns that judgement and never raises for it. The wrapper is here for
        # the other case: an unexpected exception in the spot check is a bug, and
        # it exits non-zero even though every artifact is already written.
        verifier.verify(corpus_path=CORPUS_PATH, sample_size=VERIFY_SAMPLE_SIZE)

    _echo_warnings(ctx)

    elapsed = time.monotonic() - started
    print(
        f"\n=== done in {elapsed:.1f}s: {rows} chunk(s) indexed from "
        f"{stats.pages_indexed} page(s). Run report: {REPORT_PATH}",
        flush=True,
    )
    return SUCCESS_EXIT_CODE


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, run the pipeline, and return the process exit code.

    `argv` defaults to `sys.argv[1:]`; it is a parameter so a test can drive the
    CLI without touching the real process arguments.

    This is the error boundary for the whole run: 0 when every phase completed,
    otherwise non-zero with the failing phase named on stderr. Recoverable
    problems are handled inside the phases and cannot reach here, so nothing but
    a fatal error or Ctrl-C changes the code.

    Argument parsing sits outside the boundary on purpose. A usage error is
    argparse's `SystemExit(2)` with argparse's own message, and no phase has run
    yet — dressing it up as a phase failure would rename an error the user
    already understands and lose the conventional code.
    """
    args = build_parser().parse_args(argv)

    # Created out here so a fatal error still gets its recoverable warnings
    # echoed: they are usually the trail leading up to the abort.
    ctx = RunContext()
    started = time.monotonic()

    try:
        return _run(args, ctx, started)
    except _PhaseFailure as failure:
        _echo_warnings(ctx)
        _report_failure(failure, time.monotonic() - started)
        return failure.code
    except KeyboardInterrupt:
        _echo_warnings(ctx)
        sys.stdout.flush()
        print(
            f"\n=== interrupted after {time.monotonic() - started:.1f}s; "
            f"artifacts may be incomplete (exit {INTERRUPT_EXIT_CODE})",
            file=sys.stderr,
            flush=True,
        )
        return INTERRUPT_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main())
