import { ApiError } from "../api/client.ts";
import { errorNotice, notice, type ErrorHandlers } from "./states.ts";

/** The error beside the control buttons, with words for the writes that say what was not recorded. */
export function controlNotice(error: unknown, handlers: ErrorHandlers): HTMLElement {
  if (error instanceof ApiError) {
    if (error.kind === "forbidden") {
      return notice(
        "Not allowed",
        "This account cannot change runs.",
        [{ label: "Sign in again", onClick: handlers.signIn }],
        true,
      );
    }
    if (error.kind === "conflict" && error.code === "clock") {
      return notice(
        "Not recorded",
        "The request was not recorded because a clock is out of step with the last change.",
      );
    }
    if (error.kind === "conflict" && error.code === "damaged_control") {
      return notice(
        "Not recorded",
        "The request was not recorded because the stored request cannot be read.",
      );
    }
    if (error.kind === "conflict" && error.code === "damaged_records") {
      return notice(
        "Not recorded",
        "The cancel was not recorded because a task or attempt record of this run cannot be read, and cancelling reads them. The run goes on as it is. Repair the record or wait for a newer release of the machine, then cancel again.",
      );
    }
    if (error.kind === "conflict" && error.code === "damaged_record") {
      return notice(
        "Not recorded",
        "The request was not recorded because a stored record of this run cannot be read.",
      );
    }
  }
  return errorNotice(error, handlers);
}

/** A 2xx the page could not read: the API recorded the request, so the page reads the state again. */
export function recorded(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.kind === "malformed" &&
    error.status >= 200 &&
    error.status < 300
  );
}

/** The failure for the polite region, or null when the notice is an alert that speaks for itself. */
export function failureWords(shown: HTMLElement, error: unknown): string | null {
  if (shown.getAttribute("role") === "alert") return null;
  return `The request failed. ${error instanceof Error ? error.message : ""}`.trim();
}
