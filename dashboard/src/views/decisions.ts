import { ApiError } from "../api/client.ts";
import type { Decision } from "../api/types.ts";
import {
  choice,
  decisionKey,
  filterDecisions,
  mergeDecisions,
  toneFor,
  words,
  type DecisionFilter,
} from "../decisions/list.ts";
import type { Ctx } from "../ctx.ts";
import { h, swap, type Screen } from "../dom.ts";
import { formatClock, formatCount, formatSpend, shortId } from "../format.ts";
import { Poller } from "../poll.ts";
import { runPath } from "../router.ts";
import { pageHeader, pill } from "./chrome.ts";
import { banner, errorNotice, notice } from "./states.ts";

const FILTERS: [DecisionFilter, string][] = [
  ["all", "All"],
  ["rejected", "Rejected"],
];

function row(label: string, value: string): HTMLElement {
  return h("tr", {}, h("th", { scope: "row" }, label), h("td", {}, value));
}

export function decisionCard(item: Decision, now: number): HTMLElement {
  const chosen = choice(item);
  const cost = [
    item.ledger_usd === null ? null : formatSpend(item.ledger_usd),
    item.turns === null ? null : `${formatCount(item.turns)} turns`,
  ].filter((part): part is string => part !== null);
  return h(
    "a",
    {
      class: "card decision",
      href: runPath(item.run_id),
      "data-link": true,
      "data-key": `decision:${decisionKey(item)}`,
    },
    h(
      "span",
      { class: "row" },
      h("span", { class: "t" }, `${item.task_id} · attempt ${item.number.toString()}`),
      pill(words(item.state), toneFor(item.state)),
    ),
    h(
      "span",
      { class: "m" },
      `${item.project_id} · ${shortId(item.run_id)} · ${formatClock(item.at, now)}`,
    ),
    h(
      "table",
      { class: "facts" },
      h(
        "tbody",
        {},
        row("Route policy", item.route_policy ?? "unknown"),
        item.escalated_from !== null && row("Escalated from", item.escalated_from),
        row("Chosen", chosen ?? "no evidence kept"),
        row("Chosen by", words(item.chosen_by)),
        row("Cost · turns", cost.length > 0 ? cost.join(" · ") : "none recorded"),
      ),
    ),
    item.detail !== "" && h("span", { class: "m" }, item.detail),
  );
}

export function decisionsScreen(ctx: Ctx): Screen {
  let items: Decision[] | null = null;
  let next: string | null = null;
  let loadedMore = false;
  let loadingMore = false;
  let error: unknown = null;
  let filter: DecisionFilter = "all";
  let disposed = false;
  const abort = new AbortController();

  const header = pageHeader(
    ctx,
    "Decisions",
    "What was chosen for each attempt, and how it turned out",
  );
  const chips = h("div", { class: "chips", role: "group", "aria-label": "Show attempts" });
  const body = h("div", { class: "list" });
  const el = h("div", { class: "screen" }, header.el, chips, body);

  const signIn = (): void => {
    void ctx.session.signIn(location.pathname);
  };
  const retry = (): void => {
    error = null;
    render();
    poller.refreshNow();
  };

  const renderChips = (): void => {
    swap(
      chips,
      ...FILTERS.map(([id, label]) =>
        h(
          "button",
          {
            class: "chip",
            type: "button",
            "aria-pressed": String(filter === id),
            "data-key": `chip:${id}`,
            onclick: () => {
              filter = id;
              render();
            },
          },
          label,
        ),
      ),
    );
  };

  const renderBody = (): void => {
    if (items === null) {
      swap(
        body,
        error !== null
          ? errorNotice(error, { retry, signIn })
          : h("p", { class: "muted pad", role: "status" }, "Loading decisions"),
      );
      return;
    }
    const shown = filterDecisions(items, filter);
    const now = ctx.now();
    const empty =
      shown.length === 0 &&
      (items.length === 0
        ? notice(
            "No attempts yet",
            "Each attempt a worker makes will be listed here with the model it ran on.",
          )
        : notice(
            "Nothing here",
            next === null
              ? "No attempt was rejected."
              : "No loaded attempt was rejected. Load older attempts to look further back.",
          ));
    swap(
      body,
      error !== null &&
        banner(
          error instanceof ApiError && error.kind === "network"
            ? "Cannot reach the API. Showing the last list. Retrying."
            : "The API did not answer. Showing the last list. Retrying.",
        ),
      ...shown.map((item) => decisionCard(item, now)),
      empty,
      next !== null &&
        h(
          "button",
          {
            class: "btn more",
            type: "button",
            "data-key": "more",
            disabled: loadingMore,
            onclick: () => void loadMore(),
          },
          loadingMore ? "Loading" : "Load older",
        ),
    );
  };

  const render = (): void => {
    if (disposed) return;
    try {
      renderChips();
      renderBody();
    } catch (failure) {
      console.error("decisions render failed", failure);
      swap(body, errorNotice(failure, { retry, signIn }));
    }
  };

  const tick = async (): Promise<void> => {
    try {
      const page = await ctx.api.decisions(null, abort.signal);
      if (disposed) return;
      items = mergeDecisions(page.items, items ?? []);
      if (!loadedMore) next = page.next;
      error = null;
    } catch (failure) {
      if (disposed) return;
      error = failure;
      render();
      throw failure;
    }
    render();
  };

  const loadMore = async (): Promise<void> => {
    if (next === null || loadingMore) return;
    loadingMore = true;
    render();
    let firstNew: Decision | undefined;
    try {
      const page = await ctx.api.decisions(next, abort.signal);
      if (disposed) return;
      const held = new Set((items ?? []).map(decisionKey));
      firstNew = page.items.find((item) => !held.has(decisionKey(item)));
      items = mergeDecisions(page.items, items ?? []);
      next = page.next;
      loadedMore = true;
      error = null;
    } catch (failure) {
      if (disposed) return;
      error = failure;
    }
    loadingMore = false;
    render();
    if (firstNew !== undefined) {
      const key = `decision:${decisionKey(firstNew)}`;
      body.querySelector<HTMLElement>(`[data-key="${CSS.escape(key)}"]`)?.focus();
    }
  };

  const poller = new Poller({ tick, visibility: ctx.visibility, timers: ctx.timers, now: ctx.now });
  render();
  poller.start();
  return {
    el,
    dispose() {
      disposed = true;
      abort.abort();
      poller.stop();
    },
  };
}
