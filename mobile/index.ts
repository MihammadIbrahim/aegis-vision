// The background alarm handlers must be registered before the app renders: Android may start this bundle without UI
// for a data-only alarm push or a press on a notification's Acknowledge button while the app is killed.
import "./src/notifications/backgroundAlarm";
import "expo-router/entry";
