import type { Page } from "./types.ts";

export type Obj = Record<string, unknown>;

export class MalformedError extends Error {
  constructor(what: string) {
    super(`The API sent ${what} in a shape this page does not understand.`);
    this.name = "MalformedError";
  }
}

export function obj(value: unknown, what: string): Obj {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new MalformedError(what);
  }
  return value as Obj;
}

export function list(value: unknown, what: string): unknown[] {
  if (!Array.isArray(value)) throw new MalformedError(what);
  return value;
}

export function strings(record: Obj, keys: string[], what: string): void {
  for (const key of keys) {
    if (typeof record[key] !== "string") throw new MalformedError(what);
  }
}

export function page(value: unknown, what: string): Page<unknown> {
  const body = obj(value, what);
  const items = list(body["items"], what);
  const next = body["next"];
  if (next !== null && typeof next !== "string") throw new MalformedError(what);
  return { items, next };
}

export function count(record: Obj, key: string, what: string): void {
  const value = record[key];
  if (typeof value !== "number" || !Number.isInteger(value) || value < 0) {
    throw new MalformedError(what);
  }
}
