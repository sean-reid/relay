import { ApiError, EVENT_PAGE } from "../api/client.ts";
import type { RunDetail, RunEvent } from "../api/types.ts";
import type { Ctx } from "../ctx.ts";
import { h, swap, type Screen } from "../dom.ts";
import { formatMoney, relativeTime, shortId } from "../format.ts";
import { Poller } from "../poll.ts";
import {
  announcement,
  publishBranch,
  publishView,
  runMoved,
  type PublishView,
} from "../publish/state.ts";
import { pillFor } from "../runs/group.ts";
import { pageHeader, pill } from "./chrome.ts";
import { publishPanel } from "./publish-panel.ts";
import { candidateCard, history, safeHttpsUrl, taskCard } from "./run-parts.ts";
import { banner, errorNotice, notice } from "./states.ts";

const MAX_EVENT_PAGES = 50;

export function runDetailScreen(ctx: Ctx, id: string): Screen {
  let detail: RunDetail | null = null;
  let events: RunEvent[] = [];
  let error: unknown = null;
  let missing = false;
  let cursor: string | null = null;
  let disposed = false;
  const abort = new AbortController();
  let confirming = false;
  let sending = false;
  let publishError: unknown = null;
  let lastView: PublishView | null = null;
  let focusKey: string | null = null;

  const header = pageHeader(ctx, `Run ${shortId(id)}`, "", true);
  const body = h("div", { class: "detail" });
  const live = h("div", { class: "sr-only", role: "status", "aria-live": "polite" });
  const el = h("div", { class: "screen" }, header.el, body, live);

  const signIn = (): void => {
    void ctx.session.signIn(location.pathname);
  };
  const retry = (): void => {
    error = null;
    safeRender();
    poller.refreshNow();
  };

  const send = async (): Promise<void> => {
    if (detail === null || sending) return;
    sending = true;
    publishError = null;
    safeRender();
    try {
      const answer = await ctx.api.publish(id, detail.run.version, abort.signal);
      if (disposed) return;
      detail = { ...detail, run: answer.run, publish_request: answer.publish_request };
      focusKey = "publish-status";
      poller.refreshNow();
    } catch (failure) {
      if (disposed) return;
      if (runMoved(failure)) await tick().catch(() => undefined);
      else publishError = failure;
    } finally {
      sending = false;
      confirming = false;
      safeRender();
    }
  };
  const ask = (): void => {
    confirming = true;
    focusKey = "confirm";
    safeRender();
  };
  const cancel = (): void => {
    confirming = false;
    focusKey = "publish";
    safeRender();
  };

  const render = (): void => {
    if (missing) {
      swap(
        body,
        notice("Run not found", `The API has no run ${id}. It may have been mistyped.`, [
          { label: "Back to runs", href: "/" },
        ]),
      );
      return;
    }
    if (detail === null) {
      swap(
        body,
        error !== null
          ? errorNotice(error, { retry, signIn })
          : h("p", { class: "muted pad", role: "status" }, "Loading run"),
      );
      return;
    }
    const { run } = detail;
    const now = ctx.now();
    const { label, tone } = pillFor(run.state);
    const pr = safeHttpsUrl(detail.pull_request);
    const view = publishView(detail);
    if (view.kind !== "ready") confirming = false;
    header.title.textContent = run.project_id;
    header.sub.textContent = `${shortId(run.run_id)} · ${run.repository}@${shortId(run.source_commit)} → ${run.target_branch}`;
    header.sub.className = "sub mono";
    swap(
      body,
      error !== null &&
        banner(
          error instanceof ApiError && error.kind === "network"
            ? "Cannot reach the API. Showing the last copy of this run. Retrying."
            : "The API did not answer. Showing the last copy of this run. Retrying.",
        ),
      h(
        "section",
        { class: "card", "aria-label": "State" },
        h(
          "div",
          { class: "row" },
          pill(label, tone),
          h("span", { class: "m" }, `updated ${relativeTime(run.updated_at, now)}`),
        ),
        h("p", { class: "m" }, `${formatMoney(run.budget_total_usd)} run budget`),
        ...publishPanel({
          view,
          repository: run.repository,
          branch: publishBranch(run.run_id),
          now,
          confirming,
          sending,
          ask,
          confirm: () => void send(),
          cancel,
          retry: () => void send(),
        }),
        pr !== null &&
          h(
            "a",
            {
              class: "btn primary",
              href: pr,
              target: "_blank",
              rel: "noopener noreferrer",
              "data-key": "pull-request",
            },
            "View pull request",
          ),
      ),
      publishError !== null &&
        errorNotice(publishError, {
          retry: () => void send(),
          signIn,
        }),
      h("h2", { class: "sec" }, "Tasks"),
      ...(detail.tasks.length > 0
        ? detail.tasks.map(taskCard)
        : [h("p", { class: "muted pad" }, "No tasks are recorded for this run.")]),
      ...(detail.candidate === null
        ? []
        : [h("h2", { class: "sec" }, "Candidate"), candidateCard(detail.candidate)]),
      h("h2", { class: "sec" }, "History"),
      events.length > 0 ? history(events, now) : h("p", { class: "muted pad" }, "No events yet."),
    );
    const said = announcement(lastView, view, pr !== null);
    if (said !== null) live.textContent = said;
    lastView = view;
    if (focusKey !== null) {
      body.querySelector<HTMLElement>(`[data-key="${focusKey}"]`)?.focus({ preventScroll: true });
      focusKey = null;
    }
  };

  const safeRender = (): void => {
    if (disposed) return;
    try {
      render();
    } catch (failure) {
      console.error("run render failed", failure);
      swap(body, errorNotice(failure, { retry, signIn }));
    }
  };

  const fetchEvents = async (): Promise<void> => {
    for (let page = 0; page < MAX_EVENT_PAGES; page += 1) {
      const batch = await ctx.api.events(id, cursor, abort.signal);
      if (disposed) return;
      const known = new Set(events.map((event) => event.event_id));
      events = [...events, ...batch.items.filter((event) => !known.has(event.event_id))];
      cursor = batch.next ?? cursor;
      if (batch.items.length < EVENT_PAGE) return;
    }
  };

  const tick = async (): Promise<void> => {
    try {
      const [fresh] = await Promise.all([ctx.api.run(id, abort.signal), fetchEvents()]);
      if (disposed) return;
      detail = fresh;
      error = null;
    } catch (failure) {
      if (disposed) return;
      if (failure instanceof ApiError && failure.kind === "not_found") {
        missing = true;
        safeRender();
        poller.stop();
        return;
      }
      error = failure;
      safeRender();
      throw failure;
    }
    safeRender();
  };

  const poller = new Poller({ tick, visibility: ctx.visibility, timers: ctx.timers, now: ctx.now });
  safeRender();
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
