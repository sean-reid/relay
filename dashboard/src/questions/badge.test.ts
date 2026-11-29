import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client.ts";
import { badgeTick, type BadgeTick } from "./badge.ts";
import type { Listing } from "./listing.ts";

const NONE: Listing = { found: [], lost: [], more: false };
const MISSING = new ApiError("not_found", 404, "no route", "not_found");

function ticking(over: Partial<BadgeTick> = {}): { tick: BadgeTick; said: unknown[] } {
  const said: unknown[] = [];
  const tick: BadgeTick = {
    onQuestions: () => false,
    current: () => true,
    load: () => Promise.resolve(NONE),
    report: (count) => said.push(count),
    unsupported: () => said.push("unsupported"),
    ...over,
  };
  return { tick, said };
}

describe("badgeTick", () => {
  it("reports the count, and more than nine for unread pages with nothing found", async () => {
    const found = ticking();
    await badgeTick(found.tick);
    const pages = ticking({ load: () => Promise.resolve({ ...NONE, more: true }) });
    await badgeTick(pages.tick);
    expect([found.said, pages.said]).toEqual([[0], [10]]);
  });

  it("does nothing while the Questions screen is showing", async () => {
    const shown = ticking({ onQuestions: () => true });
    await badgeTick(shown.tick);
    expect(shown.said).toEqual([]);
  });

  it("does not overwrite the screen's count when it opened during the read", async () => {
    let open = false;
    let release: () => void = () => undefined;
    const held = ticking({
      onQuestions: () => open,
      load: () =>
        new Promise<Listing>((resolve) => {
          release = () => {
            resolve({ ...NONE, more: true });
          };
        }),
    });
    const running = badgeTick(held.tick);
    open = true;
    release();
    await running;
    expect(held.said).toEqual([]);
  });

  it("asks for the end of polling on a 404 from the current poller", async () => {
    const live = ticking({ load: () => Promise.reject(MISSING) });
    await badgeTick(live.tick);
    expect(live.said).toEqual(["unsupported"]);
  });

  it("ignores a late 404, and a late count, from a poller that was replaced", async () => {
    const late404 = ticking({ current: () => false, load: () => Promise.reject(MISSING) });
    await badgeTick(late404.tick);
    const lateCount = ticking({ current: () => false });
    await badgeTick(lateCount.tick);
    expect([late404.said, lateCount.said]).toEqual([[], []]);
  });

  it("lets other failures through so the poller backs off", async () => {
    const down = new ApiError("server", 503, "down", "store_unavailable");
    const failing = ticking({ load: () => Promise.reject(down) });
    await expect(badgeTick(failing.tick)).rejects.toBe(down);
  });
});
