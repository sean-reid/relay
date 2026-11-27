import { readFileSync } from "node:fs";
import { join } from "node:path";
import Ajv2020 from "ajv/dist/2020.js";
import addFormats from "ajv-formats";
import { describe, expect, it } from "vitest";
import { finishedRuns, scenario, type Seed } from "./fixtures.ts";

const ajv = new Ajv2020({ strict: false });
(addFormats as unknown as (instance: Ajv2020) => void)(ajv);

function validator(name: string) {
  const path = join(import.meta.dirname, "../../schemas", `${name}.schema.json`);
  return ajv.compile(JSON.parse(readFileSync(path, "utf8")) as object);
}

const run = validator("run-record");
const task = validator("task-record");
const attempt = validator("attempt-record");
const candidate = validator("candidate-record");
const event = validator("event");

function problems(check: ReturnType<typeof validator>, value: unknown): string {
  return check(value) ? "" : JSON.stringify(check.errors);
}

describe("the seeds the end-to-end suite serves match the domain schemas", () => {
  const seeds: Seed[] = [...scenario(), ...finishedRuns(3)];

  it("runs", () => {
    for (const seed of seeds) expect(problems(run, seed.run)).toBe("");
  });

  it("task records", () => {
    for (const seed of seeds) {
      for (const t of seed.tasks) {
        if (t["record"] !== null) expect(problems(task, t["record"])).toBe("");
      }
    }
  });

  it("attempts, less the evidence the report adds", () => {
    for (const seed of seeds) {
      for (const t of seed.tasks) {
        for (const a of t["attempts"] as Record<string, unknown>[]) {
          const record = Object.fromEntries(
            Object.entries(a).filter(([key]) => key !== "evidence"),
          );
          expect(problems(attempt, record)).toBe("");
        }
      }
    }
  });

  it("candidates and events", () => {
    for (const seed of seeds) {
      if (seed.candidate !== null) expect(problems(candidate, seed.candidate)).toBe("");
      for (const e of seed.events) expect(problems(event, e)).toBe("");
    }
  });
});
