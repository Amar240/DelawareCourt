# Requirements Document

## Introduction

This document specifies the requirements for the Knowledge Base Ingestion Pipeline, a subsystem of the Delaware Courts self-help assistant. The pipeline transforms the authoritative list of 308 assigned court URLs into a clean, chunked, embedded, and queryable knowledge base with verifiable citations; the measured successful output contains 305 indexed pages. Scope is limited to ingestion; retrieval, guardrails, and UI are separate specs.

## Glossary

- **Pipeline**: The end-to-end Python process that fetches, extracts, chunks, embeds, and stores court self-help web pages.
- **URL_List**: The authoritative input file (`data/assigned_urls.txt`) containing 308 assigned URLs, one per line.
- **Fetcher**: The component responsible for downloading web pages while respecting rate limits and robots.txt.
- **Soft_404**: An HTTP 200 response whose body contains markers indicating the page no longer exists (e.g., "no longer available", "the page you're looking for cannot be found").
- **Extractor**: The component that strips boilerplate and extracts main content, metadata, and structure from raw HTML.
- **Chunker**: The component that splits extracted content into token-bounded segments with overlap and metadata.
- **Embedder**: The component that generates vector embeddings via Amazon Bedrock.
- **Corpus**: The output file `data/corpus.jsonl` containing one chunk per line with text and metadata, and no embedding vectors.
- **Vector_File**: The output file `data/vectors.npy` containing a 2-dimensional float32 array of embedding vectors whose row order corresponds exactly to the line order of the Corpus.
- **Vector_Store**: A simple file-based vector index built from the Vector_File and aligned to the Corpus by row index, used for similarity search.
- **Run_Report**: The Markdown file `data/ingest_report.md` summarizing each pipeline execution.
- **Broken_Links_Report**: The CSV file `data/broken_links.csv` listing all detected soft-404 and hard-failure URLs.
- **Glossary_File**: The JSONL file `data/glossary.jsonl` containing structured term/definition pairs from court glossary pages.
- **Cache**: A local directory storing raw HTML keyed by URL to avoid redundant network fetches.
- **Court**: One of seven court code values: `jp`, `ccp`, `family`, `superior`, `supreme`, `chancery`, or `general`. The value `general` applies to pages that are not specific to a single Delaware court division, consistent with the scraping output contract.
- **Section**: The top-level corpus facet derived from the normalized first URL path segment. Section uses the closed enum `root`, `aoc`, `career`, `cascade`, `childadvocate`, `childdeath`, `declt`, `drpc`, `efiling`, `feedback`, `help`, `lawlibraries`, `locations`, `opinions`, `publicguardian`, `rules`, or `supreme`. Site-root URLs and root-level files use `root`; an unrecognized first segment fails validation rather than being bucketed into `other`.
- **Page_Type**: One of seven page classification values: `fee_schedule`, `glossary`, `procedure`, `faq`, `index`, `links`, or `other`.

## Requirements

### Requirement 1: URL Input Loading

**User Story:** As a pipeline operator, I want to load URLs from a single authoritative file, so that the pipeline processes exactly the assigned pages.

#### Acceptance Criteria

1. WHEN the Pipeline is invoked, THE Fetcher SHALL read the 308 assigned URLs from the URL_List file (`data/assigned_urls.txt`).
2. IF the URL_List file does not exist or is empty, THEN THE Pipeline SHALL exit with a descriptive error message and a non-zero exit code.
3. THE Pipeline SHALL process only URLs present in the URL_List and SHALL NOT crawl or discover additional links unless the `--discover-links` flag is explicitly passed.
4. WHEN the Pipeline completes a full run against the authoritative URL_List, THE Pipeline SHALL index exactly 305 pages from the 308 assigned URLs.

---

### Requirement 2: Robots.txt Compliance and User-Agent

**User Story:** As a responsible crawler operator, I want the pipeline to respect robots.txt and identify itself clearly, so that the government server is not abused.

#### Acceptance Criteria

1. WHEN fetching begins, THE Fetcher SHALL download and parse the `robots.txt` file for `courts.delaware.gov`.
2. WHILE fetching pages, THE Fetcher SHALL skip any URL disallowed by `robots.txt` for the configured User-Agent and record the skip in the Run_Report.
3. THE Fetcher SHALL include a descriptive User-Agent header identifying the pipeline: `UD-Hennovate-Team402/1.0`.

---

### Requirement 3: Rate Limiting

**User Story:** As a pipeline operator, I want the fetcher to limit request frequency, so that the government server is not overloaded.

#### Acceptance Criteria

1. WHILE fetching pages, THE Fetcher SHALL wait at least 1.0 seconds (strictly enforced, no tolerance for timing precision) between consecutive HTTP requests to `courts.delaware.gov`, including requests to any non-production host that is rewritten to `courts.delaware.gov`.
2. THE Fetcher SHALL apply the 1.0 second minimum interval only to HTTP requests to the court web server, and SHALL NOT apply it to AWS API calls.

---

### Requirement 4: Retry with Exponential Backoff

**User Story:** As a pipeline operator, I want transient failures retried automatically, so that temporary network issues do not abort the run.

#### Acceptance Criteria

1. WHEN a fetch attempt results in a timeout or an HTTP 5xx response, THE Fetcher SHALL retry the request up to 3 additional times (4 total attempts: 1 original + 3 retries) with exponential backoff.
2. IF all 3 retries fail after the original attempt, THEN THE Fetcher SHALL record the URL in the Broken_Links_Report with the reason "hard failure after 3 retries" and the timestamp.

---

### Requirement 5: Host Rewriting

**User Story:** As a pipeline operator, I want non-production hostnames rewritten to the canonical host, so that the pipeline fetches from the correct server.

#### Acceptance Criteria

1. WHEN a URL in the URL_List contains a non-production host (e.g., `dev.courts.state.de.us`), THE Fetcher SHALL rewrite the host to `courts.delaware.gov` while preserving the path and query string.
2. WHEN a host rewrite occurs, THE Pipeline SHALL record the original URL and the rewritten URL in the Run_Report.
3. IF URL parsing or reconstruction fails during host rewriting, THEN THE Fetcher SHALL skip the rewrite and use the original non-production URL, recording the failure in the Run_Report.

---

### Requirement 6: Soft-404 Detection

**User Story:** As a content curator, I want dead pages detected by body content analysis, so that misleading "200 OK" ghost pages are never indexed.

#### Acceptance Criteria

1. WHEN a fetched page returns HTTP 200, THE Fetcher SHALL inspect the response body for soft-404 markers including "no longer available" and "the page you're looking for cannot be found" (case-insensitive).
2. WHEN a soft-404 is detected, THE Fetcher SHALL exclude the page from further processing and SHALL NOT pass it to the Extractor.
3. WHEN a soft-404 is detected, THE Pipeline SHALL write a row to `data/broken_links.csv` containing the URL, detection reason ("soft-404: <matched marker>"), and an ISO 8601 timestamp.

---

### Requirement 7: Broken Links Report

**User Story:** As the Courts' web team, I want a CSV of all broken links with reasons and timestamps, so that content issues can be identified and fixed.

#### Acceptance Criteria

1. THE Pipeline SHALL write `data/broken_links.csv` with columns: `url`, `reason`, `timestamp`.
2. WHEN a hard failure (timeout/5xx after retries) occurs, THE Pipeline SHALL append a row with reason "hard failure" and the ISO 8601 timestamp.
3. WHEN a soft-404 is detected, THE Pipeline SHALL append a row with reason "soft-404: <matched marker>" and the ISO 8601 timestamp.

---

### Requirement 8: Content Extraction

**User Story:** As a retrieval engineer, I want only meaningful page content extracted, so that repeated boilerplate does not pollute search results.

#### Acceptance Criteria

1. WHEN processing a fetched HTML page, THE Extractor SHALL remove navigation elements, headers, footers, breadcrumbs, and script tags.
2. THE Extractor SHALL preserve HTML table structures and ordered/unordered list structures in the extracted content.
3. THE Extractor SHALL extract and retain the page title from the HTML `<title>` tag or first `<h1>` element.
4. IF the Extractor fails to remove any boilerplate element, THEN THE Extractor SHALL continue extraction with the remaining content and log a warning in the Run_Report.

---

### Requirement 9: Metadata Capture

**User Story:** As a retrieval engineer, I want structured metadata per page, so that chunks can be filtered and citations generated accurately.

#### Acceptance Criteria

1. FOR EACH successfully extracted page, THE Extractor SHALL capture: source URL, page title, court code, section, topic, page_type, language, last_modified (from HTTP `Last-Modified` header if present), fetch timestamp (ISO 8601), and character count.
2. THE Extractor SHALL derive the topic from the second normalized URL path segment (the segment after the section), strip any file extension from the segment, and use `general` when no second segment exists.
3. THE Extractor SHALL derive the court code by matching the URL filename prefix case-insensitively against the following patterns: a filename beginning with `ccp` maps to `ccp`; `jp` maps to `jp`; `fc` or `family` maps to `family`; `superior` maps to `superior`; `supreme` maps to `supreme`; `chancery` maps to `chancery`.
4. IF the URL filename has no recognised court prefix, OR the URL is directory-style with no filename (the path ends with `/`), THEN THE Extractor SHALL set the court code to `general`.
5. THE Extractor SHALL set page_type to one of `fee_schedule`, `glossary`, `procedure`, `faq`, `index`, `links`, or `other`.
6. WHEN the URL is directory-style with no filename (the path ends with `/`), THE Extractor SHALL set page_type to `index`.
7. THE Extractor SHALL set language to `es` for pages whose filename contains `-spanish`, and `en` for all other pages.
8. THE Extractor SHALL derive the section from the normalized first URL path segment using the closed Section enum, assign `root` to site-root URLs and root-level files, and fail validation for an unrecognized first segment rather than assign `other`.

---

### Requirement 10: Short Page Flagging

**User Story:** As a content curator, I want pages with very little text flagged, so that stub or broken pages are reviewed before indexing.

#### Acceptance Criteria

1. WHEN extracted text for a page is fewer than 250 characters, THE Extractor SHALL flag the page as suspect.
2. THE Pipeline SHALL list all suspect pages in the Run_Report under a "Suspiciously Short Pages" section with URL and character count.
3. THE Pipeline SHALL still index suspect pages into the Corpus (they are flagged, not excluded).

---

### Requirement 11: Glossary Page Detection and Parsing

**User Story:** As a vocabulary layer developer, I want glossary pages parsed into structured term/definition pairs, so that plain-language definitions are separately queryable.

#### Acceptance Criteria

1. WHEN a URL path contains `ccpglossary`, `fcglossary`, or `jpglossary`, THE Extractor SHALL tag the page as a glossary page.
2. FOR EACH glossary page, THE Extractor SHALL parse the content into term/definition pairs.
3. THE Pipeline SHALL write all term/definition pairs to `data/glossary.jsonl` with one JSON object per line, each containing fields: `term`, `definition`, `court`, and `source_url`.
4. THE Pipeline SHALL also process glossary pages through the normal chunking path so they appear in the Corpus.

---

### Requirement 12: Chunking with Token Bounds

**User Story:** As a retrieval engineer, I want content split into appropriately-sized chunks, so that embeddings capture coherent topics without exceeding model limits.

#### Acceptance Criteria

1. THE Chunker SHALL split extracted page content into chunks of 500 to 800 tokens with approximately 100 tokens of overlap between consecutive chunks.
2. THE Chunker SHALL prefer splitting at heading boundaries so that a single chunk does not span content from two different headings; however, the ~100 token overlap requirement takes priority over heading-boundary splits.
3. THE Chunker SHALL keep any HTML table entirely within a single chunk and SHALL NOT split a table across chunk boundaries.

---

### Requirement 13: Chunk Citation Metadata

**User Story:** As a retrieval engineer, I want every chunk traceable to its source, so that the assistant can always provide a citation link.

#### Acceptance Criteria

1. FOR EACH chunk, THE Chunker SHALL attach: source URL, page title, and the nearest preceding heading text.
2. IF a chunk lacks a source URL or page title, THEN THE Pipeline SHALL treat it as a fatal error and halt with a descriptive message indicating which chunk is missing citation data.

---

### Requirement 14: Embedding Model Discovery

**User Story:** As a pipeline operator, I want the pipeline to discover available embedding models at runtime, so that it does not assume a model that may not be enabled.

#### Acceptance Criteria

1. WHEN the embedding phase begins, THE Embedder SHALL query the Amazon Bedrock API in `us-west-2` to list embedding models enabled for the current account.
2. THE Embedder SHALL select the first available embedding model and record the chosen model ID in the Run_Report.
3. IF no embedding model is enabled, THEN THE Pipeline SHALL exit with a descriptive error message.

---

### Requirement 15: Embedding Throttling

**User Story:** As a pipeline operator, I want embedding requests rate-limited and retried, so that Bedrock throttling does not cause data loss.

#### Acceptance Criteria

1. THE Embedder SHALL issue Bedrock embedding requests concurrently with a default maximum of 8 in-flight requests, configurable via the `--embed-concurrency` flag.
2. WHEN a Bedrock API call is throttled (HTTP 429 or `ThrottlingException`), THE Embedder SHALL retry that request with exponential backoff starting at 2 seconds and doubling on each attempt, up to 3 retries, while allowing other in-flight requests to continue.
3. IF all retries for a chunk fail, THEN THE Pipeline SHALL record the failure in the Run_Report and continue processing remaining chunks.
4. IF the Pipeline cannot record an embedding failure in the Run_Report, THEN THE Pipeline SHALL continue processing remaining chunks regardless.
5. IF more than 50 percent of chunks fail embedding, THEN THE Pipeline SHALL abort the run with a descriptive error message.

---

### Requirement 16: HTML Caching

**User Story:** As a pipeline operator, I want fetched HTML cached locally, so that re-runs do not hit the network unnecessarily.

#### Acceptance Criteria

1. WHEN a page is successfully fetched, THE Fetcher SHALL write the raw HTML to a local cache directory keyed by a deterministic hash of the URL.
2. WHEN the `--use-cache` flag is passed, THE Fetcher SHALL read HTML from the cache for any URL that has a cached entry and SHALL NOT make a network request for that URL.
3. WHEN the `--use-cache` flag is passed and all URLs are cached, THE Pipeline SHALL complete without any outbound HTTP requests.
4. IF reading from cache fails (corrupted file or permission error), THEN THE Fetcher SHALL treat the URL as a fatal error for that page, record it in the Broken_Links_Report, and SHALL NOT fall back to a network request.

---

### Requirement 17: Corpus Output

**User Story:** As a retrieval engineer, I want the final output as a simple JSONL file, so that downstream systems can consume chunks without a database dependency.

#### Acceptance Criteria

1. THE Pipeline SHALL write `data/corpus.jsonl` with one JSON object per line and SHALL exclude embedding vectors from that file.
2. EACH line in `data/corpus.jsonl` SHALL contain exactly 15 fields in this order: `chunk_id`, `page_id`, `url`, `title`, `heading`, `court`, `section`, `topic`, `page_type`, `language`, `text`, `token_estimate`, `content_sha1`, `scraped_by`, and `fetched_at`.
3. THE Pipeline SHALL write embedding vectors to `data/vectors.npy` as a 2-dimensional float32 array whose row order corresponds exactly to the line order of `data/corpus.jsonl`.
4. WHEN the Pipeline loads `data/corpus.jsonl` and `data/vectors.npy` together, THE Pipeline SHALL verify that the number of corpus lines equals the number of vector rows.
5. IF the number of corpus lines differs from the number of vector rows, THEN THE Pipeline SHALL exit with a descriptive error message reporting both counts.
6. THE Pipeline SHALL NOT include any chunk derived from a soft-404 page in `data/corpus.jsonl`.

---

### Requirement 18: Vector Store

**User Story:** As a retrieval engineer, I want a simple vector index persisted alongside the corpus, so that similarity search works without a managed database.

#### Acceptance Criteria

1. THE Pipeline SHALL build the Vector_Store from the embedding vectors stored in `data/vectors.npy`.
2. THE Vector_Store SHALL support nearest-neighbor similarity search by cosine distance.
3. THE Vector_Store SHALL resolve each search result to its corresponding chunk metadata by using the vector row index as the line index into `data/corpus.jsonl`.

---

### Requirement 19: Run Report

**User Story:** As a pipeline operator, I want a summary report after every run, so that I can verify coverage and diagnose issues.

#### Acceptance Criteria

1. AFTER each pipeline execution, THE Pipeline SHALL write `data/ingest_report.md`.
2. THE Run_Report SHALL include: total pages attempted, pages successfully indexed, soft-404 count, hard failure count, host rewrites performed, suspect (short) pages, total chunk count, estimated total tokens, and per-court coverage counts.
3. THE Run_Report SHALL include per-topic coverage counts grouped by court.
4. THE Run_Report SHALL list a page count for each of the seven court values (`jp`, `ccp`, `family`, `superior`, `supreme`, `chancery`, `general`), including any court whose count is zero.
5. IF any court has a page count of zero, THEN THE Pipeline SHALL emit a warning in the Run_Report naming that court and SHALL complete the run successfully.

---

### Requirement 20: Post-Ingestion Verification

**User Story:** As a pipeline operator, I want automated spot-checks after ingestion, so that I can quickly validate citation grounding.

#### Acceptance Criteria

1. AFTER ingestion completes, THE Pipeline SHALL randomly sample 5 chunks from the Corpus.
2. FOR EACH sampled chunk, THE Pipeline SHALL verify that the `source_url` resolves to an HTTP 200 response (not a soft-404).
3. FOR EACH sampled chunk, THE Pipeline SHALL print the chunk text and its citation (source URL, page title, heading) to stdout for human review.
4. IF any sampled chunk's source URL fails verification, THEN THE Pipeline SHALL print a warning indicating the broken citation.

---

### Requirement 21: Single-Command Execution

**User Story:** As a pipeline operator, I want to run the entire pipeline with one command, so that the process is simple and reproducible.

#### Acceptance Criteria

1. THE Pipeline SHALL be invocable via a single shell command (e.g., `python -m ingest` or `python ingest.py`).
2. THE Pipeline SHALL execute all phases (fetch, extract, chunk, embed, store, report, verify) in sequence without manual intervention.
3. WHEN the Pipeline executes a full run against the 308 assigned URLs, THE Pipeline SHALL complete within the reproducible measured performance acceptance bound of 338 seconds, including 308 seconds of mandatory 1-second request rate limiting required by Requirement 3.

---

### Requirement 22: AWS Resource Tagging

**User Story:** As a cloud operations engineer, I want all AWS resources tagged with the team identifier, so that costs and ownership are traceable.

#### Acceptance Criteria

1. WHEN the Pipeline creates or interacts with taggable AWS resources, THE Pipeline SHALL apply the tag `team=402`.
2. IF tagging an AWS resource fails, THEN THE Pipeline SHALL block the operation and exit with a descriptive error rather than proceeding without tags.

---

### Requirement 23: Credential Safety

**User Story:** As a security reviewer, I want credentials excluded from source code and committed files, so that secrets are not leaked.

#### Acceptance Criteria

1. THE Pipeline SHALL NOT contain hardcoded AWS credentials, API keys, or secrets in source files.
2. THE Pipeline SHALL rely on ambient AWS credential resolution (environment variables, IAM role, or AWS profile).

---

### Requirement 24: Optional Link Discovery

**User Story:** As a content curator, I want the option to discover additional links from fetched pages, so that coverage can expand beyond the initial URL list in future iterations.

#### Acceptance Criteria

1. WHERE the `--discover-links` flag is passed, THE Fetcher SHALL extract hyperlinks from fetched pages that point to `courts.delaware.gov/help/` and report newly discovered URLs in the Run_Report, including when zero matching links are found.
2. THE Fetcher SHALL NOT fetch or process discovered links during the current run; discovery is reporting-only.
3. WHEN the `--discover-links` flag is not passed, THE Fetcher SHALL NOT perform any link extraction.
4. THE Pipeline SHALL allow previously discovered links (from prior runs) to be added to the URL_List and processed via cache or network in subsequent runs.
