import { fireEvent, render } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { I18nProvider } from "../i18n/i18n";
import type { Language } from "../i18n/messages";
import { PhotoHero, WIDE_PHOTO_MEDIA, type PhotoVariant } from "./PhotoHero";

function renderHero(variant: PhotoVariant, language: Language = "en") {
  const view = render(
    <I18nProvider initialLanguage={language}>
      <PhotoHero variant={variant} />
    </I18nProvider>,
  );
  const rerender = (next: PhotoVariant) =>
    view.rerender(
      <I18nProvider initialLanguage={language}>
        <PhotoHero variant={next} />
      </I18nProvider>,
    );
  return { ...view, rerender };
}

function hero(container: HTMLElement): HTMLElement {
  const element = container.querySelector<HTMLElement>(".photo-hero");
  expect(element).not.toBeNull();
  return element as HTMLElement;
}

function images(container: HTMLElement): HTMLImageElement[] {
  return [...container.querySelectorAll("img")];
}

describe("PhotoHero", () => {
  it("is decorative: hidden from assistive technology, images without alt text", () => {
    const { container } = renderHero("flights");
    expect(hero(container)).toHaveAttribute("aria-hidden", "true");
    for (const img of images(container)) expect(img).toHaveAttribute("alt", "");
  });

  it("on the flights tab loads only the aircraft photo, first and with high priority", () => {
    const { container } = renderHero("flights");
    const imgs = images(container);
    expect(imgs).toHaveLength(1);
    expect(imgs[0]?.getAttribute("src")).toMatch(/hero-flight-tall-768/);
    expect(imgs[0]?.getAttribute("srcset")).toMatch(/hero-flight-tall-480.*480w.*hero-flight-tall-768.*768w/);
    expect(imgs[0]).toHaveAttribute("fetchpriority", "high");
    expect(container.innerHTML).not.toMatch(/hero-train/);
    expect(hero(container)).toHaveClass("photo-hero--show-flights");
  });

  it("gives tablets the wide frame and phones and the desktop panel the tall crop", () => {
    const { container } = renderHero("flights");
    const source = container.querySelector("source");
    expect(source).toHaveAttribute("media", WIDE_PHOTO_MEDIA);
    expect(source?.getAttribute("srcset")).toMatch(/hero-flight-wide-960.*960w.*hero-flight-wide-1248.*1248w/);
    expect(images(container)[0]).toHaveAttribute("width", "768");
    expect(images(container)[0]).toHaveAttribute("height", "832");
  });

  it("requests the train photo on the first switch and shows it once it has loaded", () => {
    const { container, rerender } = renderHero("flights");
    rerender("trains");
    const train = images(container).find((img) => /hero-train-tall-768/.test(img.getAttribute("src") ?? ""));
    expect(train).toBeDefined();
    // Until it has loaded the aircraft stays, never an empty frame.
    expect(hero(container)).toHaveClass("photo-hero--show-flights");
    fireEvent.load(train as HTMLImageElement);
    expect(hero(container)).toHaveClass("photo-hero--show-trains");

    rerender("flights");
    expect(hero(container)).toHaveClass("photo-hero--show-flights");
    expect(container.innerHTML).toMatch(/hero-train/); // kept, so switching back is instant
  });

  it("does not leave the frame empty if the train photo fails", () => {
    const { container } = renderHero("trains");
    const train = images(container).find((img) => /hero-train/.test(img.getAttribute("src") ?? ""));
    fireEvent.error(train as HTMLImageElement);
    expect(hero(container)).toHaveClass("photo-hero--show-trains");
  });

  it("shows no caption on the photo", () => {
    const { container } = renderHero("flights");
    expect(container.querySelector("p")).toBeNull();
    expect(hero(container).textContent).toBe("");
  });
});
