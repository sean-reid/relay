import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BreakerProbe, RunBreaker, RunDetail } from "../api/types.ts";
import { FakeNode, stubDom } from "../testing/fake-dom.ts";
import { breakerSection } from "./run-breaker.ts";

beforeEach(stubDom);
afterEach(() => {
  vi.unstubAllGlobals();
});

function probe(finding: BreakerProbe["finding"], extra: Partial<BreakerProbe> = {}): BreakerProbe {
  return {
    finding,
    reproduced: null,
    exit_status: null,
    command: "make check",
    detail: "",
    ...extra,
  };
}

function record(probes: BreakerProbe[], extra: Partial<RunBreaker> = {}): RunBreaker {
  return { ended: "finished", spent_usd: null, spent_up_to: false, probes, ...extra };
}

function shown(breaker: RunBreaker | null, damaged = false): FakeNode {
  const section = breakerSection({ breaker, breaker_damaged: damaged } as RunDetail);
  const root = new FakeNode("div");
  for (const child of section) if (child instanceof FakeNode) root.appendChild(child);
  return root;
}

describe("the breaker section", () => {
  it("is absent when the run has no record", () => {
    expect(breakerSection({ breaker: null, breaker_damaged: false } as RunDetail)).toEqual([]);
  });

  it("opens with the count, how it ended and what it cost, marked as an upper bound", () => {
    const text = shown(
      record([probe("broke"), probe("nothing_found")], {
        ended: "capped",
        spent_usd: "0.3100",
        spent_up_to: true,
      }),
    ).textContent;
    expect(text).toContain("A model tried to break the combined change 2 times.");
    expect(text).toContain("Its budget ran out before it finished.");
    expect(text).toContain("It cost up to $0.31.");
    expect(text).toContain("never block a publish");
  });

  it("says so when the step did not finish or reported no probes", () => {
    const text = shown(record([], { ended: "unfinished" })).textContent;
    expect(text).toContain("reported no tries. It did not finish.");
    expect(text).not.toContain("found nothing");
  });

  it("lists a break that failed again as confirmed, then the claims, and counts the rest", () => {
    const page = shown(
      record([
        probe("broke", { reproduced: true, exit_status: 1, detail: "Fails on an empty list." }),
        probe("broke", { reproduced: false }),
        probe("special_cased"),
        probe("nothing_found"),
        probe("nothing_found"),
      ]),
    );
    const text = page.textContent;
    expect(text.indexOf("confirmed")).toBeLessThan(text.indexOf("claimed, not confirmed"));
    expect(text).toContain("It did not fail when run a second time.");
    expect(text).toContain("Exit status 1");
    expect(text).toContain("Fails on an empty list.");
    expect(text).toContain("Special-cased to the checks");
    expect(text).not.toContain("special_cased");
    expect(page.querySelector('[data-key="breaker-nothing"]')?.textContent).toBe(
      "2 tries found nothing.",
    );
    expect(text.match(/make check/g)).toHaveLength(3);
    expect(page.querySelector('[data-key="breaker-probe:3"]')).toBeNull();
  });

  it("says text the API held back is not shown", () => {
    const text = shown(record([probe("stub_passes", { command: null, detail: null })])).textContent;
    expect(text).toContain("Command not shown.");
    expect(text).toContain("Explanation not shown.");
  });

  it("calls a break nothing ran again a claim, with no word on a second run", () => {
    const text = shown(record([probe("broke")])).textContent;
    expect(text).toContain("claimed, not confirmed");
    expect(text).not.toContain("second time");
  });

  it("puts a model's text in as text, never as markup or a link", () => {
    const hostile = '<a href="https://example.com">x</a> [y](https://example.com)';
    const page = shown(record([probe("broke", { command: hostile, detail: hostile })]));
    expect(page.textContent).toContain(hostile);
    expect(page.find((node) => node.tag === "a")).toBeNull();
  });

  it("gives one line when the record could not be read", () => {
    const text = shown(null, true).textContent;
    expect(text).toContain("trying to break this run's result could not be read");
    expect(text).not.toContain("A model tried");
  });
});
