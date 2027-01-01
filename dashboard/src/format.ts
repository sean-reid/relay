const NANOS = 1_000_000_000n;

function toNanos(amount: string): bigint | null {
  const match = /^(\d+)(?:\.(\d+))?$/.exec(amount);
  if (match === null) return null;
  return BigInt(match[1] ?? "0") * NANOS + BigInt((match[2] ?? "").padEnd(9, "0").slice(0, 9));
}

/** The sum of decimal-string amounts; one that isn't a number counts as nothing. */
export function sumUsd(amounts: readonly string[]): string {
  const total = amounts.reduce((sum, amount) => sum + (toNanos(amount) ?? 0n), 0n);
  return `${total / NANOS}.${(total % NANOS).toString().padStart(9, "0")}`;
}

/** The larger of two amounts; one that isn't a number counts as nothing. */
export function maxUsd(a: string, b: string): string {
  return (toNanos(a) ?? 0n) >= (toNanos(b) ?? 0n) ? a : b;
}

/**
 * A decimal-string amount in USD to `places`, rounded half up, thousands grouped, and "<$0.01"
 * (at two places) for a non-zero amount that would round to nothing.
 */
function dollars(amount: string, places: number): string {
  const nanos = toNanos(amount);
  if (nanos === null) return amount;
  const scale = 10n ** BigInt(places);
  const step = NANOS / scale;
  const units = (nanos + step / 2n) / step;
  if (units === 0n && nanos !== 0n) return `<$0.${"1".padStart(places, "0")}`;
  const whole = (units / scale).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return `$${whole}.${(units % scale).toString().padStart(places, "0")}`;
}

/** Money everywhere but inside an attempt's detail. */
export function formatMoney(amount: string): string {
  return dollars(amount, 2);
}

/** What one attempt cost, where fractions of a cent matter. */
export function formatAttemptCost(amount: string): string {
  return dollars(amount, 4);
}

export function formatCount(value: number): string {
  return value.toLocaleString("en-US");
}

const UNITS: [limit: number, size: number, label: string][] = [
  [60_000, 1_000, "s"],
  [3_600_000, 60_000, "min"],
  [86_400_000, 3_600_000, "h"],
  [30 * 86_400_000, 86_400_000, "d"],
];

/** "12 s ago", "in 5 h", or "just now" inside five seconds. */
export function relativeTime(iso: string, now: number): string {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return iso;
  const delta = then - now;
  const span = Math.abs(delta);
  if (span < 5_000) return "just now";
  for (const [limit, size, label] of UNITS) {
    if (span < limit) {
      const count = delta < 0 ? Math.floor(span / size) : Math.ceil(span / size);
      const text = `${count} ${label}`;
      return delta < 0 ? `${text} ago` : `in ${text}`;
    }
  }
  return formatDate(iso);
}

export function formatDate(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return new Intl.DateTimeFormat("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
  }).format(date);
}

export function formatClock(iso: string, now: number): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const time = new Intl.DateTimeFormat("en-GB", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
  const day = (value: Date | number): string => new Intl.DateTimeFormat("en-CA").format(value);
  if (day(date) === day(now)) return time;
  const label = new Intl.DateTimeFormat("en-GB", {
    day: "numeric",
    month: "short",
  }).format(date);
  return `${label} ${time}`;
}

export function shortId(id: string): string {
  return id.slice(0, 8);
}
