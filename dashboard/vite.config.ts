import { defineConfig } from "vitest/config";

export default defineConfig({
  build: { target: "es2023", sourcemap: false },
  test: { include: ["src/**/*.test.ts", "tests/**/*.test.ts"], environment: "node" },
});
