import { useEffect, useId, useRef, type ReactNode } from "react";

import { useI18n } from "../i18n/i18n";
import { CloseIcon } from "./Icons";

interface BottomSheetProps {
  title: string;
  onClose: () => void;
  children: ReactNode;
}

/**
 * A panel that slides over the bottom of the screen (the calendar). The form
 * stays mounted behind it, so nothing entered is lost. Closed by its close button, a tap
 * on the backdrop, Escape, or Telegram's back button (handled by the app, like the other
 * panels).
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
