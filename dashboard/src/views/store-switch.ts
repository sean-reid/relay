import type { Api } from "../api/client.ts";
import type { StoreControl } from "../api/types.ts";
import {
  heldLine,
  monthLine,
  storeAnnouncement,
  storeView,
  type StoreView,
} from "../control/state.ts";
import { h, type Child } from "../dom.ts";
import { actionButton } from "./action-button.ts";
import { controlNotice, failureWords, recorded } from "./control-notice.ts";

export interface StoreSwitchDeps {
  api: Api;
  signal: AbortSignal;
  render: () => void;
  focus: (key: string) => void;
  say: (text: string) => void;
  signIn: () => void;
}

export interface StoreSwitch {
  /** Marks the start of a read of the switch, and returns what to pass to `read` with its answer. */
  begin: () => number;
  /** Takes what a read found, unless a request answered after that read began. A read that failed
   * is undefined and leaves the last good value in place. */
  read: (token: number, control: StoreControl | undefined) => void;
  /** Pause all, which the screen places by its width, the banner and any error beside it, and the
   * words for assistive technology. */
  area: (now: number) => { action: HTMLElement | null; rest: Child[]; said: string | null };
}

/** Pause all and Resume all for the Runs screen: one switch, one request at a time. */
export function storeSwitch(deps: StoreSwitchDeps): StoreSwitch {
  let held: StoreControl | null = null;
  let sending = false;
  let error: unknown = null;
  let last = true;
  let lastView: StoreView | null = null;
  let started = 0;
  let floor = 0;

  const act = async (pause: boolean): Promise<void> => {
    if (sending) return;
    last = pause;
    sending = true;
    error = null;
    deps.render();
    let failure: unknown = null;
    try {
      const answer = await (pause
        ? deps.api.pauseStore(deps.signal)
        : deps.api.resumeStore(deps.signal));
      floor = started;
      held = answer;
    } catch (caught) {
      if (recorded(caught)) {
        floor = started;
        held = await deps.api.storeControl(deps.signal).catch(() => held);
      } else failure = caught;
    }
    if (deps.signal.aborted) return;
    sending = false;
    if (failure === null) {
      deps.focus(pause && storeView(held).kind === "held" ? "resume-all" : "pause-all");
    } else {
      error = failure;
      const words = failureWords(controlNotice(failure, { retry, signIn: deps.signIn }), failure);
      if (words !== null) deps.say(words);
      deps.focus("switch-error");
    }
    deps.render();
  };

  const retry = (): void => {
    error = null;
    void act(last);
  };

  return {
    begin() {
      started += 1;
      return started;
    },
    read(token, control) {
      if (control !== undefined && token > floor) held = control;
    },
    area(now) {
      const view = storeView(held);
      if (lastView !== null && lastView.kind !== view.kind) error = null;
      const said = storeAnnouncement(lastView, view);
      lastView = view;
      const rest: Child[] = [];
      let action: HTMLElement | null = null;
      if (view.kind === "open" || view.kind === "month") {
        action = actionButton("Pause all", "pause-all", () => void act(true), sending);
      }
      if (view.kind === "held") {
        rest.push(
          h(
            "div",
            { class: "banner hold", "data-key": "hold" },
            h("p", {}, heldLine(view.since, now)),
            actionButton("Resume all", "resume-all", () => void act(false), sending, {
              primary: true,
            }),
          ),
        );
      } else if (view.kind === "month") {
        rest.push(
          h("div", { class: "banner hold", "data-key": "hold" }, h("p", {}, monthLine(view.since))),
        );
      }
      if (error !== null) {
        const notice = controlNotice(error, { retry, signIn: deps.signIn });
        notice.tabIndex = -1;
        notice.dataset["key"] = "switch-error";
        rest.push(notice);
      }
      return { action, rest, said };
    },
  };
}
