"""Retention enforcement — the job that makes the privacy notice true.

`questionlog.purge_expired()` and `gaps.purge_expired()` have existed since
those stores were written, and until this module nothing called either of them
outside the tests. Meanwhile the privacy notice tells the user that a question
is "deleted no more than 720 hours after it was asked". A retention policy
nobody runs is not a policy, it is a sentence — and a privacy notice making a
claim the code does not honour is worse than one that says nothing.

Two triggers, deliberately both:

  startup   Every deploy and every restart sweeps first. Cheap, synchronous,
            and it means a container that has been down for a month does not
            come back serving expired records.
  daily     A background task, because a long-running server would otherwise
            never sweep again after startup. The interval is a day rather than
            an hour because the window is 30 days: sweeping more often costs
            rewrites of the whole file for no additional guarantee.

**Never fatal.** A purge failure logs and the API keeps serving. The
alternative — refusing to start because a log file could not be rewritten —
takes down a public self-help service to protect a retention window that is
already measured in weeks. `purge_expired()` on both stores rewrites via
`os.replace`, so an interrupted sweep leaves the previous file intact rather
than a truncated one.
"""

from __future__ import annotations

import asyncio
import logging

from . import gaps, questionlog

logger = logging.getLogger("guardrails.retention")

# Seconds between sweeps for the background task.
SWEEP_INTERVAL_SECONDS = 24 * 60 * 60


def sweep() -> dict:
    """Purge both stores once. Returns what each did; never raises."""
    results = {}
    for name, store in (("questions", questionlog), ("gaps", gaps)):
        try:
            results[name] = store.purge_expired()
        except Exception as exc:  # noqa: BLE001 - retention must not break serving
            logger.error("retention sweep failed for %s (%s)", name, exc)
            results[name] = {"error": str(exc)}

    purged = sum(r.get("purged", 0) for r in results.values() if isinstance(r, dict))
    if purged:
        logger.info("retention sweep deleted %d expired record(s): %s", purged, results)
    return results


async def sweep_forever(interval: float = SWEEP_INTERVAL_SECONDS) -> None:
    """Sweep on a timer until cancelled.

    Runs `sweep()` in a thread rather than inline: it rewrites two files, and
    blocking the event loop while it does would stall every in-flight request.
    """
    while True:
        try:
            await asyncio.sleep(interval)
            await asyncio.to_thread(sweep)
        except asyncio.CancelledError:
            # Shutdown, not a failure. Re-raised so the runtime can finish
            # cancelling rather than treating this task as still alive.
            raise
        except Exception:  # noqa: BLE001
            logger.exception("retention sweep loop error; continuing")
