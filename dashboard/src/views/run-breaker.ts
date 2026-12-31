import type { BreakerProbe, RunBreaker, RunDetail } from "../api/types.ts";
import { h, type Child } from "../dom.ts";
import {
  ADVICE_LINE,
  COMMAND_HELD,
  DAMAGED_LINE,
  DETAIL_HELD,
  findingWords,
  foundNothing,
  nothingText,
  openingText,
  standing,
} from "../runs/breaker.ts";
import { pill } from "./chrome.ts";

function probeCard(probe: BreakerProbe, index: number): HTMLElement {
  const { label, note } = standing(probe);
  const confirmed = label === "confirmed";
  const shown = (text: string | null, mono: boolean): HTMLElement =>
    text === null
      ? h("p", { class: "m" }, mono ? COMMAND_HELD : DETAIL_HELD)
      : mono
        ? h("pre", { class: "mono wrap" }, text)
        : h("p", {}, text);
  return h(
    "div",
    { class: "card", "data-key": `breaker-probe:${index}` },
    h(
      "div",
      { class: "row" },
      h("span", { class: "t" }, findingWords(probe.finding)),
      pill(label, confirmed ? "bad" : "warn"),
    ),
    note !== null && h("p", { class: "m" }, note),
    probe.exit_status !== null && h("p", { class: "m" }, `Exit status ${probe.exit_status}`),
    shown(probe.command, true),
    probe.detail !== "" && shown(probe.detail, false),
  );
}

/** What trying to break the result found, between the combined change and the history; nothing for a run without one. */
export function breakerSection(detail: RunDetail): Child[] {
  if (detail.breaker_damaged) {
    return [
      h("h2", { class: "sec" }, "Tried to break it"),
      h("p", { class: "banner", "data-key": "breaker-damaged" }, DAMAGED_LINE),
    ];
  }
  const record: RunBreaker | null = detail.breaker;
  if (record === null) return [];
  const nothing = nothingText(record);
  return [
    h("h2", { class: "sec" }, "Tried to break it"),
    h(
      "div",
      { class: "card", "data-key": "breaker" },
      h("p", {}, openingText(record)),
      h("p", { class: "m" }, ADVICE_LINE),
    ),
    ...record.probes.flatMap((probe, index) =>
      foundNothing(probe) ? [] : [probeCard(probe, index)],
    ),
    nothing !== null && h("p", { class: "m pad", "data-key": "breaker-nothing" }, nothing),
  ];
}
