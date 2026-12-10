import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { forgetAll, forgetSaved, memo, useDisk } from "./memo.ts";

describe("memo", () => {
  beforeEach(forgetAll);

  it("returns what was remembered for the same owner and key", () => {
    const budget = memo<{ n: number }>("budget");
    budget.remember("a@example.com", { n: 1 }, "2026-11");
    expect(budget.recall("a@example.com", "2026-11")).toEqual({ n: 1 });
  });

  it("keeps owners, keys and names apart", () => {
    const budget = memo<number>("budget");
    budget.remember("a@example.com", 1, "2026-11");
    expect(budget.recall("b@example.com", "2026-11")).toBeUndefined();
    expect(budget.recall("a@example.com", "2026-10")).toBeUndefined();
    expect(memo<number>("runs").recall("a@example.com", "2026-11")).toBeUndefined();
  });

  it("forgets everything", () => {
    const runs = memo<number>("runs");
    runs.remember("a@example.com", 1);
    forgetAll();
    expect(runs.recall("a@example.com")).toBeUndefined();
  });

  describe("saved on the device", () => {
    const shelf = new Map<string, string>();
    const storage = {
      getItem: (key: string) => shelf.get(key) ?? null,
      setItem: (key: string, value: string) => void shelf.set(key, value),
      removeItem: (key: string) => void shelf.delete(key),
      get length() {
        return shelf.size;
      },
      key: (index: number) => [...shelf.keys()][index] ?? null,
    };
    const check = (saved: unknown): number => {
      if (typeof saved !== "number") throw new Error("not a number");
      return saved;
    };

    beforeEach(() => {
      shelf.clear();
      useDisk(storage);
    });
    afterEach(() => {
      useDisk(null);
    });

    it("is recalled after the page's own copy is gone", () => {
      memo<number>("budget", check).remember("a@example.com", 7, "2026-11");
      forgetAll();
      expect(memo<number>("budget", check).recall("a@example.com", "2026-11")).toBe(7);
    });

    it("is neither saved nor recalled without an owner", () => {
      const saved = memo<number>("budget", check);
      saved.remember("", 7, "2026-11");
      expect(shelf.size).toBe(0);
      shelf.set("relay.memo.budget\n\n2026-11", "7");
      forgetAll();
      expect(saved.recall("", "2026-11")).toBeUndefined();
    });

    it("gives the check the key", () => {
      const seen: (string | undefined)[] = [];
      const saved = memo<number>("budget", (value, key) => {
        seen.push(key);
        return check(value);
      });
      saved.remember("a@example.com", 7, "api\n2026-11");
      forgetAll();
      saved.recall("a@example.com", "api\n2026-11");
      expect(seen).toEqual(["api\n2026-11"]);
    });

    it("keeps one API's figures from another's", () => {
      const saved = memo<number>("budget", check);
      saved.remember("a@example.com", 7, "https://a.example\n2026-11");
      forgetAll();
      expect(saved.recall("a@example.com", "https://b.example\n2026-11")).toBeUndefined();
    });

    it("is not kept by a memo that was not given a check", () => {
      memo<number>("runs").remember("a@example.com", 7);
      forgetAll();
      expect(memo<number>("runs").recall("a@example.com")).toBeUndefined();
      expect(shelf.size).toBe(0);
    });

    it("drops a saved value the check refuses", () => {
      shelf.set("relay.memo.budget\na@example.com\n2026-11", '"text"');
      expect(memo<number>("budget", check).recall("a@example.com", "2026-11")).toBeUndefined();
      expect(shelf.size).toBe(0);
    });

    it("is removed on sign-out and leaves other keys alone", () => {
      shelf.set("relay.refresh", "token");
      memo<number>("budget", check).remember("a@example.com", 7, "2026-11");
      forgetSaved();
      forgetAll();
      expect(memo<number>("budget", check).recall("a@example.com", "2026-11")).toBeUndefined();
      expect([...shelf.keys()]).toEqual(["relay.refresh"]);
    });

    it("still answers when the device will not take it", () => {
      useDisk({
        ...storage,
        setItem: () => {
          throw new Error("full");
        },
      });
      const saved = memo<number>("budget", check);
      saved.remember("a@example.com", 7);
      expect(saved.recall("a@example.com")).toBe(7);
    });
  });
});
