import { useEffect, useRef } from "react";
import { useLocale } from "@/hooks/useLocale";

// SAFETY CRITICAL. The bare button + replace() behavior landed in stage 1
// deliberately, since it's the highest-stakes element in this app and needed
// to exist before there was anything else to be mid-conversation in when
// someone needs it. This file completes the stage-4 scope: the Shift x3
// keyboard shortcut, the shortcut hint on the button, and the honesty note.
//
// Three architectural rules this component depends on holding everywhere
// else in the app, permanently:
//   1. No router / no history.pushState. `replace()` only overwrites the
//      CURRENT history entry. A second entry pushed anywhere else (a route,
//      a `?lang=` param) gives Back a second app entry to land on.
//   2. No localStorage/sessionStorage for anything conversation- or
//      language-related. Persisted state survives the exit.
//   3. The evidence-pane iframe must never have its `src` mutated on a
//      mounted element — only key-remounted — or browsing multiple sources
//      pushes extra *top-level* history entries `replace()` doesn't reach.
//      (Verified explicitly in the stage-4/5 checklist, not assumed.)
const EXIT_URL = "https://weather.com";

// A resource on internet/device safety, for the "does not erase your
// history" honesty note. Not the exit destination — visited deliberately by
// someone who has time to read it, not part of the panic action itself.
// Checked live before shipping (curl -I, 200): a fabricated or dead safety
// link in a tool that sits in front of people who may be in domestic-violence
// situations is a real harm, the same standard guardrails/config.py holds its
// own escalation links to.
const SAFE_BROWSING_URL = "https://www.thehotline.org/plan-for-safety/internet-safety/";

function exitNow() {
  // No await, no state cleanup, no confirmation — anything before this call
  // is a delay in the moment it matters. `replace`, not `href`/`assign`:
  // it drops the current entry from history instead of adding to it, which
  // is what defeats the back button.
  window.location.replace(EXIT_URL);
}

// Three *distinct* presses, not a held key. Holding Shift while typing a
// capital letter fires one "Shift" keydown (held) followed by the letter's
// own keydown — it does not re-fire "Shift" per letter — so ordinary typing,
// even several capitalized words in a row, cannot trigger this. Reaching
// three requires physically releasing and re-pressing Shift three times,
// which is the deliberate, thoughtless-under-stress gesture the mechanism is
// built around. `event.repeat` is still checked as a second guard against a
// browser that auto-repeats a held modifier.
const SHORTCUT_PRESSES_REQUIRED = 3;
// Window between presses. Long enough for a shaking hand, short enough that
// three ordinary, unrelated taps of Shift minutes apart never accumulate.
const SHORTCUT_WINDOW_MS = 1200;

function useShiftTripleTapExit() {
  const pressCount = useRef(0);
  const lastPressAt = useRef(0);

  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key !== "Shift" || e.repeat) return;

      const now = Date.now();
      pressCount.current =
        now - lastPressAt.current <= SHORTCUT_WINDOW_MS ? pressCount.current + 1 : 1;
      lastPressAt.current = now;

      if (pressCount.current >= SHORTCUT_PRESSES_REQUIRED) {
        // Reset before navigating so a 4th press landing in the same burst
        // (unlikely, but a fast triple-tap can bounce) cannot re-trigger the
        // count and call exitNow() a second time. Harmless either way once a
        // real browser is mid-navigation, but this keeps the trigger exactly
        // one call per qualifying burst rather than relying on that.
        pressCount.current = 0;
        exitNow();
      }
    }

    // window, not a specific element: this has to fire no matter where focus
    // is — mid-question in the composer textarea above all — or it fails the
    // one moment it exists for. Capture phase so nothing upstream (a future
    // modal, a form) can swallow the event first.
    window.addEventListener("keydown", handleKeyDown, { capture: true });
    return () =>
      window.removeEventListener("keydown", handleKeyDown, { capture: true });
  }, []);
}

export function QuickExit() {
  useShiftTripleTapExit();
  const { t } = useLocale();

  return (
    // Single fixed group so the button and the note beneath it stay
    // vertically stacked without hand-computed pixel offsets between them —
    // robust to font-size changes, translation (stage 8), or either line
    // wrapping differently than expected. Capped width keeps both inside the
    // horizontal space GovBanner already reserves (`pr-32 sm:pr-40`), so
    // neither ever overlaps the page title.
    <div className="fixed top-2 right-2 z-50 flex w-32 flex-col items-end gap-1 sm:w-40">
      <button
        type="button"
        onClick={exitNow}
        className="touch-target flex w-full flex-col items-center justify-center rounded-md
                   bg-[var(--destructive)] px-3 py-2 leading-tight text-[var(--destructive-foreground)]
                   shadow-md hover:opacity-90"
      >
        <span className="text-sm font-semibold">{t("quickExit.button")}</span>
        {/* The shortcut, visible on the control itself rather than only in a
            help page nobody in this moment will go looking for. */}
        <span className="text-[11px] font-normal opacity-90">
          {t("quickExit.shortcutHint")}
        </span>
      </button>

      {/* Honesty note (task spec, safety-critical): overpromising safety is
          itself a harm, so this says plainly what quick exit does NOT do.
          Always visible — not a tooltip, not behind a toggle — same
          discoverability standard as the button above it. A solid card
          background (rather than transparent text) keeps it legible whether
          it lands over the blue banner or the white page below it. */}
      <p className="w-full rounded-md border border-border bg-background px-2 py-1.5
                    text-right text-[11px] leading-snug text-muted-foreground shadow-sm">
        {t("quickExit.honestyNote")}{" "}
        <a
          href={SAFE_BROWSING_URL}
          target="_blank"
          rel="noopener noreferrer"
          className="underline underline-offset-2"
        >
          {t("quickExit.honestyLinkText")}
        </a>
        .
      </p>
    </div>
  );
}
