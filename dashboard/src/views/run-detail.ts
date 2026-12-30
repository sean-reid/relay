import { ApiError, EVENT_PAGE } from "../api/client.ts";
import {
  isDamaged,
  type DamagedRun,
  type RunAnswer,
  type RunDetail,
  type RunEvent,
  type RunTask,
  type StoreControl,
} from "../api/types.ts";
import { holdLine, storeAnnouncement, storeView, type StoreView } from "../control/state.ts";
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
import { DAMAGED_LINE, taskRows, UNTRIED_LINE, type TaskRow } from "../runs/carry.ts";
import { poolText } from "../runs/escalation.ts";
import { sourceText } from "../runs/estimate.ts";
import { whatHappened } from "../runs/failure.ts";
import { groupOf, pillFor } from "../runs/group.ts";
import { here } from "../router.ts";
import { checkLogs, type CheckLogs } from "./check-log.ts";
import { pageHeader, pill } from "./chrome.ts";
import { publishPanel } from "./publish-panel.ts";
import { runControls } from "./run-controls.ts";
import {
  damagedCardState,
  damagedHeading,
  damagedTarget,
  offerFor,
  readable,
} from "./run-damaged.ts";
import { emptyDraft, takesHints, type HintDraft } from "../hints/state.ts";
import { damagedLine, questionAnchor } from "../questions/state.ts";
import { taskQuestions } from "./question-history.ts";
import { taskHints, type HintHooks } from "./task-hints.ts";
import { candidateCard, history, safeHttpsUrl, taskCard, type TaskContext } from "./run-parts.ts";
import { breakerSection } from "./run-breaker.ts";
import { banner, errorNotice, notice } from "./states.ts";

const MAX_EVENT_PAGES = 50;

function keyed(notice: HTMLElement): HTMLElement {
  notice.tabIndex = -1;
  notice.dataset["key"] = "publish-error";
  return notice;
}

function otherQuestions(detail: RunDetail, now: number): HTMLElement[] {
  const known = new Set(detail.tasks.map((task) => task.id));
  const strays = detail.questions.filter((asked) => !known.has(asked.task_id));
  const found = taskQuestions(strays, now);
  return found === null
    ? []
    : [h("h2", { class: "sec" }, "Other questions"), h("div", { class: "card" }, found)];
}

/** The way to the oldest open question, while the run can still take an answer. */
function answerButton({ run, questions }: RunDetail): HTMLElement | null {
  if (groupOf(run.state) === "finished") return null;
  const open = questions
    .filter((question) => question.state === "pending")
    .sort((a, b) => Date.parse(a.asked_at) - Date.parse(b.asked_at));
  const [oldest] = open;
  if (oldest === undefined) return null;
  return h(
    "a",
    {
      class: "btn primary",
      href: `/questions#${questionAnchor(oldest)}`,
      "data-link": true,
      "data-key": "answer",
    },
    open.length === 1 ? "Answer 1 question" : `Answer ${open.length} questions`,
  );
}

function taskRow(
  detail: RunDetail,
  { task, subs }: TaskRow,
  now: number,
  hints: { draftOf: (taskId: string) => HintDraft; hooks: HintHooks },
  logs: CheckLogs,
): HTMLElement {
  const { carry, estimate, escalation: pool, questions } = detail;
  const card = (each: RunTask, extra: TaskContext = {}): HTMLElement =>
    taskCard(
      each,
      taskQuestions(
        questions.filter((item) => item.task_id === each.id),
        now,
      ),
      pool,
      {
        carry,
        estimate,
        runId: detail.run.run_id,
        hints: taskHints(
          each,
          detail.hints.filter((item) => item.task_id === each.id),
          takesHints(each, detail.run.state),
          hints.draftOf(each.id),
          now,
          hints.hooks,
        ),
        output: (attempt) => logs.lines(each.id, attempt),
        ...extra,
      },
    );
  const joined = task.record?.joined_by;
  return card(task, {
    subs: subs.map((sub) => card(sub, { joins: sub.id === joined ? task.id : null })),
  });
}

export function runDetailScreen(ctx: Ctx, id: string): Screen {
  let detail: RunAnswer | null = null;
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
  let store: StoreControl | null = null;
  let lastStore: StoreView | null = null;
  let focusKey: string | null = null;
  let started = 0;
  let floor = 0;

  const header = pageHeader(ctx, `Run ${shortId(id)}`, "", true);
  const body = h("div", { class: "detail" });
  const live = h("div", { class: "sr-only", role: "status", "aria-live": "polite" });
  const el = h("div", { class: "screen" }, header.el, body, live);

  const signIn = (): void => {
    void ctx.session.signIn(here());
  };
  const retry = (): void => {
    error = null;
    safeRender();
    poller.refreshNow();
  };

  const say = (text: string): void => {
    live.textContent = text;
  };

  const focusAfter = (): string | null => {
    switch (readable(detail) ? publishView(detail).kind : "none") {
      case "ready":
        return "publish";
      case "pending":
        return "publish-status";
      case "failed":
        return "retry";
      default:
        return null;
    }
  };

  const send = async (): Promise<void> => {
    if (!readable(detail) || sending) return;
    sending = true;
    publishError = null;
    say("Sending the publish request.");
    safeRender();
    let failure: unknown = null;
    try {
      const answer = await ctx.api.publish(id, detail.run.version, abort.signal);
      floor = started;
      if (disposed) return;
      if (readable(detail)) {
        detail = { ...detail, run: answer.run, publish_request: answer.publish_request };
      }
    } catch (caught) {
      floor = started;
      if (disposed) return;
      failure = caught;
    }
    const kept = failure !== null && !runMoved(failure);
    if (!kept) await tick().catch(() => undefined);
    if (abort.signal.aborted) return;
    sending = false;
    confirming = false;
    if (kept) {
      publishError = failure;
      say(`The publish request failed. ${failure instanceof Error ? failure.message : ""}`.trim());
      focusKey = "publish-error";
    } else {
      focusKey = focusAfter();
    }
    safeRender();
  };
  const ask = (): void => {
    if (sending) return;
    publishError = null;
    confirming = true;
    focusKey = "confirm-text";
    safeRender();
  };
  const cancel = (): void => {
    if (sending) return;
    confirming = false;
    focusKey = "publish";
    safeRender();
  };
  const retryPublish = (): void => {
    publishError = null;
    if (readable(detail) && publishView(detail).kind === "ready") ask();
    else void send();
  };

  const drafts = new Map<string, HintDraft>();
  const draftOf = (taskId: string): HintDraft => {
    const found = drafts.get(taskId) ?? emptyDraft();
    drafts.set(taskId, found);
    return found;
  };
  const hintHooks: HintHooks = {
    change: (taskId, text) => {
      const draft = draftOf(taskId);
      draft.text = text;
      draft.error = null;
      safeRender();
    },
    send: (taskId) => {
      void sendHint(taskId);
    },
    signIn,
  };
  const sendHint = async (taskId: string): Promise<void> => {
    const draft = draftOf(taskId);
    if (!readable(detail) || draft.sending) return;
    draft.sending = true;
    draft.error = null;
    say(`Sending the hint to ${taskId}.`);
    safeRender();
    try {
      await ctx.api.hint(id, taskId, draft.text, abort.signal);
      floor = started;
      if (disposed) return;
      draft.text = "";
      say(`The hint was sent to ${taskId}. Its next attempt starts with it.`);
      await tick().catch(() => undefined);
    } catch (caught) {
      floor = started;
      if (disposed) return;
      draft.error = caught;
      say(`The hint was not sent. ${caught instanceof Error ? caught.message : ""}`.trim());
    }
    if (abort.signal.aborted) return;
    draft.sending = false;
    focusKey = `hint-text:${taskId}`;
    safeRender();
  };

  const controls = runControls({
    api: ctx.api,
    id,
    signal: abort.signal,
    detail: () => {
      if (detail === null) return null;
      return isDamaged(detail) ? damagedTarget(detail) : detail;
    },
    apply: ({ control }) => {
      floor = started;
      if (detail !== null) detail = { ...detail, control };
    },
    fence: () => {
      floor = started;
    },
    reload: () => tick(),
    render: () => {
      safeRender();
    },
    focus: (key) => {
      focusKey = key;
    },
    say,
    signIn,
  });

  const logs = checkLogs({
    api: ctx.api,
    runId: id,
    signal: abort.signal,
    render: () => {
      safeRender();
    },
    focus: (key) => {
      focusKey = key;
    },
    say,
    signIn,
  });

  const lostFocus = (): void => {
    for (const key of ["publish", "retry", "publish-status", "state"]) {
      const next = body.querySelector<HTMLElement>(`[data-key="${key}"]`);
      if (next !== null) {
        next.focus({ preventScroll: true });
        return;
      }
    }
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
    if (isDamaged(detail)) {
      renderDamaged(detail);
      return;
    }
    const { run, escalation: pool, estimate } = detail;
    const source = estimate === null ? null : sourceText(estimate);
    const now = ctx.now();
    const { label, tone } = pillFor(run.state);
    const pr = safeHttpsUrl(detail.pull_request);
    const view = publishView(detail);
    const held = storeView(store);
    const holding = holdLine(held, now);
    const control = controls.render(detail, now);
    if (view.kind !== "ready") confirming = false;
    if (lastView !== null && lastView.kind !== view.kind) publishError = null;
    const happened = whatHappened(detail, events);
    header.title.textContent = run.project_id;
    document.title = `${run.project_id} - relay`;
    header.sub.textContent = `${shortId(run.run_id)} · ${run.repository}@${shortId(run.source_commit)} → ${run.target_branch}`;
    header.sub.className = "sub mono";
    const focused = focusedKey();
    swap(
      body,
      staleBanner(),
      holding !== null && h("p", { class: "banner hold", "data-key": "hold" }, holding),
      h(
        "section",
        { class: "card", "aria-label": "State", tabindex: "-1", "data-key": "state" },
        h(
          "div",
          { class: "row" },
          pill(label, tone),
          h("span", { class: "m" }, `updated ${relativeTime(run.updated_at, now)}`),
        ),
        happened !== null &&
          h("p", { class: "blocker", "data-key": "happened" }, `What happened: ${happened}`),
        answerButton(detail),
        h(
          "p",
          { class: "m" },
          pool === null
            ? `${formatMoney(run.budget_total_usd)} run budget`
            : `Gross ceiling ${formatMoney(run.budget_total_usd)}, pool included`,
        ),
        pool !== null && h("p", { class: "m", "data-key": "pool" }, poolText(pool)),
        source !== null && h("p", { class: "m", "data-key": "estimate-source" }, source),
        detail.carry?.merge_untried === true &&
          h("p", { class: "m", "data-key": "untried" }, UNTRIED_LINE),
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
        ...control.section,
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
      control.notice,
      publishError !== null && keyed(errorNotice(publishError, { retry: retryPublish, signIn })),
      damagedLine(detail.damaged) !== null &&
        h("p", { class: "banner", "data-key": "damaged" }, damagedLine(detail.damaged)),
      detail.carry_damaged &&
        h("p", { class: "banner", "data-key": "carry-damaged" }, DAMAGED_LINE),
      h("h2", { class: "sec" }, "Tasks"),
      ...(detail.tasks.length > 0
        ? taskRows(detail.tasks).map((row) =>
            taskRow(detail as RunDetail, row, now, { draftOf, hooks: hintHooks }, logs),
          )
        : [h("p", { class: "muted pad" }, "No tasks are recorded for this run.")]),
      ...otherQuestions(detail, now),
      ...(detail.candidate === null
        ? []
        : [h("h2", { class: "sec" }, "Candidate"), candidateCard(detail.candidate)]),
      ...breakerSection(detail),
      h("h2", { class: "sec" }, "History"),
      events.length > 0 ? history(events, now) : h("p", { class: "muted pad" }, "No events yet."),
    );
    logs.restore();
    announce(announcement(lastView, view, pr !== null), control.said, held);
    lastView = view;
    refocus(focused);
  };

  const focusedKey = (): string | null => {
    const active = document.activeElement;
    return active instanceof HTMLElement && body.contains(active)
      ? (active.closest<HTMLElement>("[data-key]")?.dataset["key"] ?? null)
      : null;
  };

  const staleBanner = (): HTMLElement | false =>
    error !== null &&
    banner(
      error instanceof ApiError && error.kind === "network"
        ? "Cannot reach the API. Showing the last copy of this run. Retrying."
        : "The API did not answer. Showing the last copy of this run. Retrying.",
    );

  const announce = (published: string | null, controlled: string | null, held: StoreView): void => {
    const said = [published, controlled, storeAnnouncement(lastStore, held)].filter(
      (words) => words !== null,
    );
    if (said.length > 0) live.textContent = said.join(" ");
    lastStore = held;
  };

  const refocus = (focused: string | null): void => {
    if (focusKey !== null) {
      body.querySelector<HTMLElement>(`[data-key="${focusKey}"]`)?.focus({ preventScroll: true });
      focusKey = null;
    } else if (focused !== null && !body.contains(document.activeElement)) {
      lostFocus();
    }
  };

  const renderDamaged = (found: DamagedRun): void => {
    const now = ctx.now();
    const held = storeView(store);
    const holding = holdLine(held, now);
    const target = damagedTarget(found);
    const control = target === null ? null : controls.render(target, now, offerFor(found));
    const { title, sub } = damagedHeading(found.run);
    confirming = false;
    lastView = null;
    header.title.textContent = title;
    header.sub.textContent = sub;
    header.sub.className = "sub mono";
    document.title = `${title} - relay`;
    const focused = focusedKey();
    swap(
      body,
      staleBanner(),
      holding !== null && h("p", { class: "banner hold", "data-key": "hold" }, holding),
      damagedCardState(found, control?.section ?? []),
      control?.notice ?? null,
      ...(events.length > 0 ? [h("h2", { class: "sec" }, "History"), history(events, now)] : []),
    );
    announce(null, control?.said ?? null, held);
    refocus(focused);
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
    started += 1;
    const mine = started;
    try {
      const [fresh, switched, missed] = await Promise.all([
        ctx.api.run(id, abort.signal),
        ctx.api.storeControl(abort.signal).catch(() => undefined),
        fetchEvents().then(
          () => null,
          (failure: unknown) => ({ failure }),
        ),
      ]);
      if (disposed || mine <= floor) return;
      // The history of a run whose record cannot be read is refused.
      if (missed !== null && !isDamaged(fresh)) throw missed.failure;
      detail = fresh;
      if (switched !== undefined) store = switched;
      error = null;
    } catch (failure) {
      if (disposed || mine <= floor) return;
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
