import "./styles.css";
import { AnswerLinkApi, answerToken } from "./api/answer-link.ts";
import { App } from "./app.ts";
import { Session } from "./auth/session.ts";
import { loadConfig } from "./config.ts";
import { h, replace } from "./dom.ts";
import { mountAnswerLink } from "./views/answer-link.ts";
import { notice } from "./views/states.ts";

async function boot(): Promise<void> {
  const root = document.getElementById("app");
  if (root === null) return;
  if ("serviceWorker" in navigator) {
    void navigator.serviceWorker.register("/sw.js").catch((error: unknown) => {
      console.warn("service worker registration failed", error);
    });
  }
  let config;
  try {
    config = await loadConfig();
  } catch (error) {
    console.error("config", error);
    replace(
      root,
      h(
        "main",
        { class: "login", id: "main" },
        notice(
          "Cannot start",
          "config.json could not be loaded from this site. Check your connection.",
          [
            {
              label: "Try again",
              onClick: () => {
                location.reload();
              },
            },
          ],
          true,
        ),
      ),
    );
    return;
  }
  const token = answerToken(location.pathname);
  if (token !== null) {
    mountAnswerLink(root, new AnswerLinkApi(config.apiUrl, (i, init) => fetch(i, init)), token);
    return;
  }
  const timers = {
    setTimeout: (fn: () => void, ms: number): unknown => window.setTimeout(fn, ms),
    clearTimeout: (handle: unknown): void => {
      window.clearTimeout(handle as number);
    },
  };
  const session = new Session({
    config,
    fetcher: (input, init) => fetch(input, init),
    persistent: localStorage,
    transient: sessionStorage,
    now: () => Date.now(),
    timers,
    origin: location.origin,
    navigate: (url) => {
      location.assign(url);
    },
  });
  const app = new App({
    root,
    config,
    session,
    timers,
    now: () => Date.now(),
    fetcher: (i, init) => fetch(i, init),
  });
  window.addEventListener("storage", (event) => {
    if (event.storageArea === localStorage) session.handleStorage(event.key, event.newValue);
  });
  app.start();
  await session.start(location.search, (path) => {
    history.replaceState(null, "", path);
  });
}

void boot();
