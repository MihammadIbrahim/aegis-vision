/**
 * Registered at module load, before the app renders (imported first by `index.ts`).
 *
 * When the app is killed, Android starts the JS bundle without UI for a data-only alarm push (expo-notifications →
 * expo-task-manager) or for a press on the notification's Acknowledge button (Notifee's headless event task). Both
 * handlers must therefore exist as soon as the bundle loads. Android only: iOS receives no alarm pushes (no APNs
 * configuration).
 */
import notifee from "@notifee/react-native";
import * as Notifications from "expo-notifications";
import * as TaskManager from "expo-task-manager";
import { Platform } from "react-native";

import { ALARM_PUSH_TASK, handleAlarmEvent, handleAlarmPush } from "./alarmNotifications";

export function registerBackgroundAlarm(): void {
  if (Platform.OS !== "android") return;
  if (!TaskManager.isTaskDefined(ALARM_PUSH_TASK)) {
    TaskManager.defineTask(ALARM_PUSH_TASK, async ({ data, error }) => {
      if (error) return;
      await handleAlarmPush(data).catch(() => undefined);
    });
  }
  notifee.onBackgroundEvent(handleAlarmEvent);
  void Notifications.registerTaskAsync(ALARM_PUSH_TASK).catch(() => undefined);
}

registerBackgroundAlarm();
