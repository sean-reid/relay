import { Api } from "./api/client.ts";
import type { Session, SessionState, Timers } from "./auth/session.ts";
import type { Config } from "./config.ts";
import type { Ctx } from "./ctx.ts";
import { h, icon, replace, type Screen } from "./dom.ts";
import type { Visibility } from "./poll.ts";
import { matchRoute, tabFor, type Route } from "./router.ts";
import { loginScreen } from "./views/login.ts";
import { runDetailScreen } from "./views/run-detail.ts";
import { runsScreen } from "./views/runs.ts";
import { notice } from "./views/states.ts";
import { unavailable } from "./views/chrome.ts";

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

const UNAVAILABLE: Record<string, [string, string]> = {
  questions: [
    "Questions",
    "This screen is not available yet because the API does not list questions.",
  ],
  budget: ["Budget", "This screen is not available yet because the API does not report spend."],
  decisions: [
    "Decisions",
    "This screen is not available yet because the API does not report routing decisions.",
  ],
};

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

  private shell(): void {
    this.main = h("main", { class: "main", id: "main", tabindex: "-1" });
    this.nav = h(
      "nav",
      { class: "tabs", "aria-label": "Primary" },
      ...TABS.map((tab) =>
        h(
          "a",
          { class: "tab", href: tab.href, "data-link": true, "data-tab": tab.id },
          icon([...tab.paths]),
          h("span", {}, tab.label),
        ),
      ),
    );
    replace(
      this.deps.root,
      h("a", { class: "skip", href: "#main" }, "Skip to content"),
      this.main,
      this.nav,
    );
    this.route();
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
      email: state.kind === "signedIn" ? state.email : "",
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
      case "questions":
      case "budget":
      case "decisions": {
        const [title, message] = UNAVAILABLE[route.name] ?? ["", ""];
        return { el: unavailable(ctx, title, message), dispose: () => undefined };
      }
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
