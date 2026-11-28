import type { DamagedQuestion, QuestionPage, WaitingQuestion } from "../api/types.ts";
import { questionKey } from "./state.ts";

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
