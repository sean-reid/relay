import { ApiError } from "../api/client.ts";
import type { DamagedQuestion, WaitingQuestion } from "../api/types.ts";
import type { Ctx } from "../ctx.ts";
import { h, swap, type Screen } from "../dom.ts";
import { Poller } from "../poll.ts";
import { listAll, listNotes, reading } from "../questions/listing.ts";
import {
  announcement,
  canSend,
  damagedLine,
  movedLine,
  movedReason,
  questionKey,
  Sequence,
  step,
  waitingLine,
  type CardState,
  type MovedReason,
} from "../questions/state.ts";
import { here } from "../router.ts";
import { pageHeader } from "./chrome.ts";
import { questionCard, type QuestionCard } from "./question-card.ts";
import { banner, errorNotice, notice } from "./states.ts";

interface Held {
  state: CardState;
  gone: boolean;
}

export function questionsScreen(ctx: Ctx): Screen {
  let items: WaitingQuestion[] | null = null;
  let damaged: DamagedQuestion[] = [];
  let more = false;
  let error: unknown = null;
  let unsupported = false;
  let disposed = false;
  let anchored = false;
  const order = new Sequence();
  const abort = new AbortController();
  const cards = new Map<string, QuestionCard>();
  const held = new Map<string, Held>();

  const header = pageHeader(ctx, "Questions", "loading");
  const status = h("div", { class: "list" });
  const list = h("div", { class: "questions" });
  const live = h("div", { class: "sr-only", role: "status", "aria-live": "polite" });
  const el = h("div", { class: "screen" }, header.el, status, list, live);

  /** A new node each time, so a message repeated word for word is announced again. */
  const say = (text: string): void => {
    live.replaceChildren(h("p", {}, text));
  };
  const signIn = (): void => {
    void ctx.session.signIn(here());
  };
  const retry = (): void => {
    error = null;
    render();
    poller.refreshNow();
  };

  const stateOf = (key: string): CardState => held.get(key)?.state ?? { kind: "open" };

  const visible = (): WaitingQuestion[] =>
    (items ?? []).filter((item) => held.get(questionKey(item.question))?.gone !== true);

  const waiting = (): number =>
    visible().filter((item) => stateOf(questionKey(item.question)).kind !== "sent").length;

  const move = (key: string, next: CardState): void => {
    const before = stateOf(key);
    held.set(key, { state: next, gone: false });
    cards.get(key)?.setState(next);
    const said = announcement(before, next);
    if (said !== null) say(said);
  };

  const lost = (): void => {
    const next = list.querySelector<HTMLElement>("[data-key^='card:']");
    const target = next ?? status.querySelector<HTMLElement>("[data-key='empty']");
    target?.focus({ preventScroll: true });
  };

  const reconcile = (): void => {
    const active = document.activeElement;
    const hadFocus = active instanceof HTMLElement && list.contains(active);
    const shown = visible();
    const now = ctx.now();
    const keys = new Set(shown.map((item) => questionKey(item.question)));
    for (const [key, card] of cards) {
      if (keys.has(key)) continue;
      card.el.remove();
      cards.delete(key);
    }
    shown.forEach((item, index) => {
      const key = questionKey(item.question);
      let card = cards.get(key);
      if (card === undefined) {
        card = questionCard(item, now, {
          send: () => void send(key),
          signIn,
          held: () => ctx.api.heldOut(item.question.run_id, item.question.question_id),
        });
        cards.set(key, card);
        card.setState(stateOf(key));
      } else {
        card.update(item, now);
      }
      if (list.children[index] !== card.el)
        list.insertBefore(card.el, list.children[index] ?? null);
    });
    if (hadFocus && !list.contains(document.activeElement)) lost();
  };

  const emptyNotice = (): HTMLElement => {
    const found = notice("Nothing is waiting", "No run is waiting for an answer from you.");
    const title = found.querySelector("h2");
    if (title !== null) {
      title.tabIndex = -1;
      title.dataset["key"] = "empty";
    }
    return found;
  };

  const renderStatus = (): void => {
    if (unsupported) {
      swap(
        status,
        notice(
          "This API does not list questions yet",
          "Questions waiting for an answer cannot be shown here until the API is updated.",
        ),
      );
      return;
    }
    if (items === null) {
      swap(
        status,
        error !== null
          ? errorNotice(error, { retry, signIn })
          : h("p", { class: "muted pad", role: "status" }, "Loading questions"),
      );
      return;
    }
    const line = damagedLine(damaged);
    const notes = listNotes(visible().length, more, error !== null);
    swap(
      status,
      error !== null &&
        banner(
          error instanceof ApiError && error.kind === "network"
            ? "Cannot reach the API. Showing the last list. Retrying."
            : "The API did not answer. Showing the last list. Retrying.",
        ),
      line !== null && h("p", { class: "banner", "data-key": "damaged" }, line),
      notes.empty && emptyNotice(),
      notes.more &&
        h(
          "p",
          { class: "m pad" },
          "More questions are waiting than this page shows. Answer these and the rest will appear.",
        ),
    );
  };

  const render = (): void => {
    if (disposed) return;
    try {
      header.sub.textContent = unsupported
        ? "not available"
        : items === null
          ? "loading"
          : waitingLine(waiting());
      renderStatus();
      if (items !== null) reconcile();
      if (items !== null) ctx.reportWaiting(waiting());
    } catch (failure) {
      console.error("questions render failed", failure);
      swap(status, errorNotice(failure, { retry, signIn }));
    }
  };

  const anchor = (): void => {
    if (anchored || items === null) return;
    anchored = true;
    let id = "";
    try {
      id = decodeURIComponent(location.hash.slice(1));
    } catch {
      return;
    }
    if (id === "") return;
    const target = [...cards.values()].find((card) => card.el.id === id);
    target?.el.scrollIntoView({ block: "start" });
    target?.el.focus({ preventScroll: true });
  };

  /** Reads the list and shows it, unless a newer reading has been shown since this one began. */
  const read = async (): Promise<boolean> => {
    const result = await reading(order, () =>
      listAll((cursor) => ctx.api.questions(cursor, abort.signal)),
    );
    if (disposed) return false;
    switch (result.kind) {
      case "stale":
        return result.newer;
      case "unsupported":
        unsupported = true;
        ctx.reportWaiting(null);
        render();
        poller.stop();
        return false;
      case "failed":
        error = result.error;
        render();
        throw result.error;
      case "applied": {
        const page = result.listing;
        const listed = new Set(page.found.map((item) => questionKey(item.question)));
        for (const [key, entry] of held) {
          if (entry.state.kind === "sent" && !listed.has(key)) entry.gone = true;
        }
        items = page.found;
        damaged = page.lost;
        more = page.more;
        error = null;
        render();
        anchor();
        return true;
      }
    }
  };
  const tick = async (): Promise<void> => {
    await read();
  };

  const send = async (key: string): Promise<void> => {
    const card = cards.get(key);
    if (card === undefined) return;
    const before = stateOf(key);
    const next = step(before, { type: "send" });
    if (next === before || next.kind !== "sending" || !canSend(card.text())) return;
    move(key, next);
    const text = card.text();
    let outcome: CardState;
    let why: MovedReason | null = null;
    try {
      const result = await ctx.api.answer(
        card.runId,
        card.questionId,
        text,
        card.version,
        abort.signal,
      );
      outcome = step(next, { type: "sent", drops: result.drops, cancels: card.cancels() });
    } catch (failure) {
      if (disposed) return;
      why = movedReason(failure);
      outcome = step(
        next,
        why === null ? { type: "failed", error: failure } : { type: "moved", reason: why },
      );
    }
    order.fence();
    if (disposed) return;
    move(key, outcome);
    if (outcome.kind === "sent") {
      render();
    } else if (outcome.kind === "open" && why !== null) {
      const reloaded = await read().catch(() => false);
      render();
      say(movedLine(why, reloaded));
    }
  };

  const poller = new Poller({ tick, visibility: ctx.visibility, timers: ctx.timers, now: ctx.now });
  render();
  poller.start();
  let handle: unknown = null;
  const clock = (): void => {
    if (items !== null) reconcile();
    handle = ctx.timers.setTimeout(clock, 10_000);
  };
  handle = ctx.timers.setTimeout(clock, 10_000);

  return {
    el,
    dispose() {
      disposed = true;
      abort.abort();
      poller.stop();
      ctx.timers.clearTimeout(handle);
    },
  };
}
