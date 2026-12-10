import type { Budget } from "../api/types.ts";
import { budget as checkBudget } from "../api/validate.ts";

export interface Kept {
  budget: Budget;
  at: number;
}

/** A saved budget is taken back only if it is for `month`, was kept in the past, and is whole. */
export function checkKept(saved: unknown, month: string, now: number): Kept {
  if (typeof saved !== "object" || saved === null) throw new Error("nothing was saved");
  const { budget, at } = saved as Partial<Record<keyof Kept, unknown>>;
  if (typeof at !== "number" || !Number.isFinite(at) || at > now) {
    throw new Error("a saved budget has no usable time");
  }
  const checked = checkBudget(budget);
  if (checked.month !== month) throw new Error("a saved budget is for another month");
  return { budget: checked, at };
}
