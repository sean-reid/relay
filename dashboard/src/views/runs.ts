import { ApiError } from "../api/client.ts";
import type { RunItem } from "../api/types.ts";
import type { Ctx } from "../ctx.ts";
import { h, swap, type Screen } from "../dom.ts";
import { formatMoney, relativeTime, shortId } from "../format.ts";
import { Poller } from "../poll.ts";
import {
  GROUP_ORDER,
  GROUP_TITLES,
  groupOf,
  groupRuns,
  mergeRuns,
  pillFor,
  type GroupId,
} from "../runs/group.ts";
import { runPath } from "../router.ts";
import { spendLine, spentShare, taskLine } from "../runs/summary.ts";
import { pageHeader, pill } from "./chrome.ts";
import { banner, errorNotice, notice } from "./states.ts";

type Filter = "all" | GroupId;

const FILTERS: [Filter, string][] = [
  ["all", "All"],
  ["needs_you", "Needs you"],
  ["active", "Active"],
  ["finished", "Finished"],
];

export function runCard(item: RunItem, now: number): HTMLElement {
  const { run, summary } = item;
  const group = groupOf(run.state);
  const finished = group === "finished";
  const { label, tone } = pillFor(run.state);
  const money = h(
    "span",
    { class: "row m spend" },
    h(
      "span",
      {},
      summary === null
        ? `${formatMoney(run.budget_total_usd)} run budget`
        : spendLine(summary, run.budget_total_usd),
    ),
    h(
      "span",
      {},
      finished
        ? `updated ${relativeTime(run.updated_at, now)}`
        : `deadline ${relativeTime(run.deadline_at, now)}`,
    ),
  );
  if (summary !== null) {
    const share = Math.round(spentShare(summary, run.budget_total_usd) * 100);
    money.style.setProperty("--spent", `${share}%`);
  }
  return h(
    "a",
    {
      class: "card run-card",
      href: runPath(run.run_id),
      "data-link": true,
      "data-key": `run:${run.run_id}`,
    },
    h("span", { class: "row" }, h("span", { class: "t" }, run.project_id), pill(label, tone)),
    h("span", { class: "m" }, `${run.repository} · ${run.target_branch} · ${shortId(run.run_id)}`),
    (summary !== null || !finished) &&
      h("span", { class: "m counts" }, summary === null ? null : taskLine(summary)),
    money,
    (summary?.blocker || group === "needs_you") &&
      h(
        "span",
        {
          class: group === "needs_you" ? "run-blocker reserve" : "run-blocker",
          title: summary?.blocker ?? undefined,
        },
        summary?.blocker,
      ),
  );
}

export function runsScreen(ctx: Ctx): Screen {
  let runs: RunItem[] | null = null;
  let next: string | null = null;
  let loadedMore = false;
  let loadingMore = false;
  let error: unknown = null;
  let filter: Filter = "all";
  let updatedAt: number | null = null;
  let lastGood: number | null = null;
  let disposed = false;
  const abort = new AbortController();

  const header = pageHeader(ctx, "Runs", ctx.email);
  const chips = h("div", { class: "chips", role: "group", "aria-label": "Show runs" });
  const body = h("div", { class: "list" });
  const el = h("div", { class: "screen" }, header.el, chips, body);

  const refreshSub = (): void => {
    const age =
      updatedAt === null
        ? "loading"
        : `updated ${relativeTime(new Date(updatedAt).toISOString(), ctx.now())}`;
    header.sub.textContent = `${ctx.email} · ${age}`;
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

  const retry = (): void => {
    error = null;
    render();
    poller.refreshNow();
  };

  const signIn = (): void => {
    void ctx.session.signIn(location.pathname);
  };

  const bannerText = (failure: unknown): string => {
    const when =
      lastGood === null
        ? ""
        : ` Showing the list from ${relativeTime(new Date(lastGood).toISOString(), ctx.now())}.`;
    if (failure instanceof ApiError && failure.kind === "throttled") {
      return `The API asked for a pause.${when}`;
    }
    if (failure instanceof ApiError && failure.kind === "network") {
      return `Cannot reach the API.${when} Retrying.`;
    }
    const text = failure instanceof Error ? failure.message : "The API failed";
    return `${text}${when} Retrying.`;
  };

  const renderBody = (): void => {
    if (runs === null) {
      swap(
        body,
        error !== null
          ? errorNotice(error, { retry, signIn })
          : h("p", { class: "muted pad", role: "status" }, "Loading runs"),
      );
      return;
    }
    const grouped = groupRuns(runs);
    const now = ctx.now();
    const shown = GROUP_ORDER.filter((id) => filter === "all" || filter === id);
    const sections = shown.flatMap((id) => {
      const items = grouped[id];
      if (items.length === 0) return [];
      return [
        h(
          "section",
          { class: "group", "aria-labelledby": `group-${id}` },
          h("h2", { class: "sec", id: `group-${id}` }, GROUP_TITLES[id]),
          ...items.map((item) => runCard(item, now)),
        ),
      ];
    });
    const empty =
      sections.length === 0 &&
      (runs.length === 0
        ? notice(
            "No runs yet",
            "Submit a handoff with agentctl submit and its run will show up here.",
          )
        : notice(
            "Nothing here",
            `No runs are ${GROUP_TITLES[filter as GroupId].toLowerCase()} right now.`,
          ));
    swap(
      body,
      error !== null && banner(bannerText(error)),
      ...sections,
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
          loadingMore ? "Loading" : "Load older runs",
        ),
    );
  };

  const render = (): void => {
    if (disposed) return;
    try {
      renderChips();
      renderBody();
    } catch (failure) {
      console.error("runs render failed", failure);
      swap(body, errorNotice(failure, { retry, signIn }));
    }
  };

  const tick = async (): Promise<void> => {
    try {
      const page = await ctx.api.runs(null, abort.signal);
      if (disposed) return;
      runs = mergeRuns(page.items, runs ?? []);
      if (!loadedMore) next = page.next;
      error = null;
      updatedAt = ctx.now();
      lastGood = updatedAt;
    } catch (failure) {
      if (disposed) return;
      error = failure;
      render();
      throw failure;
    }
    refreshSub();
    render();
  };

  const loadMore = async (): Promise<void> => {
    if (next === null || loadingMore) return;
    loadingMore = true;
    render();
    let firstNew: string | undefined;
    try {
      const page = await ctx.api.runs(next, abort.signal);
      if (disposed) return;
      const before = new Set((runs ?? []).map((item) => item.run.run_id));
      const fresh = page.items.filter((item) => !before.has(item.run.run_id));
      runs = [...(runs ?? []), ...fresh];
      next = page.next;
      loadedMore = true;
      error = null;
      firstNew = fresh[0]?.run.run_id;
    } catch (failure) {
      if (disposed) return;
      error = failure;
    }
    loadingMore = false;
    render();
    if (firstNew !== undefined) {
      body.querySelector<HTMLElement>(`[data-key="${CSS.escape(`run:${firstNew}`)}"]`)?.focus();
    }
  };

  const poller = new Poller({
    tick,
    visibility: ctx.visibility,
    timers: ctx.timers,
    now: ctx.now,
  });

  render();
  poller.start();
  let handle: unknown = null;
  const clock = (): void => {
    refreshSub();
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
