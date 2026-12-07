import { h, type Child } from "../dom.ts";
import { relativeTime } from "../format.ts";
import type { PublishView } from "../publish/state.ts";
import { actionButton } from "./action-button.ts";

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
                actionButton("Confirm", "confirm", panel.confirm, panel.sending, { primary: true }),
                actionButton("Cancel", "cancel", panel.cancel, panel.sending),
              ),
            ),
            note(panel.branch),
          ]
        : [
            actionButton("Publish", "publish", panel.ask, panel.sending, {
              primary: true,
              wide: true,
            }),
            note(panel.branch),
          ];
    case "pending":
      return [
        h(
          "p",
          { class: "t", "data-key": "publish-status", tabindex: "-1" },
          `Publishing requested ${relativeTime(view.requestedAt, panel.now)}`,
        ),
        h("p", { class: "m" }, "This page updates when the pull request is open."),
      ];
    case "opened":
      return [h("p", { class: "blocker", "data-key": "publish-problem" }, view.problem)];
    case "failed":
      return [
        h("p", { class: "blocker", "data-key": "publish-problem" }, view.problem),
        view.attemptedAt !== null &&
          h("p", { class: "m" }, `Tried ${relativeTime(view.attemptedAt, panel.now)}`),
        actionButton("Try again", "retry", panel.retry, panel.sending, {
          primary: true,
          wide: true,
        }),
      ];
  }
}
