import type { RunItem } from "../api/types.ts";

/** The damaged ids to show: each once, leaving out any run the list now loads. */
export function damagedToShow(
  first: readonly string[],
  older: readonly string[],
  runs: readonly RunItem[],
): string[] {
  const loaded = new Set(runs.map((item) => item.run.run_id));
  return [...new Set([...first, ...older])].filter((id) => !loaded.has(id));
}
