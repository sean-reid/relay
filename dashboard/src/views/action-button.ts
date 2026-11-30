import { h } from "../dom.ts";
import { swallowRepeat } from "../publish/state.ts";

export interface ActionStyle {
  primary?: boolean;
  danger?: boolean;
  wide?: boolean;
}

/** A button for a request: ignored while one is in flight, and a held key does not click it again. */
export function actionButton(
  label: string,
  key: string,
  onclick: () => void,
  busy: boolean,
  style: ActionStyle = {},
): HTMLButtonElement {
  const classes = [
    "btn",
    style.primary && "primary",
    style.danger && "danger",
    style.wide && "wide",
  ];
  return h(
    "button",
    {
      class: classes.filter(Boolean).join(" "),
      type: "button",
      "data-key": key,
      "aria-disabled": busy ? "true" : undefined,
      "aria-busy": busy ? "true" : undefined,
      onclick: () => {
        if (!busy) onclick();
      },
      onkeydown: (event) => {
        swallowRepeat(event as KeyboardEvent);
      },
    },
    label,
  );
}
