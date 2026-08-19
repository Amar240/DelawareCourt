"""Shared fixtures.

The one fixture here is autouse and applies to the whole suite: it points the
question log (F3) at a per-test temporary file.

Without it, any test that calls `guarded_answer()` — most of test_guardrails.py
and test_redact.py — would append to the real `data/logs/question_log.jsonl`.
That is not just untidy. A test suite that writes to the production log makes
the log a mixture of real demand and fixture strings, which is precisely the
data F3 draws content-gap conclusions from.
"""

from __future__ import annotations

import pytest

from guardrails import config


@pytest.fixture(autouse=True)
def question_log_tmp(tmp_path, monkeypatch):
    """Redirect the question log into tmp for every test in the suite."""
    path = tmp_path / "question_log.jsonl"
    monkeypatch.setattr(config, "QUESTION_LOG_PATH", str(path))
    return path
