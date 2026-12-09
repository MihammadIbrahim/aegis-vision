import { api } from "../../api/client";
import type { AppNotification } from "./types";

/** Fired after notifications are read here, so the topbar count refreshes at once. */
export const NOTIFICATIONS_CHANGED = "cctv:notifications-changed";

function changed(): void {
  window.dispatchEvent(new Event(NOTIFICATIONS_CHANGED));
}

/** Server-side filters of GET /notifications: one kind, and whole days in the organization's time zone. */
export interface NotificationFilters {
  kind?: string;
  date_from?: string;
  date_to?: string;
}

export const notifications = {
  list: (unreadOnly: boolean, limit = 100, filters: NotificationFilters = {}) =>
    api<AppNotification[]>("/notifications", {
      query: {
        unread_only: unreadOnly,
        limit,
        kind: filters.kind || undefined,
        date_from: filters.date_from || undefined,
        date_to: filters.date_to || undefined,
      },
    }),
  read: async (id: string) => {
    await api<void>(`/notifications/${id}/read`, { method: "POST" });
    changed();
  },
  readAll: async () => {
    const result = await api<{ marked_read: number }>("/notifications/read-all", { method: "POST" });
    changed();
    return result;
  },
};
