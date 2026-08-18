# Knowledge Base Ingestion Pipeline — Team 402

Turns the 308 Delaware Courts URLs in `data/assigned_urls.txt` into a chunked,
embedded, citable knowledge base. One command runs nine phases in sequence — load urls,
robots, fetch, extract, chunk, embed, store, report, verify — and writes five artifacts to
`data/`. Retrieval, guardrails, and UI are separate specs; this repo stops at the corpus.

The pipeline does not crawl. The work list is exactly `data/assigned_urls.txt`; nothing else
is ever fetched, even with `--discover-links` (see below).

## Install

```bash
pip install -r requirements.txt
```

Python 3.9 or newer. The design document targets 3.11+, but every module opens with
`from __future__ import annotations`, so the `X | None` annotations evaluate lazily and the
code runs unchanged on older interpreters. It was developed and tested on 3.9.6, which is
the honest floor.

One dependency is easy to miss: `trafilatura` 2.x imports `lxml.html.clean`, which lxml 5
moved into a separate `lxml_html_clean` package. It is pinned in `requirements.txt` for that
reason — without it `import trafilatura` fails at the extract phase.

## Run

```bash
python -m ingest                          # full run: network fetch + Bedrock embeddings
python -m ingest --use-cache              # serve any cached URL from data/cache/ instead of the network
python -m ingest --discover-links         # also report /help/ links found on fetched pages
python -m ingest --embed-concurrency 4    # cap in-flight Bedrock requests (default 8)
```

The flags compose freely. A few things worth knowing about each:

- `--use-cache` reads `data/cache/{sha256(url)}.html` when an entry exists. A URL with no
  entry is still fetched and cached, so the first run populates the cache and a
  fully-cached run makes zero outbound HTTP requests — including no `robots.txt` request,
  which is why the robots phase reports itself as deferred rather than skipped.
- `--discover-links` is reporting-only. Discovered links land in the Run Report and are
  never fetched during the run. Without the flag no link extraction happens at all.
- `--embed-concurrency N` bounds the Bedrock worker pool. The 1.0 s courtesy interval
  applies to `courts.delaware.gov` only and is never applied to AWS calls.

Each phase prints a `[n/9]` banner and a one-line summary, and recoverable warnings are
echoed to stderr at the end (capped at 20 with a count for the rest).

Exit codes: `0` every phase completed, `1` a fatal error (with the failing phase named) or
an unexpected exception, `2` an argparse usage error, `130` Ctrl-C. Per-page problems — a
hard failure after four attempts, a soft-404, a robots-blocked URL, a corrupt cache entry,
a single chunk that would not embed — are recorded and skipped, and still exit `0`.

## Outputs

All five land in `data/`:

| Artifact | What it is |
|---|---|
| `corpus.jsonl` | One chunk per line, 15 fields, **no vectors**: `chunk_id`, `page_id`, `url`, `title`, `heading`, `court`, `section`, `topic`, `page_type`, `language`, `text`, `token_estimate`, `content_sha1`, `scraped_by`, `fetched_at`. |
| `vectors.npy` | 2-D `float32` array. Row *i* is the embedding of the chunk on line *i* of the corpus. Row index is the only join key. |
| `glossary.jsonl` | Term/definition pairs from `ccpglossary`, `fcglossary`, and `jpglossary`, with `court`, `source_url`, and `scraped_by`. Glossary pages also flow through the normal chunk path, so they appear in the corpus too. |
| `broken_links.csv` | `url,reason,timestamp` for every soft-404, hard failure, robots block, and cache error. This is a deliverable for the Courts' web team, not a debug log. |
| `ingest_report.md` | Per-run summary: pages attempted vs. indexed, soft-404 and hard-failure counts, host rewrites, suspiciously short pages, chunk and token totals, the embedding model chosen, and per-court plus per-topic coverage. All seven courts are listed including zeros; a zero is a warning, not a failure. |

**`corpus.jsonl` and `vectors.npy` must be uploaded and versioned together.** The retrieval
layer joins them by row index alone. A stale pairing does not error — it silently attaches
the wrong citation to every answer. The pipeline drops a chunk and its vector together, and
re-reads both files after writing to assert the line count matches the row count, but that
guarantee ends at the moment the two files are separated.

### Filtering: `section`, `topic`, `court`

Three facets, and which one is useful depends on where in the site a page lives.

`section` is the first path segment — `help`, `aoc`, `locations`, `childadvocate`,
`lawlibraries`, `childdeath`, `publicguardian`, `declt`, `efiling`, `drpc`, `opinions`,
`rules`, `supreme`, `career`, `cascade`, `feedback`, or `root` for the site root. It is the
only facet that partitions the whole corpus usefully, and it is a closed enum the validator
enforces: a URL from a new section fails validation by name rather than disappearing into a
catch-all.

`topic` is the segment *after* the section, extension stripped, so `/help/fees/jpfees.aspx`
is `fees` and `/aoc/ada.aspx` is `ada`. In nested sections it is a real grouping. In flat
sections it degenerates to a per-page slug — all 40 `/locations/` pages carry a distinct
topic — so filter those by `section` and treat `topic` there as closer to a page name.

`court` is a *filename* prefix match, not a path segment: `/help/fees/jpfees.aspx` is `jp`.
208 of the 308 pages are `general`, which is correct rather than broken — `/aoc/annualreports.aspx`
belongs to the administrative office, not to a court.

## AWS prerequisites

- Ambient credentials only — environment variables, an AWS profile, or an IAM role. No
  credentials, keys, or account ids live in this source tree.
- Region `us-west-2`, hardcoded. Both the `bedrock` control-plane client (model discovery)
  and the `bedrock-runtime` client (invocation) are built for that region.
- At least one embedding model enabled for the account. The model is discovered at runtime
  via `list_foundation_models(byOutputModality="EMBEDDING")` and never hardcoded; the first
  `ACTIVE` model wins and its id is recorded in the Run Report. No enabled model is fatal.
- Every taggable AWS resource the pipeline touches gets `team=402`. A tagging failure blocks
  the operation and exits non-zero rather than proceeding untagged. Foundation models
  themselves are not taggable — they are AWS-owned and read-only here — so a plain run has
  nothing to tag; the rule exists for resources the pipeline creates.

Permissions needed: `bedrock:ListFoundationModels`, `bedrock:InvokeModel`, and
`bedrock:TagResource`.

## Tests and validation

```bash
python3 -m pytest tests -q        # 518 passing
python scripts/validate_corpus.py # after a run: schema, enums, row alignment, coverage
```

`scripts/validate_corpus.py` extends the contract §7 validator: required fields on every
line, `court` and `page_type` within their seven-value enums, `section` within the known
sections in `config.SECTIONS`, non-empty `text`/`url`/`title`,
corpus line count equal to vector row count, a `$` amount in every fee page's chunks (fee
pages are almost entirely tables, so no dollar amounts means extraction broke), at least one
pair from each of the three glossary pages, and every assigned URL present in either
`corpus.jsonl` or `broken_links.csv`.

`hypothesis` is listed in `requirements.txt` for the design's correctness properties, but the
property tests as written generate their inputs with a seeded `random` instead, so nothing
imports it yet.

## Findings to report to the Courts

Three things the pipeline surfaces that are the Courts' to fix, not ours to paper over:

1. **A non-production host in the assigned list.** Line 33 is
   `https://dev.courts.state.de.us/help/proceedings/ccp_nonjurytrial.aspx`. The fetcher
   rewrites the host to `courts.delaware.gov` and keeps the path, and records the original
   and rewritten URL in the Run Report under host rewrites. The rewrite makes the page
   ingestable; it does not make the published link correct.
2. **Soft-404s: HTTP 200 with a "no longer available" body.** The status code cannot be
   trusted on this server, so detection is a case-insensitive body match against the three
   contract markers. Every hit is excluded from the corpus and written to
   `broken_links.csv` with the matched marker and an ISO 8601 timestamp — that CSV is the
   list to hand over. `courts.delaware.gov/help/proceedings/smallclaims.aspx` is a confirmed
   live example.
3. **`Last-Modified` is usually null.** The server rarely sends the header, so there is no
   server-side signal for whether a page changed. Change detection falls back to
   `content_sha1`, the sha1 of the extracted text, computed per page and per chunk. It works,
   but it means every re-run has to fetch and extract a page before it can tell whether
   anything changed.
