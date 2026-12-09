# Guard mobile app (`mobile/`)

The Guard app of the AI CCTV Security platform: Expo SDK 58, React Native 0.88, TypeScript, Expo Router, TanStack
Query. It talks only to the Core API (`backend/services/core_api`, under `/api/v1`). Screens, fields and rules follow
`FYP_Documentation/FYP_Final_Guards_Mobile_App_Pages_and_Their_Each_Page_Features.txt`; the exact API contract is the
SRS section at the end of that file (decision D-025). The colour palette was sampled from the project owner's
reference designs (colours only); see `src/theme/colors.ts`.

## Run it

```bash
cp .env.example .env            # set EXPO_PUBLIC_API_BASE_URL to the Core API as the phone sees it
npm install
npx expo start                  # Expo Go: everything except live call audio and remote push
```

**Development build** (needed for live call audio with LiveKit and for remote push, because both use native code
that Expo Go does not include):

```bash
npx expo run:android            # or: npx eas-cli@latest build --profile development --platform android
npx expo start --dev-client
```

**FCM push (Firebase project `fyp01-885bd`):**
- `google-services.json` sits in this folder. It is git-ignored and referenced by `app.json`
  (`expo.android.googleServicesFile`).
- The server needs `PUSH_DELIVERY_MODE=fcm`, `FCM_PROJECT_ID` and `FCM_SERVICE_ACCOUNT_FILE`.
- After changing `app.json`, a native dependency or `google-services.json`, rebuild the development build:
  `npx expo prebuild --platform android --clean`, then `npx expo run:android`.

**Alarm on a killed or locked phone:**
1. The server sends alert pushes as **high-priority data-only** messages (`kind`, `alert_id`, `alert_type`,
   `priority`; no names or places).
2. `index.ts` registers the background handlers (`src/notifications/backgroundAlarm.ts`) before the app renders:
   - an `expo-task-manager` task receives the push, even when the app is killed;
   - Notifee posts a **looping** (`FLAG_INSISTENT`), ongoing, full-screen alarm notification on the `security-alarm`
     channel (alarm audio, rings in silent mode).
3. The notification's **Acknowledge** button posts `/alerts/{id}/acknowledge` with the stored session. Only the
   server's confirmation stops the siren. If the phone is offline, it keeps ringing and says so.
4. Opening the app hands over to the in-app alarm, so an alert never rings twice.

**Android settings to check on the phone:**
- On Android 14+, allow "Full-screen notifications" for the app.
- Allow the app to ignore battery optimisation on phones that delay pushes.
- Grant "Do Not Disturb access" if the alarm must also bypass Do Not Disturb.

## Check it

```bash
npm run typecheck               # tsc --noEmit
npm run lint                    # expo lint
npm test                        # jest (jest-expo, React Native Testing Library 14)
npx expo-doctor
```

## Structure

| Folder | What |
|---|---|
| `src/app/` | Expo Router routes only: `(auth)` sign-in, code, forgot / reset password; `(app)` the signed-in app with five tabs, alert details, chats, notifications, profile change |
| `src/features/` | The screens (route files re-export them) |
| `src/api/` | `client.ts` (fetch, errors, forced sign-out on `ASSIGNMENT_CHANGED` / `ORGANIZATION_INACTIVE`), `endpoints.ts` (every route used), `types.ts` (backend field names) |
| `src/auth/` | Session in `expo-secure-store`, sign-out listeners, sign-in hand-over |
| `src/realtime/` | WebSocket client and provider (signals → query refresh; polling fallback) |
| `src/alarm/` | Persistent alert alarm: engine (looping siren + vibration), provider (stop rule), full-screen overlay |
| `src/calls/` | LiveKit voice adapter (degrades without native WebRTC), call state, call UI |
| `src/offline/` | Manual-report outbox (AsyncStorage + photo files) and `/guard/sync` |
| `src/notifications/` | Alarm notification channel, push token registration, the background alarm push handler and the looping alarm notification with Acknowledge (`alarmNotifications.ts`, `backgroundAlarm.ts`) |
| `src/test/` | Jest tests and fakes |

## Device storage

| Where | Key | What |
|---|---|---|
| Secure store | `cctv.guard.accessToken` | The access token (deleted at sign-out) |
| Secure store | `cctv.guard.session` | `{operational_mode, dashboard, expires_at}` |
| Secure store | `cctv.guard.rememberedIdentifier` | `{guard_id, email, operational_mode}` when "Remember" is on; never the password |
| Secure store | `cctv.guard.pushToken` | The push token registered with the server |
| AsyncStorage | `cctv.guard.outbox.v1` | Queued manual reports (photos are files in `documents/outbox/`) |
| AsyncStorage | `cctv.guard.reportLocations.v1` | Cached building / floor / area choices |
| AsyncStorage | `cctv.guard.lastSync` | Time of the last successful outbox sync |

## Not verified yet

No physical handset and no live LiveKit room have been tested from this repository. The backend's Firebase
credentials are verified (it obtains an FCM access token), but no push has yet been delivered to a phone. The killed /
locked-screen alarm is tested with Jest mocks only, until a development build runs on a real Android phone.

Android stops an insistent sound when the notification shade is pulled down. The notification then stays, ongoing,
with its Acknowledge button. Access tokens have no refresh, so a Guard signs in again when
the server's `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` (30 by default) runs out.
