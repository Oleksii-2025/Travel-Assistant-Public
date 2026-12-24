/** The departure time on a touch screen: the app's own sheet instead of the phone's window. */
import { useState } from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createApiClient } from "./api/client";
import { TrainSearchScreen } from "./components/TrainSearchScreen";
import { initialTrainSearch, trainSearchReducer } from "./features/trains/searchForm";
import { I18nProvider } from "./i18n/i18n";
import { LANGUAGES, MESSAGES, type Language } from "./i18n/messages";

function Screen({ time }: { time: string }) {
  const [search, setSearch] = useState(() => initialTrainSearch("2026-12-07", time));
  const [client] = useState(() => createApiClient({ getInitData: () => null, fetchImpl: vi.fn() }));
  return (
    <TrainSearchScreen
      search={search}
      dispatch={(action) => setSearch((state) => trainSearchReducer(state, action))}
      results={{ status: "idle" }}
      onResults={() => undefined}
      today="2026-12-07"
      client={client}
      onSessionError={() => undefined}
    />
  );
}

function open(time = "11:07", language: Language = "en", touch = true) {
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: touch && query === "(pointer: coarse)" }));
  render(
    <I18nProvider initialLanguage={language}>
      <Screen time={time} />
    </I18nProvider>,
  );
  return userEvent.setup();
}

const field = () => screen.getByRole("button", { name: /^Departure time: / });
const option = (group: string, name: string) =>
  within(screen.getByRole("radiogroup", { name: group })).getByRole("radio", { name });

afterEach(() => vi.unstubAllGlobals());

describe("the departure time on a touch screen", () => {
  it("starts with the time of the form and sets a new one, to the minute", async () => {
    const user = open();
    expect(document.querySelector('input[type="time"]')).toBeNull();
    await user.click(field());
    expect(option("Hours", "11")).toBeChecked();
    expect(option("Minutes", "07")).toBeChecked();

    await user.click(option("Hours", "23"));
    await user.click(option("Minutes", "59"));
    await user.click(screen.getByRole("button", { name: "Set" }));

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(field()).toHaveAccessibleName("Departure time: 23:59");
    expect(field()).toHaveFocus();
  });

  it("cancels without a change", async () => {
    const user = open();
    await user.click(field());
    await user.click(option("Hours", "05"));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(field()).toHaveAccessibleName("Departure time: 11:07");
  });

  it("clears the time, which is then asked for; an empty time needs both parts", async () => {
    const user = open();
    await user.click(field());
    await user.click(screen.getByRole("button", { name: "Clear" }));
    expect(field()).toHaveAccessibleName("Departure time: Choose a time");
    expect(screen.getByText("Required: the departure time.")).toBeInTheDocument();

    await user.click(field());
    expect(screen.getByRole("button", { name: "Set" })).toBeDisabled();
    await user.click(option("Hours", "00"));
    expect(screen.getByRole("button", { name: "Set" })).toBeDisabled();
    await user.click(option("Minutes", "00"));
    await user.click(screen.getByRole("button", { name: "Set" }));
    expect(field()).toHaveAccessibleName("Departure time: 00:00");
  });

  it.each(LANGUAGES)("%s: has the three actions", async (language) => {
    const user = open("11:07", language);
    const texts = MESSAGES[language];
    await user.click(screen.getByRole("button", { name: `${texts["trains.time"]}: 11:07` }));
    for (const key of ["trains.time_clear", "trains.time_cancel", "trains.time_set"] as const) {
      expect(screen.getByRole("button", { name: texts[key] })).toBeEnabled();
    }
  });
});

it("keeps the browser's own time field with a mouse", () => {
  open("11:07", "en", false);
  expect(screen.getByLabelText("Departure time")).toHaveValue("11:07");
  expect(screen.queryByRole("button", { name: /^Departure time/ })).not.toBeInTheDocument();
});
