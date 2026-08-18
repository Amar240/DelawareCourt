"""Pydantic request/response models for the guardrail-fronted lookup API."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

from guardrails.config import MAX_QUERY_CHARS, MIN_QUERY_CHARS


class QueryRequest(BaseModel):
    query: str = Field(
        ...,
        min_length=MIN_QUERY_CHARS,
        max_length=MAX_QUERY_CHARS,
        description="A self-help question about Delaware Courts content.",
        examples=["what does PFA mean"],
    )
    top_k: int = Field(
        5,
        ge=1,
        le=20,
        description="How many candidate chunks retrieval should consider.",
    )


class Citation(BaseModel):
    url: str
    title: str
    court: str
    # Deliberately absent, not defaulted: the corpus chunk's heading exists in
    # data/corpus.jsonl, but ingest.lookup._citation() never carries it out to
    # the shape this API consumes, and ingest/ is not modified to add it. A
    # glossary-mode citation has no heading at all (GlossaryEntry carries none).
    # Optional here so the frontend can render "no heading" honestly instead
    # of a fabricated one.
    heading: Optional[str] = None


class Escalation(BaseModel):
    name: str
    url: str


class QueryResponse(BaseModel):
    mode: str
    text: str
    citations: list[Citation]
    confidence: Optional[float]
    disclaimer: Optional[str]
    warnings: list[str]
    escalation: list[Escalation] = []


class HealthResponse(BaseModel):
    status: str
    corpus_path: str
    vectors_path: str
    glossary_path: str
    corpus_lines: Optional[int]
    vector_rows: Optional[int]
    glossary_entries: Optional[int]
    pages_indexed: Optional[int]
    row_aligned: Optional[bool]
    detail: Optional[str] = None
