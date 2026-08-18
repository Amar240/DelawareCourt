// Mirrors api/schemas.py exactly, field for field. This is the wire contract
// — nothing here should drift from what the backend actually returns.
//
// The visible modes: "definition" and "retrieval" are grounded answers,
// "refusal" is the legal-advice scope guard firing (a first-class answer,
// never an error), "abstain" is an honest "I don't know". Everything else
// the backend can return — blocked_input, blocked_rate_limit,
// service_unavailable — is a system-level notice, not a legal-information
// outcome, and gets its own neutral presentation (see lib/modes.ts) rather
// than borrowing any of the four answer colors.
export type AnswerMode = "definition" | "retrieval" | "refusal" | "abstain";
export type SystemMode = "blocked_input" | "blocked_rate_limit" | "service_unavailable";
export type Mode = AnswerMode | SystemMode;

export interface Citation {
  url: string;
  title: string;
  court: string;
  // Deliberately absent at the API layer today (ingest.lookup._citation()
  // never carries it out, and ingest/ is not modified to add it) — optional
  // here so the UI renders "no heading" honestly rather than fabricating one.
  heading?: string | null;
}

export interface Escalation {
  name: string;
  url: string;
}

export interface QueryResponse {
  mode: Mode;
  text: string;
  citations: Citation[];
  confidence: number | null;
  disclaimer: string | null;
  warnings: string[];
  escalation: Escalation[];
}

export interface HealthResponse {
  status: "ok" | "degraded";
  corpus_path: string;
  vectors_path: string;
  glossary_path: string;
  corpus_lines: number | null;
  vector_rows: number | null;
  glossary_entries: number | null;
  pages_indexed: number | null;
  row_aligned: boolean | null;
  detail: string | null;
}

// One turn in the conversation, as the UI renders it. `answer` is null while
// a request is in flight or if it errored — `error` carries that case instead
// of a fabricated answer.
export interface Turn {
  id: string;
  question: string;
  answer: QueryResponse | null;
  error: string | null;
}

export type AskStatus = "idle" | "busy";
