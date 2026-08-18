import { AnswerCard } from "@/components/AnswerCard";
import { useLocale } from "@/hooks/useLocale";
import type { AskStatus, Turn } from "@/types";

// Announcement design (stage 5), and why it deviates from the brief's literal
// wording in one place.
//
// The brief asks for the message region to carry `aria-live="polite"` with
// `aria-atomic="true"`. Applied to *this container* that would be actively
// harmful: aria-atomic="true" tells assistive tech "when anything inside
// changes, re-present the entire element", so every new answer would
// re-announce the whole conversation from the top. By the fifth question a
// screen-reader user would sit through all five turns again to hear the
// newest one. So:
//
//   * the log container is explicitly aria-atomic="false" — role="log"
//     already implies it, but it is spelled out because it is a decision, not
//     an omission. New turns are announced as they are appended; nothing else
//     is re-read.
//   * each *turn* carries aria-atomic="true", which is where the brief's
//     intent belongs and is safe: a newly appended turn is entirely new
//     content, so presenting it as one unit is exactly right and cannot
//     re-read history.
//   * aria-busy="true" on the log while a request is in flight, so partial
//     DOM updates are not announced mid-change.
//
// The busy notice is a separate role="status" region rather than a child of
// the log. It is transient state, not a conversation entry: putting it in the
// log would append "Looking through..." into the transcript a screen reader
// walks back through. role="status" is implicitly polite + atomic, which is
// correct for a short complete phrase. Before this existed the busy text was
// aria-hidden="true" and aria-busy was the only signal — meaning a
// screen-reader user got no announcement at all that their question was being
// worked on, and simply sat in silence.
//
// Nothing here moves focus. Announcements must not steal it: focus stays in
// the composer so a user can keep typing or immediately ask a follow-up.
//
// Note on `turn.question`: never passed through `t()`. It's what the user
// literally typed, not interface chrome — translating or altering it would
// misquote them back to themselves.
export function MessageList({ history, status }: MessageListProps) {
  const { t } = useLocale();
  const isBusy = status === "busy";

  return (
    <>
      {history.length === 0 ? (
        <p className="text-sm text-muted-foreground">{t("messages.empty")}</p>
      ) : (
        <div
          role="log"
          aria-live="polite"
          aria-atomic="false"
          aria-busy={isBusy}
          className="flex flex-col gap-4"
        >
          {history.map((turn) => (
            <div
              key={turn.id}
              aria-atomic="true"
              className="flex flex-col gap-2"
            >
              <p className="text-sm font-medium text-muted-foreground">
                {t("messages.youAsked")} {turn.question}
              </p>
              {turn.answer && (
                <AnswerCard response={turn.answer} headingId={`answer-${turn.id}`} />
              )}
              {turn.error && (
                <p className="text-sm text-[var(--destructive)]">{turn.error}</p>
              )}
            </div>
          ))}
        </div>
      )}

      {/* Transient status, announced as a complete phrase and kept out of the
          conversation transcript. Rendered as an always-present region whose
          *contents* change, rather than a region that mounts and unmounts:
          some screen readers miss announcements from a live region added to
          the DOM in the same tick as its text. */}
      <div role="status" className="mt-4 min-h-6">
        {isBusy && (
          <p className="text-sm text-muted-foreground">{t("messages.busy")}</p>
        )}
      </div>
    </>
  );
}

interface MessageListProps {
  history: Turn[];
  status: AskStatus;
}
