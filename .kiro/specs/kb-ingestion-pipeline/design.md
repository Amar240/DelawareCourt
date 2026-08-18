# Technical Design Document

## Overview

This document describes the technical design for the Knowledge Base Ingestion Pipeline — a Python CLI tool that transforms 60 Delaware Courts self-help URLs into a chunked, embedded, queryable knowledge base. The pipeline runs as a single command and produces five output files: `corpus.jsonl` (chunk text and metadata, no vectors), `vectors.npy` (row-aligned float32 embedding matrix), `glossary.jsonl`, `broken_links.csv`, and `ingest_report.md`.

The design aligns with the team's existing SCRAPING_CONTRACT.md (output schemas, soft-404 markers, cleaning rules) while adding chunking, embedding, and vector storage layers required by the retrieval system.

## Architecture

### System Context

```
┌─────────────────────────────────────────────────────────────────┐
│                        Pipeline CLI                              │
│                    python -m ingest                              │
│                                                                 │
│  ┌──────────┐  ┌───────────┐  ┌─────────┐  ┌────────────────┐  │
│  │ Fetcher  │→ │ Extractor │→ │ Chunker │→ │   Embedder     │  │
│  │          │  │           │  │         │  │ (Bedrock API)  │  │
│  └──────────┘  └───────────┘  └─────────┘  └────────────────┘  │
│       ↓              ↓             ↓              ↓             │
│  ┌──────────┐  ┌───────────┐  ┌─────────┐  ┌────────────────┐  │
│  │  Cache   │  │ Glossary  │  │ Corpus  │  │  Vector Store  │  │
│  │  (disk)  │  │  (jsonl)  │  │ (jsonl) │  │  (vectors.npy) │  │
│  └──────────┘  └───────────┘  └─────────┘  └────────────────┘  │
│                                                                 │
│  ┌──────────────────────────────────────────────────────────┐   │
│  │               Reporter + Verifier                         │   │
│  │         broken_links.csv  ·  ingest_report.md             │   │
│  └──────────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────┘
         ↑                                        ↑
    data/assigned_urls.txt              Amazon Bedrock (us-west-2)
```

### Pipeline Sequence

```
main()
 ├─ 1. load_urls()           → List[str]
 ├─ 2. init_robots_parser()  → RobotFileParser
 ├─ 3. fetch_all()           → List[FetchResult]
 │     ├─ host_rewrite()
 │     ├─ robots_check()
 │     ├─ fetch_with_retry()
 │     ├─ soft_404_check()
 │     └─ cache_write()
 ├─ 4. extract_all()         → List[PageRecord]
 │     ├─ strip_boilerplate()
 │     ├─ extract_metadata()
 │     ├─ clean_title()
 │     ├─ clean_headings()
 │     └─ parse_glossary()   → List[GlossaryEntry]
 ├─ 5. chunk_all()           → List[Chunk]
 │     ├─ split_by_headings()
 │     ├─ token_split()
 │     └─ attach_citations()
 ├─ 6. embed_all()           → List[Chunk] (with vectors)
 │     ├─ discover_model()
 │     └─ embed_with_throttle()
 ├─ 7. store()
 │     ├─ write_corpus_jsonl()      # metadata only, no vectors
 │     ├─ write_vectors_npy()       # float32 2-D array, row-aligned to corpus
 │     ├─ write_glossary_jsonl()
 │     └─ assert_row_alignment()
 ├─ 8. report()
 │     ├─ write_broken_links_csv()
 │     └─ write_ingest_report_md()
 └─ 9. verify()
       ├─ sample_chunks()
       └─ check_citations()
```

## Components and Interfaces

### Project Structure

```
Hackathon2026/
├── data/
│   ├── assigned_urls.txt          # Input (committed)
│   ├── cache/                     # Raw HTML cache (gitignored)
│   ├── corpus.jsonl               # Output: chunk text + metadata (no vectors)
│   ├── vectors.npy                # Output: float32 2-D array, row i ↔ corpus line i
│   ├── glossary.jsonl             # Output: term/definition pairs
│   ├── broken_links.csv           # Output: failures for Amy's team
│   └── ingest_report.md           # Output: run summary
├── ingest/
│   ├── __init__.py
│   ├── __main__.py                # CLI entry point + orchestration
│   ├── config.py                  # Constants, paths, CLI arg parsing
│   ├── fetcher.py                 # Fetch, cache, rate limit, robots, retry
│   ├── extractor.py               # HTML → content + metadata + glossary
│   ├── chunker.py                 # Content → token-bounded chunks
│   ├── embedder.py                # Bedrock embedding with throttle
│   ├── store.py                   # JSONL + numpy vector index
│   ├── reporter.py                # Report + broken links generation
│   └── verifier.py                # Post-ingestion spot-check
├── tests/
│   ├── test_fetcher.py
│   ├── test_extractor.py
│   ├── test_chunker.py
│   └── test_soft404.py
├── requirements.txt
├── .gitignore
└── README.md
```

## Data Models

### FetchResult

Returned by the fetcher for each URL attempted:

```python
@dataclass
class FetchResult:
    url: str                    # Original URL from assigned list
    canonical_url: str          # After host rewrite (same if no rewrite)
    status: str                 # "ok" | "soft_404" | "hard_failure" | "robots_blocked" | "cache_error"
    http_status: int | None     # HTTP response code, or None if never reached
    html: str | None            # Raw HTML body (None if failed)
    last_modified: str | None   # From Last-Modified header
    fetched_at: str             # ISO 8601 UTC timestamp
    host_rewritten: bool        # Whether host was rewritten
    original_url: str | None    # Original URL before rewrite (None if no rewrite)
    failure_reason: str | None  # Human-readable failure description
```

### PageRecord

Produced by the extractor for each successfully fetched page:

```python
@dataclass
class PageRecord:
    page_id: str               # First 12 chars of sha1(url)
    url: str                   # Original assigned URL
    canonical_url: str         # Production URL
    title: str                 # Cleaned title
    court: str                 # jp | ccp | family | superior | supreme | chancery | general
    topic: str                 # Path segment after /help/ (fees, proceedings, etc.)
    language: str              # "en" or "es"
    page_type: str             # fee_schedule | glossary | procedure | faq | index | links | other
    http_status: int
    last_modified: str | None
    fetched_at: str
    content_sha1: str          # sha1 of extracted text (change detection)
    char_count: int
    headings: list[str]        # Cleaned h1 + h2 headings
    text: str                  # Full extracted content
    is_glossary: bool          # True for ccpglossary/fcglossary/jpglossary pages
    is_suspect: bool           # True if char_count < 250
```

### GlossaryEntry

Parsed from glossary pages:

```python
@dataclass
class GlossaryEntry:
    term: str                  # Legal term (whitespace-trimmed)
    definition: str            # Plain-language definition
    court: str                 # jp | ccp | family
    source_url: str            # URL of the glossary page
```

### Chunk

Produced by the chunker. This is exactly the 14-field schema serialised to `corpus.jsonl` (Req 17.2) — one JSON object per line, no embedding vectors. Vectors live only in `data/vectors.npy`, where row *i* corresponds to line *i* of the corpus.

```python
@dataclass
class Chunk:
    chunk_id: str              # "{page_id}-{NNN}" — NNN zero-padded 3-digit seq within the page
    page_id: str               # First 12 chars of sha1(url), per scraping contract §1
    url: str                   # Citation URL (non-empty, validated)
    title: str                 # Citation title (non-empty, validated)
    heading: str               # Nearest preceding heading (may be empty for page start)
    court: str                 # Inherited from PageRecord
    topic: str                 # Inherited from PageRecord
    page_type: str             # Inherited from PageRecord
    language: str              # Inherited from PageRecord
    text: str                  # The text content of this chunk
    token_estimate: int        # tiktoken count for this chunk
    content_sha1: str          # sha1 of this chunk's text
    scraped_by: str            # Operator name, lowercase (contract §1)
    fetched_at: str            # Inherited from PageRecord (ISO 8601 UTC)
```

`chunk_id` identity rules:
- `page_id = sha1(url).hexdigest()[:12]` — deterministic, same URL always yields the same id
- Sequence is 0-based and zero-padded to 3 digits, so the first chunk of page `9816bc39121d` is `9816bc39121d-000`, the second `9816bc39121d-001`
- `chunk_id` replaces the previous `chunk_index` field: the ordinal is encoded in the id itself

Embeddings are carried in a separate parallel `list[list[float]]` produced by the embedder and indexed by corpus position, not as a field on `Chunk`. This keeps the corpus file free of vectors (Req 17.1) and makes the row-alignment invariant explicit.

### Component Interfaces

#### config.py — Constants and CLI

```python
# Paths
URL_LIST_PATH = "data/assigned_urls.txt"
CACHE_DIR = "data/cache"
CORPUS_PATH = "data/corpus.jsonl"
GLOSSARY_PATH = "data/glossary.jsonl"
BROKEN_LINKS_PATH = "data/broken_links.csv"
REPORT_PATH = "data/ingest_report.md"
VECTORS_PATH = "data/vectors.npy"

# Fetcher
PRODUCTION_HOST = "courts.delaware.gov"
USER_AGENT = "UD-Hennovate-Team402/1.0"
FETCH_TIMEOUT = 30  # seconds
RATE_LIMIT_SECONDS = 1.0  # courtesy limit, courts.delaware.gov ONLY — never AWS calls
MAX_RETRIES = 3  # 4 total attempts (1 original + 3 retries)
BACKOFF_BASE = 2  # seconds: 2, 4, 8

# Soft-404 markers (from team contract)
SOFT_404_MARKERS = (
    "no longer available",
    "the page you're looking for cannot be found",
    "perhaps the links below can help you find your way",
)

# Extraction
TITLE_STRIP_PATTERNS = [" - Help & Support", " - Delaware Courts"]
JUNK_HEADINGS = {"MENU", "Navigation", ""}
MIN_CHAR_COUNT = 250  # Below this = suspect

# Chunking
MIN_CHUNK_TOKENS = 500
MAX_CHUNK_TOKENS = 800
OVERLAP_TOKENS = 100
TIKTOKEN_ENCODING = "cl100k_base"

# AWS
AWS_REGION = "us-west-2"
AWS_TAG = {"team": "402"}

# Embedding (no rate limit — RATE_LIMIT_SECONDS does not apply to AWS calls)
EMBED_CONCURRENCY = 8           # default max in-flight Bedrock requests
EMBED_BACKOFF_BASE = 2          # per-request backoff on throttling: 2, 4, 8
EMBED_MAX_RETRIES = 3
EMBED_FAILURE_ABORT_RATIO = 0.5  # abort run if >50% of chunks fail

# Court mapping
COURT_MAP = {
    "ccp": "ccp",
    "family": "family",
    "fc": "family",
    "jp": "jp",
    "superior": "superior",
    "supreme": "supreme",
    "chancery": "chancery",
}

# Glossary page identifiers
GLOSSARY_IDENTIFIERS = ("ccpglossary", "fcglossary", "jpglossary")
```

CLI parsed via `argparse`:
- `--use-cache`: Skip network fetches, read from cache
- `--discover-links`: Extract and report outbound links (no fetch)
- `--embed-concurrency N`: Max in-flight Bedrock embedding requests (default `EMBED_CONCURRENCY` = 8)

#### fetcher.py — Network + Cache Layer

Responsibilities: Load URLs, rewrite hosts, check robots.txt, rate-limit, retry, detect soft-404s, write/read cache.

Key design decisions:
- Cache key: SHA-256 hash of the canonical URL → `data/cache/{hash}.html`
- Rate limiting: minimum 1.0 s between consecutive HTTP requests to `courts.delaware.gov`, enforced with a monotonic clock check (including URLs rewritten to that host). This is a courtesy limit for the court web server only — it is never applied to AWS API calls (Req 3.2).
- Retry: Catches `requests.Timeout` and HTTP 5xx; sleeps `BACKOFF_BASE ** attempt` seconds
- Soft-404: Substring match on decoded response body, case-insensitive
- robots.txt: `urllib.robotparser.RobotFileParser` loaded once at start; URLs failing check get status `robots_blocked`

```python
def fetch_all(urls: list[str], use_cache: bool) -> list[FetchResult]:
    """Fetch all URLs respecting rate limits, caching, and robots.txt."""
    ...

def rewrite_host(url: str) -> tuple[str, bool]:
    """Rewrite non-production hosts to courts.delaware.gov. Returns (url, was_rewritten)."""
    ...

def is_soft_404(html_text: str) -> str | None:
    """Returns matched marker string if soft-404, else None."""
    ...
```

#### extractor.py — Content Extraction

Responsibilities: Strip boilerplate, extract text (preserving tables/lists), derive metadata, parse glossaries.

Key design decisions:
- Primary extraction: `trafilatura.extract(html, include_tables=True, include_links=False)` — specified in team contract
- Fallback: If trafilatura returns empty/None, fall back to BeautifulSoup manual extraction
- Title cleaning: Strip everything from ` - Help & Support` or ` - Delaware Courts` onward, collapse whitespace
- Heading extraction: BeautifulSoup find_all h1+h2, collapse whitespace, drop MENU/Navigation/empty
- Glossary parsing: Split on first ` - ` in each line under single-letter headings (per contract §5)

##### Court and topic derivation

The URL shape is `/help/{topic}/{court-prefixed-filename}.aspx`. Topic and court come from different parts of the path — topic from a path segment, court from the *filename*, not from a segment:

- **Topic** (Req 9.2): the path segment immediately following `/help/`. Observed values in the URL_List: `changename`, `fees`, `garagekeeper`, `judgments`, `landlordtenant`, `licensesregistrations`, `links`, `proceedings`.
- **Court** (Req 9.3): case-insensitive prefix match against the filename, using `COURT_MAP`. A filename beginning with `ccp` → `ccp`; `jp` → `jp`; `fc` or `family` → `family`; `superior` → `superior`; `supreme` → `supreme`; `chancery` → `chancery`.
- **Fallback to `general`** (Req 9.4): when the filename has no recognised court prefix, or the URL is directory-style with no filename (path ends with `/`).
- **Directory-style URLs** (Req 9.6): additionally get `page_type = "index"`.
- **Language** (Req 9.7): `es` when the filename contains `-spanish`, otherwise `en`.

Example: `https://courts.delaware.gov/help/fees/jpfees.aspx` → topic `fees`, court `jp` (filename prefix `jp`), page_type `fee_schedule`, language `en`.

Observed court distribution across the 60 assigned URLs:

| Court | Pages |
|---|---|
| jp | 22 |
| ccp | 13 |
| general | 11 |
| family | 10 |
| supreme | 2 |
| superior | 1 |
| chancery | 1 |

The distribution is heavily skewed and three courts have a single-digit page count, which is why the per-court coverage check in the Run_Report is a **warning** rather than an assertion (Req 19.5). A zero count for `chancery` or `superior` after a partial-failure run is plausible and must not fail the run.

```python
def extract_all(fetch_results: list[FetchResult]) -> tuple[list[PageRecord], list[GlossaryEntry]]:
    """Extract content and metadata from all successfully fetched pages."""
    ...

def parse_glossary(html: str, court: str, source_url: str) -> list[GlossaryEntry]:
    """Parse glossary page into term/definition pairs."""
    ...

def derive_topic(url: str) -> str:
    """Return the path segment immediately following /help/."""
    ...

def derive_court(url: str) -> str:
    """Case-insensitive filename-prefix match via COURT_MAP; 'general' if no
    prefix matches or the URL is directory-style (path ends with '/')."""
    ...

def derive_page_type(url: str, text: str) -> str:
    """Classify page_type; directory-style URLs (path ends with '/') → 'index'."""
    ...
```

#### chunker.py — Token-Bounded Splitting

Responsibilities: Split content into 500-800 token chunks with ~100 token overlap, heading-aligned, table-preserving.

Key design decisions:
- Tokenizer: `tiktoken.get_encoding("cl100k_base")` — accurate, fast, compatible
- Algorithm: Walk content by heading sections → accumulate tokens → emit when 500-800 range reached
- Tables: Kept atomic; if >800 tokens, emitted as oversized chunk
- Overlap: Prepend last ~100 tokens of previous chunk to current (overlap takes priority over heading-boundary splits)
- Citation: Every chunk inherits `url` and `title` from its PageRecord (both validated non-empty); `heading` is nearest preceding heading
- Identity: `chunk_id = f"{page.page_id}-{seq:03d}"`, `seq` 0-based within the page; `content_sha1` is the sha1 of the chunk's own `text`

```python
def chunk_all(pages: list[PageRecord]) -> list[Chunk]:
    """Split all pages into citation-carrying chunks."""
    ...

def split_page(page: PageRecord) -> list[Chunk]:
    """Split a single page into chunks respecting token bounds and tables."""
    ...
```

#### embedder.py — Bedrock Integration

Responsibilities: Discover available models, generate embeddings concurrently with per-request retry.

Key design decisions:
- Discovery: `bedrock_client.list_foundation_models(byOutputModality='EMBEDDING')` → filter for ACTIVE → pick first
- Likely model: `amazon.titan-embed-text-v2:0` (1024 dim) but never hardcoded
- **No rate limit on Bedrock.** The 1.0 s interval is a courtesy limit scoped to `courts.delaware.gov` and does not apply to AWS API calls (Req 3.2). There is no sleep between embedding requests.
- Concurrency (Req 15.1): a bounded worker pool (`ThreadPoolExecutor` with `max_workers=EMBED_CONCURRENCY`, default 8) keeps up to 8 requests in flight. Override with `--embed-concurrency N`.
- Retry (Req 15.2): a worker that receives HTTP 429 or `ThrottlingException` backs off *within its own thread* — 2 s, 4 s, 8 s, up to 3 retries. Backoff is per-request, so a throttled request never stalls the other in-flight requests or the pool.
- Ordering: results are collected by submission index, so the returned vector list is in the same order as the input chunks regardless of completion order. This is what guarantees row alignment with the corpus.
- Failure tolerance: single chunk fail after retries → record in Run_Report and continue with a `None` slot (Req 15.3); >50% of chunks fail → abort the run (Req 15.5).
- Tagging: `team=402` applied to every taggable resource the embedder touches; a tagging failure is fatal (Req 22).

```python
def discover_model(bedrock_client) -> str:
    """Find first active embedding model. Exits if none available."""
    ...

def embed_all(
    chunks: list[Chunk],
    model_id: str,
    concurrency: int = EMBED_CONCURRENCY,
) -> list[list[float] | None]:
    """Embed all chunks with up to `concurrency` requests in flight.

    Returns vectors ordered by input chunk index (None for chunks that failed
    after all retries). Aborts if more than EMBED_FAILURE_ABORT_RATIO fail.
    """
    ...

def embed_one_with_backoff(text: str, model_id: str) -> list[float]:
    """Single Bedrock call; retries 429/ThrottlingException with 2/4/8s backoff
    inside the calling thread, without blocking other in-flight requests."""
    ...
```

#### store.py — Persistence

Responsibilities: Write the two row-aligned artifacts (`corpus.jsonl` and `vectors.npy`), write glossary JSONL, and enforce the alignment invariant on load.

Key design decisions:
- **Two artifacts, one ordering.** `corpus.jsonl` holds one JSON object per line with the 14 `Chunk` fields and **no vectors** (Req 17.1, 17.2). `vectors.npy` holds a 2-D `float32` array written with `numpy.save`, where row *i* is the embedding of the chunk on line *i* of the corpus (Req 17.3). Row index is the only join key — there is no id column in the array.
- Chunks whose embedding failed are excluded from both files together, so the two never drift.
- Soft-404-derived chunks never reach this layer (Req 17.6).
- **Load-time assertion** (Req 17.4, 17.5): `load_corpus_and_vectors()` asserts `len(corpus_lines) == vectors.shape[0]` and, on mismatch, exits with a message reporting both counts.
- Search: load, L2-normalize rows, dot product against the normalized query → top-k `(row_index, cosine_score)`. The row index is used directly as the corpus line index to resolve chunk metadata (Req 18.3).

```python
def write_corpus(chunks: list[Chunk], path: str = CORPUS_PATH) -> None:
    """Write chunk metadata to corpus.jsonl, one JSON object per line, no vectors."""
    ...

def write_vectors(vectors: list[list[float]], path: str = VECTORS_PATH) -> None:
    """Save vectors as a 2-D float32 array; row i ↔ corpus line i."""
    ...

def write_glossary(entries: list[GlossaryEntry], path: str = GLOSSARY_PATH) -> None:
    """Write glossary entries to glossary.jsonl."""
    ...

def load_corpus_and_vectors(
    corpus_path: str = CORPUS_PATH,
    vectors_path: str = VECTORS_PATH,
) -> tuple[list[dict], "np.ndarray"]:
    """Load both artifacts and assert row alignment.

    Exits with a descriptive error reporting both counts if
    len(corpus_lines) != vectors.shape[0].
    """
    ...

def search(query_vector: list[float], top_k: int = 5) -> list[tuple[int, float]]:
    """Return top-k (row_index, cosine_score). row_index is the corpus line index."""
    ...
```

#### reporter.py — Output Reports

Responsibilities: Generate `broken_links.csv` and `ingest_report.md`.

```python
@dataclass
class RunStats:
    pages_attempted: int
    pages_indexed: int
    soft_404_count: int
    hard_failure_count: int
    robots_blocked_count: int
    host_rewrites: list[tuple[str, str]]
    suspect_pages: list[tuple[str, int]]
    chunk_count: int
    total_tokens: int
    embedding_model: str
    embedding_failures: int
    court_counts: dict[str, int]
    topic_counts: dict[str, dict[str, int]]
    discovered_links: list[str]

def write_broken_links(broken: list[FetchResult], path: str) -> None:
    """Write broken_links.csv with header row."""
    ...

def write_report(stats: RunStats, path: str) -> None:
    """Write ingest_report.md with full coverage stats."""
    ...
```

#### verifier.py — Post-Ingestion Spot-Check

Responsibilities: Sample 5 chunks, verify citations resolve, print for human review.

```python
def verify(corpus_path: str, sample_size: int = 5) -> None:
    """Sample chunks and verify each chunk's `url` is live and not a soft-404,
    printing text plus citation (url, title, heading) for human review."""
    ...
```

## Correctness Properties

### Property 1: Citation Integrity

**Validates: Requirements 13, 17**

Every chunk in `corpus.jsonl` has a non-empty `url` and `title`. Violation is a fatal error that halts the pipeline.

### Property 2: Soft-404 Exclusion

**Validates: Requirements 6, 7, 17**

No chunk derived from a page detected as soft-404 appears in `corpus.jsonl`. Every soft-404 appears in `broken_links.csv`.

### Property 3: Token Bounds

**Validates: Requirements 12.1, 12.2, 12.3**

Every chunk contains between 500-800 tokens. Exceptions: final chunk of a page may be shorter; oversized table chunks may be longer.

### Property 4: Cache Determinism

**Validates: Requirements 16.1, 16.2, 16.3**

Given the same URL, the cache key is always the same SHA-256 hash. `--use-cache` produces identical extraction results as a fresh fetch of the same content.

### Property 5: Rate Limit Guarantee

**Validates: Requirements 3.1**

Minimum 1.0 seconds between consecutive HTTP requests to the same host, enforced via monotonic clock.

### Property 6: Idempotent Output

**Validates: Requirements 16, 17, 21**

Running the pipeline twice with `--use-cache` produces identical `corpus.jsonl` (deterministic chunking and embedding given same input).

### Property 7: Corpus/Vector Row Alignment

**Validates: Requirements 17.3, 17.4, 17.5**

The number of lines in `data/corpus.jsonl` always equals the number of rows in `data/vectors.npy`, and row *i* of the vector array is the embedding of the chunk on line *i* of the corpus. This holds regardless of embedding completion order or partial failures, since a chunk and its vector are always written or dropped together. A mismatch detected on load is a fatal error: the pipeline exits with a descriptive message reporting both counts.

### Pre-conditions

- `data/assigned_urls.txt` exists and contains at least one URL
- AWS credentials are available via ambient resolution (env vars, profile, or IAM role)
- At least one embedding model is enabled in Bedrock `us-west-2`
- Network access to `courts.delaware.gov` (unless `--use-cache` with full cache)

### Post-conditions

- `data/corpus.jsonl` exists with at least 1 chunk
- `data/glossary.jsonl` exists (may be empty if all glossary pages are soft-404)
- `data/broken_links.csv` exists (header row always present)
- `data/ingest_report.md` exists with a page count listed for all seven court values, including zeros (zeros are warnings, not failures)
- `data/vectors.npy` exists as a 2-D float32 array whose row count equals the corpus line count

## Error Handling

| Error Type | Severity | Behavior | Requirement |
|---|---|---|---|
| URL file missing/empty | Fatal | exit(1) with descriptive message | Req 1 |
| Single fetch failure (after 4 attempts) | Recoverable | Log to broken_links.csv, continue | Req 4, 7 |
| Soft-404 detected | Recoverable | Log to broken_links.csv, skip page | Req 6, 7 |
| robots.txt blocks URL | Recoverable | Log to report, skip page | Req 2 |
| Host rewrite parse failure | Recoverable | Use original URL, log to report | Req 5 |
| Extraction boilerplate removal fails | Recoverable | Continue with partial content, warn in report | Req 8 |
| Cache read failure (--use-cache) | Page-fatal | Log to broken_links, skip page, no network fallback | Req 16 |
| Chunk missing citation data | Fatal | exit(1) indicating which chunk | Req 13 |
| No Bedrock embedding model available | Fatal | exit(1) with descriptive message | Req 14 |
| Single embedding failure (after retries) | Recoverable | Log to report, continue | Req 15 |
| >50% embedding failures in a run | Fatal | Abort run, report failure count | Req 15 |
| Corpus line count ≠ vectors.npy row count | Fatal | exit(1) reporting both counts | Req 17.4, 17.5 |
| Court page count of zero | Recoverable | Warning in report naming the court, run completes successfully | Req 19.5 |
| AWS tagging failure | Fatal | exit(1) with descriptive message | Req 22 |
| Run report write failure | Recoverable | Print to stderr, continue processing | Req 15 |

### Error Propagation

Errors are collected in a `RunContext` object passed through the pipeline:

```python
@dataclass
class RunContext:
    broken_links: list[FetchResult]
    host_rewrites: list[tuple[str, str]]
    suspect_pages: list[tuple[str, int]]
    embedding_failures: list[tuple[str, str]]  # (chunk_id, reason)
    warnings: list[str]
```

Each phase appends to this context. The reporter reads it at the end to generate outputs.

## Dependencies

```
# requirements.txt
requests>=2.31.0
beautifulsoup4>=4.12.0
lxml>=5.0.0
trafilatura>=1.8.0
tiktoken>=0.7.0
numpy>=1.26.0
boto3>=1.34.0
```

## Performance Budget

For 60 URLs completing in under 10 minutes:

| Phase | Estimated Time | Bottleneck |
|---|---|---|
| Fetch (60 URLs × 1.0s courtesy interval) | ~60s | Court server rate limit |
| Extract (60 pages) | ~2s | CPU (trafilatura) |
| Chunk (~800 chunks) | ~1s | CPU (tiktoken) |
| Embed (~800 chunks, 8 concurrent, no rate limit) | ~100-120s | Bedrock round-trip latency |
| Store + Report + Verify | ~5s | Disk I/O |
| **Total** | **~3 minutes** | Fetch and embed phases roughly equal |

Embedding is now the smaller half of the budget: ~800 chunks at 8-way concurrency and roughly 1 s per Bedrock round trip is ~100 requests deep, so ~100-120 s including retry overhead. That leaves ample headroom against the 10-minute ceiling in Req 21.3.

With `--use-cache`: fetch phase drops to under a second, total ~2 minutes.

## Security Considerations

- No credentials in code or committed files; relies on ambient AWS credential chain
- `.gitignore` excludes `data/cache/`, `.env`, `*.pem`, credential files
- Cache contains raw HTML from public government pages (no PII)
- All AWS API calls go to `us-west-2` only
- No outbound data transmission except to Bedrock for embeddings

## Testing Strategy

| Test | What It Validates | How |
|---|---|---|
| test_soft404.py | Soft-404 detection with all 3 markers | Feed known HTML, assert detection |
| test_fetcher.py | Host rewriting, cache key generation | Unit test with mocked requests |
| test_extractor.py | Title cleaning, topic from `/help/` segment, court from filename prefix with `general` fallback, glossary parsing | Unit test with sample HTML and URL fixtures |
| test_chunker.py | Token bounds, table preservation, `chunk_id` format `{page_id}-{NNN}`, citation attachment | Unit test with known text |
| test_store.py | Corpus contains no vector field; `vectors.npy` row count equals corpus line count; mismatch exits with both counts | Unit test with synthetic chunks and vectors |
| Integration (manual) | Full pipeline E2E | Run against live site, inspect report |

## Traceability Matrix

| Requirement | Component(s) | Key Function(s) |
|---|---|---|
| Req 1: URL Loading | config.py, __main__.py | `load_urls()` |
| Req 2: Robots.txt | fetcher.py | `init_robots_parser()`, `check_robots()` |
| Req 3: Rate Limiting | fetcher.py | `_enforce_rate_limit()` |
| Req 4: Retry/Backoff | fetcher.py | `fetch_with_retry()` |
| Req 5: Host Rewriting | fetcher.py | `rewrite_host()` |
| Req 6: Soft-404 | fetcher.py | `is_soft_404()` |
| Req 7: Broken Links | reporter.py | `write_broken_links()` |
| Req 8: Extraction | extractor.py | `extract_page()` |
| Req 9: Metadata | extractor.py | `extract_metadata()`, `derive_topic()` (segment after `/help/`), `derive_court()` (filename prefix → `general` fallback), `derive_page_type()` (directory-style → `index`) |
| Req 10: Short Pages | extractor.py, reporter.py | `flag_suspect()` |
| Req 11: Glossary | extractor.py | `parse_glossary()` |
| Req 12: Chunking | chunker.py | `split_page()` |
| Req 13: Citation Metadata | chunker.py | `attach_citations()` |
| Req 14: Model Discovery | embedder.py | `discover_model()` |
| Req 15: Concurrent Embedding | embedder.py | `embed_all()` (bounded pool, `--embed-concurrency`, default 8), `embed_one_with_backoff()` (per-request 2/4/8s backoff, non-blocking) |
| Req 16: HTML Caching | fetcher.py | `read_cache()`, `write_cache()` |
| Req 17: Corpus + Vectors Output | store.py | `write_corpus()` (14 fields, no vectors), `write_vectors()` (float32 2-D, row-aligned) |
| Req 17.4/17.5: Row Alignment Assertion | store.py | `load_corpus_and_vectors()` — asserts `len(corpus_lines) == vectors.shape[0]`, exits with both counts on mismatch |
| Req 18: Vector Store | store.py | `search()` (cosine top-k; row index → corpus line index) |
| Req 19: Run Report | reporter.py | `write_report()` — per-court counts for all seven values, zero counts emitted as warnings |
| Req 20: Verification | verifier.py | `verify()` |
| Req 21: Single Command | __main__.py | `main()` |
| Req 22: AWS Tagging | embedder.py | applied to Bedrock calls |
| Req 23: Credential Safety | config.py | ambient resolution only |
| Req 24: Link Discovery | fetcher.py | `discover_links()` |

## Deployment Notes

This is a local CLI tool, not a deployed service. To run:

```bash
cd Hackathon2026
pip install -r requirements.txt
python -m ingest                    # Full run
python -m ingest --use-cache        # Re-run from cache
python -m ingest --discover-links   # Also report outbound links
python -m ingest --embed-concurrency 4   # Throttle back if Bedrock quota is tight
```

The corpus and vector store produced by this pipeline are consumed by the retrieval layer (separate spec) which runs in Lambda. The handoff is `data/corpus.jsonl` and `data/vectors.npy` uploaded to S3. They must be uploaded and versioned together — the retrieval layer joins them by row index, so a stale pairing silently corrupts every citation.
