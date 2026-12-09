// Display formatting shared by every feature.
//
// Dates and times follow the organization's preferences (Organization Settings: time zone, date format
// DD/MM/YYYY | MM/DD/YYYY | YYYY-MM-DD, time format 24H | 12H), loaded once per signed-in session by
// ``useDisplayPreferences``. Until they are known (or when the time zone is not valid) the browser's own
// format and time zone are used.
import { useSyncExternalStore } from "react";

export interface DisplayPreferences {
  time_zone: string;
  date_format: string;
  time_format: string;
}

let preferences: DisplayPreferences | null = null;
const listeners = new Set<() => void>();

/** Sets (or, with null, clears) the organization's display preferences; every page re-renders with them. */
export function setDisplayPreferences(next: DisplayPreferences | null): void {
  preferences = next;
  listeners.forEach((listener) => listener());
}

export function getDisplayPreferences(): DisplayPreferences | null {
  return preferences;
}

/** Re-renders the caller when the preferences change (used once, by the app shell). */
export function useDisplayPreferences(): DisplayPreferences | null {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    () => preferences,
    () => null,
  );
}

type Parts = Record<"year" | "month" | "day" | "hour" | "minute" | "second" | "dayPeriod", string>;

function parts(date: Date, p: DisplayPreferences): Parts | null {
  try {
    const formatter = new Intl.DateTimeFormat("en-US", {
      timeZone: p.time_zone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: p.time_format === "12H",
    });
    const out = { year: "", month: "", day: "", hour: "", minute: "", second: "", dayPeriod: "" };
    for (const part of formatter.formatToParts(date)) {
      if (part.type in out) out[part.type as keyof Parts] = part.value;
    }
    if (p.time_format !== "12H" && out.hour === "24") out.hour = "00";
    return out;
  } catch {
    return null; // an unknown time zone: fall back to the browser
  }
}

function datePart(x: Parts, format: string): string {
  if (format === "MM/DD/YYYY") return `${x.month}/${x.day}/${x.year}`;
  if (format === "YYYY-MM-DD") return `${x.year}-${x.month}-${x.day}`;
  return `${x.day}/${x.month}/${x.year}`;
}

function timePart(x: Parts, format: string, seconds: boolean): string {
  const clock = `${x.hour}:${x.minute}${seconds ? `:${x.second}` : ""}`;
  return format === "12H" ? `${clock} ${x.dayPeriod}` : clock;
}

function valid(value: string | number | Date | null | undefined): Date | null {
  if (value === null || value === undefined || value === "") return null;
  const date = value instanceof Date ? value : new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** Date and time, e.g. "02/12/2026 14:05:09" in the organization's format; "—" when there is none. */
export function formatDateTime(value: string | number | Date | null | undefined): string {
  const date = valid(value);
  if (!date) return "—";
  const x = preferences ? parts(date, preferences) : null;
  if (!x || !preferences) return date.toLocaleString();
  return `${datePart(x, preferences.date_format)} ${timePart(x, preferences.time_format, true)}`;
}

/** The date only, in the organization's format. */
export function formatDate(value: string | number | Date | null | undefined): string {
  const date = valid(value);
  if (!date) return "—";
  const x = preferences ? parts(date, preferences) : null;
  if (!x || !preferences) return date.toLocaleDateString();
  return datePart(x, preferences.date_format);
}

/** The time only (with seconds), in the organization's format and time zone. */
export function formatTime(value: string | number | Date | null | undefined): string {
  const date = valid(value);
  if (!date) return "—";
  const x = preferences ? parts(date, preferences) : null;
  if (!x || !preferences) return date.toLocaleTimeString();
  return timePart(x, preferences.time_format, true);
}

/** "IT Block › Ground › Server Room", skipping missing levels; "—" when there is nothing. */
export function formatLocationPath(...parts: Array<string | null | undefined>): string {
  const present = parts.filter((p): p is string => Boolean(p));
  return present.length ? present.join(" › ") : "—";
}
