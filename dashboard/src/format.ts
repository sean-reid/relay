/** A decimal-string amount in USD: two places at least, trailing zeros past that dropped. */
export function formatMoney(amount: string): string {
  const match = /^(\d+)(?:\.(\d+))?$/.exec(amount);
  if (match === null) return amount;
  const whole = (match[1] ?? "0").replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const fraction = (match[2] ?? "").replace(/0+$/, "").padEnd(2, "0");
  return `$${whole}.${fraction}`;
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
  return formatDate(iso, undefined);
}

export function formatDate(iso: string, timeZone: string | undefined): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return new Intl.DateTimeFormat("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
    ...(timeZone ? { timeZone } : {}),
  }).format(date);
}

export function formatClock(iso: string, now: number, timeZone: string | undefined): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const zone = timeZone ? { timeZone } : {};
  const time = new Intl.DateTimeFormat("en-GB", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    ...zone,
  }).format(date);
  const day = (value: Date | number): string =>
    new Intl.DateTimeFormat("en-CA", zone).format(value);
  if (day(date) === day(now)) return time;
  const label = new Intl.DateTimeFormat("en-GB", {
    day: "numeric",
    month: "short",
    ...zone,
  }).format(date);
  return `${label} ${time}`;
}

export function shortId(id: string): string {
  return id.slice(0, 8);
}
