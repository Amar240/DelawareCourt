"""Constants for the ingestion pipeline: paths, fetcher tuning, extraction and
chunking rules, and AWS settings.

Credential safety (Req 23.1, 23.2): this module contains no AWS credentials,
API keys, secrets, or account identifiers. All AWS access relies on ambient
credential resolution (environment variables, IAM role, or AWS profile).
"""

# --- Paths -------------------------------------------------------------------
URL_LIST_PATH = "data/assigned_urls.txt"
CACHE_DIR = "data/cache"
CORPUS_PATH = "data/corpus.jsonl"
GLOSSARY_PATH = "data/glossary.jsonl"
BROKEN_LINKS_PATH = "data/broken_links.csv"
REPORT_PATH = "data/ingest_report.md"
VECTORS_PATH = "data/vectors.npy"

# --- Fetcher -----------------------------------------------------------------
PRODUCTION_HOST = "courts.delaware.gov"
USER_AGENT = "UD-Hennovate-Team402/1.0"
FETCH_TIMEOUT = 30  # seconds
RATE_LIMIT_SECONDS = 1.0  # courtesy limit, courts.delaware.gov ONLY — never AWS calls
MAX_RETRIES = 3  # 4 total attempts (1 original + 3 retries)
BACKOFF_BASE = 2  # seconds: 2, 4, 8

# Soft-404 markers, verbatim from Docs/SCRAPING_CONTRACT.md §3.
# This server returns HTTP 200 with a "no longer available" body for missing
# pages, so the status code alone cannot be trusted. Matched case-insensitively.
SOFT_404_MARKERS = (
    "no longer available",
    "the page you're looking for cannot be found",
    "perhaps the links below can help you find your way",
)

# --- Extraction --------------------------------------------------------------
TITLE_STRIP_PATTERNS = [" - Help & Support", " - Delaware Courts"]
JUNK_HEADINGS = {"MENU", "Navigation", ""}
MIN_CHAR_COUNT = 250  # Below this = suspect

# --- Chunking ----------------------------------------------------------------
MIN_CHUNK_TOKENS = 500
MAX_CHUNK_TOKENS = 800
OVERLAP_TOKENS = 100
TIKTOKEN_ENCODING = "cl100k_base"

# --- AWS ---------------------------------------------------------------------
AWS_REGION = "us-west-2"
AWS_TAG = {"team": "402"}

# Preferred embedding model — pinned, not discovered.
#
# `discover_model()` returns the first ACTIVE + ON_DEMAND model Bedrock reports,
# and Bedrock lists `amazon.titan-embed-g1-text-02` (2023, 1536-dim) ahead of
# `amazon.titan-embed-text-v2:0` (1024-dim). Nothing selected g1 on merit — it
# sorts first, so the original corpus was embedded with it by alphabetical
# accident rather than by a decision anyone made.
#
# Pinning also makes a run reproducible: retrieval quality must not silently
# change because AWS reordered a catalogue response between two runs.
#
# This is a *preference*, not a requirement. If the pinned id is not among the
# models this account can actually invoke on demand, discovery falls back to its
# normal first-available behaviour rather than failing the run — so a different
# account, region, or model-access grant still works untouched.
#
# Set to None to restore pure discovery.
PREFERRED_EMBEDDING_MODEL_ID = "amazon.titan-embed-text-v2:0"

# Embedding (no rate limit — RATE_LIMIT_SECONDS does not apply to AWS calls)
EMBED_CONCURRENCY = 8            # default max in-flight Bedrock requests
EMBED_BACKOFF_BASE = 2           # per-request backoff on throttling: 2, 4, 8
EMBED_MAX_RETRIES = 3
EMBED_FAILURE_ABORT_RATIO = 0.5  # abort run if >50% of chunks fail

# --- Metadata derivation -----------------------------------------------------
# Court is derived from a case-insensitive filename *prefix* match, not a path
# segment. No match (or a directory-style URL) falls back to "general".
COURT_MAP = {
    "ccp": "ccp",
    "family": "family",
    "fc": "family",
    "jp": "jp",
    "superior": "superior",
    "supreme": "supreme",
    "chancery": "chancery",
}

# Site sections: the first path segment of a URL, and the corpus's top-level
# facet. `topic` (the second segment) is scoped *within* a section, not a
# replacement for it — `/aoc/fees.aspx` and `/help/fees/jpfees.aspx` both carry
# topic `fees` but answer to different audiences.
#
# The site root (`https://courts.delaware.gov/`, no path segments) has no
# section segment to read, so it gets ROOT_SECTION.
ROOT_SECTION = "root"

# The known sections, derived from the assigned URL list. This is an enum the
# validator enforces, and deliberately closed: `derive_section()` returns an
# unrecognised first segment verbatim rather than bucketing it as "other", so a
# URL from a new section fails validation loudly and gets added here on purpose
# instead of disappearing into a catch-all.
SECTIONS = (
    ROOT_SECTION,
    "aoc",
    "career",
    "cascade",
    "childadvocate",
    "childdeath",
    "declt",
    "drpc",
    "efiling",
    "feedback",
    "help",
    "lawlibraries",
    "locations",
    "opinions",
    "publicguardian",
    "rules",
    "supreme",
)

# Topic fallback when a URL has no second path segment (`/aoc/`, `/rules/`).
GENERAL_TOPIC = "general"

# Glossary page identifiers (contract §5) — the highest-value pages in the corpus.
GLOSSARY_IDENTIFIERS = ("ccpglossary", "fcglossary", "jpglossary")

# Operator first name, lowercase (contract §1). Stamped on every page record,
# glossary entry, chunk, and broken-link row so format problems trace to a person.
SCRAPED_BY = "amarnath"
