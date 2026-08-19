import { useEffect, useRef } from "react";
import { GovBanner } from "@/components/GovBanner";
import { SkipLink } from "@/components/SkipLink";
import { QuickExit } from "@/components/QuickExit";
import { Composer } from "@/components/Composer";
import { MessageList } from "@/components/MessageList";
import { EvidencePane } from "@/components/EvidencePane";
import { Dashboard } from "@/components/Dashboard";
import { useAsk } from "@/hooks/useAsk";
import { useHashRoute } from "@/hooks/useHashRoute";
import { LocaleProvider } from "@/hooks/useLocale";

function AppContent() {
  const { history, status, ask } = useAsk();
  const scrollRef = useRef<HTMLElement>(null);

  // Auto-scroll to the newest content whenever the conversation changes — a
  // new question, its arriving answer, or the busy indicator. `history` is
  // already oldest-first, so the newest turn is the last DOM child; keeping
  // scrollTop pinned to scrollHeight is what puts it right above the
  // composer instead of making the user scroll down to find it.
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
  }, [history, status]);

  return (
    // h-dvh (dynamic viewport height), not h-screen/100vh: on mobile, dvh
    // tracks the *visual* viewport, which shrinks when the on-screen
    // keyboard opens. Because the composer is a flex child pinned to the
    // bottom of this container rather than position:fixed against the
    // layout viewport, it shrinks and stays above the keyboard instead of
    // risking being hidden behind it — the classic failure mode of a fixed
    // footer on mobile Safari/Chrome. overflow-hidden on this root is what
    // keeps the *page* from ever scrolling; only the message pane below does.
    <div className="flex h-dvh flex-col overflow-hidden">
      <SkipLink />
      <QuickExit />
      <GovBanner />

      {/* Stage 6: below lg, this is just the conversation column at full
          width — identical to stages 1-5. At lg+ it splits into two panes
          side by side: conversation ~40%, evidence ~60%, matching the spec's
          ratio. Both panes scroll independently (each owns its own
          overflow-y-auto), and only THIS row is allowed to grow/shrink —
          the banner above and composer below (nested inside the left column)
          stay put regardless of which pane the user is scrolled through. */}
      <div className="flex flex-1 flex-col overflow-hidden lg:flex-row">
        {/* Left column: conversation + its own composer, full width on
            mobile, 40% and bordered on the right at lg+. */}
        <div className="flex flex-1 flex-col overflow-hidden lg:w-[40%] lg:flex-none lg:border-r lg:border-border">
          <main
            ref={scrollRef}
            id="main"
            className="flex-1 overflow-y-auto px-4 py-6"
          >
            <div className="mx-auto max-w-2xl lg:mx-0 lg:max-w-none">
              <MessageList history={history} status={status} />
            </div>
          </main>

          {/* Composer bar: last flex child of the LEFT column, so it renders
              at the bottom of the conversation pane specifically — never
              above it, never scrolled away with it, and never claiming any
              of the evidence pane's width at lg+. safe-area-inset-bottom
              keeps it clear of the home indicator on notched phones. */}
          <div
            className="shrink-0 border-t border-border bg-background px-4 py-3"
            style={{ paddingBottom: "max(0.75rem, env(safe-area-inset-bottom))" }}
          >
            <div className="mx-auto max-w-2xl lg:mx-0 lg:max-w-none">
              <Composer onSubmit={ask} status={status} />
            </div>
          </div>
        </div>

        {/* Right column: evidence pane. Hidden below lg — SourceCard.tsx's
            per-answer collapsible card covers the same need on mobile, and
            the two are mutually exclusive at the exact same breakpoint. */}
        <div className="hidden lg:block lg:w-[60%]">
          <EvidencePane history={history} />
        </div>
      </div>
    </div>
  );
}

// LocaleProvider wraps everything (stage 8) so any component can read the
// current language via useLocale() without prop-drilling a locale value
// through App -> MessageList -> AnswerCard -> WhyStrip/SourceCard/etc. Kept
// as a thin wrapper rather than folded into AppContent so the provider
// boundary is visible at the top level, not buried.
function App() {
  const route = useHashRoute();

  // One route, and it is deliberately not linked from the assistant. The
  // dashboard is for the Administrative Office of the Courts, not for a
  // self-represented litigant in the middle of asking about a PFA — putting
  // "Content health" in their navigation would be clutter at best and a
  // wrong turn at worst. It is reachable at #/dashboard, and gated by
  // DASHBOARD_TOKEN when one is configured.
  //
  // Not wrapped in LocaleProvider: the assistant is bilingual because its
  // users are, while this screen has one operator audience and translating
  // "contextual prefix coverage" would be work with no reader.
  if (route.startsWith("/dashboard")) {
    return <Dashboard />;
  }

  return (
    <LocaleProvider>
      <AppContent />
    </LocaleProvider>
  );
}

export default App;
