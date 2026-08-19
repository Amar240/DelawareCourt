import { useEffect, useState } from "react";
import { useLocale } from "@/hooks/useLocale";

// F2 requirement 4. The notice itself is fetched rather than written here, and
// that is the point: every clause is a claim about backend behaviour — how long
// a question is kept, what is never stored, what happens to a domestic-violence
// question. Copy that lives in the frontend can drift from the code it
// describes and nothing catches it, which turns a privacy notice into a promise
// the system stopped keeping.
//
// So `guardrails/config.py` builds it from the same constants the behaviour
// uses, and this component renders whatever it is told.

interface NoticeSection {
  heading: string;
  body: string;
}

interface Notice {
  locale: string;
  title: string;
  retention_hours: number;
  sections: NoticeSection[];
}

export function PrivacyNotice({ onClose }: { onClose: () => void }) {
  const { locale, t } = useLocale();
  const [notice, setNotice] = useState<Notice | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    fetch(`/api/privacy-notice?lang=${encodeURIComponent(locale)}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(String(r.status)))))
      .then((body) => {
        if (!cancelled) setNotice(body as Notice);
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, [locale]);

  // Escape closes it. A modal that traps someone who opened it by accident is
  // a bad thing to put in front of a person already under stress.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/40 p-0 sm:items-center sm:p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={notice?.title ?? t("privacy.link")}
        className="max-h-[85dvh] w-full overflow-y-auto rounded-t-xl bg-background p-5
                   shadow-lg sm:max-w-lg sm:rounded-xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="mb-3 flex items-start justify-between gap-4">
          <h2 className="font-heading text-lg">
            {notice?.title ?? t("privacy.link")}
          </h2>
          <button
            type="button"
            onClick={onClose}
            className="touch-target rounded-md px-2 text-sm text-muted-foreground underline underline-offset-2"
          >
            {t("privacy.close")}
          </button>
        </div>

        {failed ? (
          // Degrading to a link rather than to silence: the notice is a
          // requirement, so "we could not load it" has to still point somewhere.
          <p className="text-sm text-muted-foreground">{t("privacy.unavailable")}</p>
        ) : !notice ? (
          <p className="text-sm text-muted-foreground">{t("privacy.loading")}</p>
        ) : (
          <div className="space-y-4">
            {notice.sections.map((section) => (
              <section key={section.heading}>
                <h3 className="text-sm font-medium">{section.heading}</h3>
                <p className="mt-1 text-sm text-muted-foreground">{section.body}</p>
              </section>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

/** The link itself. Requirement 4.6 puts it inside the query-entry container,
 * not in a footer — next to the box where someone is about to type the thing
 * the notice is warning them about. */
export function PrivacyNoticeLink() {
  const { t } = useLocale();
  const [open, setOpen] = useState(false);

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="touch-target text-xs text-muted-foreground underline underline-offset-2"
      >
        {t("privacy.link")}
      </button>
      {open ? <PrivacyNotice onClose={() => setOpen(false)} /> : null}
    </>
  );
}
