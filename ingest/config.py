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


# --- Plain-language watchlist (F3 content health) -----------------------------
# Court vocabulary a member of the public is likely to hit on courts.delaware.gov
# without already knowing what it means. `ingest.audit.watchlist_gaps()` reports,
# for each of these, how many indexed pages USE the word versus whether anything
# indexed EXPLAINS it.
#
# This list is hand-maintained, and that is a deliberate choice rather than a
# shortcut. Automatic discovery was tried first and rejected: ranking corpus
# vocabulary by page count surfaced "office" (184 pages), "hours" (107),
# "Wilmington" (84) and "Dover" (72) — navigation furniture and place names, not
# jargon. Restricting candidates to words the Courts use inside their own
# glossary definitions did no better, and it missed "prothonotary" entirely,
# because the glossary never uses that word either. Separating legal register
# from ordinary English needs a general-language frequency model, which is a
# dependency this project should not take on for a dashboard panel.
#
# Multi-word entries are matched as phrases. Matching is word-boundary and
# case-insensitive, so "file" does not match "filed".
GLOSSARY_WATCHLIST = (
    # court and officer names people are told to visit without explanation
    "prothonotary", "register in chancery", "register of wills", "court of chancery",
    "justice of the peace", "court of common pleas", "commissioner", "magistrate",
    "bailiff", "alderman's court",
    # procedure
    "praecipe", "capias", "recognizance", "arraignment", "case review",
    "preliminary hearing", "continuance", "docket", "summons", "subpoena",
    "service of process", "default judgment", "writ of possession", "garnishment",
    "attachment", "levy", "replevin", "summary possession", "voir dire",
    "nolo contendere", "nolle prosequi", "remand", "stipulation", "deposition",
    "interrogatories", "affidavit", "pleading", "expungement", "pardon",
    # money and access
    "filing fee", "fee waiver", "in forma pauperis", "restitution", "bond",
    "bail", "lien", "escheat",
    # family
    "custody", "visitation", "child support", "alimony", "divorce", "annulment",
    "guardianship", "guardian ad litem", "adoption",
    "termination of parental rights", "name change",
    # protection from abuse
    "protection from abuse", "protective order", "no contact order",
    # self-representation and accommodations
    "pro se", "interpreter", "ada accommodation", "dress code", "small claims",
    "landlord tenant", "mediation", "arbitration",
)

# A watchlist term is only reported once this many indexed pages use it. Below
# the floor, "nothing explains it" is not evidence of anything — the site barely
# mentions it, so nobody is being sent looking.
WATCHLIST_MIN_PAGES = 3
