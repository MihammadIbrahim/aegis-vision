// The Personnel page unlock (decision D-030). Organization Admins re-enter their password; the Core API answers with a
// short-lived unlock token that every Personnel / import request sends as `X-Personnel-Unlock`. It is kept in memory
// only (never in storage), ends at its expiry or on sign-out, and is dropped as soon as the server says
// PERSONNEL_LOCKED, so the page asks for the password again.
import { useSyncExternalStore } from "react";

export interface Unlock {
  token: string;
  expiresAt: number; // epoch milliseconds
}

let current: Unlock | null = null;
let timer: ReturnType<typeof setTimeout> | undefined;
const listeners = new Set<() => void>();

function notify(): void {
  listeners.forEach((listener) => listener());
}

export function setUnlock(token: string, expiresAt: string | number): void {
  const at = typeof expiresAt === "number" ? expiresAt : Date.parse(expiresAt);
  current = { token, expiresAt: at };
  if (timer) clearTimeout(timer);
  timer = setTimeout(clearUnlock, Math.max(0, at - Date.now()));
  notify();
}

export function clearUnlock(): void {
  if (timer) clearTimeout(timer);
  timer = undefined;
  if (current === null) return;
  current = null;
  notify();
}

/** The valid unlock, or null (expired grants count as none). */
export function getUnlock(): Unlock | null {
  if (current && current.expiresAt <= Date.now()) {
    current = null;
  }
  return current;
}

export function unlockHeaders(): Record<string, string> {
  const unlock = getUnlock();
  return unlock ? { "X-Personnel-Unlock": unlock.token } : {};
}

export function useUnlock(): Unlock | null {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    getUnlock,
    getUnlock,
  );
}
