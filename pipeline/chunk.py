"""Stage 1b: chunk the cleaned pages into a drop-in corpus.jsonl.

Playbook rules applied:
  ~512 token target with ~15% overlap, recursive/structure-aware
  a table is NEVER split (atomic; oversized if it must be)
  EVERY chunk is prefixed with title + breadcrumb + nearest heading
    -> contextual retrieval, the no-LLM variant. This is the piece the existing
       corpus is missing (14.1% of chunks carried their title; target is 100%).
  every chunk carries a resolvable citation; an uncitable chunk is dropped loudly

Emits corpus.jsonl in the EXACT 15-field schema ingest/store.py::CORPUS_FIELDS
expects, so it is a drop-in replacement once re-embedded.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from collections import Counter

import tiktoken

ENC = tiktoken.get_encoding("cl100k_base")
TARGET, MAXTOK, OVERLAP = 512, 800, 77          # 77 ≈ 15% of 512
MIN_LAST = 60

# A chunk below this is not worth emitting on its own: too small to answer
# anything, but still large enough to be retrieved and cited. Used when a table
# arrives while a fragment is in progress — see the comment in chunk_page().
MIN_STANDALONE = 200
SCRAPED_BY = "amarnath"


def ntok(t: str) -> int:
    return len(ENC.encode(t)) if t else 0


def is_table_line(l: str) -> bool:
    s = l.strip()
    return s.startswith("|") and s.count("|") >= 2


def page_id_for(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()[:12]


def blocks_of(text: str):
    """Split into blocks; a run of consecutive table rows collapses into ONE block."""
    out, tbl = [], []
    for line in text.split("\n"):
        s = line.rstrip()
        if is_table_line(s):
            tbl.append(s.strip())
            continue
        if tbl:
            out.append(("table", "\n".join(tbl)))
            tbl = []
        if s.strip():
            out.append(("head" if s.lstrip().startswith("#") else "text", s.strip()))
    if tbl:
        out.append(("table", "\n".join(tbl)))
    return out


def split_big_text(block: str, budget: int):
    ids = ENC.encode(block)
    if len(ids) <= budget:
        return [block]
    return [ENC.decode(ids[i:i + budget]) for i in range(0, len(ids), budget)]


def chunk_page(page):
    """Yield (heading, text) chunk drafts for one page."""
    title = page["title"]
    crumb = page.get("breadcrumb") or ""
    body = page["text"]

    drafts, cur, cur_tok, heading = [], [], 0, ""
    pending_heading = ""

    def flush(force=False):
        nonlocal cur, cur_tok, heading
        if not cur:
            return
        txt = "\n".join(cur).strip()
        if txt:
            drafts.append((heading, txt))
        if force:
            cur, cur_tok = [], 0
        else:
            tail, ttok = [], 0
            for b in reversed(cur):
                c = ntok(b)
                if ttok + c > OVERLAP:
                    break
                tail.insert(0, b)
                ttok += c
            cur, cur_tok = tail, ttok

    for kind, block in blocks_of(body):
        if kind == "head":
            pending_heading = block.lstrip("#").strip()
            if cur_tok >= TARGET:
                flush()
                heading = pending_heading

        if kind == "table":
            btok = ntok(block)
            # Only close the chunk in progress if it can stand on its own. A page
            # that opens with its title, breadcrumb and a date line, then a large
            # fee table, would otherwise emit those 39 tokens as a chunk of their
            # own — retrievable, citable, and containing no answer. jpfees.aspx
            # did exactly that: a stub chunk in front of the 835-token fee table.
            #
            # Below the floor the table joins the fragment and the chunk goes
            # oversized instead. That mirrors ingest/chunker.py, which allows an
            # oversized table chunk anywhere on a page but a short chunk only at
            # the end of one: a too-large chunk still contains the answer, a
            # too-small one does not.
            if cur_tok >= MIN_STANDALONE and cur_tok + btok > MAXTOK:
                flush(force=True)                # table gets its own chunk
            if not cur:
                heading = pending_heading or heading
            cur.append(block)
            cur_tok += btok
            if cur_tok >= TARGET:
                flush(force=True)                # never carry overlap out of a table
            continue

        for piece in split_big_text(block, MAXTOK - OVERLAP - 8):
            ptok = ntok(piece)
            if cur_tok and cur_tok + ptok > MAXTOK:
                flush()
            if not cur:
                heading = pending_heading or heading
            cur.append(piece)
            cur_tok += ptok
            if cur_tok >= TARGET:
                flush()

    if cur:
        txt = "\n".join(cur).strip()
        if txt and (ntok(txt) >= MIN_LAST or not drafts):
            drafts.append((heading, txt))
    return drafts


def contextual_prefix(title, crumb, heading):
    """The line every chunk opens with, so the embedding sees where it came from."""
    bits = [b for b in (title, crumb if crumb and crumb != title else None, heading) if b]
    seen, uniq = set(), []
    for b in bits:
        if b.lower() not in seen:
            seen.add(b.lower())
            uniq.append(b)
    return " > ".join(uniq)


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "out", "pages.jsonl")
    outdir = os.path.dirname(src) or "."
    pages = [json.loads(l) for l in open(src) if l.strip()]

    chunks, stats = [], Counter()
    for p in pages:
        url = p["canonical_url"]
        pid = page_id_for(p["url"])
        title = p["title"]
        crumb = p.get("breadcrumb") or ""
        if not url or not title:
            stats["dropped_uncitable"] += 1
            print(f"  DROP uncitable: {p.get('url')}")
            continue

        for seq, (heading, text) in enumerate(chunk_page({**p, "breadcrumb": crumb})):
            prefix = contextual_prefix(title, crumb, heading)
            full = f"{prefix}\n\n{text}" if prefix else text
            tk = ntok(full)
            has_tbl = any(is_table_line(l) for l in text.split("\n"))
            stats["chunks"] += 1
            stats["table_chunks"] += 1 if has_tbl else 0
            stats["oversized"] += 1 if tk > MAXTOK else 0
            chunks.append({
                "chunk_id": f"{pid}-{seq:03d}",
                "page_id": pid,
                "url": url,
                "title": title,
                "heading": heading,
                "court": p["court"],
                "section": p["section"],
                "topic": p["topic"],
                "page_type": p["content_type"],
                "language": p["language"],
                "text": full,
                "token_estimate": tk,
                "content_sha1": hashlib.sha1(full.encode()).hexdigest(),
                "scraped_by": SCRAPED_BY,
                "fetched_at": p.get("fetched_at") or "",
            })

    path = os.path.join(outdir, "corpus.jsonl")
    with open(path, "w", encoding="utf-8") as fh:
        for c in chunks:
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")

    toks = [c["token_estimate"] for c in chunks]
    carry = sum(1 for c in chunks if c["title"][:28].lower() in c["text"][:220].lower())
    summary = {
        "pages": len(pages), "chunks": len(chunks),
        "dropped_uncitable": stats["dropped_uncitable"],
        "table_chunks": stats["table_chunks"], "oversized_chunks": stats["oversized"],
        "total_tokens": sum(toks), "mean_tokens": round(sum(toks) / len(toks), 1),
        "min_tokens": min(toks), "max_tokens": max(toks),
        "contextual_prefix_pct": round(100 * carry / len(chunks), 1),
    }
    os.makedirs(os.path.join(outdir, "reports"), exist_ok=True)
    with open(os.path.join(outdir, "reports", "chunk_report.json"), "w") as fh:
        json.dump(summary, fh, indent=2)

    print(json.dumps(summary, indent=2))
    print(f"\nwrote {path}")


if __name__ == "__main__":
    main()
