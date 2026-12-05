/** The last good data of a screen, kept for this page load so coming back to it draws at once. */
const held = new Map<string, unknown>();

export interface Memo<T> {
  recall: (owner: string, key?: string) => T | undefined;
  remember: (owner: string, value: T, key?: string) => void;
}

export function memo<T>(name: string): Memo<T> {
  const at = (owner: string, key: string | undefined): string => `${name}\n${owner}\n${key ?? ""}`;
  return {
    recall: (owner, key) => held.get(at(owner, key)) as T | undefined,
    remember: (owner, value, key) => {
      held.set(at(owner, key), value);
    },
  };
}

export function forgetAll(): void {
  held.clear();
}
