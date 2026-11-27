import { ApiError, type Api } from "../api/client.ts";
import type { RunDetail, RunEvent } from "../api/types.ts";
import type { Ctx } from "../ctx.ts";
import { h, replace, type Screen } from "../dom.ts";
import { formatMoney, relativeTime, shortId } from "../format.ts";
import { Poller } from "../poll.ts";
import { pillFor } from "../runs/group.ts";
import { pageHeader, pill } from "./chrome.ts";
import { candidateCard, history, safeHttpsUrl, taskCard } from "./run-parts.ts";
import { banner, errorNotice, notice } from "./states.ts";

const MAX_EVENT_PAGES = 10;

export async function allEvents(api: Api, id: string): Promise<RunEvent[]> {
  const events: RunEvent[] = [];
  let after: string | null = null;
  for (let page = 0; page < MAX_EVENT_PAGES; page += 1) {
    const batch = await api.events(id, after);
    events.push(...batch.items);
    if (batch.next === null) break;
    after = batch.next;
  }
  return events;
}

export function runDetailScreen(ctx: Ctx, id: string): Screen {
  let detail: RunDetail | null = null;
  let events: RunEvent[] = [];
  let error: unknown = null;
  let missing = false;

  const header = pageHeader(ctx, `Run ${shortId(id)}`, "", true);
  const body = h("div", { class: "detail" });
  const el = h("div", { class: "screen" }, header.el, body);

  const signIn = (): void => {
    void ctx.session.signIn(location.pathname);
  };
  const retry = (): void => {
    error = null;
    render();
    poller.refreshNow();
  };

  const render = (): void => {
    if (missing) {
      replace(
        body,
        notice("Run not found", `The API has no run ${id}. It may have been mistyped.`, [
          { label: "Back to runs", href: "/" },
        ]),
      );
      return;
    }
    if (detail === null) {
      replace(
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
    header.title.textContent = run.project_id;
    header.sub.textContent = `${shortId(run.run_id)} · ${run.repository}@${shortId(run.source_commit)} → ${run.target_branch}`;
    header.sub.className = "sub mono";
    replace(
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
        pr !== null &&
          h(
            "a",
            { class: "btn primary", href: pr, target: "_blank", rel: "noopener noreferrer" },
            "View pull request",
          ),
      ),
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
  };

  const tick = async (): Promise<void> => {
    try {
      const [fresh, log] = await Promise.all([ctx.api.run(id), allEvents(ctx.api, id)]);
      detail = fresh;
      events = log;
      error = null;
    } catch (failure) {
      if (failure instanceof ApiError && failure.kind === "not_found") {
        missing = true;
        render();
        poller.stop();
        return;
      }
      error = failure;
      render();
      throw failure;
    }
    render();
  };

  const poller = new Poller({ tick, visibility: ctx.visibility, timers: ctx.timers, now: ctx.now });
  render();
  poller.start();
  return {
    el,
    dispose() {
      poller.stop();
    },
  };
}
