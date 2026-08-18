import { useEffect, useState } from "react";
import { getHealthCached } from "@/lib/health";
import type { HealthResponse } from "@/types";

/** The cached `/health` response, or `null` while loading / on failure. */
export function useHealth(): HealthResponse | null {
  const [health, setHealth] = useState<HealthResponse | null>(null);

  useEffect(() => {
    let cancelled = false;
    getHealthCached().then((result) => {
      if (!cancelled) setHealth(result);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  return health;
}
