import { readdirSync, readFileSync } from "node:fs";
import { defineConfig } from "@playwright/test";

const dashboardPort = process.env["E2E_DASHBOARD_PORT"] ?? "47173";
const controlPort = process.env["E2E_CONTROL_PORT"] ?? "47176";

// Widths the dashboard is held to. One worker: every test seeds the one stack. A test runs at
// w375 only unless its title carries LAYOUT_TAG, which puts it in every width: tag a test that
// asserts geometry, touch targets, overflow or what shows at a width, and leave the rest.
const LAYOUT_TAG = "@layout";
const DEFAULT_WIDTH = "w375";
const WIDTHS = [
  { name: "w375", width: 375, height: 812, touch: true },
  { name: "w768", width: 768, height: 1024, touch: true },
  { name: "w1024", width: 1024, height: 768, touch: false },
];

// A misspelled tag would drop a case from the wider widths without a word, so any other @word
// in a test title stops the run.
function refuseUnknownTags(dir: string): void {
  for (const file of readdirSync(dir).filter((name) => name.endsWith(".spec.ts"))) {
    const source = readFileSync(`${dir}/${file}`, "utf8");
    for (const [, , title] of source.matchAll(/\btest\(\s*(["'`])((?:(?!\1).)*)\1/g)) {
      for (const [, tag] of (title ?? "").matchAll(/(?:^|\s)(@\w+)/g)) {
        if (tag !== LAYOUT_TAG) throw new Error(`${file}: unknown tag ${tag} in "${title}"`);
      }
    }
  }
}

refuseUnknownTags("tests/e2e");

export default defineConfig({
  testDir: "tests/e2e",
  outputDir: "test-results",
  workers: 1,
  fullyParallel: false,
  retries: 0,
  timeout: 60_000,
  reporter: [["list"], ["html", { open: "never", outputFolder: "playwright-report" }]],
  use: { baseURL: `http://localhost:${dashboardPort}`, trace: "retain-on-failure" },
  projects: WIDTHS.map(({ name, width, height, touch }) => ({
    name,
    ...(name === DEFAULT_WIDTH ? {} : { grep: new RegExp(LAYOUT_TAG) }),
    use: { browserName: "chromium", viewport: { width, height }, hasTouch: touch, isMobile: false },
  })),
  // The real stack: DynamoDB Local and RustFS, the identity provider, relay-api serve, and the
  // built dashboard. Services named by RELAY_DYNAMODB_ENDPOINT and RELAY_S3_ENDPOINT are reused.
  webServer: {
    command: "uv run python dashboard/tests/real/harness.py",
    cwd: "..",
    url: `http://localhost:${controlPort}/ready`,
    reuseExistingServer: false,
    timeout: 240_000,
    gracefulShutdown: { signal: "SIGTERM", timeout: 30_000 },
    stdout: "pipe",
    stderr: "pipe",
  },
});
