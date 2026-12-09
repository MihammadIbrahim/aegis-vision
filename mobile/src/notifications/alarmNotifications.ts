/**
 * The looping alarm on a killed, locked or backgrounded phone (Android).
 *
 * The Core API sends every alert push as a **high-priority data-only** FCM message: `kind`, `notification_id`,
 * `alert_id`, `alert_type` and `priority`, with no names, places or text. Android hands such a message to the app
 * even when it is killed: `expo-notifications` starts the JS bundle without UI and runs `ALARM_PUSH_TASK` (registered
 * in `backgroundAlarm.ts`), which calls `handleAlarmPush`.
 *
 * `showAlarmNotification` posts one notification per alert with Notifee:
 * * on the `security-alarm` channel (maximum importance, the bundled siren with **alarm** audio usage, so it rings in
 *   silent mode, and Do Not Disturb bypass where allowed);
 * * with `loopSound` (Android `FLAG_INSISTENT`): the siren repeats until the notification is cancelled;
 * * as an `ongoing` alarm-category notification with a full-screen intent, which wakes the screen;
 * * with an **Acknowledge** button.
 *
 * Acknowledge (`handleAlarmEvent`, also in the background) posts `/alerts/{id}/acknowledge` with the stored session
 * token. Only when the server confirms (or the alert is already closed) is the notification cancelled, which stops
 * the siren. If the server cannot be reached, the alarm keeps ringing and says so.
 *
 * Android stops an insistent sound when the Guard pulls down the notification shade. The notification then stays,
 * ongoing, with its Acknowledge button until it is pressed or the app is opened.
 *
 * While the app is open, the in-app alarm (`AlarmProvider`) rings instead. It cancels these notifications when the
 * app comes to the foreground, and posts them when it goes to the background. Both use the same notification ID per
 * alert, so one alert never rings twice.
 */
import notifee, {
  AndroidCategory,
  AndroidImportance,
  AndroidVisibility,
  EventType,
  type Event,
} from "@notifee/react-native";
import { AppState, Platform } from "react-native";

import type { AlertPriority, AlertType } from "../api/types";
import { API_BASE_URL, API_PREFIX, REQUEST_TIMEOUT_MS } from "../config";
import { ALERT_TYPE_LABEL } from "../lib/format";
import { newId } from "../lib/ids";
import { secureGet } from "../lib/secure";
import { SECURE_KEYS } from "../lib/storageKeys";
import { ALARM_CHANNEL_ID, ensureAlarmChannel } from "./notifications";

/** The expo-task-manager task that receives data-only alarm pushes (also when the app is killed). */
export const ALARM_PUSH_TASK = "guard-alarm-push";
export const ACKNOWLEDGE_ACTION_ID = "acknowledge";
const ID_PREFIX = "alarm-";

/** Push kinds that ring the looping alarm (the server sends these data-only). */
export const ALARM_KINDS: ReadonlySet<string> = new Set([
  "ALERT_NEW",
  "ALERT_ESCALATED",
  "ALERT_AUTO_ESCALATED",
  "ALERT_ASSISTANCE_BROADCAST",
]);

export interface AlarmPush {
  kind: string;
  alertId: string;
  alertType: AlertType | null;
  priority: AlertPriority | null;
}

export function alarmNotificationId(alertId: string): string {
  return `${ID_PREFIX}${alertId}`;
}

// --- Parsing ----------------------------------------------------------------------------------------------------------

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** The FCM data map, whether given directly or inside the task payload ({data: {...}, notification: null, ...}). */
function dataOf(payload: Record<string, unknown>): Record<string, unknown> {
  const inner = isRecord(payload.data) ? payload.data : payload;
  if (typeof inner.dataString === "string") {
    try {
      const parsed: unknown = JSON.parse(inner.dataString);
      if (isRecord(parsed)) return { ...parsed, ...inner };
    } catch {
      // not JSON: use the map as it is
    }
  }
  return inner;
}

/** An alarm push from the background task's payload, or null for anything else (other kinds, taps, bad data). */
export function parseAlarmPush(payload: unknown): AlarmPush | null {
  if (!isRecord(payload) || "actionIdentifier" in payload) return null;
  const data = dataOf(payload);
  const kind = data.kind;
  const alertId = data.alert_id;
  if (typeof kind !== "string" || !ALARM_KINDS.has(kind)) return null;
  if (typeof alertId !== "string" || !/^[0-9a-fA-F-]{8,64}$/.test(alertId)) return null;
  const type = data.alert_type;
  const priority = data.priority;
  return {
    kind,
    alertId,
    alertType: typeof type === "string" && type in ALERT_TYPE_LABEL ? (type as AlertType) : null,
    priority: priority === "HIGH" || priority === "STANDARD" ? priority : null,
  };
}

// --- The notification -------------------------------------------------------------------------------------------------

const BODY: Record<string, string> = {
  ALERT_NEW: "Tap Acknowledge to confirm. The alarm rings until you do.",
  ALERT_ESCALATED: "You were added to this alert. Tap Acknowledge to confirm.",
  ALERT_AUTO_ESCALATED: "No Guard acknowledged in time. Tap Acknowledge to confirm.",
  ALERT_ASSISTANCE_BROADCAST: "A Guard needs more Guards. Tap Acknowledge to confirm.",
};

export function alarmText(push: AlarmPush, note?: string): { title: string; body: string } {
  const label = push.alertType ? ALERT_TYPE_LABEL[push.alertType] : "Security alert";
  return {
    title: `${push.priority === "HIGH" ? "HIGH PRIORITY: " : ""}${label}`,
    body: note ?? BODY[push.kind] ?? BODY.ALERT_NEW,
  };
}

/** Posts (or replaces) the looping alarm notification of one alert. Android only; never throws. */
export async function showAlarmNotification(push: AlarmPush, note?: string): Promise<void> {
  if (Platform.OS !== "android") return;
  try {
    await ensureAlarmChannel();
    const { title, body } = alarmText(push, note);
    await notifee.displayNotification({
      id: alarmNotificationId(push.alertId),
      title,
      body,
      data: {
        kind: push.kind,
        alert_id: push.alertId,
        alert_type: push.alertType ?? "",
        priority: push.priority ?? "",
      },
      android: {
        channelId: ALARM_CHANNEL_ID,
        category: AndroidCategory.ALARM,
        importance: AndroidImportance.HIGH,
        visibility: AndroidVisibility.PUBLIC,
        loopSound: true,
        ongoing: true,
        autoCancel: false,
        lightUpScreen: true,
        pressAction: { id: "default", launchActivity: "default" },
        fullScreenAction: { id: "default", launchActivity: "default" },
        actions: [{ title: "Acknowledge", pressAction: { id: ACKNOWLEDGE_ACTION_ID } }],
      },
    });
  } catch {
    // Notifee unavailable (e.g. Expo Go): the in-app alarm still rings when the app is opened.
  }
}

export async function cancelAlarmNotification(alertId: string): Promise<void> {
  try {
    await notifee.cancelNotification(alarmNotificationId(alertId));
  } catch {
    // nothing displayed
  }
}

export async function cancelAllAlarmNotifications(): Promise<void> {
  try {
    const shown = await notifee.getDisplayedNotifications();
    const ids = shown.map((n) => n.id ?? n.notification.id ?? "").filter((id) => id.startsWith(ID_PREFIX));
    if (ids.length > 0) await notifee.cancelDisplayedNotifications(ids);
  } catch {
    // nothing displayed
  }
}

// --- In-process signals for the in-app alarm --------------------------------------------------------------------------

export type AlarmSignal = { type: "push"; push: AlarmPush } | { type: "acknowledged"; alertId: string };
const listeners = new Set<(signal: AlarmSignal) => void>();

/** AlarmProvider listens: a push means "refresh the alert list", an acknowledgement means "stop ringing for it". */
export function subscribeAlarmSignals(listener: (signal: AlarmSignal) => void): () => void {
  listeners.add(listener);
  return () => void listeners.delete(listener);
}

function emit(signal: AlarmSignal): void {
  listeners.forEach((listener) => {
    try {
      listener(signal);
    } catch {
      // a listener's failure never stops the alarm
    }
  });
}

// --- Background handlers ----------------------------------------------------------------------------------------------

/** The background task body: rings for an alarm push unless the app is open (the in-app alarm rings then). */
export async function handleAlarmPush(payload: unknown): Promise<void> {
  const push = parseAlarmPush(payload);
  if (!push) return;
  emit({ type: "push", push });
  if (AppState.currentState === "active") return;
  if (!(await secureGet<string>(SECURE_KEYS.accessToken))) return; // signed out on this phone: never ring
  await showAlarmNotification(push);
}

export type AcknowledgeResult = { status: "CONFIRMED" | "SIGNED_OUT" } | { status: "FAILED"; reason: string };

/** "Acknowledge Alert" from the notification, outside the app (no React tree): the stored token, a fresh ID. */
export async function acknowledgeFromNotification(alertId: string): Promise<AcknowledgeResult> {
  const token = await secureGet<string>(SECURE_KEYS.accessToken);
  if (!token) return { status: "SIGNED_OUT" };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  let status: number;
  let text = "";
  try {
    const response = await fetch(`${API_BASE_URL}${API_PREFIX}/alerts/${alertId}/acknowledge`, {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify({ client_action_id: newId() }),
      signal: controller.signal,
    });
    status = response.status;
    text = await response.text().catch(() => "");
  } catch {
    return { status: "FAILED", reason: "no connection to the server" };
  } finally {
    clearTimeout(timer);
  }
  if (status >= 200 && status < 300) return { status: "CONFIRMED" };
  let code: string | null = null;
  try {
    const body: unknown = JSON.parse(text);
    if (isRecord(body) && typeof body.code === "string") code = body.code;
  } catch {
    // no JSON body
  }
  // Closed meanwhile, or this Guard is no longer a recipient: nothing is left to acknowledge.
  if (code === "ALERT_CLOSED" || status === 404) return { status: "CONFIRMED" };
  if (status === 401) return { status: "SIGNED_OUT" };
  return { status: "FAILED", reason: status >= 500 ? "the server could not complete it" : `refused (HTTP ${status})` };
}

function pushOf(data: Record<string, unknown> | undefined): AlarmPush | null {
  return data ? parseAlarmPush({ data }) : null;
}

/** Notifee events (background and foreground): the Acknowledge button stops the siren once the server confirms. */
export async function handleAlarmEvent({ type, detail }: Event): Promise<void> {
  if (type !== EventType.ACTION_PRESS || detail.pressAction?.id !== ACKNOWLEDGE_ACTION_ID) return;
  const push = pushOf(detail.notification?.data as Record<string, unknown> | undefined);
  if (!push) return;
  const result = await acknowledgeFromNotification(push.alertId);
  if (result.status === "FAILED") {
    // Not confirmed: keep ringing, and say why.
    await showAlarmNotification(
      push,
      `Not confirmed: ${result.reason}. Tap Acknowledge again or open the Guard app.`,
    );
    return;
  }
  if (result.status === "SIGNED_OUT") {
    await cancelAllAlarmNotifications(); // no session on this phone: no alarm may ring
    return;
  }
  await cancelAlarmNotification(push.alertId);
  emit({ type: "acknowledged", alertId: push.alertId });
}
