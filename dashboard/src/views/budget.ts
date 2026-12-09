import { ApiError } from "../api/client.ts";
import type { Budget } from "../api/types.ts";
import {
  costPerAccepted,
  currentMonth,
  daysLeft,
  fromNanos,
  limitUse,
  modelMeters,
  monthLabel,
  runLabel,
  shiftMonth,
  spent,
  toNanos,
  type Meter,
} from "../budget/summary.ts";
import type { Ctx } from "../ctx.ts";
import { h, swap, type Screen } from "../dom.ts";
import { formatCount, formatSpend, relativeTime } from "../format.ts";
import { memo } from "../memo.ts";
import { budget as checkBudget } from "../api/validate.ts";
import { Poller } from "../poll.ts";
import { runPath } from "../router.ts";
import { pageHeader } from "./chrome.ts";
import { banner, errorNotice } from "./states.ts";

export function meterBar(label: string, fill: number, text: string): HTMLElement {
  const inner = h("i", {});
  inner.style.width = `${fill.toString()}%`;
  return h(
    "div",
    {
      class: "meter",
      role: "meter",
      "aria-label": label,
      "aria-valuemin": 0,
      "aria-valuemax": 100,
      "aria-valuenow": Math.round(fill),
      "aria-valuetext": text,
    },
    inner,
  );
}

function tile(label: string, value: string, key: string): HTMLElement {
  return h(
    "div",
    { class: "card tile", "data-tile": key },
    h("span", { class: "m" }, label),
    h("span", { class: "v" }, value),
  );
}

function hero(budget: Budget): HTMLElement {
  const used = limitUse(budget);
  const total = fromNanos(spent(budget));
  const limit = formatSpend(budget.limit_usd ?? "0");
  return h(
    "section",
    { class: "card", "aria-label": "Spent or held this month" },
    h("span", { class: "m" }, "Spent or held this month"),
    h("span", { class: "hero" }, formatSpend(total)),
    ...(used === null
      ? [h("p", { class: "m" }, "No monthly limit is set.")]
      : [
          meterBar(
            "Spent against the monthly limit",
            used.fill,
            `${used.percent} of ${limit} limit`,
          ),
          h(
            "div",
            { class: "row m" },
            h("span", {}, `${used.percent} of ${limit} limit`),
            h("span", {}, `${formatSpend(used.remaining)} ${used.over ? "over" : "left"}`),
          ),
        ]),
  );
}

function modelRows(meters: Meter[]): HTMLElement {
  return h(
    "div",
    { class: "card" },
    ...meters.map((item) =>
      h(
        "div",
        { class: "bar-row", "data-model": item.label },
        h(
          "div",
          { class: "row" },
          h("span", {}, item.label),
          h("span", {}, formatSpend(item.amount)),
        ),
        meterBar(`${item.label} share of spend`, item.fill, `${item.percent} of the month`),
        h("span", { class: "m" }, `${item.percent} of the month`),
      ),
    ),
  );
}

function runTable(budget: Budget): HTMLElement {
  return h(
    "div",
    { class: "card table-card" },
    h(
      "table",
      { class: "table", "aria-labelledby": "by-run" },
      h(
        "thead",
        { class: "sr" },
        h(
          "tr",
          {},
          h("th", { scope: "col" }, "Run"),
          h("th", { scope: "col" }, "Attempts"),
          h("th", { scope: "col" }, "Spent"),
        ),
      ),
      h(
        "tbody",
        {},
        ...budget.by_run.map((item) => {
          const held = toNanos(item.held_usd);
          return h(
            "tr",
            {},
            h(
              "td",
              {},
              h(
                "a",
                {
                  class: "cell-link",
                  href: runPath(item.run_id),
                  "data-link": true,
                  "data-key": `spend:${item.run_id}`,
                },
                runLabel(item),
              ),
            ),
            h(
              "td",
              { class: "m num" },
              `${formatCount(item.attempts)} ${item.attempts === 1 ? "attempt" : "attempts"}`,
            ),
            h(
              "td",
              { class: "num" },
              formatSpend(fromNanos(toNanos(item.settled_usd) + held)),
              held > 0n && h("span", { class: "m block" }, `${formatSpend(item.held_usd)} held`),
            ),
          );
        }),
      ),
    ),
  );
}

interface Kept {
  budget: Budget;
  at: number;
}

function checkKept(saved: unknown): Kept {
  const { budget, at } = saved as Partial<Record<keyof Kept, unknown>>;
  if (typeof at !== "number") throw new Error("a saved budget has no time");
  return { budget: checkBudget(budget), at };
}

const lastBudget = memo<Kept>("budget", checkKept);

export function budgetScreen(ctx: Ctx): Screen {
  const kept = (target: string | null): Kept | undefined =>
    lastBudget.recall(ctx.email, target ?? currentMonth(ctx.now()));
  const first = kept(null);
  let budget: Budget | null = first?.budget ?? null;
  let month: string | null = null;
  let error: unknown = null;
  let updatedAt: number | null = first?.at ?? null;
  let disposed = false;
  let generation = 0;
  let abort = new AbortController();

  const header = pageHeader(ctx, "Budget", "");
  const switcher = h("div", { class: "months", role: "group", "aria-label": "Month" });
  const body = h("div", { class: "detail" });
  const el = h("div", { class: "screen" }, header.el, switcher, body);

  const signIn = (): void => {
    void ctx.session.signIn(location.pathname);
  };

  const showing = (): string => budget?.month ?? month ?? currentMonth(ctx.now());

  const select = (target: string): void => {
    const now = currentMonth(ctx.now());
    month = target === now ? null : target;
    const again = kept(month);
    budget = again?.budget ?? null;
    error = null;
    updatedAt = again?.at ?? null;
    generation += 1;
    abort.abort();
    abort = new AbortController();
    render();
    poller.refreshNow();
  };

  const renderSwitcher = (): void => {
    const shown = showing();
    const newest = shown >= currentMonth(ctx.now());
    swap(
      switcher,
      h(
        "button",
        {
          class: "chip",
          type: "button",
          "aria-label": "Previous month",
          "data-key": "month:previous",
          onclick: () => {
            select(shiftMonth(shown, -1));
          },
        },
        "‹",
      ),
      h("span", { class: "month-label", "aria-live": "polite" }, monthLabel(shown)),
      h(
        "button",
        {
          class: "chip",
          type: "button",
          "aria-label": "Next month",
          "data-key": "month:next",
          disabled: newest,
          onclick: () => {
            select(shiftMonth(shown, 1));
          },
        },
        "›",
      ),
    );
  };

  const renderSub = (): void => {
    const now = ctx.now();
    const shown = showing();
    const parts = [monthLabel(shown)];
    if (shown === currentMonth(now)) parts.push(`resets in ${daysLeft(now).toString()} days`);
    if (updatedAt !== null) {
      parts.push(`updated ${relativeTime(new Date(updatedAt).toISOString(), now)}`);
    }
    header.sub.textContent = parts.join(" · ");
  };

  const render = (): void => {
    if (disposed) return;
    renderSwitcher();
    renderSub();
    const retry = (): void => {
      error = null;
      render();
      poller.refreshNow();
    };
    if (budget === null) {
      swap(
        body,
        error !== null
          ? errorNotice(error, { retry, signIn })
          : h("p", { class: "muted pad", role: "status" }, "Loading the budget"),
      );
      return;
    }
    const meters = modelMeters(budget);
    const accepted = costPerAccepted(budget);
    swap(
      body,
      error !== null &&
        banner(
          error instanceof ApiError && error.kind === "network"
            ? "Cannot reach the API. Showing the last figures. Retrying."
            : "The API did not answer. Showing the last figures. Retrying.",
        ),
      budget.unusable > 0 &&
        h(
          "p",
          { class: "banner", role: "status", "data-unusable": "" },
          `${formatCount(budget.unusable)} evidence ${budget.unusable === 1 ? "record" : "records"} could not be read and ${budget.unusable === 1 ? "is" : "are"} left out, so these figures may be low.`,
        ),
      hero(budget),
      h(
        "div",
        { class: "tiles" },
        tile("Settled", formatSpend(budget.settled_usd), "settled"),
        tile("Held by running work", formatSpend(budget.held_usd), "held"),
        tile("Runs this month", formatCount(budget.by_run.length), "runs"),
        tile(
          "Cost per accepted attempt",
          accepted === null ? "None yet" : formatSpend(accepted),
          "accepted",
        ),
      ),
      ...(budget.attempts === 0
        ? [
            h(
              "p",
              { class: "muted pad", "data-empty": "" },
              `No attempts were recorded in ${monthLabel(budget.month)}.`,
            ),
          ]
        : [
            h("h2", { class: "sec" }, "By model"),
            modelRows(meters),
            h("h2", { class: "sec", id: "by-run" }, "By run"),
            runTable(budget),
          ]),
    );
  };

  const tick = async (): Promise<void> => {
    for (;;) {
      const mine = generation;
      try {
        const fresh = await ctx.api.budget(month, abort.signal);
        if (disposed) return;
        if (mine !== generation) continue;
        budget = fresh;
        error = null;
        updatedAt = ctx.now();
        lastBudget.remember(ctx.email, { budget: fresh, at: updatedAt }, fresh.month);
      } catch (failure) {
        if (disposed) return;
        if (mine !== generation) continue;
        error = failure;
        render();
        throw failure;
      }
      render();
      return;
    }
  };

  const poller = new Poller({ tick, visibility: ctx.visibility, timers: ctx.timers, now: ctx.now });
  render();
  poller.start();
  const clock = (): void => {
    renderSub();
    handle = ctx.timers.setTimeout(clock, 10_000);
  };
  let handle: unknown = ctx.timers.setTimeout(clock, 10_000);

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
