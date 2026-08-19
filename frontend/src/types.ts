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
export type AnswerMode =
  | "definition"
  | "retrieval"
  // Category B, "guide but don't resolve": a court was identified from the
  // retrieved citation, so the answer points at it without resolving the
  // underlying legal question. A sibling of retrieval, not of refusal — it
  // carries a real citation and real navigation help.
  | "guidance"
  | "refusal"
  // F1 requirement 13.4: the practical answer differs by courthouse and the
  // question named none, so the response is a question back rather than a
  // guess. An answer mode, not a system notice — the assistant understood
  // perfectly and needs one more thing.
  | "clarify"
  | "abstain";

// `small_talk` is grouped here for its VISUAL treatment (the neutral tint the
// system modes share) rather than because it is an error condition — it isn't
// one. It is a friendly reply to "hello" with no retrieval and no citation,
// and grouping it with the answer modes would give it a colored border and a
// confidence strip it has nothing to fill in.
export type SystemMode =
  | "small_talk"
  | "blocked_input"
  | "blocked_rate_limit"
  | "service_unavailable";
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
