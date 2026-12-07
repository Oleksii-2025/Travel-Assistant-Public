import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import type { TripType } from "../features/flights/searchForm";
import { I18nProvider } from "../i18n/i18n";
import { TripTypeToggle } from "./TripTypeToggle";

function Harness({ onChange }: { onChange: (tripType: TripType) => void }) {
  const [value, setValue] = useState<TripType>("one_way");
  return (
    <>
      <button type="button">before</button>
      <TripTypeToggle
        value={value}
        onChange={(tripType) => {
          onChange(tripType);
          setValue(tripType);
        }}
      />
      <button type="button">after</button>
    </>
  );
}

function renderToggle() {
  const onChange = vi.fn();
  render(
    <I18nProvider initialLanguage="en">
      <Harness onChange={onChange} />
    </I18nProvider>,
  );
  return { onChange, user: userEvent.setup() };
}

const radio = (name: "One way" | "Round trip") => screen.getByRole("radio", { name });

function expectSelected(name: "One way" | "Round trip") {
  const other = name === "One way" ? "Round trip" : "One way";
  expect(radio(name)).toHaveAttribute("aria-checked", "true");
  expect(radio(name)).toHaveAttribute("tabindex", "0");
  expect(radio(name)).toHaveFocus();
  expect(radio(other)).toHaveAttribute("aria-checked", "false");
  expect(radio(other)).toHaveAttribute("tabindex", "-1");
}

describe("TripTypeToggle keyboard", () => {
  it("is a radiogroup; only the selected option is in the Tab order", async () => {
    const { user } = renderToggle();

    expect(screen.getByRole("radiogroup", { name: "Trip type" })).toBeInTheDocument();
    screen.getByRole("button", { name: "before" }).focus();
    await user.tab();
    expect(radio("One way")).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "after" })).toHaveFocus();
  });

  it.each(["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"])("%s selects the other option and wraps around", async (key) => {
    const { user, onChange } = renderToggle();
    radio("One way").focus();

    await user.keyboard(`{${key}}`);
    expectSelected("Round trip");
    await user.keyboard(`{${key}}`);
    expectSelected("One way");
    expect(onChange.mock.calls).toEqual([["round_trip"], ["one_way"]]);
  });

  it("Home selects One way, End selects Round trip", async () => {
    const { user } = renderToggle();
    radio("One way").focus();

    await user.keyboard("{End}");
    expectSelected("Round trip");
    await user.keyboard("{Home}");
    expectSelected("One way");
  });

  it.each([
    ["Space", "[Space]"],
    ["Enter", "{Enter}"],
  ])("%s selects the focused option once", async (_name, keys) => {
    const { user, onChange } = renderToggle();

    radio("Round trip").focus();
    await user.keyboard(keys);
    expectSelected("Round trip");
    expect(onChange).toHaveBeenCalledTimes(1);
  });

  it("other keys change nothing; the mouse still works", async () => {
    const { user, onChange } = renderToggle();
    radio("One way").focus();

    await user.keyboard("a{PageDown}");
    expect(onChange).not.toHaveBeenCalled();
    await user.click(radio("Round trip"));
    expectSelected("Round trip");
  });
});
