"""FastAPI layer over `guardrails.pipeline.guarded_answer()`.

Read-only with respect to `data/` and `ingest/`: every request either answers
from the glossary index built in `ingest.lookup` or reads
`data/corpus.jsonl` / `data/vectors.npy` through `ingest.store.search()`.
Nothing here writes to `data/`, runs a phase of `python -m ingest`, or has a
code path that could regenerate the corpus or the vector store.
"""
