// Audit fixes after decision D-029: the location-based Camera ID on live tiles, alerts and chatbot references (the
// internal ID only for a camera that had none), Admins editing a Supervisor and setting its password, manual report
// and notification filters sent to the server, and dates in the organization's time zone and formats (loaded with
// the session). Mocked URLs and bodies are the Core API's.
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";

import { setToken } from "../api/client";
import { AuthProvider, useAuth } from "../auth/AuthContext";
import type { Alert } from "../features/alerts/types";
import { AlertsPage } from "../features/alerts/pages/AlertsPage";
import { MessageView } from "../features/assistant/components/AnswerCard";
import type { AssistantMessage } from "../features/assistant/types";
import type { Camera } from "../features/cameras";
import { CameraIdLabel, cameraIdText } from "../features/cameras";
import { ReportsPage } from "../features/manual-reports/pages/ReportsPage";
import { NotificationsPage } from "../features/notifications/pages/NotificationsPage";
import { StaffMemberPage } from "../features/staff/pages/StaffMemberPage";
import type { StaffMember } from "../features/staff/types";
import { LivePage } from "../features/video/pages/LivePage";
import { formatDate, formatDateTime, formatTime, getDisplayPreferences, setDisplayPreferences } from "../lib/format";
import { mockApi, renderAs, sent } from "./helpers";

afterEach(() => setDisplayPreferences(null));

const TREE = [
  {
    id: "b1", name: "Admin Block", kind: "INDOOR", camera_count: 1, guard_count: 0,
    floors: [{ id: "f1", building_id: "b1", name: "Ground", level: 0, camera_count: 1, guard_count: 0,
      areas: [{ id: "a1", building_id: "b1", floor_id: "f1", name: "Lobby", boundary_direction: null, boundary_name: null, boundary_side: null, camera_count: 1, guard_count: 0 }] }],
    areas: [],
  },
];

describe("Camera IDs instead of internal IDs (D-029)", () => {
  it("shows the Camera ID, or the internal ID marked as such when there is none", () => {
    expect(cameraIdText("SEN-F02-BP-001", "uuid-1")).toBe("SEN-F02-BP-001");
    expect(cameraIdText(null, "uuid-1")).toBe("uuid-1");
    render(<CameraIdLabel code={null} id="uuid-2" />);
    expect(screen.getByText("uuid-2").getAttribute("title")).toMatch(/Internal camera ID/);
  });

  it("labels live tiles with the Camera ID (internal ID only for an unassigned camera)", async () => {
    const camera = (id: string, name: string, code: string | null): Camera => ({
      id, campus_id: "k1", display_name: name, connection_type: "RTSP", stream_url: null, environment: null, location: null,
      created_at: null, updated_at: null, mac_address: null, assignment_status: code ? "ASSIGNED" : "UNASSIGNED", camera_code: code,
    });
    const status = { state: "ONLINE", last_error: null, last_seen_at: null, source: "INGESTION", state_changed_at: null, reported_at: null };
    mockApi([
      { method: "GET", url: /\/locations$/, body: [] },
      { method: "GET", url: /\/live\/cameras(\?.*)?$/, body: [{ camera: camera("c1", "Gate", "AB-F00-LOB-001"), status }, { camera: camera("c2", "Spare", null), status }] },
      { method: "POST", url: /\/live\/sessions$/, body: [] },
      { method: "GET", url: /\/alerts/, body: [] },
    ]);
    renderAs("SUPERVISOR", <LivePage />);
    expect(await screen.findByText("AB-F00-LOB-001")).toBeTruthy();
    expect(screen.getByText("c2").getAttribute("title")).toMatch(/Internal camera ID/);
    expect(screen.queryByText("c1")).toBeNull();
  });

  it("shows each alert's Camera ID in the alert list", async () => {
    const alert = {
      id: "al1", alert_type: "WEAPON", priority: "HIGH", status: "NEW", camera_id: "c1", camera_name: "Gate Camera",
      camera_code: "AB-F00-LOB-001",
      location: { building_id: "b1", building_name: "Admin Block", building_kind: "INDOOR", floor_id: "f1", floor_name: "Ground", area_id: "a1", area_name: "Lobby" },
      confidence: "0.9", detected_at: "2026-11-01T10:00:00Z", last_detected_at: "2026-11-01T10:00:00Z", detection_count: 1,
      close_note: null, closed_at: null, created_at: "2026-11-01T10:00:00Z", updated_at: "2026-11-01T10:00:00Z", recipients: [],
    } as unknown as Alert;
    mockApi([[/\/locations$/, TREE], [/\/alerts\?/, [alert]]]);
    renderAs("ADMIN", <AlertsPage />);
    const table = await screen.findByRole("table");
    expect(await within(table).findByText("AB-F00-LOB-001")).toBeTruthy();
  });

  it("shows the Camera ID on the chatbot's camera references", () => {
    const message: AssistantMessage = {
      id: "m1", session_id: "s1", role: "ASSISTANT", content: "Gate Camera went offline twice.", tool_calls: [], blocks: [],
      insufficient_evidence: false, provider: null, model_name: null, created_at: "2026-11-01T10:00:00Z",
      citations: [{ entity_type: "CAMERA", id: "c1", label: "Gate Camera", route: "/cameras?camera=c1", camera_code: "AB-F00-LOB-001" }],
    };
    render(<MemoryRouter><MessageView message={message} /></MemoryRouter>);
    const refs = screen.getByRole("list", { name: "References" });
    expect(within(refs).getByText(/AB-F00-LOB-001/)).toBeTruthy();
  });
});

describe("Admins edit Supervisors", () => {
  const SUPERVISOR: StaffMember = {
    id: "s1", display_id: "SUPABC123456789012345678901", role: "SUPERVISOR", status: "ACTIVE", full_name: "Sana Supervisor",
    username: "sana.s", email: "sana@acme.example", phone_number: "+923001234567", created_at: "2026-11-01T10:00:00Z",
    category: null, location: null,
  };

  it("edits a Supervisor's details and sets its password (PUT /staff/supervisors/{id}…)", async () => {
    const calls = mockApi([
      { method: "GET", url: /\/staff\/s1$/, body: SUPERVISOR },
      { method: "PUT", url: /\/staff\/supervisors\/s1$/, body: { ...SUPERVISOR, full_name: "Sana Akhtar" } },
      { method: "PUT", url: /\/staff\/supervisors\/s1\/password$/, status: 204, body: null },
    ]);
    renderAs("ADMIN", <StaffMemberPage />, "/staff/s1", "/staff/:id");
    fireEvent.click(await screen.findByRole("button", { name: "Edit details" }));
    let dialog = screen.getByRole("dialog", { name: "Edit Sana Supervisor" });
    expect(within(dialog).getByText("The email address is changed by the Supervisor, with a code sent to it.")).toBeTruthy();
    fireEvent.change(within(dialog).getByLabelText(/^Full name/), { target: { value: "Sana Akhtar" } });
    fireEvent.change(within(dialog).getByLabelText(/Your current password/), { target: { value: "Admin-pass-2026" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(sent(calls, "PUT", /\/staff\/supervisors\/s1$/)).toHaveLength(1));
    expect(sent(calls, "PUT", /\/staff\/supervisors\/s1$/)[0].body).toEqual({
      full_name: "Sana Akhtar", username: "sana.s", phone_number: "+923001234567", current_password: "Admin-pass-2026",
    });
    expect(sent(calls, "PUT", /\/staff\/guards\//)).toHaveLength(0);

    fireEvent.click(await screen.findByRole("button", { name: "Set password" }));
    dialog = screen.getByRole("dialog", { name: /Set a new password for/ });
    expect(within(dialog).getByText(/The Supervisor is signed out everywhere/)).toBeTruthy();
    fireEvent.change(within(dialog).getByLabelText(/^New password/), { target: { value: "Fresh-supervisor-2027" } });
    fireEvent.change(within(dialog).getByLabelText(/^Repeat the new password/), { target: { value: "Fresh-supervisor-2027" } });
    fireEvent.change(within(dialog).getByLabelText(/Your current password/), { target: { value: "Admin-pass-2026" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Set password" }));
    await waitFor(() => expect(sent(calls, "PUT", /\/staff\/supervisors\/s1\/password$/)).toHaveLength(1));
    expect(sent(calls, "PUT", /\/password$/)[0].body).toEqual({ new_password: "Fresh-supervisor-2027", current_password: "Admin-pass-2026" });
    expect(screen.queryByRole("button", { name: "New Guard ID" })).toBeNull(); // Supervisor IDs are permanent
  });
});

describe("Server-side filters", () => {
  it("filters manual reports by text, type, place and dates (GET /manual-reports?…)", async () => {
    const calls = mockApi([[/\/locations$/, TREE], [/\/manual-reports\?/, []]]);
    renderAs("SUPERVISOR", <ReportsPage />);
    await waitFor(() => expect((screen.getByLabelText("Building") as HTMLSelectElement).options.length).toBe(2));
    fireEvent.change(screen.getByLabelText("Search"), { target: { value: "bilal" } });
    fireEvent.change(screen.getByLabelText("Report type"), { target: { value: "Trespassing" } });
    fireEvent.change(screen.getByLabelText("Building"), { target: { value: "b1" } });
    fireEvent.change(screen.getByLabelText("Floor"), { target: { value: "f1" } });
    fireEvent.change(screen.getByLabelText("From date"), { target: { value: "2026-11-01" } });
    fireEvent.change(screen.getByLabelText("To date"), { target: { value: "2026-11-30" } });
    await waitFor(() =>
      expect(calls[calls.length - 1].url).toBe(
        "/api/v1/manual-reports?limit=26&offset=0&q=bilal&report_type=Trespassing&building_id=b1&floor_id=f1&date_from=2026-11-01&date_to=2026-11-30",
      ),
    );
    expect(await screen.findByText("No reports match.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(calls[calls.length - 1].url).toBe("/api/v1/manual-reports?limit=26&offset=0"));
  });

  it("filters notifications by dates on the server (GET /notifications?date_from=&date_to=)", async () => {
    const calls = mockApi([[/\/notifications\?/, []]]);
    renderAs("ADMIN", <NotificationsPage />);
    await screen.findByText("No notifications.");
    fireEvent.change(screen.getByLabelText("From date"), { target: { value: "2026-11-01" } });
    fireEvent.change(screen.getByLabelText("To date"), { target: { value: "2026-11-02" } });
    await waitFor(() =>
      expect(calls[calls.length - 1].url).toBe("/api/v1/notifications?unread_only=false&limit=100&date_from=2026-11-01&date_to=2026-11-02"),
    );
    expect(await screen.findByText("No notifications match.")).toBeTruthy();
  });
});

describe("Organization date and time formats", () => {
  const AT = "2026-12-02T14:05:09Z";

  it("formats in the organization's time zone, date format and 24-hour or 12-hour clock", () => {
    expect(getDisplayPreferences()).toBeNull();
    setDisplayPreferences({ time_zone: "Asia/Karachi", date_format: "DD/MM/YYYY", time_format: "24H" });
    expect(formatDateTime(AT)).toBe("02/12/2026 19:05:09");
    expect(formatDate(AT)).toBe("02/12/2026");
    expect(formatTime(AT)).toBe("19:05:09");
    setDisplayPreferences({ time_zone: "UTC", date_format: "MM/DD/YYYY", time_format: "12H" });
    expect(formatDateTime(AT)).toBe("12/02/2026 02:05:09 PM");
    setDisplayPreferences({ time_zone: "America/New_York", date_format: "YYYY-MM-DD", time_format: "24H" });
    expect(formatDateTime(AT)).toBe("2026-12-02 09:05:09");
    expect(formatDateTime(null)).toBe("—");
    setDisplayPreferences({ time_zone: "Not/A_Zone", date_format: "DD/MM/YYYY", time_format: "24H" });
    expect(formatDateTime(AT)).toBe(new Date(AT).toLocaleString()); // an unknown zone: the browser's format
  });

  it("loads the preferences with the session, before any page shows a date, and forgets them on sign-out", async () => {
    setToken("test-token");
    const calls = mockApi([
      [/\/auth\/me$/, { user_id: "u1", full_name: "Admin A", role: "ADMIN", dashboard: null }],
      [/\/organization\/preferences$/, { time_zone: "Asia/Karachi", date_format: "YYYY-MM-DD", time_format: "24H" }],
    ]);
    function Probe() {
      const { session, signOut } = useAuth();
      if (!session) return <p>signed out</p>;
      return (
        <>
          <p>{formatDateTime(AT)}</p>
          <button onClick={() => signOut()}>Sign out</button>
        </>
      );
    }
    render(<AuthProvider><Probe /></AuthProvider>);
    expect(await screen.findByText("2026-12-02 19:05:09")).toBeTruthy();
    expect(calls.map((c) => c.url)).toEqual(["/api/v1/auth/me", "/api/v1/organization/preferences"]);
    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
    expect(await screen.findByText("signed out")).toBeTruthy();
    expect(getDisplayPreferences()).toBeNull();
  });
});
