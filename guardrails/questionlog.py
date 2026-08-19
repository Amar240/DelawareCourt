"""Question log — the input to F3's content-gap view.

Every question the assistant is asked, recorded with the mode it routed to and
the citation it returned. The view that matters is the abstentions: those are
demand with no supply, and each one is a page the Courts' site does not have.
"Prothonotary" was found by hand, once. This makes that a standing feed.

**What is deliberately NOT recorded, and why**

No client id. No session id. No IP. No user agent. No raw query text.

Some of these questions are about domestic violence — the corpus carries the
Protection From Abuse glossary, and "how do I get a PFA against my husband" is a
question someone asks at a moment of real risk. NNEDV guidance is explicit that
storing those queries creates danger for the person who asked: a log that links
a question to a person is a record that can be subpoenaed, breached, or read by
the wrong person on a shared device.

So the linkage is broken structurally, in two directions:

    application log  ->  client_id, mode, pii kinds     (no question text)
    question log     ->  question text, mode, citation  (no client identifier)

Neither store alone connects a person to a question, and they share no join key.
That is a stronger guarantee than a retention promise, because it does not
depend on anyone honouring it later.

**Fail soft.** Unlike `redact.py`, which fails closed, this fails open. Losing a
log entry costs an analytics data point; refusing to answer because a log write
failed costs someone the help they came for. Every path here swallows its errors.

**Retention.** `purge_expired()` drops entries past the window and rewrites the
file. Call it from a scheduled job; it is not automatic, because a purge that
runs inside a request would make one unlucky user pay for everyone's cleanup.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone

from . import config

# Settings are read from `config` at CALL time, not bound as default arguments
# at import time. A module-level `from .config import QUESTION_LOG_PATH` would
# freeze the path into every function signature, so a test (or an operator
# flipping the switch at runtime) could not redirect it without reloading this
# module. Late binding costs one attribute lookup per call.

logger = logging.getLogger("guardrails.questionlog")

# One writer at a time. uvicorn with >1 worker would still interleave across
# processes; an append of a single short line is atomic enough on POSIX for this
# scale, and the alternative (a real database) is not worth the operational
# weight for a log nobody reads in real time.
_lock = threading.Lock()

# The published record shape. Written explicitly rather than derived, so adding a
# field to the response object cannot silently start persisting it.
FIELDS = (
    "ts",              # ISO 8601 UTC, second precision
    "query",           # REDACTED text only — never what the user typed
    "pii_kinds",       # which entity kinds the redactor found, not their values
    "mode",            # definition | retrieval | abstain | guidance | refusal | ...
    "confidence",      # float | None
    "citation_url",    # the page returned, or None
    "court",           # facet of the cited page, for grouping
    "section",         # facet of the cited page
    "answered",        # convenience flag: did the user get real content
)

# Modes that mean "we had nothing for you". These are the whole point of the log.
UNMET_MODES = frozenset({"abstain", "refusal"})

# Modes where the user actually received corpus content.
ANSWERED_MODES = frozenset({"definition", "retrieval", "guidance"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_dir(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def record(
    query_redacted: str,
    mode: str,
    confidence: float | None = None,
    citations: list | None = None,
    pii_kinds=(),
    path: str | None = None,
    enabled: bool | None = None,
) -> bool:
    """Append one entry. Returns True if it landed; never raises.

    `query_redacted` must already have been through `redact.redact()`. This
    function does not redact — it would be the wrong place, because by the time a
    response exists the guards have already made routing decisions on the
    redacted text, and re-deriving it here could disagree with them.
    """
    if enabled is None:
        enabled = config.QUESTION_LOG_ENABLED
    if not enabled:
        return False
    path = path or config.QUESTION_LOG_PATH

    try:
        top = (citations or [{}])[0] or {}
        entry = {
            "ts": _now(),
            "query": query_redacted,
            "pii_kinds": sorted(pii_kinds),
            "mode": mode,
            "confidence": round(confidence, 4) if isinstance(confidence, (int, float)) else None,
            "citation_url": top.get("url") or None,
            "court": top.get("court") or None,
            "section": top.get("section") or None,
            "answered": mode in ANSWERED_MODES,
        }
        line = json.dumps({k: entry[k] for k in FIELDS}, ensure_ascii=False)

        with _lock:
            _ensure_dir(path)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return True
    except Exception as exc:  # noqa: BLE001 - logging must never break a request
        logger.warning("question log write failed (%s); continuing", exc)
        return False


def read_all(path: str | None = None) -> list:
    """Every entry, oldest first. Malformed lines are skipped, not fatal."""
    path = path or config.QUESTION_LOG_PATH
    if not os.path.isfile(path):
        return []
    out = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    out.append(json.loads(raw))
                except json.JSONDecodeError:
                    continue
    except OSError as exc:
        logger.warning("question log read failed (%s)", exc)
    return out


def unmet_demand(path: str | None = None, limit: int = 50) -> list:
    """Questions the system could not answer, most frequent first.

    This is F3's headline view. Each row is a question people ask that the
    Delaware Courts site does not answer — a content gap, evidenced by demand
    rather than guessed at.

    Grouped by the redacted question text so repeats aggregate. Exact-match
    grouping is deliberately naive: near-duplicate clustering would need its own
    tuning, and an operator reading fifty rows can see "PFA cost" and "cost of a
    PFA" are the same thing far more reliably than a threshold can.
    """
    counts: dict = {}
    for entry in read_all(path):
        if entry.get("mode") not in UNMET_MODES:
            continue
        key = (entry.get("query") or "").strip().lower()
        if not key:
            continue
        row = counts.setdefault(key, {"query": entry.get("query"), "count": 0,
                                      "modes": set(), "last_seen": entry.get("ts")})
        row["count"] += 1
        row["modes"].add(entry.get("mode"))
        if (entry.get("ts") or "") > (row["last_seen"] or ""):
            row["last_seen"] = entry.get("ts")

    rows = [{**r, "modes": sorted(r["modes"])} for r in counts.values()]
    rows.sort(key=lambda r: (-r["count"], r["query"]))
    return rows[:limit]


def summary(path: str | None = None) -> dict:
    """Counts by mode, plus the answered rate. Cheap enough to call per page load."""
    entries = read_all(path)
    by_mode: dict = {}
    for e in entries:
        by_mode[e.get("mode", "unknown")] = by_mode.get(e.get("mode", "unknown"), 0) + 1
    total = len(entries)
    answered = sum(1 for e in entries if e.get("answered"))
    return {
        "total": total,
        "answered": answered,
        "unmet": sum(by_mode.get(m, 0) for m in UNMET_MODES),
        "answered_rate": round(answered / total, 4) if total else None,
        "by_mode": dict(sorted(by_mode.items(), key=lambda kv: -kv[1])),
        "oldest": entries[0].get("ts") if entries else None,
        "newest": entries[-1].get("ts") if entries else None,
    }


def purge_expired(
    path: str | None = None,
    retention_days: int | None = None,
) -> dict:
    """Drop entries older than the retention window. Returns what it did.

    Run from a scheduled job, not from a request: a purge inside a request makes
    one unlucky user wait for everyone else's cleanup.

    Rewrites via a temporary file and `os.replace`, which is atomic on the same
    filesystem — an interrupted purge leaves the previous log intact rather than
    a truncated one.

    An entry with an unparseable timestamp is KEPT. Deleting a record because its
    date could not be read is the wrong default; the operator should see it.
    """
    path = path or config.QUESTION_LOG_PATH
    if retention_days is None:
        retention_days = config.QUESTION_LOG_RETENTION_DAYS
    if not os.path.isfile(path):
        return {"kept": 0, "purged": 0, "retention_days": retention_days}

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    kept, purged = [], 0

    for entry in read_all(path):
        ts = entry.get("ts")
        try:
            when = datetime.fromisoformat(ts) if ts else None
        except (ValueError, TypeError):
            when = None
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when is not None and when < cutoff:
            purged += 1
            continue
        kept.append(entry)

    try:
        with _lock:
            _ensure_dir(path)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for entry in kept:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            os.replace(tmp, path)
    except OSError as exc:
        logger.error("question log purge failed (%s); log left unchanged", exc)
        return {"kept": len(kept), "purged": 0, "error": str(exc),
                "retention_days": retention_days}

    return {"kept": len(kept), "purged": purged, "retention_days": retention_days}
