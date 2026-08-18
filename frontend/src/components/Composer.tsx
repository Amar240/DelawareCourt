import { useState } from "react";
import { Button } from "@/components/ui/button";
import type { AskStatus } from "@/types";

// Mirrors guardrails/config.py::MAX_QUERY_CHARS (500). Duplicated as a plain
// number rather than imported — the two are different languages — but kept
// in one place in this file so a backend change is one grep away from a fix
// here, not a silent mismatch a user discovers via a 422.
const MAX_QUERY_CHARS = 500;

interface ComposerProps {
  onSubmit: (question: string) => void;
  status: AskStatus;
}

export function Composer({ onSubmit, status }: ComposerProps) {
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
        Ask a question about Delaware Courts self-help topics
      </label>
      <textarea
        id="composer-input"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        rows={3}
        autoComplete="off"
        placeholder='For example: "what does PFA mean" or "how do I file a small claims case"'
        className="w-full rounded-md border border-input bg-background p-3 text-base
                   focus-visible:outline-none"
        style={{ fontSize: "16px" }} // keeps iOS Safari from zooming on focus
      />
      <div className="flex items-center justify-between">
        <span
          className={`text-sm ${overLimit ? "text-[var(--destructive)]" : "text-muted-foreground"}`}
        >
          {remaining} characters left
        </span>
        <Button
          type="submit"
          disabled={!value.trim() || overLimit || isBusy}
          className="touch-target"
        >
          {isBusy ? "Asking…" : "Ask"}
        </Button>
      </div>
    </form>
  );
}
