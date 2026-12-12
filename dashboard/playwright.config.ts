import { readdirSync, readFileSync } from "node:fs";
import { createServer, type AddressInfo, type Server } from "node:net";
import { defineConfig } from "@playwright/test";

// Four ports are asked of the OS together, each probe held open until all are read so none comes
// back twice. The variables carry them to the harness and to the workers, which load this file
// again; an empty variable counts as unset.
function listening(): Promise<Server> {
  return new Promise((resolve, reject) => {
    const probe = createServer();
    probe.once("error", reject);
    probe.listen(0, "127.0.0.1", () => {
      resolve(probe);
    });
  });
}

const closed = (probe: Server): Promise<void> =>
  new Promise((resolve) => {
    probe.close(() => {
      resolve();
    });
  });

const PORT_VARIABLES = ["E2E_DASHBOARD_PORT", "E2E_API_PORT", "E2E_IDP_PORT", "E2E_CONTROL_PORT"];
const unset = PORT_VARIABLES.filter((variable) => !process.env[variable]);
const probes = await Promise.all(unset.map(listening));
for (const [at, variable] of unset.entries()) {
  const address = probes[at]?.address();
  process.env[variable] = String((address as AddressInfo).port);
}
await Promise.all(probes.map(closed));

const dashboardPort = process.env["E2E_DASHBOARD_PORT"];
const controlPort = process.env["E2E_CONTROL_PORT"];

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
