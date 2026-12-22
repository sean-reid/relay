import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "tests",
  workers: 2,
  use: { baseURL: "http://127.0.0.1:4173", screenshot: "on", trace: "on" },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: { command: "node server.js", url: "http://127.0.0.1:4173", reuseExistingServer: false },
});
