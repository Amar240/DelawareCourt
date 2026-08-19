"""Corpus rebuild tooling.

Separate from `ingest/` on purpose. `ingest/` is the production pipeline that runs
against an assigned URL list and is covered by the test suite. This package is the
tooling that produced the current corpus: crawl the Courts site, clean and chunk it
with contextual prefixes, embed it, and stand up a Bedrock Knowledge Base.

Run via `make rebuild`, or individually:

    python pipeline/crawl.py data/assigned_urls.txt
    python pipeline/chunk.py pipeline/out/pages.jsonl
    python pipeline/embed.py data/corpus.jsonl data/vectors.npy
    python pipeline/kb_setup.py
"""
