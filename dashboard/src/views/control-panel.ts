import { h, type Child } from "../dom.ts";
import { relativeTime } from "../format.ts";
import type { ControlView } from "../control/state.ts";
import { actionButton } from "./action-button.ts";

/** Which buttons a page has for its run: all of them, only Cancel run, or none. */
export type Offer = "all" | "cancel" | "none";

export interface ControlPanel {
  view: ControlView;
  now: number;
  offer: Offer;
  confirming: boolean;
  sending: boolean;
  pause: () => void;
  resume: () => void;
  ask: () => void;
  confirm: () => void;
  keep: () => void;
}

export const DAMAGED_LINE =
  "This run's last request cannot be read. The controller holds the run until it can.";

function status(text: string, key = "control-status"): HTMLElement {
  return h("p", { class: "t", "data-key": key, tabindex: "-1" }, text);
}

function confirmGroup(panel: ControlPanel): HTMLElement {
  return h(
    "div",
    { role: "group", "aria-labelledby": "cancel-confirm", "data-key": "cancel-group" },
    h(
      "p",
      { class: "t", id: "cancel-confirm", tabindex: "-1", "data-key": "cancel-text" },
      "Cancel this run? Accepted work stays on its branch. No pull request is opened.",
    ),
    h(
      "div",
      { class: "actions" },
      actionButton("Cancel run", "cancel-confirm", panel.confirm, panel.sending, { danger: true }),
      actionButton("Keep running", "cancel-keep", panel.keep, panel.sending),
    ),
  );
}

function buttons(panel: ControlPanel, first: "pause" | "resume", primary: boolean): HTMLElement {
  const { sending } = panel;
  return h(
    "div",
    { class: "actions" },
    panel.offer === "all" &&
      (first === "pause"
        ? actionButton("Pause", "pause", panel.pause, sending)
        : actionButton("Resume", "resume", panel.resume, sending, { primary })),
    actionButton("Cancel run", "cancel-run", panel.ask, sending),
  );
}

/** Pause, resume and cancel for a run, in its State card. */
export function controlPanel(panel: ControlPanel): Child[] {
  const { view, now } = panel;
  const body = (first: "pause" | "resume", primary = false): Child => {
    if (panel.offer === "none") return false;
    return panel.confirming ? confirmGroup(panel) : buttons(panel, first, primary);
  };
  switch (view.kind) {
    case "none":
      return [];
    case "damaged":
      return [
        h("p", { class: "blocker", "data-key": "control-damaged", tabindex: "-1" }, DAMAGED_LINE),
      ];
    case "live":
      return panel.offer === "none" ? [] : [body("pause")];
    case "paused":
      return panel.offer === "none" ? [] : [body("resume", true)];
    case "pause-asked":
      return [
        status(`Pause requested ${relativeTime(view.requestedAt, now)}.`),
        view.running && h("p", { class: "m" }, "The attempt in progress finishes first."),
        body("resume"),
      ];
    case "resume-asked":
      return [status(`Resume requested ${relativeTime(view.requestedAt, now)}.`), body("pause")];
    case "cancel-asked":
      return [
        status(
          `Cancel requested ${relativeTime(view.requestedAt, now)}. Accepted work stays on its branch.`,
        ),
      ];
  }
}
