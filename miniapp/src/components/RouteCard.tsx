import type { Place } from "../api/types";
import { useI18n } from "../i18n/i18n";
import { CityIcon, PlaneIcon, SwapIcon } from "./Icons";

export type Endpoint = "from" | "to";

interface RouteCardProps {
  from: Place | null;
  to: Place | null;
  onPick: (endpoint: Endpoint) => void;
  onSwap: () => void;
}

function samePlace(a: Place | null, b: Place | null): boolean {
  return a !== null && b !== null && a.code === b.code;
}

function PlaceField({
  endpoint,
  label,
  place,
  onPick,
}: {
  endpoint: Endpoint;
  label: string;
  place: Place | null;
  onPick: (endpoint: Endpoint) => void;
}) {
  const { t } = useI18n();
  return (
    <button
      type="button"
      className="place-field"
      onClick={() => onPick(endpoint)}
      aria-label={`${label}: ${place ? place.display_name : t("route.choose")}`}
    >
      <span className="place-field__icon">
        {place?.kind === "city" ? <CityIcon /> : <PlaneIcon />}
      </span>
      <span className="place-field__text">
        <span className="place-field__label">{label}</span>
        {place ? (
          <>
            <span className="place-field__value">{place.name}</span>
            <span className="place-field__meta">
              <span className="code-badge">{place.code}</span>
              {place.country}
            </span>
          </>
        ) : (
          <span className="place-field__placeholder">{t("route.choose")}</span>
        )}
      </span>
    </button>
  );
}

export function RouteCard({ from, to, onPick, onSwap }: RouteCardProps) {
  const { t } = useI18n();
  const same = samePlace(from, to);
  return (
    <section className="card route-card" aria-labelledby="route-title">
      <h2 id="route-title" className="card__title">
        {t("route.title")}
      </h2>
      <div className="route-card__fields">
        <PlaceField endpoint="from" label={t("route.from")} place={from} onPick={onPick} />
        <button
          type="button"
          className="swap-button"
          onClick={onSwap}
          disabled={from === null && to === null}
          aria-label={t("route.swap")}
          title={t("route.swap")}
        >
          <SwapIcon />
        </button>
        <PlaceField endpoint="to" label={t("route.to")} place={to} onPick={onPick} />
      </div>
      {same ? (
        <p className="route-card__warning" role="alert">
          {t("route.same")}
        </p>
      ) : null}
      <button type="button" className="button button--primary button--block" disabled>
        {t("route.search")}
      </button>
      <p className="route-card__note">{t("route.search_soon")}</p>
    </section>
  );
}
