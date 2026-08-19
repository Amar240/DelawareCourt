"""Content gaps — requirement 15's deliverable.

When the Assistant abstains from a practical, ADA or interpreter question
because the corpus does not support it, that abstention is the useful output.
It names a page Delaware's site does not have, evidenced by someone asking for
it. This module is where those land, and where the report that groups them
lives.

**Distinct from the question log, deliberately.** `questionlog.py` records every
question and whether it was answered — breadth. This records only unsupported
practical questions, with the provenance needed to act on one: which topic,
which courts were searched, and why the answer was refused. Merging them would
mean either padding every ordinary question with fields it has no use for, or
diluting the gap report with abstentions that are not content gaps at all.

**What is never stored** (15.4): raw query text, raw PII, or any
person-linkable session identifier. `event_id` is a fresh random value per
request — not derived from a client id, an IP, or a session, so two gaps from
the same person share nothing.

**Domestic-violence questions store no text at all** (15.8). Redaction removes
names and numbers, but "how do I get a PFA against my husband" identifies a
situation no redactor can neutralise, and the gap does not need the sentence to
be actionable: "someone asked about protection from abuse and we had nothing" is
the entire finding. The marker goes in the text field, everything else is
recorded normally, and the topic still shows up in the report.

**Fail soft** (15.9): a failed gap write must never change the response the user
already has. Every path here swallows its errors.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone

from . import config

logger = logging.getLogger("guardrails.gaps")

_lock = threading.Lock()

# Requirement 15.3, in order. `report_rows()` and the CSV export both read this,
# so the displayed report and the exported file cannot disagree about which
# fields there are or what order they come in (15.7).
FIELDS = (
    "event_id",
    "ts",                # UTC_Timestamp
    "broad_topic",
    "question_text",     # Redacted_Query, or the withheld marker — never both
    "text_withheld",     # explicit flag, so a marker is never mistaken for a question
    "gap_reason",
    "route_category",
    "searched_courts",   # the source filters that were searched
    "identified_court",
)

# Fields the report groups on, in requirement 15.5's order.
GROUP_FIELDS = ("broad_topic", "gap_reason", "question_text", "searched_courts")

_DV_RES = tuple(re.compile(p, re.IGNORECASE) for p in config.SENSITIVE_DV_PATTERNS)

# Requirement 15.2: exactly one Content_Gap per Event_ID. The write path is
# already once-per-request, so this guards against a retry or a future caller
# double-reporting rather than against normal flow. Bounded, because an
# unbounded set in a long-running process is a slow leak; a repeat arriving
# after 4096 other requests is not the case this is defending against.
_seen_events: dict = {}
_SEEN_MAX = 4096


def new_event_id() -> str:
    """A fresh, unlinkable id for one request.

    `uuid4` rather than a hash of anything about the caller: a derived id would
    be stable per person, which is exactly the linkage requirement 15.4 forbids.
    """
    return uuid.uuid4().hex[:16]


def is_sensitive(text: str) -> bool:
    """Does this question read as domestic-violence related (15.8)?

    Deliberately over-inclusive. A false positive costs one question's text in
    the gap report — the topic, reason and count all survive, so the finding
    does not. A false negative writes a domestic-violence question into a file
    an operator exports to a spreadsheet. Those are not comparable costs.
    """
    return any(rx.search(text or "") for rx in _DV_RES)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_dir(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def record(
    event_id: str,
    broad_topic: str,
    redacted_query: str,
    gap_reason: str,
    route_category: str,
    searched_courts=(),
    identified_court: str | None = None,
    path: str | None = None,
    enabled: bool | None = None,
) -> bool:
    """Write one content gap. Returns True if it landed; never raises.

    `redacted_query` must already have been through `redact.redact()`. This
    function does not redact — it withholds, which is a different decision made
    on different grounds, and re-deriving the redaction here could disagree with
    the one the guards actually routed on.
    """
    if enabled is None:
        enabled = config.GAP_LOG_ENABLED
    if not enabled:
        return False
    path = path or config.GAP_LOG_PATH

    try:
        with _lock:
            if event_id in _seen_events:
                return False
            if len(_seen_events) >= _SEEN_MAX:
                _seen_events.clear()
            _seen_events[event_id] = True

        withheld = is_sensitive(redacted_query)
        entry = {
            "event_id": event_id,
            "ts": _now(),
            "broad_topic": broad_topic,
            "question_text": (
                config.SENSITIVE_TEXT_WITHHELD if withheld else redacted_query
            ),
            "text_withheld": withheld,
            "gap_reason": gap_reason,
            "route_category": route_category,
            "searched_courts": sorted(searched_courts),
            "identified_court": identified_court,
        }
        line = json.dumps({k: entry[k] for k in FIELDS}, ensure_ascii=False)

        with _lock:
            _ensure_dir(path)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return True
    except Exception as exc:  # noqa: BLE001 - 15.9: never change the response
        logger.warning("content gap write failed (%s); response unchanged", exc)
        return False


def read_all(path: str | None = None) -> list:
    """Every gap, oldest first. Malformed lines are skipped, not fatal."""
    path = path or config.GAP_LOG_PATH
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
        logger.warning("content gap read failed (%s)", exc)
    return out


def report_rows(path: str | None = None, limit: int = 200) -> list:
    """The Content_Gap_Report: grouped, counted, sorted (15.5, 15.6).

    Grouped by broad topic, gap reason, safe question text and searched
    filters. Sorted by descending occurrence count, then ascending normalized
    grouping key — the tie-break matters, because without it two groups with
    equal counts would swap order between page loads and an operator working
    through the list would lose their place.
    """
    groups: dict = {}
    for entry in read_all(path):
        key = tuple(
            ",".join(entry.get(f) or []) if f == "searched_courts"
            else (entry.get(f) or "")
            for f in GROUP_FIELDS
        )
        row = groups.setdefault(key, {
            "broad_topic": entry.get("broad_topic"),
            "gap_reason": entry.get("gap_reason"),
            "question_text": entry.get("question_text"),
            "text_withheld": bool(entry.get("text_withheld")),
            "searched_courts": entry.get("searched_courts") or [],
            "route_category": entry.get("route_category"),
            "count": 0,
            "last_seen": entry.get("ts"),
        })
        row["count"] += 1
        if (entry.get("ts") or "") > (row["last_seen"] or ""):
            row["last_seen"] = entry.get("ts")

    rows = list(groups.values())
    rows.sort(key=lambda r: (
        -r["count"],
        (r["broad_topic"] or "").lower(),
        (r["gap_reason"] or "").lower(),
        (r["question_text"] or "").lower(),
        ",".join(r["searched_courts"]).lower(),
    ))
    return rows[:limit]


# The exported column order. Requirement 15.7 wants the export to carry the same
# safe fields in the same order as the display, so both read this one tuple.
EXPORT_COLUMNS = (
    "broad_topic",
    "gap_reason",
    "question_text",
    "searched_courts",
    "route_category",
    "count",
    "last_seen",
)


def export_csv(path: str | None = None, limit: int = 200) -> str:
    """The same report as `report_rows()`, as CSV text (15.7).

    Built from `EXPORT_COLUMNS` over `report_rows()` output rather than from a
    second query, so the file an operator downloads is the table they were
    looking at.
    """
    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(EXPORT_COLUMNS)
    for row in report_rows(path, limit=limit):
        writer.writerow([
            ",".join(row[c]) if c == "searched_courts" else row.get(c, "")
            for c in EXPORT_COLUMNS
        ])
    return buf.getvalue()


def summary(path: str | None = None) -> dict:
    entries = read_all(path)
    by_topic: dict = {}
    by_reason: dict = {}
    for e in entries:
        t = e.get("broad_topic") or "unknown"
        r = e.get("gap_reason") or "unknown"
        by_topic[t] = by_topic.get(t, 0) + 1
        by_reason[r] = by_reason.get(r, 0) + 1
    return {
        "total": len(entries),
        "withheld": sum(1 for e in entries if e.get("text_withheld")),
        "by_topic": dict(sorted(by_topic.items(), key=lambda kv: -kv[1])),
        "by_reason": dict(sorted(by_reason.items(), key=lambda kv: -kv[1])),
        "oldest": entries[0].get("ts") if entries else None,
        "newest": entries[-1].get("ts") if entries else None,
    }


def purge_expired(path: str | None = None, retention_days: int | None = None) -> dict:
    """Drop gaps past the retention window. Scheduled job, not a request path.

    Ninety days rather than the question log's thirty: a content gap is a work
    item for whoever writes the pages, and a quarter is the shortest window in
    which "we keep being asked this" is visible as a pattern.
    """
    path = path or config.GAP_LOG_PATH
    if retention_days is None:
        retention_days = config.GAP_LOG_RETENTION_DAYS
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
        logger.error("content gap purge failed (%s); log left unchanged", exc)
        return {"kept": len(kept), "purged": 0, "error": str(exc),
                "retention_days": retention_days}

    return {"kept": len(kept), "purged": purged, "retention_days": retention_days}
