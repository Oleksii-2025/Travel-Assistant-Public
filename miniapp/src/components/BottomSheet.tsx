import { useEffect, useId, useRef, type KeyboardEvent, type ReactNode } from "react";

import { useI18n } from "../i18n/i18n";
import { CloseIcon } from "./Icons";

interface BottomSheetProps {
  title: string;
  onClose: () => void;
  children: ReactNode;
}

const TABBABLE =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * Tab and Shift+Tab stay inside the sheet (it is a modal dialog): from the
 * last control Tab goes to the first, from the first (or the sheet itself) Shift+Tab goes
 * to the last.
 */
function keepFocusInside(event: KeyboardEvent<HTMLElement>, sheet: HTMLElement) {
  const tabbable = Array.from(sheet.querySelectorAll<HTMLElement>(TABBABLE));
  const first = tabbable[0];
  const last = tabbable[tabbable.length - 1];
  if (first === undefined || last === undefined) return;
  const active = document.activeElement;
  if (event.shiftKey && (active === first || active === sheet)) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && active === last) {
    event.preventDefault();
    first.focus();
  }
}

/**
 * A panel that slides over the bottom of the screen (the calendar). The form
 * stays mounted behind it, so nothing entered is lost. Closed by its close button, a tap
 * on the backdrop, Escape, or Telegram's back button (handled by the app, like the other
 * panels). Focus stays inside while it is open; where it goes back to when it
 * closes is decided by the form (the field that opened it).
 */
export function BottomSheet({ title, onClose, children }: BottomSheetProps) {
  const { t } = useI18n();
  const titleId = useId();
  const sheet = useRef<HTMLElement>(null);

  useEffect(() => {
    sheet.current?.focus();
  }, []);

  return (
    <div className="sheet-backdrop" onClick={onClose}>
      <section
        ref={sheet}
        className="sheet"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        onClick={(event) => event.stopPropagation()}
        onKeyDown={(event) => {
          if (event.key === "Escape") onClose();
          else if (event.key === "Tab" && sheet.current) keepFocusInside(event, sheet.current);
        }}
      >
        <header className="sheet__header">
          <h2 id={titleId} className="sheet__title">
            {title}
          </h2>
          <button type="button" className="icon-button" onClick={onClose} aria-label={t("calendar.close")}>
            <CloseIcon />
          </button>
        </header>
        {children}
      </section>
    </div>
  );
}
