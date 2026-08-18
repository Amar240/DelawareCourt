import { confidenceBand } from "@/lib/confidence";
import { modeBadgeLabel } from "@/lib/i18n";
import { useLocale } from "@/hooks/useLocale";
import type { QueryResponse } from "@/types";

// The "Why this answer" strip: one compact line under every response that
// says what kind of answer this is, how sure the system is, and where it
// came from — the reader's-digest version of the evidence card above it.
//
//   From court pages · Confidence: High · Source: Arraignment in the CCP ↗
//
// Per-mode content:
//   definition  — no numeric confidence exists (an exact glossary hit is
//                 deterministic, not scored), so the middle segment says
//                 "Exact glossary match" rather than faking a band.
//   retrieval   — the qualitative band from lib/confidence.ts. Never the
//                 raw number; that lives in "Behind the scenes" (stage 7).
//   refusal / abstain / system notices — no strip at all. There is no
//                 retrieval behind those responses, so a "why" strip would
//                 have nothing true to say; the badge and body copy already
//                 carry the why.
//
// The source segment names the first citation only. Multi-citation answers
// (rare — a multi-court glossary term) list every source in the SourceCard;
// the strip is a summary, not a second list.
export function WhyStrip({ response }: { response: QueryResponse }) {
  const { locale, t } = useLocale();
  const isDefinition = response.mode === "definition";
  const band = confidenceBand(response.confidence);
  const source = response.citations[0] ?? null;

  // `guidance` shows a strip for the same reason retrieval does: it carries a
  // real, scored citation worth summarizing. `small_talk` never does — no
  // retrieval happened, so there is nothing true for a strip to say.
  if (!isDefinition && response.mode !== "retrieval" && response.mode !== "guidance") {
    return null;
  }

  return (
    <p className="mt-3 flex flex-wrap items-center gap-x-2 gap-y-1 border-t border-border pt-2 text-xs text-muted-foreground">
      <span className="font-medium">{modeBadgeLabel(response.mode, locale)}</span>

      {isDefinition ? (
        <>
          <span aria-hidden="true">·</span>
          <span>{t("whyStrip.exactGlossaryMatch")}</span>
        </>
      ) : band ? (
        <>
          <span aria-hidden="true">·</span>
          <span>
            {t("whyStrip.confidence")}{" "}
            {band === "high" ? t("whyStrip.confidenceHigh") : t("whyStrip.confidenceMedium")}
          </span>
        </>
      ) : null}

      {source ? (
        <>
          <span aria-hidden="true">·</span>
          <span className="inline-flex items-center gap-1">
            {t("whyStrip.source")}{" "}
            <a
              href={source.url}
              target="_blank"
              rel="noopener noreferrer"
              className="touch-target inline-flex items-center gap-1 text-[var(--primary)] underline underline-offset-2"
            >
              {source.title}
              <span aria-hidden="true">↗</span>
            </a>
          </span>
        </>
      ) : null}
    </p>
  );
}
