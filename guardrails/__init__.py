"""Guardrail layer in front of `ingest.lookup.answer()`.

Everything here is read-only with respect to `ingest/` and `data/`: no module
in this package writes to `data/`, runs any phase of `python -m ingest`, or
imports anything that could regenerate `corpus.jsonl` / `vectors.npy`. The one
call this package makes into `ingest` is `ingest.lookup.answer()` itself,
which reads the corpus, vectors, and glossary files the pipeline already
produced and versioned together.

Modules:

- `config` — tunable constants: limits, thresholds, fixed response text,
  detection patterns. No logic.
- `sanitize` — reject unusable input outright (empty, too long); flag risky
  input for logging (PII-shaped substrings, prompt-injection-shaped phrases)
  without blocking it.
- `scope_guard` — catch requests for personalized/predictive legal advice
  ("will I win my case") before they reach retrieval, which has no honest
  answer for them.
- `ratelimit` — per-client sliding-window throttling, in-process.
- `grounding` — the second, independent check that nothing without a real
  citation (and, for a retrieval hit, without enough confidence) leaves this
  layer.
- `pipeline` — `guarded_answer()`, the one entry point that runs all of the
  above in order and is what an API or CLI should call.
"""
