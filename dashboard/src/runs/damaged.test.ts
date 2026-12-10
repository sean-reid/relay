import { describe, expect, it } from "vitest";
import type { RunItem } from "../api/types.ts";
import { damagedToShow } from "./damaged.ts";

const loaded = (id: string): RunItem => ({ run: { run_id: id } as RunItem["run"], summary: null });

describe("damagedToShow", () => {
  it("lists each damaged id once, first page before older ones", () => {
    expect(damagedToShow(["a", "b"], ["b", "c"], [])).toEqual(["a", "b", "c"]);
  });

  it("drops a run that the list now loads, so a repaired run has one card", () => {
    expect(damagedToShow(["a"], ["b", "c"], [loaded("a"), loaded("c")])).toEqual(["b"]);
  });
});
