# Scraping Output Contract — Team 402

**Everyone produces this exact format.** If your output doesn't validate, it can't be merged into the shared knowledge base.

Two files per person:

| File | Contents |
|---|---|
| `data/pages/{yourname}.jsonl` | One JSON object per successfully scraped page |
| `data/broken/{yourname}.csv` | One row per page that failed or was a soft-404 |

JSONL = one complete JSON object per line, no commas between lines, no wrapping array.

---

## 1. Page record schema

```json
{
  "page_id": "9816bc39121d",
  "url": "https://courts.delaware.gov/help/fees/jpfees.aspx",
  "canonical_url": "https://courts.delaware.gov/help/fees/jpfees.aspx",
  "title": "Fees and Filings for the Delaware Justice of the Peace Court",
  "court": "jp",
  "topic": "fees",
  "language": "en",
  "page_type": "fee_schedule",
  "http_status": 200,
  "is_soft_404": false,
  "last_modified": null,
  "fetched_at": "2026-08-17T18:49:14+00:00",
  "content_sha1": "659b493ceeda206d093598fc61ed5e146fc7a304",
  "char_count": 5055,
  "headings": [
    "Justice of the Peace Court Civil Fees",
    "How To File An Application For a Waiver of Court Fees"
  ],
  "scraped_by": "amarnath",
  "text": "Justice of the Peace Court Civil Fees (10 Del. C. § 9801)\nAmount\nAbandoned Property Suit: Filing Fee\n$45\n..."
}
```

### Field rules

| Field | Type | Rule |
|---|---|---|
| `page_id` | string | First 12 chars of `sha1(url)`. Deterministic — same URL always gives the same id. |
| `url` | string | Exactly as it appears in your assigned list. |
| `canonical_url` | string | After host rewrite. See §3. |
| `title` | string | From `<title>`, with the site suffix stripped. See §4. |
| `court` | enum | `jp` · `ccp` · `family` · `superior` · `supreme` · `chancery` · `general` |
| `topic` | string | The path segment after `/help/` — e.g. `fees`, `proceedings`, `judgments`, `landlordtenant`, `changename`, `garagekeeper`, `licensesregistrations`, `links` |
| `language` | enum | `es` if the filename contains `-spanish`, else `en` |
| `page_type` | enum | `fee_schedule` · `glossary` · `procedure` · `faq` · `index` · `links` · `other` |
| `http_status` | int | Actual response code |
| `is_soft_404` | bool | Always `false` in this file — soft-404s go to the broken CSV instead |
| `last_modified` | string\|null | `Last-Modified` header. **Usually null on this server** — expect it. |
| `fetched_at` | string | UTC ISO-8601, seconds precision |
| `content_sha1` | string | `sha1` of the extracted `text`. This is our change-detection mechanism since `last_modified` is absent. |
| `char_count` | int | `len(text)` |
| `headings` | array | `h1` + `h2` only, cleaned. See §4. |
| `scraped_by` | string | Your first name, lowercase. Needed to trace format problems back to a person. |
| `text` | string | Full extracted content. Not truncated. |

---

## 2. Broken-link CSV schema

```csv
url,reason,http_status,detected_at,scraped_by
https://courts.delaware.gov/help/proceedings/smallclaims.aspx,soft_404,200,2026-08-17T18:49:14+00:00,amarnath
https://dev.courts.state.de.us/help/proceedings/ccp_nonjurytrial.aspx,host_rewritten,200,2026-08-17T18:50:02+00:00,amarnath
```

`reason` is one of: `soft_404` · `http_error` · `timeout` · `empty_content` · `host_rewritten`

**This file is a deliverable for Amy's team, not a debug log.** Keep it clean.

---

## 3. Two traps that will corrupt the knowledge base

### Soft 404s

This site returns **HTTP 200 with a "no longer available" body** for missing pages. Checking the status code is not enough — you will index dead pages and the assistant will confidently cite them.

Detect by body text, case-insensitive:

```python
SOFT_404_MARKERS = (
    "no longer available",
    "the page you're looking for cannot be found",
    "perhaps the links below can help you find your way",
)

def is_soft_404(html_text):
    low = html_text.lower()
    return any(m in low for m in SOFT_404_MARKERS)
```

Confirmed live on `courts.delaware.gov/help/proceedings/smallclaims.aspx`.

### Non-production host

One assigned URL uses `dev.courts.state.de.us`. Rewrite the host to `courts.delaware.gov`, keep the path, put the original in the broken CSV with reason `host_rewritten`. Do not silently fix it — it's a finding for the Courts.

---

## 4. Cleaning rules (do these, or merges will be inconsistent)

**Titles** arrive with newlines and a site suffix:

```
"Fees and Filings for the Delaware Justice of the Peace Court - \r\n    Help & Support\r\n        - Delaware Courts - State of Delaware"
```

Collapse whitespace, then strip everything from ` - Help & Support` or ` - Delaware Courts` onward.

**Headings** come out with missing spaces (`"Justiceof the Peace Court"`) and junk entries (`"MENU"`). Collapse whitespace, drop any heading that is `MENU`, `Navigation`, or empty. Do not attempt to fix the missing-space bug — log it and move on; it's a site defect, not ours.

**Text extraction** must strip nav, header, footer, and scripts, and must preserve tables. Use:

```python
trafilatura.extract(html, include_tables=True, include_links=False)
```

Fee pages are almost entirely tables. If your fee page extraction has no dollar amounts, it's broken.

---

## 5. Glossary pages are special

`ccpglossary.aspx`, `fcglossary.aspx`, `jpglossary.aspx` also go into a **second** file: `data/glossary/{yourname}.jsonl`

```json
{
  "term": "Affidavit",
  "definition": "a written statement of facts sworn to by someone authorized to administer oaths such as a notary or Delaware attorney.",
  "court": "jp",
  "source_url": "https://courts.delaware.gov/help/proceedings/jpglossary.aspx",
  "scraped_by": "amarnath"
}
```

Format on the page is `Term - definition`, grouped under single-letter headings. Split on the first ` - ` only; some definitions contain further dashes.

These pages are how we answer `pfa meaning`, `prothonotary`, and `arraignment meaning` — three of the highest-volume, worst-converting queries in the search data. They are the highest-value pages in the whole corpus. Do them carefully.

---

## 6. Rules of the road

- **Rate limit: 1 request/second.** Five people scraping in parallel is already 5 req/s against a government server. Do not remove the delay.
- User-Agent: `UD-Hennovate-Team402/1.0`
- Retry timeouts and 5xx up to 3 times with backoff. Do not retry 404s.
- Cache raw HTML to `data/raw/{page_id}.html` so re-runs don't re-fetch.
- Never edit someone else's file. One file per person; we merge at the end.

---

## 7. Validate before you commit

```python
import json, sys
REQUIRED = ["page_id","url","canonical_url","title","court","topic","language",
            "page_type","http_status","is_soft_404","fetched_at","content_sha1",
            "char_count","headings","scraped_by","text"]
COURTS = {"jp","ccp","family","superior","supreme","chancery","general"}

ok = True
for i, line in enumerate(open(sys.argv[1]), 1):
    r = json.loads(line)
    missing = [f for f in REQUIRED if f not in r]
    if missing:            print(f"L{i}: missing {missing}"); ok = False
    if r["court"] not in COURTS: print(f"L{i}: bad court {r['court']}"); ok = False
    if r["char_count"] < 250:    print(f"L{i}: suspiciously short — check extraction"); ok = False
    if not r["text"].strip():    print(f"L{i}: empty text"); ok = False
print("PASS" if ok else "FAIL")
```

Run it. Fix failures. Then commit.

---

## 8. Definition of done

- [ ] Every assigned URL appears in either the pages file or the broken CSV — none missing
- [ ] Validator prints `PASS`
- [ ] Fee pages contain dollar amounts in `text`
- [ ] Glossary pages produced term/definition pairs
- [ ] No page under 250 chars silently indexed
- [ ] Raw HTML cached
- [ ] Committed and pushed
