import { useLocale } from "@/hooks/useLocale";
import { isSpanishSource } from "@/lib/i18n";
import { courtLabel } from "@/lib/courts";
import type { Citation } from "@/types";

// Shared between SourceCard (mobile — collapsed per-answer) and EvidencePane
// (desktop — always-open in the right pane). One rendering of a citation, so
// the two never drift into showing different fields for the same data.
export function CitationDetail({ citation }: { citation: Citation }) {
  const { locale, t } = useLocale();
  // The brief's own requirement: "state plainly when the underlying source
  // page is English and link it" — never present an untranslated English
  // source as if it were Spanish. Shown only in Spanish mode; in English mode
  // every source is trivially "in English" and the note would be noise.
  const showEnglishSourceNote = locale === "es" && !isSpanishSource(citation.url);

  return (
    <li className="border-t border-border pt-3 first:border-t-0 first:pt-0">
      <p className="font-medium">{citation.title}</p>
      <p className="text-sm text-muted-foreground">
        {courtLabel(citation.court)}
      </p>
      {/* `heading` is optional in the wire contract and absent for every
          glossary-mode citation (a GlossaryEntry carries none). Rendered only
          when present — an empty "Section:" line would imply the corpus lost
          something it never had. */}
      {citation.heading ? (
        <p className="text-sm text-muted-foreground">
          {t("citation.section")} {citation.heading}
        </p>
      ) : null}
      {showEnglishSourceNote && (
        <p className="mt-1 text-sm italic text-muted-foreground">
          {t("citation.englishSourceNote")}
        </p>
      )}
      <a
        href={citation.url}
        target="_blank"
        rel="noopener noreferrer"
        className="touch-target mt-1 inline-flex items-center gap-1 text-sm
                   text-[var(--primary)] underline underline-offset-2"
      >
        {t("citation.viewFullPage")}
        <span aria-hidden="true">↗</span>
      </a>
      {/* The URL in full, so a user can see they're being sent to the courts'
          own site before they tap. Trust is the whole point of the evidence
          card; a bare "View full page" link asks them to take it on faith. */}
      <p className="mt-1 text-xs break-all text-muted-foreground">
        {citation.url}
      </p>
    </li>
  );
}
