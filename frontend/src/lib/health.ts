import type { HealthResponse } from "@/types";

// GET /api/health, fetched once and cached for the life of the tab. Every
// AnswerCard's "Behind the scenes" panel needs the same corpus-wide number
// (`pages_indexed`) — there is no reason for the 20th answer in a
// conversation to trigger the 20th identical health check. Not persisted
// anywhere (matches the rest of the app: no localStorage/sessionStorage for
// anything beyond a single page load).
let cached: Promise<HealthResponse | null> | null = null;

async function fetchHealth(): Promise<HealthResponse | null> {
  try {
    const res = await fetch("/api/health");
    if (!res.ok) return null;
    const body = (await res.json()) as HealthResponse;
    return body;
  } catch {
    // A failed health check must not break the panel that reports on it —
    // "Behind the scenes" degrades to omitting the corpus-size line rather
    // than showing an error inside an already-optional, closed-by-default
    // evaluator panel.
    return null;
  }
}

export function getHealthCached(): Promise<HealthResponse | null> {
  if (!cached) cached = fetchHealth();
  return cached;
}
