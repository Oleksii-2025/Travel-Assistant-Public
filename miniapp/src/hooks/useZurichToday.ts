import { useEffect, useState } from "react";

import { nextZurichMidnight, todayInZurich, type IsoDate } from "../features/flights/dates";

/**
 * Today's date in Zurich, read from `now` on every render, plus one timer set
 * for the next local midnight in Zurich, so an open form moves to the new day by itself:
 * past dates then show their error and the calendar no longer offers yesterday. When the
 * timer fires, the date is read again; if the day has not changed yet (the timer came
 * early, e.g. after a clock adjustment) it is simply set again. The timer is cleared on
 * unmount. There is deliberately no `visibilitychange` handling; any
 * interaction re-renders the form and reads `now` again anyway.
 */
export function useZurichToday(now: () => number): IsoDate {
  const today = todayInZurich(now());
  const [, setNewDays] = useState(0);

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const schedule = () => {
      const start = now();
      timer = setTimeout(() => {
        if (todayInZurich(now()) === today) schedule();
        else setNewDays((count) => count + 1);
      }, nextZurichMidnight(start) - start);
    };
    schedule();
    return () => clearTimeout(timer);
  }, [now, today]);

  return today;
}
