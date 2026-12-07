import { useRef, type KeyboardEvent } from "react";

/**
 * Keyboard for a radiogroup of buttons (WAI-ARIA radio pattern), shared by the
 * class, trip type, direction and place-kind switches. With a roving tabindex (the
 * component gives the selected option `tabIndex={0}`, the others -1): ArrowRight/Down
 * select the next option and ArrowLeft/Up the previous one, wrapping around; Home and End
 * select the first and last; focus follows the selection. Space and Enter are left to
 * the button's own click (handling them here too would select twice).
 */
export function useRadioKeys<T extends string>(options: readonly T[], onSelect: (value: T) => void) {
  const buttons = useRef(new Map<T, HTMLButtonElement>());

  /** The `ref` of one option's button. */
  const register = (option: T) => (element: HTMLButtonElement | null) => {
    if (element) buttons.current.set(option, element);
    else buttons.current.delete(option);
  };

  /** The `onKeyDown` of one option's button. */
  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>, current: T) => {
    const index = options.indexOf(current);
    let target: number;
    switch (event.key) {
      case "ArrowRight":
      case "ArrowDown":
        target = (index + 1) % options.length;
        break;
      case "ArrowLeft":
      case "ArrowUp":
        target = (index - 1 + options.length) % options.length;
        break;
      case "Home":
        target = 0;
        break;
      case "End":
        target = options.length - 1;
        break;
      default:
        return;
    }
    const next = options[target];
    if (next === undefined) return;
    event.preventDefault();
    onSelect(next);
    buttons.current.get(next)?.focus();
  };

  return { register, onKeyDown };
}
