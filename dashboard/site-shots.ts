// Retakes the landing page screenshots in ../site/images from the real dashboard on sample data.
import { spawn, type ChildProcess } from "node:child_process";
import { mkdirSync } from "node:fs";
import { chromium, type Page } from "@playwright/test";
import { monthLimit, seedSample, urls } from "./tests/e2e/backend.ts";

const OUT = new URL("../site/images/", import.meta.url).pathname;
const SAMPLE_LIMIT = "30.00";
// One size for the three desktop images, tall enough for the whole runs list.
const DESKTOP = { width: 800, height: 1228 };
const PHONE = { width: 360, height: 740, scale: 2.5 };

async function ready(stack: ChildProcess): Promise<void> {
  let failed: Error | undefined;
  stack.once("error", (error) => (failed = error));
  for (let attempt = 0; attempt < 240; attempt += 1) {
    if (failed !== undefined) throw failed;
    if (stack.exitCode !== null) throw new Error(`the stack exited with ${stack.exitCode}`);
    const up = await fetch(`${urls.control}/ready`).then(
      (r) => r.ok,
      () => false,
    );
    if (up) return;
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
  throw new Error("the stack did not come up in 240 seconds");
}

async function shoot(page: Page, name: string): Promise<void> {
  await page.screenshot({ path: `${OUT}${name}.png` });
}

async function signIn(page: Page): Promise<void> {
  await page.goto(urls.dashboard);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.getByRole("navigation", { name: "Primary" }).waitFor();
}

async function main(): Promise<void> {
  mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch();
  const stack = spawn("uv", ["run", "python", "dashboard/tests/real/harness.py"], {
    cwd: new URL("..", import.meta.url).pathname,
    stdio: "inherit",
  });
  try {
    await ready(stack);
    await seedSample();
    await monthLimit(SAMPLE_LIMIT);

    const desktop = await browser.newContext({
      viewport: DESKTOP,
      deviceScaleFactor: 2,
      colorScheme: "light",
    });
    const page = await desktop.newPage();
    await signIn(page);
    await page.getByText("supplier-import-duplicates").waitFor();
    await shoot(page, "runs");

    await page.getByText("supplier-import-duplicates").click();
    await page.getByRole("heading", { name: "History" }).waitFor();
    await shoot(page, "run");

    await page
      .getByRole("navigation", { name: "Primary" })
      .getByRole("link", { name: "Budget" })
      .click();
    await page.getByRole("region", { name: "Spent or held this month" }).waitFor();
    await shoot(page, "budget");

    const phone = await browser.newContext({
      viewport: { width: PHONE.width, height: PHONE.height },
      deviceScaleFactor: PHONE.scale,
      colorScheme: "light",
      hasTouch: true,
    });
    const small = await phone.newPage();
    await signIn(small);
    await small.getByText("supplier-import-duplicates").waitFor();
    await shoot(small, "runs-phone");
  } finally {
    await browser.close();
    if (stack.pid !== undefined && stack.exitCode === null && stack.signalCode === null) {
      const gone = new Promise((resolve) => stack.once("exit", resolve));
      stack.kill("SIGTERM");
      await gone;
    }
  }
}

await main();
