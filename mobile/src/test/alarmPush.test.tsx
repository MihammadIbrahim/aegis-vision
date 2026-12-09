/* The looping alarm for a killed / locked / backgrounded phone: data-only alarm pushes, the insistent notification
   with its Acknowledge button, and the handover between that notification and the in-app alarm. */
import { act, render, screen, waitFor } from "@testing-library/react-native";
import { AppState, Platform } from "react-native";

import { AlarmOverlay } from "../alarm/AlarmOverlay";
import {
  ACKNOWLEDGE_ACTION_ID,
  ALARM_PUSH_TASK,
  alarmNotificationId,
  handleAlarmEvent,
  handleAlarmPush,
  parseAlarmPush,
  subscribeAlarmSignals,
  type AlarmSignal,
} from "../notifications/alarmNotifications";
import { registerBackgroundAlarm } from "../notifications/backgroundAlarm";
import { resetRouter } from "./routerMock";
import { alert, FakeEngine, fail, mockApi, NETWORK, ok, secureStore, signedInRoutes, storeSession, withProviders } from "./utils";

jest.mock("expo-router", () => require("./routerMock").routerModule);

const notifeeMock = require("@notifee/react-native");
const notifee = notifeeMock.default as {
  displayNotification: jest.Mock;
  cancelNotification: jest.Mock;
  cancelDisplayedNotifications: jest.Mock;
  onBackgroundEvent: jest.Mock;
  onForegroundEvent: jest.Mock;
};
const displayed = notifeeMock.__displayed as Map<
  string,
  { id?: string; android: Record<string, unknown>; body: string; title: string }
>;

const ALERT_ID = "7d0c1e1a-4b7e-4c55-9a8e-2f6f4f1b9a10";
/** The FCM data map as the expo-notifications task receives it for a data-only message (the app killed). */
const TASK_PAYLOAD = {
  data: {
    kind: "ALERT_NEW",
    notification_id: "1f2e3d4c-0000-4000-8000-000000000001",
    alert_id: ALERT_ID,
    alert_type: "WEAPON",
    priority: "HIGH",
    dataString: null,
  },
  notification: null,
  priority: 1,
};

function setPlatform(os: "android" | "ios"): void {
  Object.defineProperty(Platform, "OS", { configurable: true, get: () => os });
}

function setAppState(state: "active" | "background"): void {
  Object.defineProperty(AppState, "currentState", { configurable: true, get: () => state });
}

function actionPress(alertId = ALERT_ID, id = ACKNOWLEDGE_ACTION_ID) {
  return {
    type: 2, // EventType.ACTION_PRESS
    detail: {
      pressAction: { id },
      notification: {
        id: alarmNotificationId(alertId),
        data: { kind: "ALERT_NEW", alert_id: alertId, alert_type: "WEAPON", priority: "HIGH" },
      },
    },
  };
}

beforeEach(() => {
  resetRouter();
  secureStore().clear();
  displayed.clear();
  jest.clearAllMocks();
  setPlatform("android");
  setAppState("background");
});

afterAll(() => {
  setPlatform("ios");
  setAppState("active");
});

describe("Alarm push parsing", () => {
  it("reads the data-only alarm push in the task payload, and ignores anything else", () => {
    expect(parseAlarmPush(TASK_PAYLOAD)).toEqual({
      kind: "ALERT_NEW",
      alertId: ALERT_ID,
      alertType: "WEAPON",
      priority: "HIGH",
    });
    // The bare data map, and a JSON dataString, work too.
    expect(parseAlarmPush(TASK_PAYLOAD.data)?.alertId).toBe(ALERT_ID);
    expect(parseAlarmPush({ data: { dataString: JSON.stringify({ kind: "ALERT_ESCALATED", alert_id: ALERT_ID }) } }))
      .toEqual({ kind: "ALERT_ESCALATED", alertId: ALERT_ID, alertType: null, priority: null });
    // A case-chat invitation, a notification tap, a bad ID or an unknown type are not alarms (or have no type).
    expect(parseAlarmPush({ data: { kind: "INCIDENT_INVITED", incident_id: ALERT_ID } })).toBeNull();
    expect(parseAlarmPush({ actionIdentifier: "default", notification: {} })).toBeNull();
    expect(parseAlarmPush({ data: { kind: "ALERT_NEW", alert_id: "../../etc" } })).toBeNull();
    expect(parseAlarmPush({ data: { kind: "ALERT_NEW", alert_id: ALERT_ID, alert_type: "BOMB" } })?.alertType).toBeNull();
    expect(parseAlarmPush(null)).toBeNull();
  });
});

describe("Killed or locked phone", () => {
  it("registers the background task and Notifee's background handler when the bundle loads", () => {
    const tasks = require("expo-task-manager").__tasks as Map<string, (body: unknown) => Promise<void>>;
    registerBackgroundAlarm();
    expect(tasks.has(ALARM_PUSH_TASK)).toBe(true);
    expect(require("expo-notifications").registerTaskAsync).toHaveBeenCalledWith(ALARM_PUSH_TASK);
    expect(notifee.onBackgroundEvent).toHaveBeenCalledTimes(1);
  });

  it("rings a looping, ongoing, full-screen alarm with an Acknowledge button for a data-only push", async () => {
    storeSession();
    const tasks = require("expo-task-manager").__tasks as Map<string, (body: unknown) => Promise<void>>;
    registerBackgroundAlarm();
    await tasks.get(ALARM_PUSH_TASK)!({ data: TASK_PAYLOAD, error: null, executionInfo: { taskName: ALARM_PUSH_TASK } });
    const shown = displayed.get(alarmNotificationId(ALERT_ID));
    expect(shown?.title).toBe("HIGH PRIORITY: Weapon Detection");
    expect(shown?.android).toMatchObject({
      channelId: "security-alarm",
      category: "alarm",
      loopSound: true,
      ongoing: true,
      autoCancel: false,
      fullScreenAction: { id: "default", launchActivity: "default" },
      actions: [{ title: "Acknowledge", pressAction: { id: ACKNOWLEDGE_ACTION_ID } }],
    });
    // The text has no name or place: only the alert type from the push.
    expect(JSON.stringify(shown)).not.toMatch(/Lobby|Admin Block/);
  });

  it("does not ring when signed out on this phone or while the app is open (the in-app alarm rings then)", async () => {
    await handleAlarmPush(TASK_PAYLOAD);
    expect(notifee.displayNotification).not.toHaveBeenCalled();
    storeSession();
    setAppState("active");
    const signals: AlarmSignal[] = [];
    const stop = subscribeAlarmSignals((s) => signals.push(s));
    await handleAlarmPush(TASK_PAYLOAD);
    stop();
    expect(notifee.displayNotification).not.toHaveBeenCalled();
    expect(signals).toEqual([{ type: "push", push: expect.objectContaining({ alertId: ALERT_ID }) }]);
  });

  it("Acknowledge from the lock screen confirms with the server, then stops the siren", async () => {
    storeSession("STATIONED", "stored-token");
    displayed.set(alarmNotificationId(ALERT_ID), { id: alarmNotificationId(ALERT_ID), android: {}, body: "", title: "" });
    const api = mockApi({
      [`POST /alerts/${ALERT_ID}/acknowledge`]: ok({ alert_id: ALERT_ID, outcome: "DONE", status: "ACKNOWLEDGED" }),
    });
    const signals: AlarmSignal[] = [];
    const stop = subscribeAlarmSignals((s) => signals.push(s));
    await handleAlarmEvent(actionPress() as never);
    stop();
    const [call] = api.find("POST", `/alerts/${ALERT_ID}/acknowledge`);
    expect(call.headers.Authorization).toBe("Bearer stored-token");
    expect(call.body).toEqual({ client_action_id: expect.any(String) });
    expect(notifee.cancelNotification).toHaveBeenCalledWith(alarmNotificationId(ALERT_ID));
    expect(displayed.has(alarmNotificationId(ALERT_ID))).toBe(false);
    expect(signals).toEqual([{ type: "acknowledged", alertId: ALERT_ID }]);
  });

  it("keeps ringing (and says why) when the server cannot be reached; a closed alert stops it", async () => {
    storeSession();
    let reply: unknown = NETWORK;
    mockApi({ [`POST /alerts/${ALERT_ID}/acknowledge`]: () => reply as never });
    await handleAlarmEvent(actionPress() as never);
    expect(notifee.cancelNotification).not.toHaveBeenCalled();
    const again = displayed.get(alarmNotificationId(ALERT_ID));
    expect(again?.android.loopSound).toBe(true);
    expect(again?.body).toMatch(/^Not confirmed: no connection to the server/);

    reply = fail(409, "The alert is closed.", "ALERT_CLOSED");
    await handleAlarmEvent(actionPress() as never);
    expect(displayed.has(alarmNotificationId(ALERT_ID))).toBe(false);
  });

  it("silences every alarm when the phone has no session, and ignores other presses", async () => {
    displayed.set(alarmNotificationId(ALERT_ID), { id: alarmNotificationId(ALERT_ID), android: {}, body: "", title: "" });
    const api = mockApi({});
    await handleAlarmEvent(actionPress(ALERT_ID, "default") as never);
    expect(displayed.size).toBe(1);
    await handleAlarmEvent(actionPress() as never);
    expect(api.calls).toHaveLength(0);
    expect(displayed.size).toBe(0);
  });
});

describe("Handover between the in-app alarm and the notification", () => {
  it("rings in the app in the foreground, the looping notification in the background, never both", async () => {
    setAppState("active");
    storeSession();
    const A = alert();
    let listener: ((state: string) => void) | undefined;
    const original = AppState.addEventListener;
    AppState.addEventListener = ((_type: string, handler: (state: string) => void) => {
      listener = handler;
      return { remove: () => undefined };
    }) as never;
    mockApi(signedInRoutes({ "GET /alerts": ok([A]) }));
    const engine = new FakeEngine();
    await render(withProviders(<AlarmOverlay />, { engine }));
    expect(await screen.findByTestId("alarm-modal")).toBeTruthy();
    expect(engine.ringing).toBe(true);
    expect(displayed.size).toBe(0);

    await act(async () => listener?.("background"));
    await waitFor(() => expect(displayed.get(alarmNotificationId(A.id))?.android.loopSound).toBe(true));
    expect(engine.ringing).toBe(false);

    await act(async () => listener?.("active"));
    await waitFor(() => expect(displayed.size).toBe(0));
    expect(engine.ringing).toBe(true);
    AppState.addEventListener = original;
  });

  it("an Acknowledge pressed on the notification also stops the in-app alarm", async () => {
    setAppState("active");
    storeSession();
    const A = alert();
    mockApi(
      signedInRoutes({
        "GET /alerts": ok([A]),
        [`POST /alerts/${A.id}/acknowledge`]: ok({ alert_id: A.id, outcome: "DONE", status: "ACKNOWLEDGED" }),
      }),
    );
    const engine = new FakeEngine();
    await render(withProviders(<AlarmOverlay />, { engine }));
    await waitFor(() => expect(engine.ringing).toBe(true));
    await act(async () => handleAlarmEvent(actionPress(A.id) as never));
    await waitFor(() => expect(engine.ringing).toBe(false));
  });
});
