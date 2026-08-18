import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader } from "@/components/ui/card";
import { SourceCard } from "@/components/SourceCard";
import { WhyStrip } from "@/components/WhyStrip";
import { BehindTheScenes } from "@/components/BehindTheScenes";
import { presentationFor, isAnswerMode } from "@/lib/modes";
import { modeBadgeLabel } from "@/lib/i18n";
import { useLocale } from "@/hooks/useLocale";
import { toBlocks, type TextBlock } from "@/lib/text";
import type { QueryResponse } from "@/types";

interface AnswerCardProps {
  response: QueryResponse;
  /** Stable id so an answer's heading can be a focus/aria target later
   * (stage 5) without this component needing to know why. */
  headingId: string;
}

function TableBlock({ block }: { block: Extract<TextBlock, { kind: "table" }> }) {
  // Fee tables are wide; the wrapper scrolls horizontally so the *page*
  // never does. A real <table> (not styled divs) so screen readers get
  // row/column navigation over fee schedules for free.
  return (
    <div className="overflow-x-auto">
      <table className="my-2 w-full border-collapse text-sm">
        {block.header && (
          <thead>
            <tr>
              {block.header.map((cell, i) => (
                <th
                  key={i}
                  scope="col"
                  className="border border-border bg-muted/60 px-2 py-1.5 text-left font-semibold"
                >
                  {cell}
                </th>
              ))}
            </tr>
          </thead>
        )}
        <tbody>
          {block.rows.map((row, r) => (
            <tr key={r}>
              {row.map((cell, c) => (
                <td key={c} className="border border-border px-2 py-1.5 align-top">
                  {cell}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function MultilineText({ text }: { text: string }) {
  return (
    <div className="space-y-1">
      {toBlocks(text).map((block, b) =>
        block.kind === "table" ? (
          <TableBlock key={b} block={block} />
        ) : (
          block.lines.map((line, i) =>
            line.trim() === "" ? (
              <div key={`${b}-${i}`} className="h-2" aria-hidden="true" />
            ) : (
              <p key={`${b}-${i}`} className="leading-relaxed">
                {line}
              </p>
            ),
          )
        ),
      )}
    </div>
  );
}

function EscalationList({ response }: { response: QueryResponse }) {
  const { t } = useLocale();
  if (response.escalation.length === 0) return null;
  return (
    <div className="mt-3 border-t border-border pt-3 text-sm">
      <p className="mb-1 font-medium">{t("escalation.otherPlaces")}</p>
      <ul className="space-y-1">
        {response.escalation.map((link) => (
          <li key={link.url}>
            <a
              href={link.url}
              target="_blank"
              rel="noopener noreferrer"
              className="touch-target inline-flex items-center gap-1 py-1 text-[var(--primary)] underline underline-offset-2"
            >
              {link.name}
              <span aria-hidden="true">↗</span>
            </a>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function AnswerCard({ response, headingId }: AnswerCardProps) {
  const { locale, t } = useLocale();
  // presentationFor() still owns color/border classes only (lib/modes.ts's
  // one job); the display TEXT for a mode is a translation concern and comes
  // from i18n.ts's modeBadgeLabel() instead, so the two never fight over
  // which one is the "real" label for a mode.
  const presentation = presentationFor(response.mode);
  const isAnswer = isAnswerMode(response.mode);
  const badgeText = modeBadgeLabel(response.mode, locale);

  return (
    <Card
      className={`border-l-4 ${presentation.borderClass} ${
        isAnswer ? "" : "bg-(--mode-system-bg)/40"
      }`}
    >
      <CardHeader className="pb-2">
        <Badge className={`${presentation.badgeClass} w-fit border-0`}>
          {badgeText}
        </Badge>
      </CardHeader>
      <CardContent>
        <h3 id={headingId} tabIndex={-1} className="sr-only">
          {t("answerHeading", { label: badgeText })}
        </h3>
        <MultilineText text={response.text} />
        <WhyStrip response={response} />
        <SourceCard citations={response.citations} />
        <EscalationList response={response} />
        <BehindTheScenes response={response} />
        {response.disclaimer && (
          <p className="mt-3 border-t border-border pt-3 text-sm text-muted-foreground">
            {response.disclaimer}
          </p>
        )}
      </CardContent>
    </Card>
  );
}
