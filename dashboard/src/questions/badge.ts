import { ApiError } from "../api/client.ts";
import { tabCount, type Listing } from "./listing.ts";

export interface BadgeTick {
  /** Whether the Questions screen is showing; it keeps the count itself. */
  onQuestions: () => boolean;
  /** Whether the poller that is ticking is still the app's current one. */
  current: () => boolean;
  load: () => Promise<Listing>;
  report: (count: number) => void;
  /** The API has no questions route. */
  unsupported: () => void;
}

/** One poll of the tab count. A poller that has been replaced, or a screen that took over, reports nothing. */
export async function badgeTick(tick: BadgeTick): Promise<void> {
  if (tick.onQuestions()) return;
  try {
    const listing = await tick.load();
    if (!tick.current() || tick.onQuestions()) return;
    tick.report(tabCount(listing));
  } catch (failure) {
    if (failure instanceof ApiError && failure.kind === "not_found") {
      if (tick.current()) tick.unsupported();
      return;
    }
    throw failure;
  }
}
