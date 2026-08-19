import type { QueryResponse } from "@/types";

// Same-origin in dev via the /api proxy in vite.config.ts, which rewrites
// /api/query -> http://127.0.0.1:8000/query. Going through the proxy rather
// than hitting :8000 directly means the backend's permissive `API_CORS_ORIGINS=*`
// demo default is never actually relied on, so it can be tightened to a real
// origin later with no change on this side.
const QUERY_ENDPOINT = "/api/query";

// api/main.py::query() is documented as *always* 200 — a blocked, rate-limited,
// abstained, or refused outcome is a normal response whose `mode` says which,
// not an HTTP error. The one exception is a malformed body (empty/over-length
// query, top_k out of range), which pydantic rejects with 422 before the
// handler runs.
//
// So the only cases this module has to invent a response for are the ones the
// backend never got to answer at all: a network failure, a 5xx, a proxy error,
// or a body that isn't the JSON we expect. Those become a locally-built
// `service_unavailable` response rather than a thrown error, which keeps the
// renderer on exactly one code path.
//
// `service_unavailable` already has a *neutral system* presentation in
// lib/modes.ts, deliberately distinct from all four answer colors. That
// distinction is the point: an outage is not the scope guard refusing to give
// legal advice, and it must never be dressed up as one.
function systemNotice(text: string): QueryResponse {
  return {
    mode: "service_unavailable",
    text,
    citations: [],
    confidence: null,
    disclaimer: null,
    warnings: [],
    escalation: [
      {
        name: "Delaware Courts Self-Help Center",
        url: "https://courts.delaware.gov/help/",
      },
    ],
  };
}

const UNREACHABLE_TEXT =
  "I can't reach the court information service right now, so I can't answer " +
  "that yet. This is a problem on our side, not with your question. Please " +
  "try again in a moment.";

const UNEXPECTED_REPLY_TEXT =
  "I got an unexpected reply from the court information service, so I'd " +
  "rather not show you something I can't stand behind. Please try again in a " +
  "moment.";

const TOO_LONG_TEXT =
  "That question is longer than I can accept (the limit is 2000 characters). " +
  "Please shorten it and ask again.";

/**
 * Ask the backend one question. Never throws for an expected condition —
 * returns a `QueryResponse` in every case, including failure.
 *
 * `signal` lets the caller abort an in-flight request (component unmount, or
 * a second question submitted before the first resolves). An abort is the one
 * case that *does* propagate, as a DOMException named "AbortError": the caller
 * asked for it and must be able to tell it apart from a real answer rather
 * than having it render as a system notice.
 */
export async function postQuery(
  query: string,
  signal?: AbortSignal,
): Promise<QueryResponse> {
  let response: Response;
  try {
    response = await fetch(QUERY_ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query }),
      signal,
    });
  } catch (err) {
    // Let a deliberate abort through untouched; everything else here is a
    // genuine transport failure (backend down, DNS, connection reset).
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    return systemNotice(UNREACHABLE_TEXT);
  }

  // 422 is pydantic rejecting the body. In practice the composer's own
  // character guard should mean a user never sees this, so treat it as the belt-and-braces
  // path it is: say the one thing that is actionable rather than surfacing a
  // validation payload written for a developer.
  if (response.status === 422) {
    return systemNotice(TOO_LONG_TEXT);
  }

  if (!response.ok) {
    return systemNotice(UNREACHABLE_TEXT);
  }

  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    return systemNotice(UNEXPECTED_REPLY_TEXT);
  }

  if (!isQueryResponse(payload)) {
    return systemNotice(UNEXPECTED_REPLY_TEXT);
  }

  return payload;
}

/**
 * Structural check on the wire payload before it's rendered as an answer.
 *
 * Worth doing rather than trusting the type assertion: this text is presented
 * to a self-represented litigant as court information, and a malformed or
 * partial body should degrade to an honest system notice instead of rendering
 * `undefined` into a card that looks authoritative. Only the fields the UI
 * actually reads are required; unknown extra fields pass through, so the
 * backend can add to the shape without breaking this.
 */
function isQueryResponse(value: unknown): value is QueryResponse {
  if (typeof value !== "object" || value === null) return false;
  const v = value as Record<string, unknown>;

  if (typeof v.mode !== "string" || typeof v.text !== "string") return false;
  if (!Array.isArray(v.citations)) return false;
  if (!Array.isArray(v.warnings)) return false;
  if (!Array.isArray(v.escalation)) return false;
  if (v.confidence !== null && typeof v.confidence !== "number") return false;
  if (v.disclaimer !== null && typeof v.disclaimer !== "string") return false;

  return v.citations.every((c) => {
    if (typeof c !== "object" || c === null) return false;
    const cit = c as Record<string, unknown>;
    return (
      typeof cit.url === "string" &&
      typeof cit.title === "string" &&
      typeof cit.court === "string"
    );
  });
}
