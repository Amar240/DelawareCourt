import { useEffect, useState } from "react";

/**
 * The current `location.hash`, minus the leading `#`, kept in sync with the
 * back/forward buttons.
 *
 * Hash routing rather than a router library, and that is a deployment decision
 * rather than a preference. In production the built app is served by FastAPI's
 * `StaticFiles(html=True)` mount, which serves `index.html` for `/` but returns
 * 404 for any other unknown path — so a real path route like `/dashboard` would
 * work when navigated to inside the app and break on refresh or a shared link.
 * Making it work would mean a catch-all route on the backend that swallows
 * every unmatched path, which is a much bigger change to make an operator
 * screen reachable.
 *
 * A hash never reaches the server, so `#/dashboard` survives a refresh, a
 * bookmark, and a copied link with no backend change at all.
 */
export function useHashRoute(): string {
  const [route, setRoute] = useState(() => window.location.hash.replace(/^#/, ""));

  useEffect(() => {
    const onChange = () => setRoute(window.location.hash.replace(/^#/, ""));
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);

  return route;
}
