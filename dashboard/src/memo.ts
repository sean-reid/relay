/** The last good data of a screen, kept for this page load so coming back to it draws at once. */
const held = new Map<string, unknown>();

const SAVED = "relay.memo.";

interface Disk {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
  readonly length: number;
  key(index: number): string | null;
}

let disk: Disk | null = typeof localStorage === "undefined" ? null : localStorage;

/** Where saved memos live; tests give their own. */
export function useDisk(next: Disk | null): void {
  disk = next;
}

export interface Memo<T> {
  recall: (owner: string, key?: string) => T | undefined;
  remember: (owner: string, value: T, key?: string) => void;
}

/**
 * A memo of `name`. With `check` the value is also saved on this device, for a signed-in owner
 * only, and a saved one is recalled in a later page load if `check` accepts it (it is given the
 * key too), so the screen draws before the API answers.
 */
export function memo<T>(
  name: string,
  check?: (saved: unknown, key: string | undefined) => T,
): Memo<T> {
  const at = (owner: string, key: string | undefined): string => `${name}\n${owner}\n${key ?? ""}`;
  return {
    recall: (owner, key) => {
      const id = at(owner, key);
      if (held.has(id)) return held.get(id) as T;
      if (check === undefined || disk === null || owner === "") return undefined;
      try {
        const text = disk.getItem(SAVED + id);
        if (text === null) return undefined;
        const value = check(JSON.parse(text), key);
        held.set(id, value);
        return value;
      } catch {
        disk.removeItem(SAVED + id);
        return undefined;
      }
    },
    remember: (owner, value, key) => {
      const id = at(owner, key);
      held.set(id, value);
      if (check === undefined || disk === null || owner === "") return;
      try {
        disk.setItem(SAVED + id, JSON.stringify(value));
      } catch {
        // storage is full or off; the screen still has the copy in memory
      }
    },
  };
}

export function forgetAll(): void {
  held.clear();
}

/** Drops what was saved on this device, for example on sign-out. */
export function forgetSaved(): void {
  if (disk === null) return;
  const names: string[] = [];
  for (let index = 0; index < disk.length; index += 1) {
    const name = disk.key(index);
    if (name?.startsWith(SAVED) === true) names.push(name);
  }
  for (const name of names) disk.removeItem(name);
}
