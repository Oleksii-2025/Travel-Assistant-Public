import type { ApiErrorKind } from "../api/errors";
import { useI18n } from "../i18n/i18n";
import type { MessageKey } from "../i18n/messages";
import { PlaneIcon } from "./Icons";

export type StatusKind = "loading" | "outside" | ApiErrorKind;

interface Texts {
  title: MessageKey;
  body: MessageKey;
  retry: boolean;
}

/** What the user sees for each state; the backend's reasons are never shown. */
export function statusTexts(kind: Exclude<StatusKind, "loading">): Texts {
  switch (kind) {
    case "outside":
      return { title: "status.outside.title", body: "status.outside.body", retry: false };
    case "not_registered":
      return {
        title: "status.not_registered.title",
        body: "status.not_registered.body",
        retry: true,
      };
    case "unauthorized":
      return { title: "status.reopen.title", body: "status.reopen.body", retry: false };
    case "unavailable":
      return { title: "status.unavailable.title", body: "status.unavailable.body", retry: true };
    case "network":
      return { title: "status.network.title", body: "status.network.body", retry: true };
    case "rate_limited":
      return { title: "status.rate_limited.title", body: "status.rate_limited.body", retry: true };
    default:
      return { title: "status.error.title", body: "status.error.body", retry: true };
  }
}

export function StatusScreen({ kind, onRetry }: { kind: StatusKind; onRetry?: () => void }) {
  const { t } = useI18n();
  if (kind === "loading") {
    return (
      <section className="status" aria-busy="true">
        <div className="status__icon status__icon--pulse">
          <PlaneIcon />
        </div>
        <p className="status__body" role="status">
          {t("status.loading")}
        </p>
      </section>
    );
  }
  const texts = statusTexts(kind);
  return (
    <section className="status" role="alert">
      <div className="status__icon">
        <PlaneIcon />
      </div>
      <h2 className="status__title">{t(texts.title)}</h2>
      <p className="status__body">{t(texts.body)}</p>
      {texts.retry && onRetry ? (
        <button type="button" className="button button--primary" onClick={onRetry}>
          {t("action.retry")}
        </button>
      ) : null}
    </section>
  );
}
