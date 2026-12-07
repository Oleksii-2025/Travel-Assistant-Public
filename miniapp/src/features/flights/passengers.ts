/**
 * Passengers of the flight search: the one set of rules used by the
 * reducer (which refuses a change that breaks them), by the form validation and by the
 * counters' buttons (enabled only for an allowed step).
 *
 * Project decisions: adults from 12 years, at least 1; children 2–11 years; infants under
 * 2 years (no seat of their own); at most 9 passengers in all, infants included; no
 * more infants than adults. A change never adjusts another category by itself.
 */

export const PASSENGER_CATEGORIES = ["adults", "children", "infants"] as const;
/** Adults (12+); children 2–11 years; infants under 2 years. */
export type PassengerCategory = (typeof PASSENGER_CATEGORIES)[number];
export type Passengers = Record<PassengerCategory, number>;

export const DEFAULT_PASSENGERS: Readonly<Passengers> = { adults: 1, children: 0, infants: 0 };

/** At most 9 passengers in all, infants included. */
export const MAX_PASSENGERS = 9;
export const MIN_ADULTS = 1;

export type PassengerError =
  | "invalid_count"
  | "adults_min"
  | "too_many_passengers"
  | "infants_exceed_adults";

export function totalPassengers(passengers: Passengers): number {
  return passengers.adults + passengers.children + passengers.infants;
}

/** Why these passengers cannot travel together, or null. */
export function checkPassengers(passengers: Passengers): PassengerError | null {
  if (!PASSENGER_CATEGORIES.every((c) => Number.isSafeInteger(passengers[c]) && passengers[c] >= 0)) {
    return "invalid_count";
  }
  if (passengers.adults < MIN_ADULTS) return "adults_min";
  if (totalPassengers(passengers) > MAX_PASSENGERS) return "too_many_passengers";
  if (passengers.infants > passengers.adults) return "infants_exceed_adults";
  return null;
}

/** The passengers with one category set to `count` (nothing else changes). */
export function withCount(passengers: Passengers, category: PassengerCategory, count: number): Passengers {
  return { ...passengers, [category]: count };
}

/** Why setting `category` to `count` is refused, or null if it is allowed. */
export function countProblem(
  passengers: Passengers,
  category: PassengerCategory,
  count: number,
): PassengerError | null {
  return checkPassengers(withCount(passengers, category, count));
}

/** Whether the "+" (1) or "−" (−1) button of a category may be used. */
export function canStep(passengers: Passengers, category: PassengerCategory, step: 1 | -1): boolean {
  return countProblem(passengers, category, passengers[category] + step) === null;
}
