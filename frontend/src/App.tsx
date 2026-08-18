import { useEffect, useRef } from "react";
import { GovBanner } from "@/components/GovBanner";
import { SkipLink } from "@/components/SkipLink";
import { QuickExit } from "@/components/QuickExit";
import { Composer } from "@/components/Composer";
import { MessageList } from "@/components/MessageList";
import { useAsk } from "@/hooks/useAsk";

function App() {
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

      {/* The only scrolling element. flex-1 takes all height left over
          after the banner and composer bars claim theirs. */}
      <main
        ref={scrollRef}
        id="main"
        className="flex-1 overflow-y-auto px-4 py-6"
      >
        <div className="mx-auto max-w-2xl">
          <MessageList history={history} status={status} />
        </div>
      </main>

      {/* Composer bar: last flex child, so it renders at the bottom of the
          viewport-height column — never above the conversation, never
          scrolled away with it. safe-area-inset-bottom keeps it clear of
          the home indicator on notched phones. */}
      <div
        className="shrink-0 border-t border-border bg-background px-4 py-3"
        style={{ paddingBottom: "max(0.75rem, env(safe-area-inset-bottom))" }}
      >
        <div className="mx-auto max-w-2xl">
          <Composer onSubmit={ask} status={status} />
        </div>
      </div>
    </div>
  );
}

export default App;
