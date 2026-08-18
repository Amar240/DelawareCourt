# Implementation Plan: Knowledge Base Ingestion Pipeline

## Overview

Build the Python CLI pipeline described in `design.md` as a 3-day hackathon prototype. Implementation language is Python 3.11+, as specified throughout the design.

Sequencing favours something runnable early: scaffolding and shared data models land first, then the five mutually independent components (fetcher, extractor, glossary parser, chunker, reporter) can be built concurrently, then the dependent layers (embedder, store, verifier) and finally CLI wiring.

Two structural notes:

- **Glossary parsing lives in `ingest/glossary.py`**, not inside `extractor.py` as the design's traceability matrix shows. `extractor.py` imports and delegates to it. This split exists so glossary work — the highest-value content in the corpus — can proceed in parallel with general extraction. Mark the delegation call with `# PROTOTYPE:` noting the design places this in `extractor.py`.
- `Docs/SCRAPING_CONTRACT.md` is authoritative for the soft-404 marker strings (§3), title and heading cleaning (§4), the glossary `Term - definition` rule (§5), and the field-level output schema (§1). Read it before implementing tasks 3.3, 4.2, and 5.1.

`data/assigned_urls.txt` already exists with all 60 URLs. No task creates it.

**Live run status:** the first full live run has completed. All 60 URLs are accounted for, `corpus.jsonl` holds 167 chunks, `glossary.jsonl` holds 752 terms, `broken_links.csv` contains only its header row (zero broken links), and `vectors.npy` is row-aligned with the corpus. Section 15 exists because that run surfaced a retrieval defect the plan had not anticipated — see below.

## Tasks

- [x] 1. Project scaffolding
  - [x] 1.1 Create `requirements.txt` and `.gitignore`
    - Pin the dependency set from the design: `requests>=2.31.0`, `beautifulsoup4>=4.12.0`, `lxml>=5.0.0`, `trafilatura>=1.8.0`, `tiktoken>=0.7.0`, `numpy>=1.26.0`, `boto3>=1.34.0`, plus `pytest` for tests
    - `.gitignore` excludes `data/cache/`, `.env`, `*.pem`, `credentials`, `.aws/`, `__pycache__/`, `*.pyc`, `.venv/`
    - `.gitignore` must NOT exclude `data/assigned_urls.txt` or the output artifacts the team needs to review
    - _Requirements: 23.1, 23.2_

  - [x] 1.2 Create the `ingest/` and `tests/` package skeleton
    - `ingest/__init__.py` plus empty-but-importable modules: `models.py`, `fetcher.py`, `extractor.py`, `glossary.py`, `chunker.py`, `embedder.py`, `store.py`, `reporter.py`, `verifier.py`, `__main__.py`
    - `tests/__init__.py`
    - Each module gets a one-line docstring stating its responsibility so `python -c "import ingest"` works from task 1.2 onward
    - Do NOT create `ingest/config.py` here — task 1.3 owns that file
    - _Requirements: 21.1_

  - [x] 1.3 Implement `ingest/config.py` with every constant from the design
    - Paths: `URL_LIST_PATH`, `CACHE_DIR`, `CORPUS_PATH`, `GLOSSARY_PATH`, `BROKEN_LINKS_PATH`, `REPORT_PATH`, `VECTORS_PATH`
    - Fetcher: `PRODUCTION_HOST`, `USER_AGENT`, `FETCH_TIMEOUT`, `RATE_LIMIT_SECONDS`, `MAX_RETRIES`, `BACKOFF_BASE`
    - `SOFT_404_MARKERS` — all three strings, copied verbatim from `Docs/SCRAPING_CONTRACT.md` §3
    - Extraction: `TITLE_STRIP_PATTERNS`, `JUNK_HEADINGS`, `MIN_CHAR_COUNT`
    - Chunking: `MIN_CHUNK_TOKENS`, `MAX_CHUNK_TOKENS`, `OVERLAP_TOKENS`, `TIKTOKEN_ENCODING`
    - AWS: `AWS_REGION`, `AWS_TAG`, `EMBED_CONCURRENCY`, `EMBED_BACKOFF_BASE`, `EMBED_MAX_RETRIES`, `EMBED_FAILURE_ABORT_RATIO`
    - `COURT_MAP`, `GLOSSARY_IDENTIFIERS`, and `SCRAPED_BY` (operator first name, lowercase, per contract §1)
    - No credentials, keys, or account identifiers anywhere in this file
    - _Requirements: 2.3, 3.1, 4.1, 6.1, 10.1, 12.1, 14.1, 15.1, 22.1, 23.1, 23.2_

- [x] 2. Shared data models
  - [x] 2.1 Implement the four core dataclasses in `ingest/models.py`
    - `FetchResult`, `PageRecord`, `GlossaryEntry`, `Chunk` with exactly the fields and types listed in the design's Data Models section
    - `Chunk` carries the 14 corpus fields and no embedding vector field — vectors are a separate parallel list
    - Add `page_id_for(url)` and `chunk_id_for(page_id, seq)` helpers: `sha1(url).hexdigest()[:12]` and `f"{page_id}-{seq:03d}"`
    - _Requirements: 9.1, 11.3, 13.1, 17.1, 17.2_

  - [x] 2.2 Add `RunStats` and `RunContext` to `ingest/models.py`
    - `RunStats` with every field from the design's reporter section, including `court_counts`, `topic_counts`, `embedding_model`, `embedding_failures`, `discovered_links`
    - `RunContext` with `broken_links`, `host_rewrites`, `suspect_pages`, `embedding_failures`, `warnings`, all defaulting to empty lists via `field(default_factory=list)`
    - _Requirements: 5.2, 10.2, 15.3, 19.2, 19.3, 24.1_

- [x] 3. Fetcher: network, cache, and failure handling
  - [x] 3.1 Implement URL loading and host rewriting in `ingest/fetcher.py`
    - `load_urls()` reads `data/assigned_urls.txt`, strips blanks and comments; missing or empty file exits non-zero with a descriptive message
    - `rewrite_host(url) -> tuple[str, bool]` rewrites any non-production host to `courts.delaware.gov`, preserving path and query
    - On `urlparse`/`urlunparse` failure, keep the original URL and append a warning to `RunContext.warnings` rather than raising
    - Record every rewrite as `(original, rewritten)` in `RunContext.host_rewrites`
    - _Requirements: 1.1, 1.2, 1.3, 5.1, 5.2, 5.3_

  - [x] 3.2 Implement robots.txt parsing and the courtesy rate limiter
    - `init_robots_parser()` loads `https://courts.delaware.gov/robots.txt` once via `urllib.robotparser.RobotFileParser`
    - `check_robots(url)` returns False for disallowed URLs; those get `status="robots_blocked"` and a Run_Report entry
    - `_enforce_rate_limit()` guarantees at least `RATE_LIMIT_SECONDS` (1.0s) between consecutive requests to the court host using `time.monotonic()`, including URLs rewritten to that host
    - The limiter is keyed to the court host only and is never invoked from the embedder or any AWS path
    - _Requirements: 2.1, 2.2, 2.3, 3.1, 3.2_

  - [x] 3.3 Implement fetch with retry and soft-404 detection
    - `fetch_with_retry(url)` sends the `UD-Hennovate-Team402/1.0` User-Agent with `FETCH_TIMEOUT`; retries `requests.Timeout` and HTTP 5xx 3 additional times (4 attempts total) sleeping 2s, 4s, 8s
    - Never retry 4xx (contract §6)
    - `is_soft_404(html_text) -> str | None` lowercases the body and returns the first matching marker from `SOFT_404_MARKERS`; also treat an empty or whitespace-only body as a failure with reason `empty_content`
    - Soft-404 pages get `status="soft_404"` and are never passed to the extractor
    - Exhausted retries produce `status="hard_failure"` with reason "hard failure after 3 retries" and an ISO 8601 UTC timestamp
    - _Requirements: 2.3, 4.1, 4.2, 6.1, 6.2, 6.3_

  - [x] 3.4 Implement the SHA-256 keyed HTML cache
    - `cache_key(url)` = `sha256(canonical_url).hexdigest()`; `write_cache()` stores to `data/cache/{key}.html` after every successful fetch
    - `read_cache()` used when `--use-cache` is passed: any URL with a cached entry makes zero network requests
    - A corrupt or unreadable cache file is page-fatal — record it in the Broken_Links_Report and skip the page, with no network fallback
    - Create `data/cache/` on demand
    - _Requirements: 16.1, 16.2, 16.3, 16.4_

  - [x] 3.5 Implement reporting-only link discovery
    - `discover_links(html, base_url)` returns absolute URLs under `courts.delaware.gov/help/` not already in the URL_List
    - Only runs when `--discover-links` is passed; results go to `RunContext` for the Run_Report, including the zero-links case
    - Discovered links are never fetched during the current run
    - _Requirements: 24.1, 24.2, 24.3, 24.4_

  - [x] 3.6 Write unit tests for soft-404 detection
    - `tests/test_soft404.py` asserts detection for each of the three contract markers independently, plus mixed casing, plus the empty-body case, plus a known-good fee page body that must NOT match
    - _Requirements: 6.1, 6.2_

  - [x] 3.7 Write property test for cache determinism
    - `tests/test_fetcher.py`
    - **Property 4: Cache Determinism**
    - **Validates: Requirements 16.1, 16.2, 16.3**
    - Also unit-test `rewrite_host` against the real `dev.courts.state.de.us` URL from the assigned list and against a URL with a query string
    - _Requirements: 5.1, 16.1_

  - [x] 3.8 Write property test for the rate limit guarantee
    - `tests/test_fetcher_ratelimit.py`
    - **Property 5: Rate Limit Guarantee**
    - **Validates: Requirements 3.1**
    - Assert with mocked `requests.get` that consecutive court-host calls are at least 1.0s apart, and that an AWS-style call path is not delayed
    - _Requirements: 3.1, 3.2_

- [x] 4. Extractor: content and metadata
  - [x] 4.1 Implement core extraction in `ingest/extractor.py`
    - Primary path: `trafilatura.extract(html, include_tables=True, include_links=False)` exactly as the contract §4 specifies
    - Fallback to BeautifulSoup (`lxml` parser) manual extraction when trafilatura returns None or empty, preserving `<table>`, `<ul>`, `<ol>` structure
    - Strip nav, header, footer, breadcrumbs, and `<script>`/`<style>` before fallback extraction
    - A boilerplate-removal failure appends a warning to `RunContext.warnings` and continues with partial content rather than aborting the page
    - _Requirements: 8.1, 8.2, 8.4_

  - [x] 4.2 Implement title and heading cleaning per contract §4
    - `clean_title()`: collapse whitespace, then strip everything from ` - Help & Support` or ` - Delaware Courts` onward; fall back to the first `<h1>` when `<title>` is absent
    - `clean_headings()`: `h1` + `h2` only, collapse whitespace, drop entries in `JUNK_HEADINGS` (`MENU`, `Navigation`, empty)
    - Do not attempt to repair the site's missing-space defect (`"Justiceof the Peace Court"`) — log one warning and move on
    - _Requirements: 8.3_

  - [x] 4.3 Implement metadata derivation
    - `derive_topic(url)`: the path segment immediately following `/help/`
    - `derive_court(url)`: case-insensitive **filename prefix** match against `COURT_MAP` — `ccp`→`ccp`, `jp`→`jp`, `fc`/`family`→`family`, `superior`, `supreme`, `chancery`; note that court comes from the filename, not a path segment
    - Return `general` when no prefix matches or the path ends with `/`
    - `derive_page_type(url, text)`: directory-style URLs (path ends with `/`) → `index`; otherwise classify into `fee_schedule`, `glossary`, `procedure`, `faq`, `links`, `other`. Mark the keyword heuristics `# PROTOTYPE:` — they are good enough for 60 known pages, not general
    - `derive_language(url)`: `es` when the filename contains `-spanish`, else `en`
    - _Requirements: 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 9.7_

  - [x] 4.4 Implement `extract_all`, content hashing, and the suspect flag
    - Build a `PageRecord` per successful `FetchResult`, skipping any result whose status is not `ok`
    - `content_sha1` = sha1 of the extracted text — the change-detection mechanism, since this server returns a null `Last-Modified`
    - Set `is_suspect = char_count < 250` and append `(url, char_count)` to `RunContext.suspect_pages`; suspect pages are still indexed, never excluded
    - Set `is_glossary` for URLs containing any `GLOSSARY_IDENTIFIERS` value and delegate parsing to `ingest.glossary`
    - _Requirements: 9.1, 10.1, 10.2, 10.3, 11.1_

  - [x] 4.5 Write unit tests for extraction and metadata
    - `tests/test_extractor.py` covering title cleaning against the multi-line contract §4 example, heading junk removal, and topic/court/page_type/language derivation using real URLs from `data/assigned_urls.txt`
    - Must include a directory-style URL asserting `court == "general"` and `page_type == "index"`, a `-spanish` URL, and a `jpfees.aspx`-style URL asserting `topic == "fees"` and `court == "jp"`
    - _Requirements: 8.3, 9.2, 9.3, 9.4, 9.6, 9.7_

- [x] 5. Glossary parser
  - [x] 5.1 Implement `ingest/glossary.py`
    - These three pages (`ccpglossary`, `fcglossary`, `jpglossary`) are the highest-value content in the whole corpus: they answer `pfa meaning`, `prothonotary`, and `arraignment meaning` — three of the highest-volume, worst-converting queries in the Courts' search data. Parse them carefully
    - `is_glossary_page(url)` matches any `GLOSSARY_IDENTIFIERS` value in the path
    - `parse_glossary(html, court, source_url) -> list[GlossaryEntry]`: entries are grouped under single-letter headings, formatted `Term - definition`. Split on the **first** ` - ` only — some definitions contain further dashes (contract §5)
    - Trim whitespace on both term and definition; skip lines with no separator or an empty definition
    - A glossary page yielding zero pairs appends a named warning to `RunContext.warnings` and emits nothing
    - _Requirements: 11.1, 11.2, 11.3_

  - [x] 5.2 Write unit tests for glossary parsing
    - `tests/test_glossary.py` with a fixture containing a definition that itself contains ` - `, asserting the split happens only at the first occurrence
    - Assert the zero-pair page produces a warning and an empty list, and that `court` and `source_url` are populated on every entry
    - _Requirements: 11.1, 11.2, 11.3_

- [x] 6. Chunker
  - [x] 6.1 Implement token counting and page splitting in `ingest/chunker.py`
    - `tiktoken.get_encoding("cl100k_base")`, encoder created once at module level
    - `split_page(page)` walks heading sections, accumulating until the 500-800 token window is reached, carrying ~100 tokens of the previous chunk forward as overlap
    - Overlap takes priority over heading-boundary alignment when the two conflict
    - The final chunk of a page may fall below 500 tokens
    - _Requirements: 12.1, 12.2_

  - [x] 6.2 Keep tables atomic across chunk boundaries
    - Detect table blocks in the extracted text and treat each as an indivisible unit
    - A table exceeding 800 tokens is emitted as its own oversized chunk rather than split
    - Mark the block-detection heuristic `# PROTOTYPE:` — it relies on trafilatura's table output shape, not a general parser
    - _Requirements: 12.3_

  - [x] 6.3 Attach citations and enforce the citation fatal check
    - Generate `chunk_id = f"{page_id}-{seq:03d}"`, `seq` 0-based per page, so the first chunk of `9816bc39121d` is `9816bc39121d-000`
    - Inherit `url`, `title`, `court`, `topic`, `page_type`, `language`, `fetched_at` from the `PageRecord`; set `heading` to the nearest preceding heading (empty at page start)
    - Set `token_estimate`, per-chunk `content_sha1`, and `scraped_by`
    - A chunk missing `url` or `title` is fatal: exit non-zero naming the offending `chunk_id`
    - _Requirements: 13.1, 13.2, 17.2_

  - [x] 6.4 Write property test for token bounds
    - `tests/test_chunker.py`
    - **Property 3: Token Bounds**
    - **Validates: Requirements 12.1, 12.2, 12.3**
    - Allow the two documented exceptions: a short final chunk per page, and oversized atomic table chunks. Also assert a table fixture is never split
    - _Requirements: 12.1, 12.2, 12.3_

  - [x] 6.5 Write property test for citation integrity
    - `tests/test_chunker_citations.py`
    - **Property 1: Citation Integrity**
    - **Validates: Requirements 13.1, 13.2, 17.2**
    - Assert every chunk has non-empty `url` and `title`, that `chunk_id` matches `^[0-9a-f]{12}-\d{3}$`, and that a page with a blank title triggers a non-zero exit
    - _Requirements: 13.1, 13.2_

- [x] 7. Checkpoint - core extraction path
  - Ensure all tests pass, ask the user if questions arise.
  - At this point fetch → extract → chunk should run end to end on cached HTML without embeddings.

- [x] 8. Embedder
  - [x] 8.1 Implement runtime model discovery in `ingest/embedder.py`
    - `boto3.client("bedrock", region_name=AWS_REGION)` then `list_foundation_models(byOutputModality='EMBEDDING')`, filtered to ACTIVE models, selecting the first
    - No model ID is hardcoded anywhere; `amazon.titan-embed-text-v2:0` may appear only in a comment as the expected result
    - Record the chosen model ID for the Run_Report; exit non-zero with a descriptive message when no embedding model is enabled
    - Apply `team=402` to every taggable resource touched; a tagging failure is fatal
    - _Requirements: 14.1, 14.2, 14.3, 22.1, 22.2, 23.2_

  - [x] 8.2 Implement `embed_one_with_backoff`
    - Single `bedrock-runtime` `invoke_model` call returning a `list[float]`
    - Retry HTTP 429 and `ThrottlingException` with 2s, 4s, 8s backoff, up to `EMBED_MAX_RETRIES`
    - Backoff sleeps inside the calling thread only, so a throttled request never stalls other in-flight requests
    - Never call the fetcher's rate limiter here — the 1.0s interval is scoped to the court host
    - _Requirements: 3.2, 15.2_

  - [x] 8.3 Implement `embed_all` with a bounded worker pool
    - `ThreadPoolExecutor(max_workers=concurrency)` with `concurrency` defaulting to `EMBED_CONCURRENCY` (8), overridable per call
    - Collect results by submission index so the returned vector list matches input chunk order regardless of completion order — this is what makes row alignment hold
    - A chunk failing all retries yields a `None` slot and an entry in `RunContext.embedding_failures`; processing continues
    - Abort the run with a descriptive error when more than `EMBED_FAILURE_ABORT_RATIO` (50%) of chunks fail
    - A failure to record the failure must not stop the remaining chunks
    - _Requirements: 15.1, 15.2, 15.3, 15.4, 15.5_

  - [x] 8.4 Write unit tests for the embedder
    - `tests/test_embedder.py` with a mocked Bedrock client: assert no-active-model exits non-zero, assert output order matches input order when responses complete out of order, assert a 429 retries with the expected backoff sequence, and assert the >50% failure abort
    - _Requirements: 14.3, 15.1, 15.2, 15.5_

- [x] 9. Store: corpus, vectors, and search
  - [x] 9.1 Implement `write_corpus` and `write_vectors` in `ingest/store.py`
    - `write_corpus()` writes one JSON object per line with exactly the 14 `Chunk` fields and no vector field
    - `write_vectors()` saves a 2-D `float32` array via `numpy.save` where row *i* is the embedding of corpus line *i*
    - Chunks whose embedding is `None` are dropped from both files together, so the two can never drift
    - Chunks derived from soft-404 pages never reach this layer
    - _Requirements: 17.1, 17.2, 17.3, 17.6_

  - [x] 9.2 Implement `write_glossary`
    - Write `data/glossary.jsonl`, one JSON object per line with `term`, `definition`, `court`, `source_url` (plus `scraped_by` per contract §5)
    - Create the file with zero lines when no pairs were parsed, so downstream consumers always find it
    - _Requirements: 11.3, 11.4_

  - [x] 9.3 Implement `load_corpus_and_vectors` with the alignment assertion
    - Load both artifacts and verify `len(corpus_lines) == vectors.shape[0]`
    - On mismatch, exit non-zero with a message reporting **both** counts explicitly
    - _Requirements: 17.4, 17.5_

  - [x] 9.4 Implement cosine similarity search
    - `search(query_vector, top_k=5)` L2-normalizes the matrix rows and the query, takes the dot product, and returns `(row_index, cosine_score)` sorted descending
    - The row index is used directly as the corpus line index to resolve chunk metadata — there is no id column in the array
    - _Requirements: 18.1, 18.2, 18.3_

  - [x] 9.5 Write property test for corpus/vector row alignment
    - `tests/test_store.py`
    - **Property 7: Corpus/Vector Row Alignment**
    - **Validates: Requirements 17.3, 17.4, 17.5**
    - Also assert no corpus line contains a vector or embedding key, and that a deliberately truncated `vectors.npy` causes a non-zero exit whose message contains both counts
    - _Requirements: 17.1, 17.4, 17.5_

- [x] 10. Reporter
  - [x] 10.1 Implement `write_broken_links` in `ingest/reporter.py`
    - Write `data/broken_links.csv` with the header row `url,reason,timestamp` always present, even when there are zero failures
    - Soft-404 rows use reason `soft-404: <matched marker>`; exhausted retries use `hard failure`; include the ISO 8601 UTC timestamp
    - This file is a deliverable for Amy's team, not a debug log — keep it clean
    - _Requirements: 6.3, 7.1, 7.2, 7.3, 16.4_

  - [x] 10.2 Implement `write_report`
    - Write `data/ingest_report.md` covering every `RunStats` field: pages attempted, pages indexed, soft-404 count, hard failure count, robots-blocked count, host rewrites, suspect pages under a "Suspiciously Short Pages" section, chunk count, estimated total tokens, embedding model ID, embedding failures, and discovered links
    - Emit a page count for all seven court values including zeros, plus per-topic counts grouped by court
    - Any court at zero produces a warning naming that court; the run still completes successfully
    - A report write failure prints to stderr and does not stop the run
    - _Requirements: 2.2, 5.2, 10.2, 14.2, 15.3, 19.1, 19.2, 19.3, 19.4, 19.5, 24.1_

  - [x] 10.3 Write unit tests for the reporter
    - `tests/test_reporter.py`: assert the CSV header exists with an empty failure list, and that a `RunStats` with `chancery: 0` produces a warning naming chancery without raising
    - _Requirements: 7.1, 19.4, 19.5_

- [x] 11. Verifier
  - [x] 11.1 Implement `verify` in `ingest/verifier.py`
    - Randomly sample 5 chunks from the corpus (all chunks when fewer than 5 exist)
    - HTTP GET each chunk's `url` with a 10 second timeout; treat a soft-404 match or a body at or under 512 characters as a verification failure
    - Print the chunk text truncated to 500 characters alongside its citation (url, title, heading) for human review
    - Print a warning line per broken citation and a final pass/fail summary line
    - _Requirements: 20.1, 20.2, 20.3, 20.4_

  - [x] 11.2 Write unit tests for the verifier
    - `tests/test_verifier.py` with mocked responses: a 200 real page passes, a 200 soft-404 body fails, a 400-character body fails, and sampling works with fewer than 5 chunks available
    - _Requirements: 20.1, 20.2, 20.4_

- [x] 12. CLI orchestration
  - [x] 12.1 Implement `ingest/__main__.py` phase sequence and argument parsing
    - `argparse` flags: `--use-cache`, `--discover-links`, `--embed-concurrency N` (default `EMBED_CONCURRENCY`)
    - Run all phases in order: load urls → robots → fetch → extract (+glossary) → chunk → embed → store → report → verify, threading one `RunContext` through
    - Print a one-line progress banner per phase so a hackathon run is legible without a debugger
    - _Requirements: 1.1, 1.3, 16.2, 15.1, 21.1, 21.2, 24.3_

  - [x] 12.2 Implement exit codes and fatal-vs-recoverable error handling
    - Exit 0 on success; on any fatal error exit non-zero with the failing phase named in the message
    - Fatal set from the design's error table: missing/empty URL file, chunk missing citation data, no embedding model, >50% embedding failures, corpus/vector count mismatch, AWS tagging failure
    - Per-URL failures (fetch, soft-404, robots-blocked, corrupt cache, single embedding failure) are recorded and skipped so the run continues
    - _Requirements: 1.2, 4.2, 6.2, 13.2, 14.3, 15.3, 15.5, 16.4, 17.5, 21.2, 22.2_

  - [x] 12.3 Write property test for soft-404 exclusion
    - `tests/test_pipeline_integration.py`
    - **Property 2: Soft-404 Exclusion**
    - **Validates: Requirements 6.2, 7.3, 17.6**
    - Drive the pipeline over a fixture cache containing one soft-404 page; assert no chunk from that URL appears in the corpus and that the URL does appear in `broken_links.csv`
    - _Requirements: 6.2, 7.3, 17.6_

  - [x] 12.4 Write property test for idempotent output
    - `tests/test_pipeline_idempotent.py`
    - **Property 6: Idempotent Output**
    - **Validates: Requirements 16.2, 16.3, 17.1, 21.2**
    - Run twice with `--use-cache` and a stubbed embedder; assert byte-identical `corpus.jsonl` across runs
    - _Requirements: 16.2, 16.3, 21.2_

- [x] 13. Corpus validation and first live run
  - [x] 13.1 Write `scripts/validate_corpus.py`
    - Extend the contract §7 validator: every required field present on every line, `court` within the seven-value enum, `page_type` within its seven-value enum, non-empty `text`, non-empty `url` and `title`
    - Assert corpus line count equals `vectors.npy` row count
    - Assert every fee page's chunks contain a `$` dollar amount — the contract warns that fee extraction without dollar amounts means extraction is broken, and fee pages are almost entirely tables
    - Assert the three glossary pages produced at least one pair each, and that every assigned URL appears in either `corpus.jsonl` or `broken_links.csv` with none missing
    - Print `PASS`/`FAIL` with a per-check breakdown and exit non-zero on FAIL
    - _Requirements: 7.1, 8.2, 9.1, 11.2, 13.1, 17.2, 17.4, 19.4_

  - [x] 13.2 Checkpoint - first live run
    - Ensure all tests pass, ask the user if questions arise.
    - Run `python -m ingest`, then `python scripts/validate_corpus.py` and confirm: single command completes under 10 minutes, all 60 URLs accounted for, corpus and vectors row-aligned, fee pages carry dollar amounts, glossary pairs present, and the report lists all seven courts

- [x] 14. README
  - [x] 14.1 Write `README.md`
    - What the pipeline does, install (`pip install -r requirements.txt`), and the four invocations: plain, `--use-cache`, `--discover-links`, `--embed-concurrency N`
    - What each output artifact is: `corpus.jsonl` (metadata only), `vectors.npy` (row-aligned, must be uploaded and versioned together with the corpus or every citation silently corrupts), `glossary.jsonl`, `broken_links.csv`, `ingest_report.md`
    - AWS prerequisites: ambient credentials, `us-west-2`, at least one embedding model enabled, `team=402` tagging
    - Findings to report to the Courts: the `dev.courts.state.de.us` URL in the assigned list, every soft-404 discovered, and the null `Last-Modified` header that forces `content_sha1` change detection
    - _Requirements: 5.2, 6.3, 9.1, 17.3, 21.1, 22.1, 23.2_

## Notes

- Tasks marked with `*` are optional and can be skipped for a faster MVP. Given the 3-day window, the property tests for Property 1 (citation integrity) and Property 7 (row alignment) are the two worth keeping — both guard failures that silently corrupt every citation downstream.
- Shortcuts flagged `# PROTOTYPE:` in the code: `page_type` keyword heuristics, table block detection, and the `glossary.py` module placement.
- Each task references specific requirement clauses for traceability.
- Checkpoints at tasks 7 and 13.2 give natural integration points.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2"] },
    { "id": 1, "tasks": ["1.3"] },
    { "id": 2, "tasks": ["2.1"] },
    { "id": 3, "tasks": ["2.2"] },
    { "id": 4, "tasks": ["3.1", "4.1", "5.1", "6.1", "10.1"] },
    { "id": 5, "tasks": ["3.2", "4.2", "5.2", "6.2", "10.2"] },
    { "id": 6, "tasks": ["3.3", "3.8", "4.3", "6.3", "10.3"] },
    { "id": 7, "tasks": ["3.4", "3.6", "4.4", "6.4", "6.5", "8.1", "9.1"] },
    { "id": 8, "tasks": ["3.5", "3.7", "4.5", "8.2", "9.2", "11.1"] },
    { "id": 9, "tasks": ["8.3", "9.3", "11.2"] },
    { "id": 10, "tasks": ["8.4", "9.4"] },
    { "id": 11, "tasks": ["9.5", "12.1"] },
    { "id": 12, "tasks": ["12.2"] },
    { "id": 13, "tasks": ["12.3", "12.4", "13.1", "14.1"] }
  ]
}
```
