import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { I18nProvider } from "../i18n/i18n";
import type { Language } from "../i18n/messages";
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
