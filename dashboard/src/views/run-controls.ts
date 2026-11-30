import type { Api } from "../api/client.ts";
import type { RunDetail } from "../api/types.ts";
import {
  controlAnnouncement,
  controlMoved,
  controlView,
  type ControlView,
} from "../control/state.ts";
import { h, type Child } from "../dom.ts";
import { controlPanel } from "./control-panel.ts";
import { controlNotice, failureWords, recorded } from "./control-notice.ts";

type Action = "pause" | "resume" | "cancel";

export interface RunControlsDeps {
  api: Api;
  id: string;
  signal: AbortSignal;
  detail: () => RunDetail | null;
  /** Shows the request's answer at once and keeps any poll already in flight from undoing it. */
  apply: (next: RunDetail) => void;
  /** Keeps any poll already in flight from replacing what the page knows now. */
  fence: () => void;
  /** Reads the run again, quietly. */
  reload: () => Promise<void>;
  render: () => void;
  focus: (key: string) => void;
  say: (text: string) => void;
  signIn: () => void;
}

export interface Rendered {
  section: Child[];
  notice: HTMLElement | null;
  said: string | null;
}

export interface RunControls {
  render: (detail: RunDetail, now: number) => Rendered;
  /** Drops the error shown beside the buttons, as a poll that read the run does. */
  settle: () => void;
}

const FOCUS_AFTER: Record<ControlView["kind"], string> = {
  live: "pause",
  paused: "resume",
  "pause-asked": "control-status",
  "resume-asked": "control-status",
  "cancel-asked": "control-status",
  damaged: "control-damaged",
  none: "state",
};

/** The state and the handlers behind the pause, resume and cancel buttons of a run's page. */
export function runControls(deps: RunControlsDeps): RunControls {
  let confirming = false;
  let sending = false;
  let error: unknown = null;
  let last: Action = "pause";
  let lastView: ControlView | null = null;

  const stopped = (): boolean => deps.signal.aborted;

  const call = (action: Action): ReturnType<Api["pauseRun"]> => {
    const { api, id, signal } = deps;
    if (action === "pause") return api.pauseRun(id, signal);
    if (action === "resume") return api.resumeRun(id, signal);
    return api.cancelRun(id, signal);
  };

  const act = async (action: Action): Promise<void> => {
    if (deps.detail() === null || sending) return;
    last = action;
    sending = true;
    error = null;
    deps.render();
    let failure: unknown = null;
    let reload = false;
    try {
      const answer = await call(action);
      deps.fence();
      if (stopped()) return;
      const held = deps.detail();
      if (answer.pending && held !== null) deps.apply({ ...held, control: answer });
      else reload = true;
    } catch (caught) {
      deps.fence();
      if (stopped()) return;
      if (controlMoved(caught) || recorded(caught)) reload = true;
      else failure = caught;
    }
    if (reload) await deps.reload().catch(() => undefined);
    if (stopped()) return;
    sending = false;
    confirming = false;
    if (failure !== null) {
      error = failure;
      const words = failureWords(controlNotice(failure, { retry, signIn: deps.signIn }), failure);
      if (words !== null) deps.say(words);
      deps.focus("control-error");
    } else {
      const detail = deps.detail();
      deps.focus(detail === null ? "state" : FOCUS_AFTER[controlView(detail).kind]);
    }
    deps.render();
  };

  const ask = (): void => {
    if (sending) return;
    confirming = true;
    deps.focus("cancel-text");
    deps.render();
  };

  const keep = (): void => {
    if (sending) return;
    confirming = false;
    deps.focus("cancel-run");
    deps.render();
  };

  const retry = (): void => {
    error = null;
    if (last === "cancel") ask();
    else void act(last);
  };

  return {
    settle() {
      error = null;
    },
    render(detail, now) {
      const view = controlView(detail);
      if (view.kind === "none" || view.kind === "damaged" || view.kind === "cancel-asked") {
        confirming = false;
      }
      if (lastView !== null && lastView.kind !== view.kind) error = null;
      const children = controlPanel({
        view,
        now,
        confirming,
        sending,
        pause: () => void act("pause"),
        resume: () => void act("resume"),
        ask,
        confirm: () => void act("cancel"),
        keep,
      });
      const said = controlAnnouncement(lastView, view, detail.run.state);
      lastView = view;
      let notice: HTMLElement | null = null;
      if (error !== null) {
        notice = controlNotice(error, { retry, signIn: deps.signIn });
        notice.tabIndex = -1;
        notice.dataset["key"] = "control-error";
      }
      return {
        section:
          children.length === 0
            ? []
            : [h("div", { class: "control", "data-key": "control" }, ...children)],
        notice,
        said,
      };
    },
  };
}
