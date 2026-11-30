import type { Api } from "../api/client.ts";
import type { StoreControl } from "../api/types.ts";
import { heldLine, storeAnnouncement, storeView, type StoreView } from "../control/state.ts";
import { h, type Child } from "../dom.ts";
import { actionButton } from "./action-button.ts";
import { errorNotice } from "./states.ts";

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
  /** Takes what a read found, unless a request answered after that read began. */
  read: (token: number, control: StoreControl | null) => void;
  /** The button or the banner, any error beside it, and the words for assistive technology. */
  area: (now: number) => { children: Child[]; said: string | null };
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
      failure = caught;
    }
    if (deps.signal.aborted) return;
    sending = false;
    if (failure === null) {
      deps.focus(pause ? "resume-all" : "pause-all");
    } else {
      error = failure;
      deps.say(`The request failed. ${failure instanceof Error ? failure.message : ""}`.trim());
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
      if (token > floor) held = control;
    },
    area(now) {
      const view = storeView(held);
      if (lastView !== null && lastView.kind !== view.kind) error = null;
      const said = storeAnnouncement(lastView, view);
      lastView = view;
      const children: Child[] = [];
      if (view.kind === "open") {
        children.push(actionButton("Pause all", "pause-all", () => void act(true), sending, {}));
      } else if (view.kind === "held") {
        children.push(
          h(
            "div",
            { class: "banner hold", role: "status", "data-key": "hold" },
            h("p", {}, heldLine(view.since, now)),
            actionButton("Resume all", "resume-all", () => void act(false), sending, {
              primary: true,
            }),
          ),
        );
      }
      if (error !== null) {
        const notice = errorNotice(error, { retry, signIn: deps.signIn });
        notice.tabIndex = -1;
        notice.dataset["key"] = "switch-error";
        children.push(notice);
      }
      return { children, said };
    },
  };
}
