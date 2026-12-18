import { ApiError } from "../api/client.ts";
import type { RunItem, WorkerStatus } from "../api/types.ts";
import type { Ctx } from "../ctx.ts";
import { h, swap, type Screen } from "../dom.ts";
import { relativeTime } from "../format.ts";
import { memo } from "../memo.ts";
import { Poller } from "../poll.ts";
import {
  GROUP_ORDER,
  GROUP_TITLES,
  groupRuns,
  mergeRuns,
  pillFor,
  type GroupId,
} from "../runs/group.ts";
import { runPath } from "../router.ts";
import { cardText } from "../runs/card.ts";
import { damagedToShow } from "../runs/damaged.ts";
import { pageHeader, pill } from "./chrome.ts";
import { banner, errorNotice, notice } from "./states.ts";
import { storeSwitch } from "./store-switch.ts";
import { workerLine } from "../worker/line.ts";
import { slotRows } from "../worker/slots.ts";
import { workerNote } from "./worker-note.ts";
import { workerSlots } from "./worker-slots.ts";

type Filter = "all" | GroupId;

const FILTERS: [Filter, string][] = [
  ["all", "All"],
  ["needs_you", "Needs you"],
  ["active", "Active"],
  ["finished", "Finished"],
];

export function runCard(item: RunItem, now: number): HTMLElement {
  const { run } = item;
  const { label, tone } = pillFor(run.state);
  const text = cardText(item, now);
  const money = h(
    "span",
    { class: text.bar === null ? "row m" : "row m metered" },
    h("span", {}, text.money),
    h("span", {}, text.when),
  );
  if (text.bar !== null) {
    const bar = h("i", { class: text.bar.over ? "bar over" : "bar", "aria-hidden": "true" });
    bar.style.width = `${text.bar.percent}%`;
    money.append(bar);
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
    h("span", { class: "m" }, text.meta),
    text.counts !== null && h("span", { class: "m counts" }, text.counts),
    money,
    text.blocker !== null && h("span", { class: "run-blocker" }, text.blocker),
  );
}

export function damagedCard(runId: string): HTMLElement {
  return h(
    "div",
    { class: "card run-card damaged", "data-key": `damaged:${runId}` },
    h("span", { class: "row" }, h("span", { class: "t" }, runId), pill("damaged", "bad")),
    h("span", { class: "m" }, "The API cannot read this run's record, so it shows no details."),
  );
}

interface Kept {
  runs: RunItem[];
  next: string | null;
  damaged: string[];
  at: number;
}

const lastRuns = memo<Kept>("runs");

export function runsScreen(ctx: Ctx): Screen {
  const kept = lastRuns.recall(ctx.email);
  let runs: RunItem[] | null = kept?.runs ?? null;
  let next: string | null = kept?.next ?? null;
  let firstDamaged: string[] = kept?.damaged ?? [];
  let olderDamaged: string[] = [];
  let loadedMore = false;
  let loadingMore = false;
  let error: unknown = null;
  let filter: Filter = "all";
  let updatedAt: number | null = kept?.at ?? null;
  let worker: WorkerStatus | null = null;
  let lastGood: number | null = kept?.at ?? null;
  let disposed = false;
  const abort = new AbortController();

  const header = pageHeader(ctx, "Runs", ctx.email);
  header.sub.classList.add("account");
  const chips = h("div", { class: "chips", role: "group", "aria-label": "Show runs" });
  const body = h("div", { class: "list" });
  const hold = h("div");
  const live = h("div", { class: "sr-only", role: "status", "aria-live": "polite" });
  const note = workerNote();
  const slots = workerSlots();
  const el = h("div", { class: "screen" }, header.el, hold, note.el, slots.el, chips, body, live);
  let focusKey: string | null = null;
  const everything = storeSwitch({
    api: ctx.api,
    signal: abort.signal,
    render: () => {
      render();
    },
    focus: (key) => {
      focusKey = key;
    },
    say: (text) => {
      live.textContent = text;
    },
    signIn: () => {
      void ctx.session.signIn(location.pathname);
    },
  });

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

  const renderHold = (): void => {
    const { bar, rest, said } = everything.area(ctx.now());
    swap(hold, bar, ...rest);
    if (said !== null) live.textContent = said;
    if (focusKey !== null) {
      el.querySelector<HTMLElement>(`[data-key="${focusKey}"]`)?.focus({ preventScroll: true });
      focusKey = null;
    }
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
    const damaged = damagedToShow(firstDamaged, olderDamaged, runs);
    const damagedSection =
      damaged.length > 0 && (filter === "all" || filter === "needs_you")
        ? [
            h(
              "section",
              { class: "group", "aria-labelledby": "group-damaged" },
              h("h2", { class: "sec", id: "group-damaged" }, "Damaged"),
              ...damaged.map(damagedCard),
            ),
          ]
        : [];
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
    sections.unshift(...damagedSection);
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
      renderHold();
      note.show(workerLine(worker, runs, ctx.now()));
      slots.show(slotRows(worker, runs, ctx.now()));
      renderChips();
      renderBody();
    } catch (failure) {
      console.error("runs render failed", failure);
      swap(body, errorNotice(failure, { retry, signIn }));
    }
  };

  const keep = (): void => {
    if (runs !== null && lastGood !== null) {
      lastRuns.remember(ctx.email, { runs, next, damaged: firstDamaged, at: lastGood });
    }
  };

  const finish = async (
    token: ReturnType<typeof everything.begin>,
    switched: Promise<Awaited<ReturnType<typeof ctx.api.storeControl>> | undefined>,
    status: Promise<WorkerStatus | null>,
  ): Promise<void> => {
    const [held, state] = await Promise.all([switched, status]);
    if (disposed) return;
    everything.read(token, held);
    worker = state;
    keep();
    render();
  };

  const tick = async (): Promise<void> => {
    try {
      const token = everything.begin();
      const switched = ctx.api.storeControl(abort.signal).catch(() => undefined);
      const status = ctx.api.worker(abort.signal).catch(() => null);
      const page = await ctx.api.runs(null, abort.signal);
      if (disposed) return;
      runs = mergeRuns(page.items, runs ?? []);
      if (!loadedMore) next = page.next;
      firstDamaged = page.damaged;
      if (!loadedMore) olderDamaged = [];
      error = null;
      updatedAt = ctx.now();
      lastGood = updatedAt;
      keep();
      refreshSub();
      render();
      await finish(token, switched, status);
    } catch (failure) {
      if (disposed) return;
      error = failure;
      render();
      throw failure;
    }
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
      olderDamaged = [...new Set([...olderDamaged, ...page.damaged])];
      loadedMore = true;
      error = null;
      keep();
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

  if (kept !== undefined) refreshSub();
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
