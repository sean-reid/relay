import { z } from "zod";

const numbers = z.array(z.number().int());

export function parseNumbers(text: string): number[] {
  return numbers.parse(text.split(",").map(Number));
}

export function total(xs: number[]): number {
  return xs.reduce((sum, x) => sum + x, 0);
}

export function shout(s: string): string {
  return `${s.toUpperCase()}!`;
}
