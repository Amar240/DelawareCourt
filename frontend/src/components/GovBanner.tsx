// USWDS-leaning gov banner. The "Demo — not an official..." line is not a
// footer disclaimer — the audience is stressed, rushed, and often new to
// court websites, so the tool's boundary (information, not advice; and its
// non-official status) belongs at the top, in the header, not buried.
export function GovBanner() {
  return (
    <header className="bg-[var(--primary)] text-[var(--primary-foreground)]">
      <div className="mx-auto flex max-w-5xl flex-col gap-1 px-4 py-3 pr-36 sm:pr-44">
        <h1 className="text-lg font-semibold leading-tight sm:text-xl">
          Delaware Courts Self-Help Assistant
        </h1>
        <p className="text-sm opacity-90">
          Demo — not an official Delaware Courts service.
        </p>
      </div>
    </header>
  );
}
