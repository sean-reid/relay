import AxeBuilder from "@axe-core/playwright";
import { expect, test as base, type Page, type TestInfo } from "@playwright/test";
import { DEFAULT_LIMIT, idpReset, monthLimit, shellDelay, startApi } from "./backend.ts";

// A case runs at 375 only unless its title carries @layout, which runs it at every width.
// Every test starts with the identity provider at its defaults and the API running.
export const test = base.extend<{ stack: undefined }>({
  stack: [
    async ({ page: _page }, use) => {
      await idpReset();
      await monthLimit(DEFAULT_LIMIT);
      await startApi();
      await shellDelay(0);
      await use(undefined);
      await shellDelay(0);
      await startApi();
    },
    { auto: true },
  ],
});

export { expect };

export async function signIn(page: Page, path = "/"): Promise<void> {
  await page.goto(path);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("navigation", { name: "Primary" })).toBeVisible();
}

export async function shot(
  page: Page,
  info: TestInfo,
  name: string,
  fullPage = false,
): Promise<void> {
  await page.screenshot({
    path: `screenshots/${info.project.name}/${name}.png`,
    fullPage,
  });
}

export async function expectAccessible(page: Page): Promise<void> {
  const result = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21aa"])
    .analyze();
  expect(
    result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`),
  ).toEqual([]);
}

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, content-type",
  "Access-Control-Expose-Headers": "retry-after",
};

/** Answers matching API requests with a body the real API cannot be made to send on demand. */
export async function injectApi(
  page: Page,
  pattern: string | RegExp | ((url: URL) => boolean),
  status: number,
  body: unknown,
  headers: Record<string, string> = {},
  onRequest: () => void = () => undefined,
): Promise<void> {
  await page.route(pattern, async (route) => {
    if (route.request().method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers: CORS });
      return;
    }
    onRequest();
    await route.fulfill({
      status,
      contentType: "application/json",
      headers: { ...CORS, ...headers },
      body: JSON.stringify(body),
    });
  });
}

/** Resolves once a request issued now has finished, so any request issued before it has been seen. */
export async function quiesce(page: Page): Promise<void> {
  for (let i = 0; i < 2; i += 1) {
    const sentinel = page.waitForRequest((r) => r.url().includes(`/config.json?sentinel=${i}`));
    await page.evaluate((n) => fetch(`/config.json?sentinel=${n}`).then(() => undefined), i);
    await sentinel;
  }
}

/** Advances the clock to the next poll of a run and returns once the page has applied its answers. */
export async function pollRun(page: Page, id: string): Promise<void> {
  const answered = ["", "/events"].map((tail) =>
    page.waitForResponse(
      (r) => r.request().method() === "GET" && new URL(r.url()).pathname === `/runs/${id}${tail}`,
    ),
  );
  await advanceUntilRequest(page, (url) => url.pathname === `/runs/${id}`);
  await Promise.all(answered.map((response) => response.then((done) => done.finished())));
  for (let turn = 0; turn < 3; turn += 1) {
    await page.evaluate(
      () =>
        new Promise<void>((done) => {
          const channel = new MessageChannel();
          channel.port1.onmessage = () => {
            done();
          };
          channel.port2.postMessage(0);
        }),
    );
  }
}

/** Opens a collapsed Details of the run page, by the task's id or "run" for the run's own. */
export async function openDetails(page: Page, of: string): Promise<void> {
  const key = of === "run" ? "fold:run" : `fold:task:${of}`;
  await page.locator(`summary[data-key="${key}"]`).click();
}

/** The bearer token the page sends to the API, read off its first request. */
export async function bearerOf(page: Page, apiUrl: string): Promise<string> {
  const request = await page.waitForRequest(
    (r) => r.url().startsWith(apiUrl) && r.method() === "GET" && "authorization" in r.headers(),
  );
  return request.headers()["authorization"] ?? "";
}

/**
 * Advances the page's clock by one poll interval at a time until `done` holds. A poll that is
 * still in flight when the clock moves has no timer to fire, so a single advance can miss it.
 */
export async function advanceUntil(
  page: Page,
  done: () => Promise<boolean>,
  step = 16_000,
): Promise<void> {
  await expect
    .poll(
      async () => {
        await page.clock.fastForward(step);
        return done();
      },
      { timeout: 30_000, intervals: [250, 500, 1000] },
    )
    .toBe(true);
}

/**
 * Advances the clock one poll interval at a time until a request matching `matches` is sent,
 * and stops there, so the poll it started is the only one.
 */
export async function advanceUntilRequest(
  page: Page,
  matches: (url: URL) => boolean,
  step = 16_000,
): Promise<void> {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const sent = page
      .waitForRequest((request) => matches(new URL(request.url())), { timeout: 1500 })
      .then(
        () => true,
        () => false,
      );
    await page.clock.fastForward(step);
    if (await sent) return;
  }
  throw new Error("no request was sent after advancing the clock 30 times");
}
