"""Tests for retention enforcement.

The gap these cover is the one that made this module necessary: both stores had
a working `purge_expired()` and nothing ever called it, while the privacy notice
told users their questions were deleted after 720 hours. Every test here is
really asking the same question — does the code do what the notice says.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from api.main import app
from guardrails import config, gaps, questionlog, retention


def _iso(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(
        timespec="seconds")


@pytest.fixture
def stores(tmp_path, monkeypatch):
    q = tmp_path / "question_log.jsonl"
    g = tmp_path / "content_gaps.jsonl"
    monkeypatch.setattr(config, "QUESTION_LOG_PATH", str(q))
    monkeypatch.setattr(config, "GAP_LOG_PATH", str(g))
    gaps._seen_events.clear()
    return q, g


def _write(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _rows(path):
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


# --- the sweep ----------------------------------------------------------------

def test_a_sweep_deletes_expired_records_from_both_stores(stores):
    q, g = stores
    _write(q, [{"ts": _iso(40), "query": "old", "mode": "abstain"},
               {"ts": _iso(1), "query": "recent", "mode": "abstain"}])
    _write(g, [{"ts": _iso(120), "broad_topic": "parking", "gap_reason": "x"},
               {"ts": _iso(1), "broad_topic": "parking", "gap_reason": "x"}])

    result = retention.sweep()

    assert result["questions"]["purged"] == 1
    assert result["gaps"]["purged"] == 1
    assert [r["query"] for r in _rows(q)] == ["recent"]
    assert len(_rows(g)) == 1


def test_the_two_stores_keep_their_own_windows(stores):
    """Questions go at 30 days, gaps at 90. A gap is a work item for whoever
    writes the pages, and a quarter is the shortest window in which "we keep
    being asked this" shows up as a pattern."""
    q, g = stores
    _write(q, [{"ts": _iso(45), "query": "q", "mode": "abstain"}])
    _write(g, [{"ts": _iso(45), "broad_topic": "parking", "gap_reason": "x"}])

    retention.sweep()

    assert _rows(q) == [], "a 45-day-old question is past the 30-day window"
    assert len(_rows(g)) == 1, "a 45-day-old gap is inside the 90-day window"


def test_a_sweep_keeps_everything_inside_the_window(stores):
    q, _ = stores
    _write(q, [{"ts": _iso(d), "query": f"q{d}", "mode": "abstain"}
               for d in (0, 5, 29)])
    assert retention.sweep()["questions"]["purged"] == 0
    assert len(_rows(q)) == 3


def test_a_sweep_over_empty_stores_is_a_no_op(stores):
    result = retention.sweep()
    assert result["questions"]["purged"] == 0
    assert result["gaps"]["purged"] == 0


def test_a_failing_store_does_not_stop_the_other(stores, monkeypatch):
    """Retention must never take the service down, and one broken file must not
    mean the other never gets swept."""
    q, _ = stores
    _write(q, [{"ts": _iso(40), "query": "old", "mode": "abstain"}])

    def boom(*a, **kw):
        raise OSError("disk on fire")

    monkeypatch.setattr(gaps, "purge_expired", boom)
    result = retention.sweep()
    assert "error" in result["gaps"]
    assert result["questions"]["purged"] == 1


# --- the window matches what the notice promises ------------------------------

def test_the_question_window_matches_the_privacy_notice():
    """Requirement 4.3 caps retention at 720 hours, and the notice quotes the
    configured value. If someone widens the window past the cap, this fails
    here rather than shipping a notice that is out of compliance."""
    assert config.QUESTION_LOG_RETENTION_DAYS * 24 <= 720


# --- wiring -------------------------------------------------------------------

def test_the_api_sweeps_on_startup(stores, monkeypatch):
    """The whole point of this module. Before it, `purge_expired` was called
    only from tests while the notice promised deletion."""
    calls = []
    monkeypatch.setattr(retention, "sweep", lambda: calls.append(1) or {})
    with TestClient(app):
        pass
    assert calls, "startup should have swept"


def test_a_startup_sweep_failure_does_not_stop_the_api(stores, monkeypatch):
    """A retention window measured in weeks is not worth refusing to serve a
    public self-help site over."""
    monkeypatch.setattr(questionlog, "purge_expired",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("nope")))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


def test_the_background_loop_sweeps_on_its_interval(stores, monkeypatch):
    calls = []
    monkeypatch.setattr(retention, "sweep", lambda: calls.append(1) or {})

    async def run():
        task = asyncio.create_task(retention.sweep_forever(interval=0.01))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert len(calls) >= 2, "the loop should sweep repeatedly, not once"


def test_the_background_loop_survives_a_failing_sweep(stores, monkeypatch):
    calls = []

    def flaky():
        calls.append(1)
        raise RuntimeError("transient")

    monkeypatch.setattr(retention, "sweep", flaky)

    async def run():
        task = asyncio.create_task(retention.sweep_forever(interval=0.01))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert len(calls) >= 2, "one failure must not end the loop"
