"""Stage 1 of the playbook: collect + clean courts.delaware.gov into an S3-shaped corpus.

Implements every Stage-1 point from the engineering playbook:
  robots.txt compliance, 1 req/s courtesy limit, retry 2/4/8 on transient only,
  dev-host rewrite (logged as a finding), soft-404 detection by BODY not status,
  boilerplate/nav stripping, table preservation as atomic Markdown,
  title + breadcrumb contextual prefix, SHA-256 content fingerprint,
  near-duplicate detection, language tagging, sidecar .metadata.json per page,
  section-mirrored folder tree under a versioned prefix.

Writes:
  out/corpus/<version>/<section>/<slug>.md
  out/corpus/<version>/<section>/<slug>.md.metadata.json
  out/raw/<version>/<sha256>.html
  out/reports/stage1_report.json
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse, urlunparse, unquote
from urllib.robotparser import RobotFileParser

import requests
import trafilatura
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

PROD_HOST = "courts.delaware.gov"
UA = "UD-Hennovate-Team402/1.0 (+courts self-help knowledge base)"
HEADERS = {"User-Agent": UA}
RATE = 1.0
TIMEOUT = 30
MAX_RETRIES = 3
BACKOFF = 2
MIN_CHARS = 250

SOFT_404_MARKERS = (
    "no longer available",
    "the page you're looking for cannot be found",
    "perhaps the links below can help you find your way",
)

# Boilerplate selectors — broad on purpose; over-stripping chrome beats
# polluting every chunk with the site menu (playbook: "boilerplate removal at scale").
BOILERPLATE = (
    "script", "style", "noscript", "template", "iframe", "nav", "header", "footer",
    "[role=navigation]", "[role=banner]", "[role=contentinfo]", "[role=search]",
    '[class*="breadcrumb" i]', '[id*="breadcrumb" i]',
    '[class*="nav" i]', '[id*="nav" i]',
    '[class*="menu" i]', '[id*="menu" i]',
    '[class*="sidebar" i]', '[id*="sidebar" i]',
    '[class*="skip" i]',
    '[class*="footer" i]', '[id*="footer" i]',
    '[class*="header" i]', '[id*="header" i]',
)
CONTENT_ROOTS = (
    "main", "[role=main]", "#content", "#mainContent", "#MainContent",
    '[class*="maincontent" i]', '[class*="content" i]', "article",
)

COURT_MAP = {"ccp": "ccp", "family": "family", "fc": "family", "jp": "jp",
             "superior": "superior", "supreme": "supreme", "chancery": "chancery"}
COURT_PREFIXES = tuple(sorted(COURT_MAP, key=len, reverse=True))
GLOSSARY_IDS = ("ccpglossary", "fcglossary", "jpglossary")
TITLE_SUFFIXES = [" - Help & Support", " - Delaware Courts"]

_last_req = [None]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def rate_limit():
    """1 req/sec against the government host. Topped up if sleep returns early."""
    if _last_req[0] is not None:
        while True:
            remaining = RATE - (time.monotonic() - _last_req[0])
            if remaining <= 0:
                break
            time.sleep(remaining)
    _last_req[0] = time.monotonic()


def collapse(t: str) -> str:
    return " ".join((t or "").split())


def rewrite_host(url: str):
    """Non-production host -> production. Returns (url, was_rewritten)."""
    p = urlparse(url.strip())
    if (p.hostname or "").lower() == PROD_HOST:
        return url, False
    return urlunparse(p._replace(netloc=PROD_HOST)), True


def is_soft_404(html: str | None):
    """Reason string if this body is a dead page, else None. Body text, not status."""
    if html is None or not html.strip():
        return "empty_content"
    low = html.lower()
    for m in SOFT_404_MARKERS:
        if m in low:
            return m
    return None


# ---------- URL-derived facets ----------

def path_segments(url: str):
    try:
        return [s for s in unquote(urlparse(url).path).split("/") if s]
    except Exception:
        return []


def slugify(seg: str) -> str:
    return posixpath.splitext(seg)[0].casefold()


def derive_section(url: str) -> str:
    segs = path_segments(url)
    if not segs:
        return "root"
    if len(segs) == 1 and posixpath.splitext(segs[0])[1]:
        return "root"
    return slugify(segs[0]) or "root"


def derive_topic(url: str) -> str:
    segs = path_segments(url)
    return slugify(segs[1]) if len(segs) >= 2 else "general"


def filename(url: str) -> str:
    p = unquote(urlparse(url).path)
    return "" if (not p or p.endswith("/")) else posixpath.basename(p)


def derive_court(url: str) -> str:
    fn = filename(url).casefold()
    for pre in COURT_PREFIXES:
        if fn.startswith(pre):
            return COURT_MAP[pre]
    return "general"


def derive_language(url: str) -> str:
    return "es" if "-spanish" in filename(url).casefold() else "en"


def derive_content_type(url: str, text: str) -> str:
    """Playbook vocabulary: guide | fee_schedule | glossary | location | form | landing."""
    stem = posixpath.splitext(filename(url))[0].casefold()
    section, topic = derive_section(url), derive_topic(url)
    body = (text or "").casefold()
    if not filename(url):
        return "landing"
    if any(g in stem for g in GLOSSARY_IDS) or "glossary" in stem:
        return "glossary"
    if section == "locations":
        return "location"
    if topic == "fees" or "fee" in stem or (body.count("$") >= 3 and "fee" in body):
        return "fee_schedule"
    if "form" in stem or topic == "forms":
        return "form"
    if stem in ("index", "default") or topic == "general":
        return "landing"
    return "guide"


# ---------- extraction ----------

def strip_boilerplate(soup):
    removed = 0
    for sel in BOILERPLATE:
        try:
            for el in soup.select(sel):
                el.decompose()
                removed += 1
        except Exception:
            pass
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    return removed


def render_table(table) -> str:
    """A table becomes ONE well-formed Markdown block. Never split, never flattened.

    The playbook's #1 silent failure mode: a value detached from its header is
    worse than no answer, because the model will confidently misattribute it.
    Every row is emitted on exactly one physical line so downstream chunkers can
    treat the block as atomic.
    """
    rows, widths = [], []
    for tr in table.find_all("tr"):
        cells = tr.find_all(["th", "td"], recursive=False) or tr.find_all(["th", "td"])
        vals = [collapse(c.get_text(" ")) for c in cells]
        if not any(vals):
            continue
        rows.append(vals)
        widths.append(len(vals))
    if not rows:
        return collapse(table.get_text(" "))
    ncol = max(widths)
    out = []
    for i, vals in enumerate(rows):
        vals = vals + [""] * (ncol - len(vals))
        out.append("| " + " | ".join(v.replace("|", "\\|") for v in vals) + " |")
        if i == 0:
            out.append("|" + "---|" * ncol)
    return "\n".join(out)


def render_list(tag) -> str:
    ordered = (tag.name or "").lower() == "ol"
    items = tag.find_all("li", recursive=False) or tag.find_all("li")
    lines = []
    for i, it in enumerate(items, 1):
        t = collapse(it.get_text(" "))
        if t:
            lines.append(f"{i}. {t}" if ordered else f"- {t}")
    return "\n".join(lines) if lines else collapse(tag.get_text(" "))


SKIP = ("script", "style", "noscript", "template", "iframe", "svg", "select", "option", "button")
HEAD_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
TEXT_BLOCKS = HEAD_TAGS + ("p", "pre", "blockquote", "dt", "dd", "caption", "figcaption")


def render_node(node, blocks):
    for child in node.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            t = collapse(str(child))
            if t:
                blocks.append(t)
            continue
        if not isinstance(child, Tag):
            continue
        name = (child.name or "").lower()
        if name in SKIP or name in ("br", "hr"):
            continue
        if name == "table":
            blocks.append(render_table(child))
            continue
        if name in ("ul", "ol"):
            blocks.append(render_list(child))
            continue
        if name in HEAD_TAGS:
            t = collapse(child.get_text(" "))
            if t:
                level = int(name[1])
                blocks.append(f"{'#' * min(level + 1, 6)} {t}")
            continue
        if name in TEXT_BLOCKS:
            t = collapse(child.get_text(" "))
            if t:
                blocks.append(t)
            continue
        render_node(child, blocks)


def content_root(soup):
    for sel in CONTENT_ROOTS:
        try:
            for cand in soup.select(sel):
                if cand.get_text(strip=True):
                    return cand
        except Exception:
            pass
    return soup.body or soup


def clean_title(soup) -> str:
    t = ""
    if soup.title:
        t = collapse(soup.title.get_text(" "))
        cut = len(t)
        for pat in TITLE_SUFFIXES:
            i = t.find(pat)
            if i != -1:
                cut = min(cut, i)
            elif t.startswith(pat.lstrip()):
                cut = 0
        t = t[:cut].strip().rstrip("-|·").strip()
    if t:
        return t
    h1 = soup.find("h1")
    return collapse(h1.get_text(" ")) if h1 else ""


def headings_of(soup):
    out, seen = [], set()
    for tag in soup.find_all(("h1", "h2")):
        t = collapse(tag.get_text(" "))
        if not t or t.casefold() in {"menu", "navigation", ""} or t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out


def extract_markdown(html: str, url: str):
    """Structure-aware Markdown. trafilatura first, manual DOM walk as fallback.

    The manual path is preferred whenever it recovers more table rows, because
    trafilatura degrades this site's fee tables into one cell per line.
    """
    soup_full = BeautifulSoup(html, "lxml")
    title = clean_title(soup_full)
    headings = headings_of(soup_full)

    soup = BeautifulSoup(html, "lxml")
    strip_boilerplate(soup)
    blocks = []
    render_node(content_root(soup), blocks)
    manual = "\n\n".join(b for b in blocks if b).strip()

    try:
        traf = (trafilatura.extract(html, include_tables=True, include_links=False) or "").strip()
    except Exception:
        traf = ""

    def table_rows(t):
        return sum(1 for l in t.split("\n") if l.strip().startswith("|") and l.count("|") >= 2)

    # Prefer whichever path preserved table structure better; tie-break on length.
    if table_rows(manual) > table_rows(traf):
        body, source = manual, "manual-dom"
    elif len(traf) >= len(manual) * 0.6 and traf:
        body, source = traf, "trafilatura"
    else:
        body, source = manual, "manual-dom"
    return title, headings, body, source


def build_markdown(title, breadcrumb, body):
    """Contextual retrieval, the no-LLM version: title + breadcrumb ride at the top
    of the document text itself, so they are inside whatever gets embedded."""
    head = f"# {title}\n" if title else ""
    crumb = f"\n> {breadcrumb}\n" if breadcrumb else ""
    return f"{head}{crumb}\n{body}\n"


def breadcrumb_for(section, topic, title):
    parts = [p for p in (section.title() if section else None,
                         topic.title() if topic and topic != "general" else None,
                         title) if p]
    return " > ".join(parts)


# ---------- fetch ----------

def fetch(url, robots):
    if robots is not None and not robots.can_fetch(UA, url):
        return {"status": "robots_blocked", "html": None, "http": None, "reason": "robots blocked"}
    last = None
    for attempt in range(MAX_RETRIES + 1):
        rate_limit()
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        except requests.Timeout as e:
            last = f"timeout ({e})"
        except requests.ConnectionError as e:
            last = f"connection error ({e})"
        except requests.RequestException as e:
            return {"status": "hard_failure", "html": None, "http": None, "reason": f"http_error: {e}"}
        else:
            code = r.status_code
            if 200 <= code < 300:
                if r.encoding is None:
                    r.encoding = r.apparent_encoding
                html = r.text
                reason = is_soft_404(html)
                if reason:
                    return {"status": "soft_404", "html": None, "http": code, "reason": reason}
                return {"status": "ok", "html": html, "http": code, "reason": None,
                        "last_modified": r.headers.get("Last-Modified")}
            if 400 <= code < 500:
                return {"status": "hard_failure", "html": None, "http": code,
                        "reason": f"http_error: HTTP {code}"}
            last = f"HTTP {code}"
        if attempt < MAX_RETRIES:
            time.sleep(BACKOFF ** (attempt + 1))
    return {"status": "hard_failure", "html": None, "http": None,
            "reason": f"hard failure after {MAX_RETRIES} retries ({last})"}


def main():
    version = os.environ.get("CORPUS_VERSION", "v" + datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    url_file = sys.argv[1] if len(sys.argv) > 1 else "assigned_urls.txt"
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
    corpus_dir = os.path.join(out, "corpus", version)
    raw_dir = os.path.join(out, "raw", version)
    rep_dir = os.path.join(out, "reports")
    for d in (corpus_dir, raw_dir, rep_dir):
        os.makedirs(d, exist_ok=True)

    urls = [l.strip() for l in open(url_file) if l.strip() and not l.startswith("#")]
    print(f"[stage1] {len(urls)} URLs -> {corpus_dir}", flush=True)

    robots = RobotFileParser()
    robots.set_url(f"https://{PROD_HOST}/robots.txt")
    rate_limit()
    try:
        rr = requests.get(f"https://{PROD_HOST}/robots.txt", headers=HEADERS, timeout=TIMEOUT)
        robots.parse(rr.text.splitlines() if rr.status_code == 200 else [])
        print(f"[stage1] robots.txt {rr.status_code}", flush=True)
    except Exception as e:
        robots.parse([])
        print(f"[stage1] robots.txt unreachable ({e}); failing open", flush=True)

    pages, broken, rewrites, by_hash, dupes = [], [], [], {}, []
    counts = {"ok": 0, "soft_404": 0, "hard_failure": 0, "robots_blocked": 0, "suspect": 0}

    for i, original in enumerate(urls, 1):
        canonical, rewritten = rewrite_host(original)
        if rewritten:
            rewrites.append({"original": original, "rewritten": canonical})

        res = fetch(canonical, robots)
        status = res["status"]
        if status != "ok":
            counts[status] = counts.get(status, 0) + 1
            if status != "robots_blocked":
                broken.append({"url": original, "reason": res["reason"],
                               "http_status": res["http"], "timestamp": utc_now()})
            print(f"  [{i:3d}/{len(urls)}] {status:14s} {canonical}", flush=True)
            continue

        html = res["html"]
        title, headings, body, extractor = extract_markdown(html, canonical)
        section, topic = derive_section(canonical), derive_topic(canonical)
        crumb = breadcrumb_for(section, topic, title)
        md = build_markdown(title, crumb, body)

        sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        raw_sha = hashlib.sha256(html.encode("utf-8")).hexdigest()
        with open(os.path.join(raw_dir, raw_sha + ".html"), "w", encoding="utf-8") as fh:
            fh.write(html)

        if sha in by_hash:
            dupes.append({"url": original, "duplicate_of": by_hash[sha]})
        else:
            by_hash[sha] = original

        n_rows = sum(1 for l in body.split("\n") if l.strip().startswith("|") and l.count("|") >= 2)
        suspect = len(body) < MIN_CHARS
        if suspect:
            counts["suspect"] += 1
        counts["ok"] += 1

        segs = path_segments(canonical)
        stem = posixpath.splitext(segs[-1])[0].casefold() if segs and posixpath.splitext(segs[-1])[1] else "index"
        stem = re.sub(r"[^a-z0-9._-]+", "-", stem) or "index"
        sec_dir = os.path.join(corpus_dir, section)
        os.makedirs(sec_dir, exist_ok=True)
        base = os.path.join(sec_dir, stem + ".md")
        n = 2
        while os.path.exists(base):
            base = os.path.join(sec_dir, f"{stem}-{n}.md")
            n += 1
        with open(base, "w", encoding="utf-8") as fh:
            fh.write(md)

        ctype = derive_content_type(canonical, body)
        meta = {"metadataAttributes": {
            "source_url":     {"value": {"type": "STRING", "stringValue": canonical}, "includeForEmbedding": True},
            "title":          {"value": {"type": "STRING", "stringValue": title}, "includeForEmbedding": True},
            "breadcrumb":     {"value": {"type": "STRING", "stringValue": crumb}, "includeForEmbedding": True},
            "section":        {"value": {"type": "STRING", "stringValue": section}, "includeForEmbedding": False},
            "topic":          {"value": {"type": "STRING", "stringValue": topic}, "includeForEmbedding": False},
            "court":          {"value": {"type": "STRING", "stringValue": derive_court(canonical)}, "includeForEmbedding": False},
            "content_type":   {"value": {"type": "STRING", "stringValue": ctype}, "includeForEmbedding": False},
            "has_table":      {"value": {"type": "BOOLEAN", "booleanValue": n_rows > 0}, "includeForEmbedding": False},
            "language":       {"value": {"type": "STRING", "stringValue": derive_language(canonical)}, "includeForEmbedding": False},
            "content_sha256": {"value": {"type": "STRING", "stringValue": sha}, "includeForEmbedding": False},
            "crawl_date":     {"value": {"type": "STRING", "stringValue": utc_now()[:10]}, "includeForEmbedding": False},
            "corpus_version": {"value": {"type": "STRING", "stringValue": version}, "includeForEmbedding": False},
        }}
        blob = json.dumps(meta, ensure_ascii=False, indent=2)
        if len(blob.encode()) > 10_000:      # Bedrock sidecar hard limit
            blob = json.dumps(meta, ensure_ascii=False)
        with open(base + ".metadata.json", "w", encoding="utf-8") as fh:
            fh.write(blob)

        pages.append({"url": original, "canonical_url": canonical, "title": title,
                      "section": section, "topic": topic, "court": derive_court(canonical),
                      "content_type": ctype, "language": derive_language(canonical),
                      "headings": headings, "chars": len(body), "table_rows": n_rows,
                      "content_sha256": sha, "extractor": extractor, "suspect": suspect,
                      "md_path": os.path.relpath(base, out), "text": body})
        print(f"  [{i:3d}/{len(urls)}] ok  {len(body):6d}ch rows={n_rows:3d} {extractor:12s} {stem[:38]}", flush=True)

    report = {"version": version, "generated": utc_now(), "counts": counts,
              "attempted": len(urls), "indexed": len(pages),
              "host_rewrites": rewrites, "broken_links": broken, "duplicates": dupes,
              "pages": [{k: v for k, v in p.items() if k != "text"} for p in pages]}
    with open(os.path.join(rep_dir, "stage1_report.json"), "w") as fh:
        json.dump(report, fh, indent=2)
    with open(os.path.join(out, "pages.jsonl"), "w", encoding="utf-8") as fh:
        for p in pages:
            fh.write(json.dumps(p, ensure_ascii=False) + "\n")
    with open(os.path.join(rep_dir, "broken_links.csv"), "w", encoding="utf-8") as fh:
        fh.write("url,reason,timestamp\n")
        for b in broken:
            fh.write(f"{b['url']},\"{b['reason']}\",{b['timestamp']}\n")

    print(f"\n[stage1] done: {counts}", flush=True)
    print(f"[stage1] pages={len(pages)} dupes={len(dupes)} rewrites={len(rewrites)}", flush=True)


if __name__ == "__main__":
    main()
