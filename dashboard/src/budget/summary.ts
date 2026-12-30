import type { Budget, ModelSpend, RunSpend, Spend, StoreControl } from "../api/types.ts";
import { monthName, storeView } from "../control/state.ts";

const NANOS_PER_USD = 1_000_000_000n;
const MONTHS = [
  "January",
  "February",
  "March",
  "April",
  "May",
  "June",
  "July",
  "August",
  "September",
  "October",
  "November",
  "December",
];

/** A decimal-string amount as whole nanodollars, with no float in between. */
export function toNanos(amount: string): bigint {
  const [whole = "0", fraction = ""] = amount.split(".");
  return BigInt(whole) * NANOS_PER_USD + BigInt(fraction.padEnd(9, "0").slice(0, 9));
}

/** Whole nanodollars as a decimal string, two places at least and no other trailing zeros. */
export function fromNanos(nanos: bigint): string {
  const whole = nanos / NANOS_PER_USD;
  const fraction = (nanos % NANOS_PER_USD).toString().padStart(9, "0").replace(/0+$/, "");
  return `${whole.toString()}.${fraction.padEnd(2, "0")}`;
}

/** What the month has cost: what settled plus what running work still holds. */
export function spent(item: Spend): bigint {
  return toNanos(item.settled_usd) + toNanos(item.held_usd);
}

/** Settled cost per accepted attempt, rounded to a hundredth of a cent, or null with none. */
export function costPerAccepted(budget: Budget): string | null {
  if (budget.accepted === 0) return null;
  const each = toNanos(budget.settled_usd) / BigInt(budget.accepted);
  const step = 100_000n;
  return fromNanos(((each + step / 2n) / step) * step);
}

/** Tenths of a percent of `whole` that `part` makes, rounded down, and over 1000 when part is more. */
export function tenths(part: bigint, whole: bigint): number {
  if (whole <= 0n) return 0;
  return Number((part * 1000n) / whole);
}

/** The width of a bar for `part` of `whole`, capped at full. */
function fillOf(part: bigint, whole: bigint): number {
  return Math.min(100, tenths(part, whole) / 10);
}

export function formatPercent(part: bigint, whole: bigint): string {
  if (part <= 0n || whole <= 0n) return "0%";
  const value = tenths(part, whole);
  if (value === 0) return "<0.1%";
  return `${(value / 10).toString()}%`;
}

export interface Meter {
  label: string;
  amount: string;
  percent: string;
  fill: number;
}

function meter(label: string, item: Spend, total: bigint): Meter {
  const amount = spent(item);
  return {
    label,
    amount: fromNanos(amount),
    percent: formatPercent(amount, total),
    fill: fillOf(amount, total),
  };
}

/** One meter per model, each the model's share of the month's spend. */
export function modelMeters(budget: Budget): Meter[] {
  const total = spent(budget);
  return budget.by_model.map((item: ModelSpend) => meter(item.model, item, total));
}

export function runLabel(item: RunSpend): string {
  return `${item.project_id ?? "unknown run"} · ${item.run_id.slice(0, 8)}`;
}

export interface Limit {
  fill: number;
  percent: string;
  remaining: string;
  over: boolean;
}

/** How much of the limit the month has used, or null with no limit set. */
export function limitUse(budget: Budget): Limit | null {
  if (budget.limit_usd === null) return null;
  const limit = toNanos(budget.limit_usd);
  const used = spent(budget);
  const over = used > limit;
  const none = limit === 0n;
  return {
    fill: none ? (used > 0n ? 100 : 0) : fillOf(used, limit),
    percent: none ? (used > 0n ? "over" : "0%") : formatPercent(used, limit),
    remaining: fromNanos(over ? used - limit : limit - used),
    over,
  };
}

/** Whether the shown month is this one and needs a larger limit: the loop's month hold is on, or
 * the spend has reached the limit. */
export function needsRaise(budget: Budget, control: StoreControl | null, now: number): boolean {
  if (budget.month !== currentMonth(now)) return false;
  const view = storeView(control);
  if (view.kind === "month" && monthName(view.since) === monthName(new Date(now).toISOString())) {
    return true;
  }
  return budget.limit_usd !== null && spent(budget) >= toNanos(budget.limit_usd);
}

export function currentMonth(now: number): string {
  return new Date(now).toISOString().slice(0, 7);
}

export function shiftMonth(month: string, delta: number): string {
  const [year = 0, number = 1] = month.split("-").map(Number);
  const index = year * 12 + (number - 1) + delta;
  const shown = (index % 12) + 1;
  return `${Math.floor(index / 12)
    .toString()
    .padStart(4, "0")}-${shown.toString().padStart(2, "0")}`;
}

export function monthLabel(month: string): string {
  const [year = "", number = "1"] = month.split("-");
  return `${MONTHS[Number(number) - 1] ?? month} ${year}`;
}

/** Whole days until the next UTC month begins, rounded up. */
export function daysLeft(now: number): number {
  const date = new Date(now);
  const end = Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + 1, 1);
  return Math.ceil((end - now) / 86_400_000);
}
