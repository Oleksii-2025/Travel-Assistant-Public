/** The local preview opens the real screens on made-up data and sends nothing. */
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent, { type UserEvent } from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { previewAllowed } from "./allowed";

const network = vi.fn();
const xhr = vi.fn();
let opened: typeof window.open;

// Noon in Zurich. Only `Date` is replaced, timers stay real: without this, a run that passes
// midnight fills in a date that is yesterday when the search starts.
const NOON = "2026-12-10T11:00:00Z";

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date(NOON) });
  vi.resetModules();
  vi.stubGlobal("fetch", network);
  vi.stubGlobal("XMLHttpRequest", xhr);
  vi.spyOn(window, "open").mockImplementation(() => null);
  document.body.innerHTML = '<div id="root"></div>';
  opened = window.open;
});

afterEach(() => {
  expect(network).not.toHaveBeenCalled();
  expect(xhr).not.toHaveBeenCalled();
  expect(opened).not.toHaveBeenCalled();
  window.open = opened; // the website view puts its own in place
  window.history.replaceState(null, "", "/");
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

async function open(query = ""): Promise<UserEvent> {
  window.history.replaceState(null, "", `/${query}`);
  vi.stubEnv("VITE_LOCAL_PREVIEW", "true");
  await act(async () => void (await import("./main")));
  await waitFor(() => expect(screen.getByRole("button", { name: /^From:/ })).toBeEnabled());
  return userEvent.setup();
}

const badge = () => screen.getByRole("complementary", { name: "Local preview" });
const choose = (user: UserEvent, state: string) =>
  user.selectOptions(within(badge()).getByLabelText("Next search:"), state);

async function fillFlight(user: UserEvent) {
  // A visitor of the website has no home airport that fills the Swiss side.
  if (screen.queryByRole("button", { name: /^From:.*GVA/ }) === null) {
    await user.click(screen.getByRole("button", { name: /^From:/ }));
    await user.click(screen.getByRole("button", { name: /GVA/ }));
  }
  await user.click(screen.getByRole("button", { name: /^To:/ }));
  await user.type(screen.getByRole("searchbox"), "Paris");
  await user.click(await screen.findByRole("button", { name: /^Paris\s*City/ }));
  await user.click(screen.getByRole("button", { name: /^Departure date/ }));
  // Tomorrow is always selectable; its label ends with the year.
  const tomorrow = new Date(Date.now() + 86_400_000);
  const label = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "long", year: "numeric", timeZone: "Europe/Zurich" }).format(tomorrow);
  const nextMonth = screen.queryByRole("button", { name: new RegExp(`\\b${label}`) }) === null;
  if (nextMonth) await user.click(screen.getByRole("button", { name: "Next month" }));
  await user.click(screen.getByRole("button", { name: new RegExp(`\\b${label}`) }));
}

async function fillTrain(user: UserEvent, from: string, to: string) {
  await user.click(screen.getByRole("radio", { name: "Trains" }));
  for (const [field, name] of [["From", from], ["To", to]] as const) {
    await user.click(screen.getByRole("button", { name: new RegExp(`^${field}:`) }));
    await user.type(screen.getByRole("searchbox"), name);
    await user.click(await screen.findByRole("button", { name }));
  }
}

it.each([
  [{ DEV: true, VITE_LOCAL_PREVIEW: "true" }, true],
  [{ DEV: true }, false],
  [{ DEV: true, VITE_LOCAL_PREVIEW: "" }, false],
  [{ DEV: true, VITE_LOCAL_PREVIEW: "1" }, false],
  [{ DEV: true, VITE_LOCAL_PREVIEW: "TRUE" }, false],
  [{ DEV: false, VITE_LOCAL_PREVIEW: "true" }, false],
])("%j: allowed %s", (env, allowed) => {
  expect(previewAllowed(env)).toBe(allowed);
});

it.each([
  [true, undefined],
  [false, "true"],
])("shows no screen of the app with DEV=%s and the flag %s", async (dev, flag) => {
  vi.stubEnv("DEV", dev);
  vi.stubEnv("VITE_LOCAL_PREVIEW", flag);
  await import("./main");
  expect(document.body).toHaveTextContent("The local preview is off.");
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
});

it("shows the flight search with its states, without amounts, and the label", async () => {
  const user = await open();
  expect(badge()).toHaveTextContent("LOCAL PREVIEW · demo data");
  await fillFlight(user);
  await user.click(screen.getByRole("button", { name: "Search flights" }));
  const result = await screen.findByRole("region", { name: "Cached observations" });
  expect(result).not.toHaveTextContent(/CHF\s*\d/);

  await user.click(await screen.findByRole("button", { name: "Continue to purchase on Aviasales" }));
  expect(within(badge()).getByRole("status")).toHaveTextContent("Link not opened: www.aviasales.com");

  await choose(user, "error");
  await user.click(screen.getByRole("button", { name: "Search flights" }));
  expect((await screen.findAllByRole("alert")).length).toBeGreaterThan(0);
}, 30_000);

it("shows the website with the Aviasales link: button, round trip, Business, no settings", async () => {
  const user = await open("?view=website");
  expect(badge()).toHaveTextContent("website, Aviasales link on");
  expect(screen.queryByRole("button", { name: "Settings" })).not.toBeInTheDocument();
  expect(screen.getByRole("radio", { name: "Round trip" })).toBeEnabled();
  await fillFlight(user);
  await user.click(screen.getByRole("button", { name: "Search flights" }));
  await user.click(await screen.findByRole("button", { name: "Continue to purchase on Aviasales" }));
  expect(within(badge()).getByRole("status")).toHaveTextContent("Link not opened: www.aviasales.com");
  await user.click(screen.getByRole("button", { name: /^Passengers/ }));
  await user.click(screen.getByRole("radio", { name: "Business" }));
  await user.click(screen.getByRole("button", { name: "Done" }));
  await user.click(screen.getByRole("button", { name: "Search flights" }));
  await screen.findByRole("button", { name: "Continue to purchase on Aviasales" });
  expect(screen.queryByRole("region", { name: "Cached observations" })).not.toBeInTheDocument();
}, 30_000);

it("shows the website without the link: results, no button, one way in Economy only", async () => {
  const user = await open("?view=website&links=off");
  expect(screen.getByRole("radio", { name: "Round trip" })).toBeDisabled();
  await fillFlight(user);
  await user.click(screen.getByRole("button", { name: "Search flights" }));
  await screen.findByRole("region", { name: "Cached observations" });
  expect(screen.queryByRole("button", { name: /Aviasales/ })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: /^Passengers/ }));
  await user.click(screen.getByRole("radio", { name: "Business" }));
  await user.click(screen.getByRole("button", { name: "Done" }));
  expect(screen.getByText(/Choose Economy to search/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Search flights" })).toBeDisabled();
}, 30_000);

it("shows the settings button to a Telegram user in both modes", async () => {
  const user = await open();
  expect(screen.getByRole("button", { name: "Settings" })).toBeVisible();
  await user.click(screen.getByRole("radio", { name: "Trains" }));
  expect(screen.getByRole("button", { name: "Settings" })).toBeVisible();
});

it.each([3, 5, 10])("shows as many connections as chosen: %i", async (count) => {
  const user = await open();
  await fillTrain(user, "Genève", "Paris CDG");
  await user.click(screen.getByRole("radio", { name: String(count) }));
  await user.click(screen.getByRole("button", { name: "Search connections" }));
  await screen.findAllByText(/DEMO 1/);
  const times = [...document.querySelectorAll(".connection-list > .connection")].map((card) => card.textContent?.slice(0, 13));
  expect(times).toHaveLength(count);
  expect(new Set(times).size).toBe(count);
}, 30_000);

it("refuses a train search whose date became yesterday at midnight", async () => {
  // The clock and the app's own midnight timer move together. 23:59 in Zurich:
  vi.useRealTimers();
  vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout"], now: new Date("2026-12-10T22:59:00Z"), shouldAdvanceTime: true });
  const user = await open();
  await fillTrain(user, "Genève", "Paris CDG");
  const past = "This date is in the past. Please choose another date.";
  expect(screen.queryByText(past)).not.toBeInTheDocument();

  act(() => vi.advanceTimersByTime(60_000)); // the next day
  expect((await screen.findAllByText(past)).length).toBeGreaterThan(0);
  await user.click(screen.getByRole("button", { name: "Search connections" }));
  act(() => vi.advanceTimersByTime(1_000));
  expect(screen.queryAllByText(/DEMO/)).toHaveLength(0);
}, 30_000);

it("shows a train search between any two stations, and its states", async () => {
  const user = await open();
  await fillTrain(user, "Genève", "Paris CDG");
  const search = () => user.click(screen.getByRole("button", { name: "Search connections" }));
  await search();
  const trains = await screen.findAllByText(/DEMO 1/);
  expect(trains.length).toBeGreaterThan(0);
  expect(screen.getAllByText(/Genève → Paris CDG/).length).toBeGreaterThan(0);
  expect(screen.queryByText(/Zürich HB|\bIC 1\b/)).not.toBeInTheDocument();

  await choose(user, "empty");
  await search();
  await waitFor(() => expect(screen.queryByText(/DEMO/)).not.toBeInTheDocument());

  await choose(user, "loading");
  await search();
  await new Promise((resolve) => setTimeout(resolve, 100));
  expect(screen.queryByText(/DEMO/)).not.toBeInTheDocument();
  await choose(user, "results"); // the waiting search is answered now
  expect((await screen.findAllByText(/DEMO 1/)).length).toBeGreaterThan(0);
}, 30_000);
