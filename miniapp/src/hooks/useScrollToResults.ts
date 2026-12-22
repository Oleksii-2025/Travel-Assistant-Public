import { useEffect, useRef, type RefObject } from "react";

/**
 * Brings the results into view once a search has succeeded: they appear under the form,
 * often below the edge of the screen. Give the returned ref to the results area.
 *
 * It scrolls only on the change from "loading" to a success ("done", "ready") seen while
 * the screen is open: never on an error, on a language change, or when kept results are
 * shown again after a visit to another tab. With `paused` (a picker or sheet is open) that
 * success is skipped, not scrolled to later. Smooth, or at once when the system asks for
 * reduced motion. The space above the heading is `scroll-margin-top` in styles.css.
 */
export function useScrollToResults(status: string, paused: boolean): RefObject<HTMLDivElement | null> {
  const area = useRef<HTMLDivElement>(null);
  const previous = useRef(status);
  useEffect(() => {
    const found = previous.current === "loading" && (status === "done" || status === "ready");
    previous.current = status;
    if (!found || paused) return;
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
    area.current?.scrollIntoView?.({ behavior: reduced ? "auto" : "smooth", block: "start" });
  }, [status, paused]);
  return area;
}
