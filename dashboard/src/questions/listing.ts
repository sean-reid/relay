import { ApiError } from "../api/client.ts";
import type { DamagedQuestion, QuestionPage, WaitingQuestion } from "../api/types.ts";
import { MANY, questionKey, type Sequence } from "./state.ts";

export const MAX_PAGES = 5;

export interface Listing {
  found: WaitingQuestion[];
  lost: DamagedQuestion[];
  /** True when pages remained after `MAX_PAGES`. */
  more: boolean;
}

/**
 * Every waiting question, following `next` until it is null: a page can be empty and still have
 * one. A question that appears on two pages (one was asked while paging) is listed once.
 */
export async function listAll(
  fetchPage: (cursor: string | null) => Promise<QuestionPage>,
  maxPages = MAX_PAGES,
): Promise<Listing> {
  const found = new Map<string, WaitingQuestion>();
  const lost = new Map<string, DamagedQuestion>();
  let cursor: string | null = null;
  for (let turn = 0; turn < maxPages; turn += 1) {
    const page: QuestionPage = await fetchPage(cursor);
    for (const item of page.items) {
      const key = questionKey(item.question);
      if (!found.has(key)) found.set(key, item);
    }
    for (const item of page.damaged) {
      const key = questionKey(item);
      if (!lost.has(key)) lost.set(key, item);
    }
    cursor = page.next;
    if (cursor === null)
      return { found: [...found.values()], lost: [...lost.values()], more: false };
  }
  return { found: [...found.values()], lost: [...lost.values()], more: true };
}

export type Reading =
  | { kind: "applied"; listing: Listing }
  | { kind: "stale"; newer: boolean }
  | { kind: "unsupported" }
  | { kind: "failed"; error: unknown };

/**
 * One reading of the list. It is "applied" only when no newer reading was applied first; a 404
 * means the API has no such route.
 */
export async function reading(order: Sequence, load: () => Promise<Listing>): Promise<Reading> {
  const mine = order.begin();
  try {
    const listing = await load();
    return order.accept(mine)
      ? { kind: "applied", listing }
      : { kind: "stale", newer: order.overtaken(mine) };
  } catch (error) {
    if (order.stale(mine)) return { kind: "stale", newer: order.overtaken(mine) };
    if (error instanceof ApiError && error.kind === "not_found") return { kind: "unsupported" };
    return { kind: "failed", error };
  }
}

/** What the list screen says besides the cards: nothing waiting, or pages it did not read. */
export function listNotes(
  shown: number,
  more: boolean,
  failed: boolean,
): {
  empty: boolean;
  more: boolean;
} {
  return { empty: shown === 0 && !more && !failed, more };
}

/** The count the tab shows: the questions found, or "more than nine" when pages remain and none held any. */
export function tabCount(listing: Listing): number {
  if (listing.found.length === 0 && listing.more) return MANY;
  return listing.found.length;
}
