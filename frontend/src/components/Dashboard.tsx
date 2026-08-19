import { useEffect, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardAction,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible";
import {
  getContentHealth,
  getOverview,
  getTerm,
  setDashboardToken,
  type ContentHealth,
  type Overview,
  type GapRow,
  type SamplePage,
  type TermRow,
} from "@/lib/dashboard";

// F3: the operator view. Not for the public — this is the screen someone at the
// Administrative Office of the Courts would open to decide what to write next.
//
// Two questions, side by side, and the pairing is the whole idea:
//
//   what did people ASK that we couldn't answer   (demand with no supply)
//   what do we SAY without ever explaining it     (supply that assumes too much)
//
// Reached at #/dashboard. See hooks/useHashRoute.ts for why the route is a hash.

function StatCard({
  label,
  value,
  detail,
}: {
  label: string;
  value: string | number;
  detail?: string;
}) {
  return (
    <Card size="sm">
      <CardContent>
        <div className="text-xs font-medium text-muted-foreground">{label}</div>
        <div className="mt-1 font-heading text-2xl leading-none">{value}</div>
        {detail ? (
          <div className="mt-1 text-xs text-muted-foreground">{detail}</div>
        ) : null}
      </CardContent>
    </Card>
  );
}

function SamplePages({ pages }: { pages: SamplePage[] }) {
  if (!pages.length) return null;
  return (
    <Collapsible>
      <CollapsibleTrigger className="touch-target py-1 text-xs text-muted-foreground underline underline-offset-2">
        Where it appears ({pages.length})
      </CollapsibleTrigger>
      <CollapsibleContent>
        <ul className="mt-1 space-y-1">
          {pages.map((p) => (
            <li key={p.url} className="text-xs">
              <a
                className="text-primary underline underline-offset-2"
                href={p.url}
                target="_blank"
                rel="noreferrer"
              >
                {p.title || p.url}
              </a>
            </li>
          ))}
        </ul>
      </CollapsibleContent>
    </Collapsible>
  );
}

function TermVerdict({ row }: { row: TermRow }) {
  if (row.verdict === "explained") {
    return (
      <Badge variant="secondary">
        {row.glossary_entry ? "in the glossary" : "has a page about it"}
      </Badge>
    );
  }
  if (row.verdict === "rare") return <Badge variant="outline">barely used</Badge>;
  return <Badge variant="destructive">nothing explains it</Badge>;
}

// Machine reasons, in the words an operator would use. A dashboard that shows
// `no_source_for_identified_court` is asking the reader to learn the codebase.
const GAP_REASONS: Record<string, string> = {
  no_supporting_source: "nothing in the corpus covers it",
  no_source_for_identified_court: "covered, but not for that courthouse",
  source_conflict: "our pages disagree",
  no_extractable_sentence: "the page mentions it but never states it",
};

function GapTable({ rows }: { rows: GapRow[] }) {
  if (!rows.length) {
    return (
      <p className="text-sm text-muted-foreground">
        No practical or ADA questions have gone unanswered yet. Ask the
        assistant about courtroom conduct or building access — the corpus
        doesn't cover either, so both should land here.
      </p>
    );
  }
  return (
    <ul className="divide-y divide-border">
      {rows.map((row, i) => (
        <li key={`${row.broad_topic}-${row.question_text}-${i}`} className="py-2">
          <div className="flex items-baseline justify-between gap-3">
            <span className="text-sm font-medium">{row.broad_topic}</span>
            <Badge variant="outline">{row.count}</Badge>
          </div>
          <p className="mt-0.5 text-sm text-muted-foreground">
            {/* A withheld question is shown as withheld rather than hidden.
                An operator who cannot see the row cannot act on the topic,
                and the topic is the part that matters. */}
            {row.text_withheld ? (
              <em>question withheld — sensitive topic</em>
            ) : (
              `\u201c${row.question_text}\u201d`
            )}
          </p>
          <p className="mt-0.5 text-xs text-muted-foreground">
            {GAP_REASONS[row.gap_reason] || row.gap_reason}
            {row.searched_courts.length
              ? ` · searched: ${row.searched_courts.join(", ")}`
              : ""}
          </p>
        </li>
      ))}
    </ul>
  );
}

/** The free-text version of the prothonotary check. */
function TermLookup() {
  const [q, setQ] = useState("");
  const [row, setRow] = useState<TermRow | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    const term = q.trim();
    if (term.length < 2) return;
    setBusy(true);
    setError(null);
    const result = await getTerm(term);
    setBusy(false);
    if (result.status === "ok") {
      setRow(result.data);
    } else {
      setRow(null);
      setError(
        result.status === "unauthorized"
          ? "This dashboard needs a token."
          : result.message,
      );
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Check a word</CardTitle>
      </CardHeader>
      <CardContent>
        <p className="mb-3 text-sm text-muted-foreground">
          How many indexed pages use it, and does anything explain it?
        </p>
        <form onSubmit={submit} className="flex gap-2">
          <label className="sr-only" htmlFor="term-input">
            Word or phrase to check
          </label>
          <input
            id="term-input"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="prothonotary"
            maxLength={80}
            className="h-8 flex-1 rounded-lg border border-border bg-background px-2.5 text-sm
                       outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
          />
          <Button type="submit" disabled={busy || q.trim().length < 2}>
            {busy ? "Checking…" : "Check"}
          </Button>
        </form>

        {error ? (
          <p className="mt-3 text-sm text-destructive">{error}</p>
        ) : null}

        {row ? (
          <div className="mt-4 border-t border-border pt-3">
            <div className="flex items-center justify-between gap-2">
              <span className="font-heading text-base">{row.term}</span>
              <TermVerdict row={row} />
            </div>
            <dl className="mt-2 grid grid-cols-2 gap-2 text-sm">
              <div>
                <dt className="text-xs text-muted-foreground">pages that use it</dt>
                <dd>{row.pages_mentioning}</dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">pages about it</dt>
                <dd>{row.pages_titled}</dd>
              </div>
            </dl>
            {row.definition ? (
              <p className="mt-2 text-sm">
                <span className="text-muted-foreground">Glossary: </span>
                {row.definition}
              </p>
            ) : null}
            <div className="mt-2">
              <SamplePages pages={row.sample_pages} />
            </div>
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}

function TokenGate({ onSubmit }: { onSubmit: (token: string) => void }) {
  const [value, setValue] = useState("");
  return (
    <div className="mx-auto max-w-md py-16">
      <Card>
        <CardHeader>
          <CardTitle>Dashboard token required</CardTitle>
        </CardHeader>
        <CardContent>
          <p className="mb-3 text-sm text-muted-foreground">
            This deployment has <code>DASHBOARD_TOKEN</code> set. The token is
            held for this page only and is not saved.
          </p>
          <form
            className="flex gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              onSubmit(value);
            }}
          >
            <label className="sr-only" htmlFor="token-input">
              Dashboard token
            </label>
            <input
              id="token-input"
              type="password"
              value={value}
              onChange={(e) => setValue(e.target.value)}
              className="h-8 flex-1 rounded-lg border border-border bg-background px-2.5 text-sm
                         outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
            />
            <Button type="submit">Continue</Button>
          </form>
        </CardContent>
      </Card>
    </div>
  );
}

export function Dashboard() {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [health, setHealth] = useState<ContentHealth | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "locked" | "error">(
    "loading",
  );
  const [message, setMessage] = useState("");
  const [reload, setReload] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setState("loading");
    Promise.all([getOverview(), getContentHealth()]).then(([o, h]) => {
      if (cancelled) return;
      if (o.status === "unauthorized" || h.status === "unauthorized") {
        setState("locked");
        return;
      }
      if (o.status === "error") {
        setMessage(o.message);
        setState("error");
        return;
      }
      setOverview(o.data);
      if (h.status === "ok") setHealth(h.data);
      setState("ready");
    });
    return () => {
      cancelled = true;
    };
  }, [reload]);

  if (state === "locked") {
    return (
      <TokenGate
        onSubmit={(t) => {
          setDashboardToken(t);
          setReload((n) => n + 1);
        }}
      />
    );
  }

  if (state === "loading") {
    return <p className="p-8 text-sm text-muted-foreground">Loading…</p>;
  }

  if (state === "error" || !overview) {
    return (
      <div className="p-8">
        <p className="text-sm text-destructive">
          {message || "Couldn't load the dashboard."}
        </p>
        <Button className="mt-3" variant="outline" onClick={() => setReload((n) => n + 1)}>
          Try again
        </Button>
      </div>
    );
  }

  const q = overview.questions;
  const answeredPct =
    q.answered_rate === null ? "—" : `${Math.round(q.answered_rate * 100)}%`;
  const allTerms = health?.watchlist_gaps ?? overview.unexplained_terms;
  // Capped, and the remainder is stated rather than silently dropped. Twenty
  // rows of equal weight is a list nobody reads; ten plus a count is a list
  // someone acts on, and the count keeps it honest about what was left out.
  const terms = allTerms.slice(0, 10);
  const hiddenTerms = allTerms.length - terms.length;

  return (
    // Owns its own scrolling. index.css pins html and body to height:100% with
    // overflow:hidden — correct for the assistant, whose message pane is the
    // only scrollable region and whose composer must stay pinned above the
    // mobile keyboard. It means the document itself cannot scroll, so a long
    // page rendered here would simply be cut off below the fold with no
    // scrollbar to reveal it. h-dvh + overflow-y-auto gives this screen the
    // scroll container the document will not provide.
    <div className="h-dvh overflow-y-auto">
    <div className="mx-auto max-w-5xl px-4 py-8">
      <header className="mb-6">
        <a
          href="#/"
          className="text-sm text-primary underline underline-offset-2"
        >
          ← Back to the assistant
        </a>
        <h1 className="mt-2 font-heading text-2xl">Content health</h1>
        {/* The scope note comes from the API rather than being written here, so
            the caveat travels with the data instead of being a UI claim that
            could drift from what the numbers actually cover. */}
        <p className="mt-1 max-w-2xl text-sm text-muted-foreground">
          {overview.scope_note}
        </p>
      </header>

      <div className="mb-6 grid grid-cols-2 gap-3 md:grid-cols-5">
        <StatCard
          label="Questions asked"
          value={q.total}
          detail={`${q.unmet} went unanswered`}
        />
        <StatCard label="Answered" value={answeredPct} />
        <StatCard
          label="Pages indexed"
          value={overview.corpus.pages}
          detail={`${overview.corpus.chunks} passages`}
        />
        <StatCard
          label="Content gaps"
          value={overview.gaps?.total ?? 0}
          detail="practical questions with no source"
        />
        <StatCard
          label="Dead links"
          value={overview.broken_links}
          detail={
            overview.stale_pages
              ? `${overview.stale_pages} stale pages`
              : "nothing stale"
          }
        />
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        {/* Demand with no supply. */}
        <Card>
          <CardHeader>
            <CardTitle>Questions we couldn't answer</CardTitle>
          </CardHeader>
          <CardContent>
            <p className="mb-3 text-sm text-muted-foreground">
              Grouped by question, most frequent first. Recorded with personal
              details removed and with nothing linking a question to who asked
              it.
            </p>
            {overview.top_unmet.length ? (
              <ul className="divide-y divide-border">
                {overview.top_unmet.map((row) => (
                  <li
                    key={row.query}
                    className="flex items-baseline justify-between gap-3 py-2"
                  >
                    <span className="text-sm">{row.query}</span>
                    <Badge variant="outline">{row.count}</Badge>
                  </li>
                ))}
              </ul>
            ) : (
              // An empty state that tells the operator how to fill it, because
              // on a fresh deployment this panel is empty and "no data" reads
              // like something is broken.
              <p className="text-sm text-muted-foreground">
                Nothing yet. Ask the assistant something it can't answer and it
                shows up here.
              </p>
            )}
          </CardContent>
        </Card>

        <TermLookup />
      </div>

      {/* F1's content-gap report. Separate from "questions we couldn't answer"
          above, and narrower: these are practical, ADA and interpreter
          questions where the system refused to improvise, each with the reason
          it refused and the courts it searched first. */}
      <Card className="mt-4">
        <CardHeader>
          <CardTitle>Practical questions with no source</CardTitle>
          <CardAction>
            <Button
              variant="outline"
              size="sm"
              render={<a href="/api/dashboard/gaps.csv" download />}
            >
              Export CSV
            </Button>
          </CardAction>
        </CardHeader>
        <CardContent>
          <p className="mb-3 max-w-3xl text-sm text-muted-foreground">
            Courthouse, accommodation and interpreter questions the Assistant
            declined to answer because no indexed page supported one. Each row
            is a page somebody needs written.
            {overview.gaps?.withheld
              ? ` ${overview.gaps.withheld} question${overview.gaps.withheld === 1 ? " is" : "s are"} stored without its text — see the privacy note in the question log.`
              : ""}
          </p>
          <GapTable rows={overview.top_gaps ?? []} />
        </CardContent>
      </Card>

      {/* Supply that assumes too much. */}
      <Card className="mt-4">
        <CardHeader>
          <CardTitle>Words we use without explaining</CardTitle>
        </CardHeader>
        <CardContent>
          <p className="mb-3 max-w-3xl text-sm text-muted-foreground">
            Court vocabulary used on at least three indexed pages, with no
            glossary entry and no page named after it. These are candidates to
            review, not confirmed gaps — a page can explain a term without
            putting it in the title.
          </p>
          {terms.length ? (
            <ul className="divide-y divide-border">
              {terms.map((row) => (
                <li key={row.term} className="py-2">
                  <div className="flex items-baseline justify-between gap-3">
                    <span className="text-sm font-medium">{row.term}</span>
                    <span className="text-xs text-muted-foreground">
                      {row.pages_mentioning} pages
                    </span>
                  </div>
                  <SamplePages pages={row.sample_pages} />
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-muted-foreground">
              Every watchlist term is explained somewhere in the corpus.
            </p>
          )}
          {hiddenTerms > 0 ? (
            <p className="mt-3 text-xs text-muted-foreground">
              {hiddenTerms} more below the top ten. Use “Check a word” for any
              term not listed.
            </p>
          ) : null}
        </CardContent>
      </Card>

      {health ? (
        <div className="mt-4 grid gap-4 lg:grid-cols-2">
          <Card>
            <CardHeader>
              <CardTitle>Pages by court</CardTitle>
            </CardHeader>
            <CardContent>
              <ul className="space-y-2">
                {health.by_court.map((row) => (
                  <li key={row.value} className="text-sm">
                    <div className="flex items-baseline justify-between">
                      <span>{row.value}</span>
                      <span className="text-muted-foreground">{row.pages}</span>
                    </div>
                    <div
                      className="mt-1 h-1.5 rounded-full bg-primary/70"
                      style={{
                        width: `${Math.max(
                          2,
                          (row.pages / health.by_court[0].pages) * 100,
                        )}%`,
                      }}
                      aria-hidden="true"
                    />
                  </li>
                ))}
              </ul>
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>Pages that no longer exist</CardTitle>
            </CardHeader>
            <CardContent>
              <p className="mb-3 text-sm text-muted-foreground">
                Found during the crawl. Most of these return HTTP 200 with a "no
                longer available" body, so they look healthy to anything
                checking status codes.
              </p>
              {health.broken_links.length ? (
                <ul className="space-y-2">
                  {health.broken_links.map((row) => (
                    <li key={row.url} className="text-xs break-all">
                      <a
                        className="text-primary underline underline-offset-2"
                        href={row.url}
                        target="_blank"
                        rel="noreferrer"
                      >
                        {row.url}
                      </a>
                      {row.reason ? (
                        <span className="text-muted-foreground"> — {row.reason}</span>
                      ) : null}
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="text-sm text-muted-foreground">
                  No dead pages in this crawl.
                </p>
              )}
            </CardContent>
          </Card>
        </div>
      ) : null}

      <p className="mt-8 text-xs text-muted-foreground">
        Corpus: {overview.corpus.chunks} passages,{" "}
        {overview.corpus.uncitable_chunks} without a citation,{" "}
        {overview.corpus.contextual_prefix_pct}% carrying their page context.
      </p>
    </div>
    </div>
  );
}
