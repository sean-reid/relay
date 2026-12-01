import { Api } from "./api/client.ts";
import type { Session, SessionState, Timers } from "./auth/session.ts";
import type { Config } from "./config.ts";
import type { Ctx } from "./ctx.ts";
import { h, icon, replace, type Screen } from "./dom.ts";
import type { Visibility } from "./poll.ts";
import { matchRoute, tabFor, type Route } from "./router.ts";
import { budgetScreen } from "./views/budget.ts";
import { decisionsScreen } from "./views/decisions.ts";
import { loginScreen } from "./views/login.ts";
import { runDetailScreen } from "./views/run-detail.ts";
import { runsScreen } from "./views/runs.ts";
import { notice } from "./views/states.ts";
import { questionsScreen } from "./views/questions.ts";
import { badgeLabel, badgeSpeech } from "./questions/state.ts";
import { Poller } from "./poll.ts";
import { badgeTick } from "./questions/badge.ts";
import { listAll } from "./questions/listing.ts";

const TABS = [
  {
    id: "runs",
    label: "Runs",
    href: "/",
    paths: ["M4 6h16M4 12h16M4 18h16"],
  },
  {
    id: "questions",
    label: "Questions",
    href: "/questions",
    paths: [
      "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z",
      "M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .8-1 1.5",
      "M12 17h.01",
    ],
  },
  {
    id: "budget",
    label: "Budget",
    href: "/budget",
    paths: [
      "M12 3v18",
      "M16 7.5c0-1.4-1.8-2.5-4-2.5s-4 1.1-4 2.5 1.8 2.5 4 2.5 4 1.1 4 2.5-1.8 2.5-4 2.5-4-1.1-4-2.5",
    ],
  },
  {
    id: "decisions",
    label: "Decisions",
    href: "/decisions",
    paths: ["M4 8h14l-3-3", "M20 16H6l3 3"],
  },
] as const;

export interface AppDeps {
  root: HTMLElement;
  config: Config;
  session: Session;
  timers: Timers;
  now: () => number;
  fetcher: typeof fetch;
}

export const documentVisibility: Visibility = {
  hidden: () => document.hidden,
  subscribe(listener) {
    document.addEventListener("visibilitychange", listener);
    return () => {
      document.removeEventListener("visibilitychange", listener);
    };
  },
};

export class App {
  private readonly deps: AppDeps;
  private screen: Screen | null = null;
  private main: HTMLElement | null = null;
  private nav: HTMLElement | null = null;
  private signedIn = false;
  private waiting: number | null = null;
  private current: Route["name"] | null = null;
  private badge: HTMLElement | null = null;
  private questionsLink: HTMLElement | null = null;
  private badgePoller: Poller | null = null;

  constructor(deps: AppDeps) {
    this.deps = deps;
  }

  start(): void {
    const { session, root } = this.deps;
    session.subscribe((state) => {
      this.onSession(state);
    });
    root.addEventListener("click", (event) => {
      const link = (event.target as Element).closest<HTMLAnchorElement>("a[data-link]");
      if (link === null || event.defaultPrevented || event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      this.navigate(link.getAttribute("href") ?? "/");
    });
    window.addEventListener("popstate", () => {
      this.route();
    });
    documentVisibility.subscribe(() => {
      if (!document.hidden) void session.wake();
    });
    this.onSession(session.state);
  }

  navigate(path: string): void {
    if (path !== location.pathname) history.pushState(null, "", path);
    else if (location.hash !== "") history.replaceState(null, "", path);
    this.route();
    window.scrollTo(0, 0);
  }

  private onSession(state: SessionState): void {
    if (state.kind === "signedIn") {
      if (!this.signedIn) {
        this.signedIn = true;
        this.shell();
      }
      return;
    }
    this.signedIn = false;
    this.leave();
    this.badgePoller?.stop();
    this.badgePoller = null;
    replace(
      this.deps.root,
      loginScreen(state, {
        signIn: () => void this.deps.session.signIn(location.pathname + location.search),
        retry: () => void this.deps.session.refresh(),
      }),
    );
    document.title = "Sign in - relay";
  }

  private leave(): void {
    this.screen?.dispose();
    this.screen = null;
  }

  private reportWaiting(count: number | null): void {
    this.waiting = count;
    const label = badgeLabel(count);
    if (this.badge !== null) {
      this.badge.textContent = label ?? "";
      this.badge.hidden = label === null;
    }
    this.questionsLink?.setAttribute("aria-label", `Questions${badgeSpeech(count)}`);
  }

  /** Keeps the Questions tab's count current while another screen is showing. */
  private pollBadge(): void {
    const poller: Poller = new Poller({
      tick: () =>
        badgeTick({
          onQuestions: () => matchRoute(location.pathname).name === "questions",
          current: () => this.badgePoller === poller,
          load: () => {
            const api = this.ctx().api;
            return listAll((cursor) => api.questions(cursor));
          },
          report: (count) => {
            this.reportWaiting(count);
          },
          unsupported: () => {
            poller.stop();
            this.badgePoller = null;
            this.reportWaiting(null);
          },
        }),
      visibility: documentVisibility,
      timers: this.deps.timers,
      now: this.deps.now,
      intervalMs: this.deps.config.pollIntervalMs,
    });
    this.badgePoller = poller;
    poller.start();
  }

  private shell(): void {
    this.main = h("main", { class: "main", id: "main", tabindex: "-1" });
    this.nav = h(
      "nav",
      { class: "tabs", "aria-label": "Primary" },
      ...TABS.map((tab) => {
        const link = h(
          "a",
          { class: "tab", href: tab.href, "data-link": true, "data-tab": tab.id },
          icon([...tab.paths]),
          h("span", {}, tab.label),
          ...(tab.id === "questions" ? this.questionsBadge() : []),
        );
        if (tab.id === "questions") this.questionsLink = link;
        return link;
      }),
    );
    replace(
      this.deps.root,
      h("a", { class: "skip", href: "#main" }, "Skip to content"),
      this.main,
      this.nav,
    );
    this.reportWaiting(this.waiting);
    this.pollBadge();
    this.route();
  }

  private questionsBadge(): HTMLElement[] {
    this.badge = h("span", { class: "badge", "aria-hidden": "true" });
    this.badge.hidden = true;
    return [this.badge];
  }

  private ctx(): Ctx {
    const { session, config, timers, now, fetcher } = this.deps;
    const state = session.state;
    return {
      api: new Api(config.apiUrl, session, fetcher),
      session,
      navigate: (path) => {
        this.navigate(path);
      },
      visibility: documentVisibility,
      timers,
      now,
      pollIntervalMs: config.pollIntervalMs,
      email: state.kind === "signedIn" ? state.email : "",
      reportWaiting: (count) => {
        this.reportWaiting(count);
      },
    };
  }

  private route(): void {
    if (!this.signedIn || this.main === null || this.nav === null) return;
    const route = matchRoute(location.pathname);
    this.leave();
    this.screen = this.build(route);
    replace(this.main, this.screen.el);
    const tab = tabFor(route);
    for (const link of this.nav.querySelectorAll<HTMLElement>("[data-tab]")) {
      if (link.dataset["tab"] === tab) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    if (this.current === "questions" && route.name !== "questions") {
      if (this.badgePoller === null) this.pollBadge();
      else this.badgePoller.refreshNow();
    }
    this.current = route.name;
    const heading = this.main.querySelector("h1");
    document.title = `${heading?.textContent ?? "relay"} - relay`;
    this.main.focus({ preventScroll: true });
  }

  private build(route: Route): Screen {
    const ctx = this.ctx();
    switch (route.name) {
      case "runs":
        return runsScreen(ctx);
      case "run":
        return runDetailScreen(ctx, route.id);
      case "budget":
        return budgetScreen(ctx);
      case "decisions":
        return decisionsScreen(ctx);
      case "questions":
        return questionsScreen(ctx);
      case "notfound":
        return {
          el: h(
            "div",
            { class: "screen" },
            h("h1", {}, "Page not found"),
            notice("No such page", "This address is not part of the dashboard.", [
              { label: "Back to runs", href: "/" },
            ]),
          ),
          dispose: () => undefined,
        };
    }
  }
}
