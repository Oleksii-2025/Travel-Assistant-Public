import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { I18nProvider } from "../i18n/i18n";
import type { Language } from "../i18n/messages";
import type { TrainConnection } from "../api/types";
import { DIRECT, VIA_OLTEN, connectionsResult } from "../test/fakeBackend";
import { ConnectionList } from "./ConnectionList";

const LINK = DIRECT.sbb_url as string;

function renderList(language: Language, onOpenLink = vi.fn()) {
  render(
    <I18nProvider initialLanguage={language}>
      <ConnectionList result={connectionsResult([DIRECT, VIA_OLTEN])} onOpenLink={onOpenLink} />
    </I18nProvider>,
  );
  return onOpenLink;
}

describe("the SBB button of a connection", () => {
  it.each([
    ["en", "Open in SBB"],
    ["fr", "Ouvrir sur le site des CFF"],
    ["de", "Bei SBB öffnen"],
    ["it", "Apri sul sito FFS"],
    ["ru", "Открыть в SBB"],
  ] as const)("in %s is labelled and opens exactly the backend's link", async (language, label) => {
    const onOpenLink = renderList(language);

    const buttons = screen.getAllByRole("button", { name: label });
    expect(buttons).toHaveLength(1);
    await userEvent.setup().click(buttons[0]!);

    expect(onOpenLink).toHaveBeenCalledTimes(1);
    expect(onOpenLink).toHaveBeenCalledWith(LINK);
  });

  it("is in the card of its own connection only; a connection without a link has none", () => {
    renderList("en");

    const cards = document.querySelectorAll<HTMLElement>(".connection");
    expect(within(cards[0]!).getByRole("button", { name: "Open in SBB" })).toBeInTheDocument();
    expect(within(cards[1]!).queryByRole("button")).not.toBeInTheDocument();
  });

  it("no link in the answer means no button at all", () => {
    render(
      <I18nProvider initialLanguage="en">
        <ConnectionList result={connectionsResult([{ ...DIRECT, sbb_url: null }])} />
      </I18nProvider>,
    );

    expect(screen.queryByRole("button", { name: "Open in SBB" })).not.toBeInTheDocument();
  });

  it.each([
    ["cancelled", { cancelled: true }],
    ["infeasible", { infeasible: true }],
  ] as const)("a %s connection shows no button even with a link, but is still listed", (_name, flags) => {
    render(
      <I18nProvider initialLanguage="en">
        <ConnectionList result={connectionsResult([{ ...DIRECT, ...flags }, DIRECT])} />
      </I18nProvider>,
    );

    const cards = document.querySelectorAll<HTMLElement>(".connection");
    expect(cards).toHaveLength(2);
    expect(within(cards[0]!).queryByRole("button", { name: "Open in SBB" })).not.toBeInTheDocument();
    expect(within(cards[0]!).getByText("Route details")).toBeInTheDocument();
    expect(within(cards[1]!).getByRole("button", { name: "Open in SBB" })).toBeInTheDocument();
  });
});

describe("what a connection card says", () => {
  function cards(...connections: TrainConnection[]) {
    render(
      <I18nProvider initialLanguage="en">
        <ConnectionList result={connectionsResult(connections)} route="Zürich HB → Bern" />
      </I18nProvider>,
    );
    return [...document.querySelectorAll<HTMLElement>(".connection")];
  }
  const WALK = VIA_OLTEN.legs[1]!;

  it("names the search, and on each card the stations, times, duration and transfers", () => {
    const [direct, via] = cards(DIRECT, VIA_OLTEN);
    expect(document.querySelector(".train-results__route")).toHaveTextContent("Zürich HB → Bern");
    expect(direct!.querySelector(".connection__stations")).toHaveTextContent("Zürich HB → Bern");
    expect(direct).toHaveTextContent("13:02 – 13:58");
    expect(direct).toHaveTextContent("56 min");
    expect(direct).toHaveTextContent("Direct · IC 1");
    expect(via!.querySelector(".connection__stations")).toHaveTextContent("Zürich HB → Bern");
    expect(via).toHaveTextContent("Transfers: 1 · IR 36 → IR 16");
  });

  it("the stations are the source's, not the search's; without a name there is no such line", () => {
    const first = DIRECT.legs[0]!;
    if (first.kind !== "timed" || WALK.kind !== "transfer") throw new Error("fixture");
    const [other, unnamed] = cards(
      { ...DIRECT, legs: [{ ...first, alight: { ...first.alight, name: "Bern Wankdorf" } }] },
      { ...DIRECT, legs: [first, { ...WALK, end: { ...WALK.end, name: null } }] },
    );
    expect(other!.querySelector(".connection__stations")).toHaveTextContent("Zürich HB → Bern Wankdorf");
    expect(unnamed!.querySelector(".connection__stations")).toBeNull();
    expect(unnamed).toHaveTextContent("13:02 – 13:58");
  });

  it("a route on foot is not called a direct train", () => {
    const [walk] = cards({ ...DIRECT, legs: [WALK] });
    expect(walk).not.toHaveTextContent("Direct");
    expect(walk).toHaveTextContent("Change: 6 min");
  });

  it("the only connection shows its route at once; several start folded", () => {
    const [only] = cards(DIRECT);
    expect(only!.querySelector("details")).toHaveAttribute("open");
    document.body.innerHTML = "";
    for (const card of cards(DIRECT, VIA_OLTEN)) expect(card.querySelector("details")).not.toHaveAttribute("open");
  });
});
