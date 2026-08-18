import { useLocale } from "@/hooks/useLocale";

// USWDS-leaning gov banner. The "Demo — not an official..." line is not a
// footer disclaimer — the audience is stressed, rushed, and often new to
// court websites, so the tool's boundary (information, not advice; and its
// non-official status) belongs at the top, in the header, not buried.
export function GovBanner() {
  const { locale, setLocale, t } = useLocale();
  const toEs = locale === "en";
  const nextLabel = toEs ? t("banner.switchToSpanish") : t("banner.switchToEnglish");

  return (
    <header className="bg-[var(--primary)] text-[var(--primary-foreground)]">
      <div className="mx-auto flex max-w-5xl flex-col gap-1 px-4 py-3 pr-36 sm:pr-44">
        <h1 className="text-lg font-semibold leading-tight sm:text-xl">
          {t("banner.title")}
        </h1>
        <p className="text-sm opacity-90">{t("banner.subtitle")}</p>
        {/* Interface-chrome-only toggle (stage 8): switches every string this
            app authors, never the backend's own answer text or citation
            titles — see lib/i18n.ts for why that split is deliberate, not a
            gap. A labelled text button, matching the rest of this app's
            "labelled button, not icon" rule (QuickExit.tsx put that rule in
            writing first; a globe icon here would be exactly the kind of
            control that rule exists to rule out). */}
        <button
          type="button"
          onClick={() => setLocale(toEs ? "es" : "en")}
          className="touch-target mt-1 w-fit rounded-md px-2 py-1 text-sm font-medium
                     underline underline-offset-2 hover:bg-white/10"
        >
          {nextLabel}
        </button>
      </div>
    </header>
  );
}
