import { CitationDetail } from "@/components/CitationDetail";
import { useLocale } from "@/hooks/useLocale";
import type { Turn } from "@/types";

// Desktop right pane (~60% width), stage 6. Mirrors the citations of the most
// recently *answered* turn that actually carries any — a refusal or abstain
// carries none, and jumping the pane to empty every time someone asks a
// follow-up that happens to be out of scope would blank out sources still
// worth reading. Always-open (unlike SourceCard's collapsed mobile version):
// at 60% of a desktop viewport there is no scarce-space reason to hide it,
// and the whole point of a dedicated pane is not making the user click to see
// what it's for.
//
// Deliberately NOT an iframe of the live court page — see the note in
// SourceCard.tsx for why: it would risk the quick-exit back-button guarantee
// for a feature this pane already delivers safely via a link.
function latestCitedTurn(history: Turn[]): Turn | null {
  for (let i = history.length - 1; i >= 0; i--) {
    if (history[i].answer && history[i].answer!.citations.length > 0) {
      return history[i];
    }
  }
  return null;
}

export function EvidencePane({ history }: { history: Turn[] }) {
  const { t } = useLocale();
  const turn = latestCitedTurn(history);

  return (
    <aside
      aria-label={t("evidencePane.ariaLabel")}
      className="flex h-full flex-col overflow-y-auto bg-muted/20 px-6 py-6"
    >
      {!turn ? (
        <p className="text-sm text-muted-foreground">{t("evidencePane.empty")}</p>
      ) : (
        <>
          <p className="mb-1 text-xs font-medium uppercase tracking-wide text-muted-foreground">
            {t("evidencePane.sourcesFor")}
          </p>
          {/* The question itself is never translated — see MessageList.tsx's
              note on the same point: it's what the user literally typed. */}
          <p className="mb-4 border-b border-border pb-4 text-sm font-medium">
            "{turn.question}"
          </p>
          <ul className="space-y-3 rounded-md bg-background p-4 shadow-sm">
            {turn.answer!.citations.map((citation, i) => (
              <CitationDetail key={`${citation.url}-${i}`} citation={citation} />
            ))}
          </ul>
        </>
      )}
    </aside>
  );
}
