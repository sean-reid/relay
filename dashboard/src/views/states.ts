import { ApiError } from "../api/client.ts";
import { h, type Child } from "../dom.ts";

export interface NoticeAction {
  label: string;
  onClick?: () => void;
  href?: string;
}

export function notice(
  title: string,
  message: string,
  actions: NoticeAction[] = [],
  urgent = false,
): HTMLElement {
  return h(
    "section",
    { class: "notice", role: urgent ? "alert" : "status" },
    h("h2", { class: "notice-title" }, title),
    h("p", { class: "muted" }, message),
    actions.length > 0 &&
      h(
        "div",
        { class: "actions" },
        ...actions.map((action): Child =>
          action.href === undefined
            ? h(
                "button",
                {
                  class: "btn",
                  type: "button",
                  "data-key": `action:${action.label}`,
                  onclick: () => action.onClick?.(),
                },
                action.label,
              )
            : h(
                "a",
                {
                  class: "btn",
                  href: action.href,
                  "data-link": true,
                  "data-key": `action:${action.label}`,
                },
                action.label,
              ),
        ),
      ),
  );
}

export interface ErrorHandlers {
  retry: () => void;
  signIn: () => void;
}

export function errorNotice(error: unknown, handlers: ErrorHandlers): HTMLElement {
  const retry: NoticeAction = { label: "Try again", onClick: handlers.retry };
  if (error instanceof ApiError) {
    switch (error.kind) {
      case "unauthorized":
        return notice(
          "Sign in again",
          "The API did not accept your sign-in. Sign in again to carry on.",
          [{ label: "Sign in", onClick: handlers.signIn }],
          true,
        );
      case "forbidden":
        return notice(
          "This account cannot read runs",
          "The API refused this account (403). Sign in with the owner account.",
          [{ label: "Sign in again", onClick: handlers.signIn }],
          true,
        );
      case "network":
        return notice(
          "Cannot reach the API",
          "Check your connection. This page keeps trying and will fill in when the API answers.",
          [retry],
          true,
        );
      case "conflict":
        return error.code === "damaged_record"
          ? notice("A stored record can't be read", error.message, [retry])
          : notice("That run changed", error.message, [retry]);
      case "throttled":
        return notice(
          "The API asked for a pause",
          "Too many requests. This page waits as long as the API asked, then tries again.",
          [retry],
        );
      case "not_found":
        return notice("Not found", error.message, [{ label: "Back to runs", href: "/" }]);
      case "malformed":
        return notice("The API sent something unexpected", error.message, [retry], true);
      case "server":
        return notice("The API had an error", error.message, [retry], true);
    }
  }
  const detail = error instanceof Error ? error.message : "an unknown error";
  return notice("This screen failed to load", `The page stopped on: ${detail}.`, [retry], true);
}

export function banner(message: string): HTMLElement {
  return h("p", { class: "banner", role: "status" }, message);
}
