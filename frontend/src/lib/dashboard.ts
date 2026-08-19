// Wire types and fetchers for the F3 operator dashboard.
//
// Mirrors api/dashboard.py. Unlike lib/api.ts, these responses are analysis
// output rather than a stable answer contract, so the types describe what the
// UI reads and tolerate extra fields the backend may add.
//
// The backend registers these routes under BOTH /api/dashboard and /dashboard,
// for the same reason /query has an /api/query alias: the dev proxy in
// vite.config.ts strips the /api prefix before forwarding, while in production
// this app is served from the same origin with no proxy and the prefix arrives
// intact. One path works in both places.

export interface QuestionSummary {
  total: number;
  answered: number;
  unmet: number;
  answered_rate: number | null;
  by_mode: Record<string, number>;
  oldest: string | null;
  newest: string | null;
}

export interface UnmetRow {
  query: string;
  count: number;
  modes: string[];
  last_seen: string | null;
}

export interface SamplePage {
  url: string;
  title: string | null;
  court: string | null;
}

export interface TermRow {
  term: string;
  pages_mentioning: number;
  pages_titled: number;
  glossary_entry: boolean;
  verdict: "explained" | "unexplained" | "rare";
  definition?: string | null;
  definition_source?: string | null;
  sample_pages: SamplePage[];
}

export interface CorpusStats {
  pages: number;
  chunks: number;
  total_tokens: number;
  mean_tokens: number | null;
  max_tokens: number | null;
  table_chunks: number;
  uncitable_chunks: number;
  contextual_prefix_pct: number | null;
  glossary_entries?: number;
}

export interface GapRow {
  broad_topic: string;
  gap_reason: string;
  question_text: string;
  text_withheld: boolean;
  searched_courts: string[];
  route_category: string;
  count: number;
  last_seen: string | null;
}

export interface GapSummary {
  total: number;
  withheld: number;
  by_topic: Record<string, number>;
  by_reason: Record<string, number>;
}

export interface Overview {
  questions: QuestionSummary;
  top_unmet: UnmetRow[];
  corpus: CorpusStats;
  unexplained_terms: TermRow[];
  broken_links: number;
  stale_pages: number;
  scope_note: string;
  gaps: GapSummary;
  top_gaps: GapRow[];
}

export interface FacetRow {
  value: string;
  pages: number;
}

export interface BrokenLink {
  url: string;
  reason: string | null;
  timestamp: string | null;
}

export interface StalePage {
  url: string;
  title: string | null;
  court: string | null;
  fetched_at: string | null;
}

export interface ContentHealth {
  stats: CorpusStats;
  by_court: FacetRow[];
  by_section: FacetRow[];
  by_page_type: FacetRow[];
  broken_links: BrokenLink[];
  stale_pages: StalePage[];
  stale_days: number;
  watchlist_gaps: TermRow[];
}

/** What a dashboard fetch can come back as. 401 is modelled separately from a
 * generic failure because it is the one the user can act on — it means a token
 * is configured and this browser doesn't have it. */
export type Fetched<T> =
  | { status: "ok"; data: T }
  | { status: "unauthorized" }
  | { status: "error"; message: string };

// Held in memory for the life of the page, never persisted. A dashboard token
// in localStorage would outlive the tab on a shared machine, which is the wrong
// trade for a credential that takes two seconds to re-enter.
let token = "";

export function setDashboardToken(value: string) {
  token = value.trim();
}

export function hasDashboardToken(): boolean {
  return token.length > 0;
}

async function get<T>(path: string): Promise<Fetched<T>> {
  let res: Response;
  try {
    res = await fetch(`/api/dashboard${path}`, {
      headers: token ? { "X-Dashboard-Token": token } : {},
    });
  } catch {
    return { status: "error", message: "Can't reach the service." };
  }
  if (res.status === 401) return { status: "unauthorized" };
  if (!res.ok) {
    return { status: "error", message: `Request failed (${res.status}).` };
  }
  try {
    return { status: "ok", data: (await res.json()) as T };
  } catch {
    return { status: "error", message: "Unexpected reply from the service." };
  }
}

export const getOverview = () => get<Overview>("/overview");
export const getContentHealth = () => get<ContentHealth>("/health");
export const getGaps = () =>
  get<{ summary: GapSummary; rows: GapRow[]; columns: string[] }>("/gaps");
export const getTerm = (q: string) =>
  get<TermRow>(`/term?q=${encodeURIComponent(q)}`);
