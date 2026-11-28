import { h, type Child } from "../dom.ts";
import { relativeTime } from "../format.ts";
import type { PublishView } from "../publish/state.ts";

export interface PublishPanel {
  view: PublishView;
  repository: string;
  branch: string;
  now: number;
  confirming: boolean;
  sending: boolean;
  ask: () => void;
  confirm: () => void;
  cancel: () => void;
  retry: () => void;
}

function button(
  label: string,
  key: string,
  onclick: () => void,
  primary: boolean,
  busy: boolean,
  wide = false,
) {
  return h(
    "button",
    {
      class: ["btn", primary ? "primary" : "", wide ? "wide" : ""].filter(Boolean).join(" "),
      type: "button",
      "data-key": key,
      "aria-disabled": busy ? "true" : undefined,
      "aria-busy": busy ? "true" : undefined,
      onclick: () => {
        if (!busy) onclick();
      },
      onkeydown: (event) => {
        if ((event as KeyboardEvent).repeat) event.preventDefault();
      },
    },
    label,
  );
}

function note(branch: string): HTMLElement {
  return h(
    "p",
    { class: "m" },
    `Publishing pushes ${branch} and opens a pull request. It never merges.`,
  );
}

/** The owner's way to publish a run, shown in its State card while the run is publishing. */
export function publishPanel(panel: PublishPanel): Child[] {
  const { view } = panel;
  switch (view.kind) {
    case "none":
      return [];
    case "ready":
      return panel.confirming
        ? [
            h(
              "div",
              {
                role: "group",
                "aria-labelledby": "publish-confirm",
                "data-key": "publish-confirm",
              },
              h(
                "p",
                { class: "t", id: "publish-confirm", tabindex: "-1", "data-key": "confirm-text" },
                `Open a pull request on ${panel.repository}?`,
              ),
              h(
                "div",
                { class: "actions" },
                button("Confirm", "confirm", panel.confirm, true, panel.sending),
                button("Cancel", "cancel", panel.cancel, false, panel.sending),
              ),
            ),
            note(panel.branch),
          ]
        : [button("Publish", "publish", panel.ask, true, panel.sending, true), note(panel.branch)];
    case "pending":
      return [
        h(
          "p",
          { class: "t", "data-key": "publish-status", tabindex: "-1" },
          `Publishing requested ${relativeTime(view.requestedAt, panel.now)}`,
        ),
        h("p", { class: "m" }, "This page updates when the pull request is open."),
      ];
    case "failed":
      return [
        h("p", { class: "blocker", "data-key": "publish-problem" }, view.problem),
        view.attemptedAt !== null &&
          h("p", { class: "m" }, `Tried ${relativeTime(view.attemptedAt, panel.now)}`),
        button("Try again", "retry", panel.retry, true, panel.sending, true),
      ];
  }
}
