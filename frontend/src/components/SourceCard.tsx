import { useState } from "react";
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible";
import { courtLabel } from "@/lib/courts";
import type { Citation } from "@/types";

// The mobile half of the evidence requirement: sources collapse into an
// expandable "See the source" card under each answer. Closed by default —
// the answer is what the user came for, and an always-open source dump pushes
// it off a 375px screen.
//
// The desktop two-pane evidence pane (stage 6) renders the *same* citation
// data at ~60% width, where an iframe of the court page becomes worth showing.
// Verified for stage 6 with `curl -I`: courts.delaware.gov currently sends
// neither `X-Frame-Options` nor a CSP `frame-ancestors`, so framing is
// permitted today — but it stays a progressive enhancement over this card,
// never a replacement for it. Headers can change, and a page that silently
// fails to frame must still leave the citation readable.
//
// Note for whoever builds that pane: per the invariants documented in
// QuickExit.tsx, the iframe must be *key-remounted* rather than have its `src`
// mutated on a live element. Mutating `src` pushes real top-level history
// entries, which is exactly what `window.location.replace()` cannot reach —
// it would quietly break the quick-exit guarantee.

interface SourceCardProps {
  citations: Citation[];
}

function CitationDetail({ citation }: { citation: Citation }) {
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
          Section: {citation.heading}
        </p>
      ) : null}
      <a
        href={citation.url}
        target="_blank"
        rel="noopener noreferrer"
        className="touch-target mt-1 inline-flex items-center gap-1 text-sm
                   text-[var(--primary)] underline underline-offset-2"
      >
        View full page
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

export function SourceCard({ citations }: SourceCardProps) {
  const [open, setOpen] = useState(false);

  if (citations.length === 0) return null;

  const label = open
    ? "Hide the source"
    : citations.length === 1
      ? "See the source"
      : `See the ${citations.length} sources`;

  return (
    <div className="mt-3 border-t border-border pt-3">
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
