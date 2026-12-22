import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

it("shows both searches with results, hidden amounts and the made-up data banner", async () => {
  const network = vi.fn();
  vi.stubGlobal("fetch", network);
  document.body.innerHTML = '<div id="root"></div>';
  await import("./main");
  const user = userEvent.setup();

  expect(await screen.findByRole("note")).toHaveTextContent("made-up data");
  await waitFor(() => expect(screen.getByRole("button", { name: /^From:/ })).toBeEnabled());
  await user.click(screen.getByRole("button", { name: /^To:/ }));
  await user.type(screen.getByRole("searchbox"), "Paris");
  await user.click(await screen.findByRole("button", { name: /^Paris\s*City/ }));
  await user.click(screen.getByRole("button", { name: /^Departure date/ }));
  // Tomorrow is always selectable; its label ends with the year.
  const tomorrow = new Date(Date.now() + 86_400_000);
  const label = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "long", year: "numeric", timeZone: "Europe/Zurich" }).format(tomorrow);
  const nextMonth = screen.queryByRole("button", { name: new RegExp(label) }) === null;
  if (nextMonth) await user.click(screen.getByRole("button", { name: "Next month" }));
  await user.click(screen.getByRole("button", { name: new RegExp(`\\b${label}`) }));
  await user.click(screen.getByRole("button", { name: "Search flights" }));
  const result = await screen.findByRole("region", { name: "Cached observations" });
  expect(result).not.toHaveTextContent(/CHF\s*\d/);
  expect(screen.queryByRole("button", { name: "Open on Aviasales" })).not.toBeInTheDocument();

  await user.click(screen.getByRole("radio", { name: "Trains" }));
  for (const [field, name] of [["From", "Zürich HB"], ["To", "Bern"]] as const) {
    await user.click(screen.getByRole("button", { name: new RegExp(`^${field}:`) }));
    await user.type(screen.getByRole("searchbox"), name);
    await user.click(await screen.findByRole("button", { name }));
  }
  await user.click(screen.getByRole("button", { name: "Search connections" }));
  expect((await screen.findAllByText(/IC 1/)).length).toBeGreaterThan(0);
  expect(network).not.toHaveBeenCalled();
}, 30_000);
