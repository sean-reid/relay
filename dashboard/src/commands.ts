/** How the page spells the command that `words` names under relay, e.g. "cloud limit". */
export function relayCommand(words: string): string {
  return `relay ${words}`;
}

/** The same, as typed in a relay checkout, where relay is not on the PATH. */
export function fromCheckout(words: string): string {
  return `uv run ${relayCommand(words)}`;
}
