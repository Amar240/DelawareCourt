import { useState } from "react";
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible";
import { CitationDetail } from "@/components/CitationDetail";
import { useLocale } from "@/hooks/useLocale";
import type { Citation } from "@/types";

// The mobile half of the evidence requirement: sources collapse into an
// expandable "See the source" card under each answer. Closed by default —
// the answer is what the user came for, and an always-open source dump pushes
// it off a 375px screen.
//
// `lg:hidden`: at the two-pane desktop breakpoint (stage 6), EvidencePane.tsx
// takes over showing the most recent answer's sources in the dedicated right
// pane, always open. Rendering this collapsed duplicate alongside it would be
// confusing — two different citation UIs for the same data on screen at once
// — so this component steps aside entirely rather than just visually
// collapsing. EvidencePane renders at the identical breakpoint, so between
// the two exactly one is ever visible.
//
// A live iframe of the source page was considered for the desktop pane and
// deliberately not used: courts.delaware.gov currently sends neither
// `X-Frame-Options` nor a CSP `frame-ancestors` (checked live), so framing is
// technically possible, but an iframe that later navigates internally can add
// entries to the *joint* session history of the top-level page — which
// `window.location.replace()` in QuickExit.tsx only overwrites the *current*
// entry of, not entries an iframe added before it fired. That is a real way
// for quick exit's back-button guarantee to quietly stop holding, for a
// feature whose entire benefit is "the source is one page over" — something
// this card already delivers safely with a link. Not worth the risk to the
// one thing in this app that has to work every time.

interface SourceCardProps {
  citations: Citation[];
}

export function SourceCard({ citations }: SourceCardProps) {
  const { t } = useLocale();
  const [open, setOpen] = useState(false);

  if (citations.length === 0) return null;

  const label = open
    ? t("sourceCard.hideSource")
    : citations.length === 1
      ? t("sourceCard.seeSource")
      : t("sourceCard.seeSourcesN", { n: citations.length });

  return (
    <div className="mt-3 border-t border-border pt-3 lg:hidden">
      <Collapsible open={open} onOpenChange={setOpen}>
        <CollapsibleTrigger
          className="touch-target flex w-full items-center justify-between gap-2
                     rounded-md py-2 text-left text-sm font-medium
                     text-[var(--primary)] underline underline-offset-2"
        >
          {label}
          <span aria-hidden="true">{open ? "▲" : "▼"}</span>
        </CollapsibleTrigger>
        <CollapsibleContent>
          <ul className="mt-2 space-y-3 rounded-md bg-muted/40 p-3">
            {citations.map((citation, i) => (
              <CitationDetail
                key={`${citation.url}-${i}`}
                citation={citation}
              />
            ))}
          </ul>
        </CollapsibleContent>
      </Collapsible>
    </div>
  );
}
