import { defineConfig } from "@playwright/test";

const external = process.env["E2E_DASHBOARD_URL"] !== undefined;
const port = process.env["STANDIN_DASHBOARD_PORT"] ?? "47173";
const dashboard = process.env["E2E_DASHBOARD_URL"] ?? `http://localhost:${port}`;

// Widths the dashboard is held to. One worker: every test seeds the shared backend.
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
  reporter: [["list"], ["html", { open: "never", outputFolder: "playwright-report" }]],
  use: { baseURL: dashboard, trace: "retain-on-failure" },
  projects: WIDTHS.map(({ name, width, height, touch }) => ({
    name,
    use: { browserName: "chromium", viewport: { width, height }, hasTouch: touch, isMobile: false },
  })),
  ...(external
    ? {}
    : {
        webServer: {
          command: "node tests/standin/server.ts",
          url: `${dashboard}/config.json`,
          reuseExistingServer: false,
          timeout: 20_000,
        },
      }),
});
