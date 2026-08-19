import { useState } from "react";
import { Button } from "@/components/ui/button";
import { PrivacyNoticeLink } from "@/components/PrivacyNotice";
import { useLocale } from "@/hooks/useLocale";
import type { AskStatus } from "@/types";

// Mirrors guardrails/config.py::MAX_QUERY_CHARS (2000). Duplicated as a plain
// number rather than imported — the two are different languages — but kept
// in one place in this file so a backend change is one grep away from a fix
// here, not a silent mismatch a user discovers via a 422.
//
// Raised from 500 after that limit was measured rejecting 2 of 13 real intake
// questions outright; see guardrails/config.py and NOTES.md for why the cap
// was an access-to-justice problem rather than a safety control.
const MAX_QUERY_CHARS = 2000;

interface ComposerProps {
  onSubmit: (question: string) => void;
  status: AskStatus;
}

export function Composer({ onSubmit, status }: ComposerProps) {
  const { t } = useLocale();
  const [value, setValue] = useState("");
  const remaining = MAX_QUERY_CHARS - value.length;
  const overLimit = remaining < 0;
  const isBusy = status === "busy";

  function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    const trimmed = value.trim();
    if (!trimmed || overLimit || isBusy) return;
    onSubmit(trimmed);
    setValue("");
  }

  return (
    <form onSubmit={handleSubmit} className="flex flex-col gap-2">
      <label htmlFor="composer-input" className="text-sm font-medium">
        {t("composer.label")}
      </label>
      <textarea
        id="composer-input"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        rows={3}
        autoComplete="off"
        placeholder={t("composer.placeholder")}
        className="w-full rounded-md border border-input bg-background p-3 text-base
                   focus-visible:outline-none"
        style={{ fontSize: "16px" }} // keeps iOS Safari from zooming on focus
      />
      <div className="flex items-center justify-between gap-3">
        <div className="flex flex-col gap-0.5">
          <span
            className={`text-sm ${overLimit ? "text-[var(--destructive)]" : "text-muted-foreground"}`}
          >
            {t("composer.charsLeft", { n: remaining })}
          </span>
          {/* F2 requirement 4.6: the link lives inside the query-entry
              container, not in a page footer. It belongs next to the box where
              someone is about to type the thing it warns them about — a notice
              they have to go looking for is one they read after the fact. */}
          <PrivacyNoticeLink />
        </div>
        <Button
          type="submit"
          disabled={!value.trim() || overLimit || isBusy}
          className="touch-target"
        >
          {isBusy ? t("composer.asking") : t("composer.ask")}
        </Button>
      </div>
    </form>
  );
}
