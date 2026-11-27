import { ApiError } from "../api/client.ts";
import type { RunRecord } from "../api/types.ts";
import type { Ctx } from "../ctx.ts";
import { h, replace, type Screen } from "../dom.ts";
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
import { pageHeader, pill } from "./chrome.ts";
import { banner, errorNotice, notice } from "./states.ts";

type Filter = "all" | GroupId;

const FILTERS: [Filter, string][] = [
  ["all", "All"],
  ["needs_you", "Needs you"],
  ["active", "Active"],
  ["finished", "Finished"],
];

export function runCard(run: RunRecord, now: number): HTMLElement {
  const finished = groupOf(run.state) === "finished";
  const { label, tone } = pillFor(run.state);
  return h(
    "a",
    { class: "card run-card", href: runPath(run.run_id), "data-link": true },
    h("span", { class: "row" }, h("span", { class: "t" }, run.project_id), pill(label, tone)),
    h("span", { class: "m" }, `${run.repository} · ${run.target_branch} · ${shortId(run.run_id)}`),
    h(
      "span",
      { class: "row m" },
      h("span", {}, `${formatMoney(run.budget_total_usd)} run budget`),
      h(
        "span",
        {},
        finished
          ? `updated ${relativeTime(run.updated_at, now)}`
          : `deadline ${relativeTime(run.deadline_at, now)}`,
      ),
    ),
  );
}

export function runsScreen(ctx: Ctx): Screen {
  let runs: RunRecord[] | null = null;
  let next: string | null = null;
  let loadedMore = false;
  let loadingMore = false;
  let error: unknown = null;
  let filter: Filter = "all";
  let updatedAt: number | null = null;
  let lastGood: number | null = null;

  const header = pageHeader(ctx, "Runs", ctx.email);
  const chips = h("div", { class: "chips", role: "group", "aria-label": "Show runs" });
  const body = h("div", { class: "list" });
  const el = h("div", { class: "screen" }, header.el, chips, body);

  const sub = (): string => {
    const age =
      updatedAt === null
        ? "loading"
        : `updated ${relativeTime(new Date(updatedAt).toISOString(), ctx.now())}`;
    return `${ctx.email} · ${age}`;
  };
  const refreshSub = (): void => {
    header.sub.textContent = sub();
  };

  const renderChips = (): void => {
    replace(
      chips,
      ...FILTERS.map(([id, label]) =>
        h(
          "button",
          {
            class: "chip",
            type: "button",
            "aria-pressed": String(filter === id),
            onclick: () => {
              filter = id;
              renderChips();
              renderBody();
            },
          },
          label,
        ),
      ),
    );
  };

  const retry = (): void => {
    error = null;
    renderBody();
    poller.refreshNow();
  };

  const signIn = (): void => {
    void ctx.session.signIn(location.pathname);
  };

  const renderBody = (focusFirstOf?: ReadonlySet<string>): void => {
    if (runs === null) {
      if (error !== null) replace(body, errorNotice(error, { retry, signIn }));
      else replace(body, h("p", { class: "muted pad", role: "status" }, "Loading runs"));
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
          ...items.map((run) => runCard(run, now)),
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
    replace(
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
            disabled: loadingMore,
            onclick: () => void loadMore(),
          },
          loadingMore ? "Loading" : "Load older runs",
        ),
    );
    if (focusFirstOf) {
      const target = [...body.querySelectorAll<HTMLElement>(".run-card")].find((card) =>
        focusFirstOf.has(card.getAttribute("href") ?? ""),
      );
      target?.focus();
    }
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

  const tick = async (): Promise<void> => {
    try {
      const page = await ctx.api.runs(null);
      runs = mergeRuns(page.items, runs ?? []);
      if (!loadedMore) next = page.next;
      error = null;
      updatedAt = ctx.now();
      lastGood = updatedAt;
    } catch (failure) {
      error = failure;
      renderBody();
      throw failure;
    }
    refreshSub();
    renderBody();
  };

  const loadMore = async (): Promise<void> => {
    if (next === null || loadingMore) return;
    loadingMore = true;
    renderBody();
    try {
      const page = await ctx.api.runs(next);
      const before = new Set((runs ?? []).map((run) => runPath(run.run_id)));
      const fresh = page.items.filter((run) => !before.has(runPath(run.run_id)));
      runs = [...(runs ?? []), ...fresh];
      next = page.next;
      loadedMore = true;
      error = null;
      loadingMore = false;
      renderBody(new Set(fresh.slice(0, 1).map((run) => runPath(run.run_id))));
    } catch (failure) {
      error = failure;
      loadingMore = false;
      renderBody();
    }
  };

  const poller = new Poller({
    tick,
    visibility: ctx.visibility,
    timers: ctx.timers,
    now: ctx.now,
  });

  renderChips();
  renderBody();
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
      poller.stop();
      ctx.timers.clearTimeout(handle);
    },
  };
}
