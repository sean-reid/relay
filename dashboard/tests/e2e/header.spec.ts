import type { Page } from "@playwright/test";
import { holdMonth, seedControl, type Controlled } from "./backend.ts";
import { expectNoSideScroll, HELD, hold, monthHeld } from "./control-parts.ts";
import { expect, signIn, test } from "./helpers.ts";

const WIDTHS = [320, 375, 390, 430, 768, 1024];

let ids: Controlled;

test.beforeEach(async ({ browserName }, info) => {
  test.skip(browserName !== "chromium" || info.project.name !== "w375", "sets its own widths");
  ids = await seedControl();
});

interface Edge {
  left: number;
  right: number;
  width: number;
  height: number;
}

/** The content box of the page: where the run cards sit. */
async function content(page: Page): Promise<{ left: number; right: number }> {
  return page.locator(".main").evaluate((el) => {
    const box = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    return {
      left: box.left + parseFloat(style.paddingLeft),
      right: box.right - parseFloat(style.paddingRight),
    };
  });
}

async function edge(page: Page, name: string, within = page.locator("body")): Promise<Edge> {
  const box = await within.getByRole("button", { name, exact: true }).boundingBox();
  if (box === null) throw new Error(`${name} is not on screen`);
  return { left: box.x, right: box.x + box.width, width: box.width, height: box.height };
}

async function expectInside(page: Page, buttons: Edge[]): Promise<void> {
  const { left, right } = await content(page);
  const viewport = page.viewportSize()?.width ?? 0;
  for (const button of buttons) {
    expect(button.left).toBeGreaterThanOrEqual(left - 1);
    expect(button.right).toBeLessThanOrEqual(right + 1);
    expect(button.right).toBeLessThanOrEqual(viewport);
    expect(button.width).toBeGreaterThanOrEqual(44);
    expect(button.height).toBeGreaterThanOrEqual(44);
  }
}

async function expectRunsHeader(page: Page, store: string): Promise<void> {
  const { right } = await content(page);
  const signOut = await edge(page, "Sign out");
  const action = await edge(page, store);
  const chip = await edge(page, "All");
  await expectInside(page, [signOut, action]);
  expect(Math.abs(signOut.right - right)).toBeLessThanOrEqual(1);
  expect(Math.abs(action.right - right)).toBeLessThanOrEqual(1);
  expect(Math.abs(signOut.right - action.right)).toBeLessThanOrEqual(1);
  expect(Math.abs(action.height - chip.height)).toBeLessThanOrEqual(1);
  const title = await page.getByRole("heading", { level: 1 }).boundingBox();
  const out = await page.getByRole("button", { name: "Sign out" }).boundingBox();
  const middle = (box: { y: number; height: number } | null): number =>
    (box?.y ?? 0) + (box?.height ?? 0) / 2;
  expect(Math.abs(middle(title) - middle(out))).toBeLessThanOrEqual(2);
  const sentence = await page.locator(".store-bar p").boundingBox();
  const bar = await page.locator(".store-bar .btn").boundingBox();
  if (
    sentence !== null &&
    bar !== null &&
    sentence.y < bar.y + bar.height &&
    bar.y < sentence.y + sentence.height
  ) {
    expect(sentence.x + sentence.width).toBeLessThanOrEqual(bar.x);
  }
  await expectNoSideScroll(page);
}

async function atEachWidth(page: Page, check: () => Promise<void>): Promise<void> {
  for (const width of WIDTHS) {
    await page.setViewportSize({ width, height: 812 });
    await check();
  }
}

test("Runs keeps Sign out and the store button on the page margin at every width", async ({
  page,
}) => {
  await signIn(page);
  await expect(page.locator(".run-card").first()).toBeVisible();
  await expect(page.getByText("Nothing is paused")).toBeVisible();
  await atEachWidth(page, () => expectRunsHeader(page, "Pause all"));

  await page.getByRole("button", { name: "Pause all", exact: true }).click();
  await expect(hold(page).locator("p")).toHaveText(HELD);
  await expect(hold(page).getByRole("button")).toHaveCount(1);
  await expect(page.getByRole("button", { name: "Resume all", exact: true })).toBeFocused();
  await atEachWidth(page, () => expectRunsHeader(page, "Resume all"));

  await page.getByRole("button", { name: "Resume all", exact: true }).click();
  await expect(page.getByText("Nothing is paused")).toBeVisible();
});

test("the store button keeps its width on a narrow screen", async ({ page }) => {
  await signIn(page);
  const widths = async (name: string): Promise<number> => (await edge(page, name)).width;
  await page.setViewportSize({ width: 1024, height: 812 });
  const pause = await widths("Pause all");
  await page.setViewportSize({ width: 320, height: 812 });
  expect(await widths("Pause all")).toBeCloseTo(pause, 0);

  await page.getByRole("button", { name: "Pause all", exact: true }).click();
  await expect(page.getByRole("button", { name: "Resume all", exact: true })).toBeVisible();
  await page.setViewportSize({ width: 1024, height: 812 });
  const resume = await widths("Resume all");
  await page.setViewportSize({ width: 320, height: 812 });
  expect(await widths("Resume all")).toBeCloseTo(resume, 0);
  await page.getByRole("button", { name: "Resume all", exact: true }).click();
});

test("a long account line is cut with an ellipsis and does not widen the page", async ({
  page,
}) => {
  const email = `${"a".repeat(48)}@example.com`;
  await page.route("**/oauth2/token", async (route) => {
    if (route.request().method() !== "POST") {
      await route.continue();
      return;
    }
    const response = await route.fetch();
    const body = (await response.json()) as { id_token?: string };
    if (body.id_token !== undefined) {
      const [head, payload, signature] = body.id_token.split(".");
      const claims = JSON.parse(Buffer.from(payload ?? "", "base64url").toString()) as object;
      const swapped = Buffer.from(JSON.stringify({ ...claims, email })).toString("base64url");
      body.id_token = [head, swapped, signature].join(".");
    }
    await route.fulfill({ response, json: body });
  });
  await signIn(page);
  await page.setViewportSize({ width: 320, height: 812 });
  const sub = page.locator(".sub.account");
  await expect(sub).toContainText(email.slice(0, 20));
  const cut = await sub.evaluate((el) => ({
    clipped: el.scrollWidth > el.clientWidth,
    overflow: getComputedStyle(el).textOverflow,
  }));
  expect(cut).toEqual({ clipped: true, overflow: "ellipsis" });
  await expectNoSideScroll(page);
  await expectInside(page, [await edge(page, "Sign out"), await edge(page, "Pause all")]);
});

test("a month hold is one sentence, with the store button under it on the margin", async ({
  page,
}) => {
  await holdMonth();
  await signIn(page);
  await expect(page.locator(".run-card").first()).toBeVisible();
  await expect(hold(page).locator("p")).toHaveText(monthHeld());
  await expect(page.getByText("Nothing is paused")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Resume all", exact: true })).toHaveCount(0);
  await atEachWidth(page, () => expectRunsHeader(page, "Pause all"));
  for (const width of [320, 375]) {
    await page.setViewportSize({ width, height: 812 });
    await expect(page.locator(".store-bar p")).toHaveCount(1);
    await expect(page.locator(".store-bar")).toHaveText(`${monthHeld()}Pause all`);
  }
});

test("Questions, Budget and Decisions put Sign out on the margin", async ({ page }) => {
  await signIn(page);
  for (const name of ["Questions", "Budget", "Decisions"]) {
    await page.getByRole("navigation", { name: "Primary" }).getByRole("link", { name }).click();
    await expect(page.getByRole("heading", { level: 1, name })).toBeVisible();
    await atEachWidth(page, async () => {
      const { right } = await content(page);
      const signOut = await edge(page, "Sign out");
      await expectInside(page, [signOut]);
      expect(Math.abs(signOut.right - right)).toBeLessThanOrEqual(1);
      await expectNoSideScroll(page);
    });
  }
});

test("a run's page keeps its buttons inside the margins", async ({ page }) => {
  await signIn(page, `/runs/${ids.running}`);
  const state = page.getByRole("region", { name: "State" });
  await expect(state.getByRole("button", { name: "Pause", exact: true })).toBeVisible();
  await atEachWidth(page, async () => {
    const buttons: Edge[] = [];
    for (const button of await state.getByRole("button").all()) {
      const box = await button.boundingBox();
      if (box === null) continue;
      buttons.push({ left: box.x, right: box.x + box.width, width: box.width, height: box.height });
    }
    expect(buttons.length).toBeGreaterThan(1);
    await expectInside(page, buttons);
    await expectNoSideScroll(page);
  });
});
