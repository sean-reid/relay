import type { SessionState } from "../auth/session.ts";
import { h } from "../dom.ts";

export interface LoginHandlers {
  signIn: () => void;
  retry: () => void;
}

export function loginScreen(state: SessionState, handlers: LoginHandlers): HTMLElement {
  let title = "Sign in to relay";
  let message = "Sign in with the owner account to see your runs.";
  let action: [string, () => void] | null = ["Sign in", handlers.signIn];
  let urgent = false;
  switch (state.kind) {
    case "starting":
      title = "Signing in";
      message = "One moment.";
      action = null;
      break;
    case "unreachable":
      title = "Cannot reach sign-in";
      message = `${state.message} This page keeps trying.`;
      action = ["Try again", handlers.retry];
      urgent = true;
      break;
    case "signedOut":
      if (state.reason === "expired") title = "Session ended";
      if (state.reason === "loggedOut") title = "Signed out";
      if (state.reason === "error") {
        title = "Sign-in failed";
        urgent = true;
      }
      if (state.message !== "") message = state.message;
      break;
    case "signedIn":
      break;
  }
  return h(
    "main",
    { class: "login", id: "main" },
    h(
      "section",
      { class: "notice login-card", role: urgent ? "alert" : "status" },
      h("p", { class: "brand" }, "relay"),
      h("h1", {}, title),
      h("p", { class: "muted" }, message),
      action !== null &&
        h("button", { class: "btn primary", type: "button", onclick: action[1] }, action[0]),
    ),
  );
}
