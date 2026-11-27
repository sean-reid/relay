import { expect, test } from "@playwright/test";
import { IDS, scenario } from "../fixtures.ts";
import { apiLog, idpMode, idpState, seed, standin, urls } from "./backend.ts";
import { expectAccessible, shot, signIn } from "./helpers.ts";

test.beforeEach(async () => {
  await seed(scenario());
  if (standin) await idpMode({ authorize: "approve", expiresIn: 3600 });
});

test("signed out, the owner sees a sign-in screen and nothing from the API", async ({
  page,
}, info) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Sign in to relay" })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Primary" })).toHaveCount(0);
  await shot(page, info, "login");
  await expectAccessible(page);
});

test("login goes to the authorize endpoint with PKCE and returns signed in", async ({ page }) => {
  const authorize = page.waitForRequest((r) => r.url().startsWith(`${urls.auth}/oauth2/authorize`));
  await page.goto("/");
  await page.getByRole("button", { name: "Sign in" }).click();
  const query = new URL((await authorize).url()).searchParams;
  expect(query.get("response_type")).toBe("code");
  expect(query.get("code_challenge_method")).toBe("S256");
  expect(query.get("code_challenge")).toMatch(/^[A-Za-z0-9_-]{43}$/);
  expect(query.get("redirect_uri")).toBe(`${urls.dashboard}/`);
  expect(query.get("scope")).toBe("openid email relay-api/runs:read relay-api/runs:write");

  await expect(page.getByRole("heading", { name: "Runs", level: 1 })).toBeVisible();
  await expect(page.getByText("owner@example.com")).toBeVisible();
  expect(new URL(page.url()).search).toBe("");
});

test("the API gets the access token as a bearer, and only the refresh token is stored", async ({
  page,
}) => {
  await signIn(page);
  await expect(page.locator(".run-card").first()).toBeVisible();
  if (standin) expect((await apiLog()).every((entry) => entry.authorized)).toBe(true);
  const stored = await page.evaluate(() => ({
    local: Object.entries(localStorage),
    session: Object.entries(sessionStorage),
  }));
  expect(stored.local.map(([key]) => key)).toEqual(["relay.refresh"]);
  expect(JSON.stringify(stored)).not.toContain("eyJ");
  expect(stored.session).toEqual([]);
});

test("a deep link survives the sign-in round trip", async ({ page }) => {
  await signIn(page, `/runs/${IDS.publishing}`);
  await expect(page).toHaveURL(new RegExp(`/runs/${IDS.publishing}$`));
  await expect(page.getByRole("heading", { name: "iso-durations", level: 1 })).toBeVisible();
});

test("the session survives a restart through the refresh token", async ({ page }) => {
  await signIn(page);
  await page.evaluate(() => {
    sessionStorage.clear();
  });
  await page.reload();
  await expect(page.getByRole("heading", { name: "Runs", level: 1 })).toBeVisible();
  await expect(page.getByText("owner@example.com")).toBeVisible();
});

test("a denied sign-in says so and offers to try again", async ({ page }, info) => {
  test.skip(!standin, "needs the stand-in's deny switch");
  await idpMode({ authorize: "deny" });
  await page.goto("/");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Sign-in failed" })).toBeVisible();
  await expect(page.getByText("The owner denied access.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
  await shot(page, info, "login-denied");
});

test("a callback this browser did not start is refused", async ({ page }) => {
  await page.goto("/?code=forged&state=forged");
  await expect(page.getByRole("heading", { name: "Sign-in failed" })).toBeVisible();
  expect(new URL(page.url()).search).toBe("");
});

test("an ended session shows the expired state", async ({ page }, info) => {
  await signIn(page);
  await page.evaluate(() => {
    localStorage.setItem("relay.refresh", "revoked-or-unknown");
  });
  await page.reload();
  await expect(page.getByRole("heading", { name: "Session ended" })).toBeVisible();
  await shot(page, info, "login-expired");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("navigation", { name: "Primary" })).toBeVisible();
});

test("sign out revokes the refresh token, clears storage, and ends the hosted session", async ({
  page,
}) => {
  await signIn(page);
  const token = await page.evaluate(() => localStorage.getItem("relay.refresh"));
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in to relay" })).toBeVisible();
  await expect(page).toHaveURL(`${urls.dashboard}/`);
  expect(await page.evaluate(() => localStorage.length)).toBe(0);
  if (standin) {
    const state = await idpState();
    expect(state.revoked).toContain(token);
    expect(state.logouts).toContain(`${urls.dashboard}/`);
  }
  await page.reload();
  await expect(page.getByRole("heading", { name: "Sign in to relay" })).toBeVisible();
});

test("a failed revoke is said in one line and the hosted session is left alone", async ({
  page,
}, info) => {
  await signIn(page);
  await page.route(`${urls.auth}/oauth2/revoke`, (route) =>
    route.fulfill({
      status: 500,
      headers: { "Access-Control-Allow-Origin": "*" },
      body: "",
    }),
  );
  const logouts = standin ? (await idpState()).logouts.length : 0;
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Signed out" })).toBeVisible();
  await expect(page.getByText(/did not confirm/)).toBeVisible();
  expect(await page.evaluate(() => localStorage.length)).toBe(0);
  if (standin) expect((await idpState()).logouts.length).toBe(logouts);
  await shot(page, info, "login-revoke-failed");
});

test("signing out in one tab signs the other tab out", async ({ page, context }) => {
  await signIn(page);
  const other = await context.newPage();
  await other.goto("/");
  await expect(other.getByRole("navigation", { name: "Primary" })).toBeVisible();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(other.getByRole("heading", { name: "Signed out" })).toBeVisible();
  await expect(other.getByText("You signed out in another tab.")).toBeVisible();
});

test("the access token is refreshed before it expires", async ({ page }) => {
  test.skip(!standin, "needs the stand-in's short token lifetime");
  await idpMode({ expiresIn: 70 });
  await page.clock.install();
  await signIn(page);
  const before = (await idpState()).tokenRequests.filter((r) => r.grant === "refresh_token").length;
  await page.clock.fastForward(60_000);
  await expect
    .poll(
      async () =>
        (await idpState()).tokenRequests.filter((r) => r.grant === "refresh_token").length,
    )
    .toBeGreaterThan(before);
  await expect(page.getByRole("heading", { name: "Runs", level: 1 })).toBeVisible();
});
