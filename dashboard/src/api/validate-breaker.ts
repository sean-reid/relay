import { list, MalformedError, obj } from "./shape.ts";
import type { BreakerProbe, RunBreaker } from "./types.ts";
import { lenient, MONEY } from "./validate-carry.ts";

const FINDINGS = ["broke", "special_cased", "weakened_assertion", "stub_passes", "nothing_found"];
const ENDINGS = ["finished", "capped", "unfinished"];
const WHAT = "a breaker record";

function text(value: unknown): void {
  if (value !== null && typeof value !== "string") throw new MalformedError(WHAT);
}

function probe(value: unknown): BreakerProbe {
  const record = obj(value, WHAT);
  if (typeof record["finding"] !== "string" || !FINDINGS.includes(record["finding"])) {
    throw new MalformedError(WHAT);
  }
  const again = record["reproduced"];
  if (again !== null && typeof again !== "boolean") throw new MalformedError(WHAT);
  const status = record["exit_status"];
  if (status !== null && !Number.isInteger(status)) throw new MalformedError(WHAT);
  text(record["command"]);
  text(record["detail"]);
  return record as unknown as BreakerProbe;
}

function breaker(value: unknown): RunBreaker {
  const record = obj(value, WHAT);
  if (typeof record["ended"] !== "string" || !ENDINGS.includes(record["ended"])) {
    throw new MalformedError(WHAT);
  }
  const spent = record["spent_usd"];
  if (spent !== null && (typeof spent !== "string" || !MONEY.test(spent))) {
    throw new MalformedError(WHAT);
  }
  if (typeof record["spent_up_to"] !== "boolean") throw new MalformedError(WHAT);
  list(record["probes"], WHAT).forEach(probe);
  return record as unknown as RunBreaker;
}

/** The run's breaker block, and whether the API said the record could not be read. A block this
 * page cannot read is dropped with a warning. */
export function lenientBreaker(value: unknown): {
  breaker: RunBreaker | null;
  breaker_damaged: boolean;
} {
  if (
    typeof value === "object" &&
    value !== null &&
    (value as Record<string, unknown>)["damaged"] === true
  ) {
    return { breaker: null, breaker_damaged: true };
  }
  return { breaker: lenient(value, breaker, WHAT) ?? null, breaker_damaged: false };
}
