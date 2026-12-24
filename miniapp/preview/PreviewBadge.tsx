/** The label of the local preview, and the choice of what the next searches answer. */
import { useEffect, useState, type CSSProperties } from "react";

import { SCENARIOS, type Scenario } from "./mockApi";

const TEXT: Record<Scenario, string> = {
  results: "Results",
  loading: "Loading",
  empty: "No results",
  error: "Error",
};
const BOX: CSSProperties = {
  position: "fixed",
  left: 8,
  bottom: 8,
  zIndex: 9999,
  maxWidth: 260,
  padding: "4px 10px",
  borderRadius: 8,
  background: "#ffe08a",
  color: "#222",
  font: "12px/1.5 system-ui, sans-serif",
  boxShadow: "0 1px 4px rgb(0 0 0 / 30%)",
};

interface PreviewBadgeProps {
  /** Whose view this is, and whether the Aviasales link is on. */
  view: string;
  onScenario: (scenario: Scenario) => void;
  /** Calls back when the app asks to open an external link; returns the unsubscribe. */
  onLink: (listener: (url: string) => void) => () => void;
}

export function PreviewBadge({ view, onScenario, onLink }: PreviewBadgeProps) {
  const [scenario, setScenario] = useState<Scenario>("results");
  const [host, setHost] = useState<string | null>(null);
  useEffect(
    () => onLink((url) => setHost(new URL(new URL(url).searchParams.get("u") ?? url).host)),
    [onLink],
  );
  return (
    <aside aria-label="Local preview" style={BOX}>
      <details>
        <summary style={{ cursor: "pointer" }}>
          <strong>LOCAL PREVIEW</strong> · demo data · {view}
        </summary>
        <p style={{ margin: "4px 0" }}>Made-up data: no real timetable, flight or offer. No network.</p>
        <label>
          Next search:{" "}
          <select
            value={scenario}
            onChange={(event) => {
              const next = event.target.value as Scenario;
              setScenario(next);
              onScenario(next);
            }}
          >
            {SCENARIOS.map((name) => (
              <option key={name} value={name}>
                {TEXT[name]}
              </option>
            ))}
          </select>
        </label>
      </details>
      <div role="status">{host === null ? null : `Link not opened: ${host}`}</div>
    </aside>
  );
}
