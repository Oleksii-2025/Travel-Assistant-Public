import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useReducer } from "react";
import { describe, expect, it, vi } from "vitest";

import type { Passengers } from "../features/flights/passengers";
import { initialSearchState, searchReducer } from "../features/flights/searchForm";
import { I18nProvider } from "../i18n/i18n";
import type { Language } from "../i18n/messages";
import { PassengersField } from "./PassengersField";
import { PassengersSheet } from "./PassengersSheet";

/** The sheet and the field driven by the real reducer, as in the app. */
function Harness({ start, onClose }: { start: Passengers; onClose: () => void }) {
  const [state, dispatch] = useReducer(searchReducer, undefined, () => {
    const initial = initialSearchState();
    return { ...initial, form: { ...initial.form, passengers: start } };
  });
  return (
    <>
      <PassengersField passengers={state.form.passengers} cabin={state.form.cabin} onPick={() => undefined} />
      <PassengersSheet
        passengers={state.form.passengers}
        cabin={state.form.cabin}
        onCount={(category, count) => dispatch({ type: "set_passengers", category, count })}
        onCabin={(cabin) => dispatch({ type: "set_cabin", cabin })}
        onClose={onClose}
      />
    </>
  );
}

function renderSheet(start: Passengers = { adults: 1, children: 0, infants: 0 }, language: Language = "en") {
  const onClose = vi.fn();
  render(
    <I18nProvider initialLanguage={language}>
      <Harness start={start} onClose={onClose} />
    </I18nProvider>,
  );
  return { onClose, user: userEvent.setup() };
}

const counter = (name: string) => screen.getByRole("group", { name });
const count = (name: string) => within(counter(name)).getByRole("status");

describe("PassengersSheet", () => {
  it("shows three categories with their ages and clear button labels", () => {
    renderSheet();

    const sheet = screen.getByRole("dialog", { name: "Passengers and class" });
    expect(within(sheet).getAllByRole("group").map((group) => group.textContent)).toEqual([
      expect.stringContaining("12 years and older"),
      expect.stringContaining("2–11 years"),
      expect.stringContaining("Under 2 years"),
    ]);
    expect(within(counter("Adults")).getByRole("button", { name: "Remove: Adults" })).toBeDisabled();
    expect(within(counter("Adults")).getByRole("button", { name: "Add: Adults" })).toBeEnabled();
    expect(within(counter("Children")).getByRole("button", { name: "Remove: Children" })).toBeDisabled();
    expect(count("Adults")).toHaveTextContent("1");
  });

  it("counts up and down; the field shows the neutral total and the class", async () => {
    const { user } = renderSheet();

    await user.click(screen.getByRole("button", { name: "Add: Children" }));
    await user.click(screen.getByRole("button", { name: "Add: Children" }));
    await user.click(screen.getByRole("button", { name: "Remove: Children" }));

    expect(count("Children")).toHaveTextContent("1");
    expect(screen.getByRole("button", { name: "Passengers and class: Passengers: 2 · Economy" })).toBeInTheDocument();
  });

  it("at 9 passengers every '+' is disabled and the limit is said", () => {
    renderSheet({ adults: 3, children: 3, infants: 3 });

    for (const name of ["Adults", "Children", "Infants"]) {
      expect(within(counter(name)).getByRole("button", { name: `Add: ${name}` })).toBeDisabled();
    }
    expect(screen.getByText("At most 9 passengers in total.")).toBeInTheDocument();
  });

  it("infants: no more than adults, and adults cannot drop below them", async () => {
    const { user } = renderSheet();

    await user.click(screen.getByRole("button", { name: "Add: Infants" }));
    expect(count("Infants")).toHaveTextContent("1");
    expect(screen.getByRole("button", { name: "Add: Infants" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Remove: Adults" })).toBeDisabled();
    expect(screen.getByText("No more infants than adults.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Add: Adults" }));
    expect(screen.getByRole("button", { name: "Add: Infants" })).toBeEnabled();
    expect(screen.queryByText("No more infants than adults.")).not.toBeInTheDocument();
  });

  it("a disabled button changes nothing", async () => {
    const { user } = renderSheet({ adults: 1, children: 0, infants: 1 });

    await user.click(screen.getByRole("button", { name: "Remove: Adults" }));

    expect(count("Adults")).toHaveTextContent("1");
    expect(count("Infants")).toHaveTextContent("1");
  });

  it("chooses the class; 'Done' closes", async () => {
    const { user, onClose } = renderSheet();

    const cabins = screen.getByRole("radiogroup", { name: "Class" });
    expect(within(cabins).getByRole("radio", { name: "Economy" })).toHaveAttribute("aria-checked", "true");
    await user.click(within(cabins).getByRole("radio", { name: "Business" }));
    expect(within(cabins).getByRole("radio", { name: "Business" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("button", { name: /Passengers: 1 · Business$/ })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(onClose).toHaveBeenCalled();
  });

  describe("class radiogroup: keyboard and roving tabindex", () => {
    const radio = (name: "Economy" | "Business") =>
      within(screen.getByRole("radiogroup", { name: "Class" })).getByRole("radio", { name });

    function expectSelected(name: "Economy" | "Business") {
      const other = name === "Economy" ? "Business" : "Economy";
      expect(radio(name)).toHaveAttribute("aria-checked", "true");
      expect(radio(name)).toHaveAttribute("tabindex", "0");
      expect(radio(name)).toHaveFocus();
      expect(radio(other)).toHaveAttribute("aria-checked", "false");
      expect(radio(other)).toHaveAttribute("tabindex", "-1");
      expect(screen.getByRole("button", { name: new RegExp(`Passengers: 1 · ${name}$`) })).toBeInTheDocument();
    }

    it("only the selected class is in the Tab order", async () => {
      const { user } = renderSheet();
      expect(radio("Economy")).toHaveAttribute("tabindex", "0");
      expect(radio("Business")).toHaveAttribute("tabindex", "-1");

      screen.getByRole("button", { name: "Add: Infants" }).focus();
      await user.tab();
      expect(radio("Economy")).toHaveFocus();
      await user.tab();
      expect(screen.getByRole("button", { name: "Done" })).toHaveFocus();

      await user.click(radio("Business"));
      screen.getByRole("button", { name: "Add: Infants" }).focus();
      await user.tab();
      expect(radio("Business")).toHaveFocus();
    });

    it.each(["ArrowRight", "ArrowDown"])("%s selects the next class and wraps around", async (key) => {
      const { user } = renderSheet();
      radio("Economy").focus();

      await user.keyboard(`{${key}}`);
      expectSelected("Business");
      await user.keyboard(`{${key}}`);
      expectSelected("Economy");
    });

    it.each(["ArrowLeft", "ArrowUp"])("%s selects the previous class and wraps around", async (key) => {
      const { user } = renderSheet();
      radio("Economy").focus();

      await user.keyboard(`{${key}}`);
      expectSelected("Business");
      await user.keyboard(`{${key}}`);
      expectSelected("Economy");
    });

    it("Home selects Economy, End selects Business", async () => {
      const { user } = renderSheet();
      radio("Economy").focus();

      await user.keyboard("{End}");
      expectSelected("Business");
      await user.keyboard("{End}");
      expectSelected("Business");
      await user.keyboard("{Home}");
      expectSelected("Economy");
      await user.keyboard("{Home}");
      expectSelected("Economy");
    });

    it.each([
      ["Space", "[Space]"],
      ["Enter", "{Enter}"],
    ])("%s selects the focused class", async (_name, keys) => {
      const { user } = renderSheet();

      radio("Business").focus();
      await user.keyboard(keys);
      expectSelected("Business");

      radio("Economy").focus();
      await user.keyboard(keys);
      expectSelected("Economy");
    });

    it("other keys change nothing", async () => {
      const { user } = renderSheet();
      radio("Economy").focus();

      await user.keyboard("{PageDown}a{Escape}");
      expect(radio("Economy")).toHaveAttribute("aria-checked", "true");
      expect(radio("Business")).toHaveAttribute("tabindex", "-1");
    });

    it("the mouse still selects, and moves the Tab stop", async () => {
      const { user } = renderSheet();

      await user.click(radio("Business"));
      expectSelected("Business");
      await user.click(radio("Economy"));
      expectSelected("Economy");
    });

    it("the passengers stay when the class changes by keyboard", async () => {
      const { user } = renderSheet({ adults: 2, children: 1, infants: 1 });
      radio("Economy").focus();

      await user.keyboard("{ArrowRight}");
      expect(count("Adults")).toHaveTextContent("2");
      expect(count("Children")).toHaveTextContent("1");
      expect(count("Infants")).toHaveTextContent("1");
      expect(radio("Business")).toHaveAttribute("aria-checked", "true");
    });
  });

  it.each([
    ["fr", "Adultes", "12 ans et plus", "Économique", "Affaires", "Passagers : 1 · Économique"],
    ["de", "Erwachsene", "Ab 12 Jahren", "Economy-Klasse", "Business-Klasse", "Reisende: 1 · Economy-Klasse"],
    ["it", "Adulti", "Da 12 anni in su", "Economica", "Business", "Passeggeri: 1 · Economica"],
    ["ru", "Взрослые", "От 12 лет", "Эконом", "Бизнес", "Пассажиры: 1 · Эконом"],
  ] as const)("%s: categories, ages, classes and the summary are translated", (language, adults, age, economy, business, summary) => {
    renderSheet(undefined, language);

    expect(counter(adults)).toHaveTextContent(age);
    expect(screen.getByRole("radio", { name: economy })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: business })).toBeInTheDocument();
    expect(screen.getByText(summary)).toBeInTheDocument();
  });
});
