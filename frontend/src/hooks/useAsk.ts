import { useCallback, useEffect, useRef, useState } from "react";
import { postQuery } from "@/lib/api";
import type { AskStatus, Turn } from "@/types";

// Stage 2: answers now come from the real backend via lib/api.ts. The hook's
// shape (history, status, ask) is unchanged from stage 1, which is why nothing
// that renders it had to change.
//
// The rule this hook exists to enforce, unchanged: there is exactly one place
// `status` leaves "busy", and it's the `finally` block. A transport failure, a
// malformed body, or an abort all reach it the same way, so `aria-busy` can
// never get stuck true — which for a screen-reader user would mean the app
// claims to be working forever.
export function useAsk() {
  const [history, setHistory] = useState<Turn[]>([]);
  const [status, setStatus] = useState<AskStatus>("idle");

  // Tracks the in-flight request so it can be cancelled. Two reasons:
  // unmounting mid-request shouldn't setState on a dead component, and a
  // second question submitted before the first resolves should supersede it
  // rather than race it into the history in whatever order they land.
  const inFlight = useRef<AbortController | null>(null);

  useEffect(() => {
    return () => inFlight.current?.abort();
  }, []);

  const ask = useCallback(async (question: string) => {
    const id =
      typeof crypto !== "undefined" && "randomUUID" in crypto
        ? crypto.randomUUID()
        : `${Date.now()}-${Math.random()}`;

    inFlight.current?.abort();
    const controller = new AbortController();
    inFlight.current = controller;

    setStatus("busy");
    try {
      const answer = await postQuery(question, controller.signal);
      setHistory((h) => [...h, { id, question, answer, error: null }]);
    } catch (err) {
      // postQuery only throws for a deliberate abort — every other failure
      // comes back as a `service_unavailable` response. A superseded or
      // unmounted request should leave no trace in the conversation.
      if (err instanceof DOMException && err.name === "AbortError") return;
      setHistory((h) => [
        ...h,
        {
          id,
          question,
          answer: null,
          error: err instanceof Error ? err.message : "Something went wrong.",
        },
      ]);
    } finally {
      // The ONLY place status leaves "busy". Guarded so a superseded request
      // can't clear the busy state belonging to the one that replaced it.
      if (inFlight.current === controller) {
        inFlight.current = null;
        setStatus("idle");
      }
    }
  }, []);

  return { history, status, ask };
}
