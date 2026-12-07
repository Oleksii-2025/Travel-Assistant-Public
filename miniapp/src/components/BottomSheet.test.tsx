import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { I18nProvider } from "../i18n/i18n";
import { BottomSheet } from "./BottomSheet";

function renderSheet() {
  const onClose = vi.fn();
  render(
    <I18nProvider initialLanguage="en">
      <button type="button">behind</button>
      <BottomSheet title="Sheet" onClose={onClose}>
        <button type="button">first inside</button>
        <button type="button" disabled>
          disabled inside
        </button>
        <button type="button">last inside</button>
      </BottomSheet>
    </I18nProvider>,
  );
  return { onClose, user: userEvent.setup() };
}

describe("BottomSheet focus", () => {
  it("takes focus when it opens", () => {
    renderSheet();
    expect(screen.getByRole("dialog", { name: "Sheet" })).toHaveFocus();
  });

  it("Tab from the last control goes back to the first (the close button), never behind the sheet", async () => {
    const { user } = renderSheet();

    screen.getByRole("button", { name: "last inside" }).focus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Close" })).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "first inside" })).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "last inside" })).toHaveFocus(); // the disabled one is skipped
    expect(screen.getByRole("button", { name: "behind" })).not.toHaveFocus();
  });

  it("Shift+Tab from the first control, or from the sheet itself, goes to the last", async () => {
    const { user } = renderSheet();

    await user.tab({ shift: true }); // from the sheet, focused on open
    expect(screen.getByRole("button", { name: "last inside" })).toHaveFocus();
    screen.getByRole("button", { name: "Close" }).focus();
    await user.tab({ shift: true });
    expect(screen.getByRole("button", { name: "last inside" })).toHaveFocus();
  });

  it("Escape, the backdrop and the close button still close it", async () => {
    const { user, onClose } = renderSheet();

    await user.keyboard("{Escape}");
    await user.click(document.querySelector(".sheet-backdrop")!);
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(3);
  });
});
