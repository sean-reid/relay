import { defineConfig } from "@playwright/test";

const dashboardPort = process.env["E2E_DASHBOARD_PORT"] ?? "47173";
const controlPort = process.env["E2E_CONTROL_PORT"] ?? "47176";

// Widths the dashboard is held to. One worker: every test seeds the one stack. A test runs at
// w375 only unless its title carries LAYOUT_TAG, which puts it in every width: tag a test that
// asserts geometry, touch targets, overflow or what shows at a width, and leave the rest.
const LAYOUT_TAG = "@layout";
const WIDTHS = [
  { name: "w375", width: 375, height: 812, touch: true },
  { name: "w768", width: 768, height: 1024, touch: true },
  { name: "w1024", width: 1024, height: 768, touch: false },
];

export default defineConfig({
  testDir: "tests/e2e",
  outputDir: "test-results",
  workers: 1,
  fullyParallel: false,
  retries: 0,
  timeout: 60_000,
  reporter: [["list"], ["html", { open: "never", outputFolder: "playwright-report" }]],
  use: { baseURL: `http://localhost:${dashboardPort}`, trace: "retain-on-failure" },
  projects: WIDTHS.map(({ name, width, height, touch }, index) => ({
    name,
    ...(index === 0 ? {} : { grep: new RegExp(LAYOUT_TAG) }),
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
