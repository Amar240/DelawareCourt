import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible";
import { useHealth } from "@/hooks/useHealth";
import { useLocale } from "@/hooks/useLocale";
import { guardrailClassification, scoreLine } from "@/lib/pipeline";
import type { QueryResponse } from "@/types";

// Stage 7: an off-by-default panel for evaluators, not end users — the
// audience this whole app is otherwise built for (rushed, stressed, reading
// at a 6th-8th grade level) has no use for a retrieval score or a mode
// string. Closed by default and visually distinct (monospaced, muted block)
// so it reads as instrumentation, not as part of the answer.
//
// Every line here is real, traceable data — nothing invented to fill out the
// spec's four bullets. Two honest departures from the spec's literal wording,
// both because the data plainly doesn't exist yet at the API layer:
//
//   "Cited passage IDs" -> "Cited page(s)". `ingest.lookup.answer()` builds
//   each citation from `{url, title, court}` only (see `ingest/lookup.py`,
//   `_citation()`) — the corpus chunk's own `chunk_id` never leaves that
//   function, so there is no passage-level id anywhere in the wire response
//   to show. The citation URL is the closest thing that's actually real,
//   so that's what's shown, honestly labeled rather than dressed up as the
//   internal id it isn't. (`ingest/` is out of scope for this build to
//   modify, or this would be the fix.)
//
//   "Grounded in N of 305 indexed pages" -> the 305 comes from a live
//   `/health` call (`pages_indexed`), not a hardcoded number that goes stale
//   the moment the corpus is re-ingested. N is the count of *distinct*
//   cited page URLs in *this* answer, computed from the response actually
//   returned, not assumed.
export function BehindTheScenes({ response }: { response: QueryResponse }) {
  const { t } = useLocale();
  const health = useHealth();
  const distinctPages = new Set(response.citations.map((c) => c.url)).size;

  return (
    <div className="mt-3 border-t border-border pt-3">
      <Collapsible>
        <CollapsibleTrigger
          className="touch-target flex w-full items-center justify-between gap-2
                     rounded-md py-2 text-left text-xs font-medium
                     text-muted-foreground underline underline-offset-2"
        >
          <span>{t("behindTheScenes.trigger")}</span>
          <span aria-hidden="true">▾</span>
        </CollapsibleTrigger>
        <CollapsibleContent>
          <dl className="mt-2 space-y-2 rounded-md bg-muted/40 p-3 font-mono text-[11px] leading-relaxed">
            <div>
              <dt className="text-muted-foreground">retrieval score</dt>
              <dd>{scoreLine(response)}</dd>
            </div>
            <div>
              <dt className="text-muted-foreground">guardrail classification</dt>
              <dd>{guardrailClassification(response)}</dd>
            </div>
            <div>
              <dt className="text-muted-foreground">
                cited page(s) — chunk-level IDs aren't exposed by the API
              </dt>
              <dd className="whitespace-pre-line break-all">
                {response.citations.length === 0
                  ? "none"
                  : response.citations.map((c) => c.url).join("\n")}
              </dd>
            </div>
            <div>
              <dt className="text-muted-foreground">grounded in</dt>
              <dd>
                {distinctPages} of{" "}
                {health?.pages_indexed ?? "…"} indexed pages
              </dd>
            </div>
            {response.warnings.length > 0 && (
              <div>
                <dt className="text-muted-foreground">warnings</dt>
                <dd>{response.warnings.join("; ")}</dd>
              </div>
            )}
          </dl>
        </CollapsibleContent>
      </Collapsible>
    </div>
  );
}
