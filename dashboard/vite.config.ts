import { createHash } from "node:crypto";
import { readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join, relative } from "node:path";
import { defineConfig, type Plugin } from "vitest/config";

function files(directory: string): string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) =>
    entry.isDirectory() ? files(join(directory, entry.name)) : [join(directory, entry.name)],
  );
}

// The service worker's cache name carries a hash of everything built, so a new build replaces
// the old shell, icons included.
function versionedWorker(): Plugin {
  return {
    name: "versioned-service-worker",
    apply: "build",
    closeBundle() {
      const dist = join(import.meta.dirname, "dist");
      const worker = join(dist, "sw.js");
      const hash = createHash("sha256");
      for (const file of files(dist).sort()) {
        if (file !== worker) hash.update(relative(dist, file)).update(readFileSync(file));
      }
      const source = readFileSync(worker, "utf8");
      writeFileSync(worker, source.replace("__BUILD_ID__", hash.digest("hex").slice(0, 12)));
    },
  };
}

export default defineConfig({
  plugins: [versionedWorker()],
  build: { target: "es2023", sourcemap: false },
  test: { include: ["src/**/*.test.ts"], environment: "node" },
});
