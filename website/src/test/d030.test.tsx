// Decision D-030 on the web: the Personnel page unlock, Member / Picture IDs, removal with renumbering, the 2-file
// import upload, the restricted-access page without personnel search for Supervisors, and Known / Unknown recognition
// on Live Cameras (Member ID only on the picture, live counters, all-cameras and per-camera switches).
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Overlay } from "../features/ai-config/api";
import type { Camera } from "../features/cameras/types";
import { UploadStep } from "../features/personnel-import/components/UploadStep";
import { PersonnelGate } from "../features/personnel/components/PersonnelGate";
import { PersonnelDetailPage } from "../features/personnel/pages/PersonnelDetailPage";
import { PersonnelFormPage } from "../features/personnel/pages/PersonnelFormPage";
import { RestrictedAccessPage } from "../features/restricted-access/pages/RestrictedAccessPage";
import { DetectionLayer, detectionText } from "../features/video/components/LiveTile";
import { LivePage } from "../features/video/pages/LivePage";
import type { MonitoredCamera } from "../features/video/types";
import { clearUnlock, getUnlock, setUnlock } from "../lib/personnelUnlock";
import { AREA, CATEGORIES, DETAIL, FIELDS, GRANT } from "./characterization/fixtures";
import { mockApi, renderAs, sent } from "./helpers";

const SOON = () => new Date(Date.now() + 600000).toISOString();

beforeEach(() => {
  clearUnlock();
  let n = 0;
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => `blob:test-${++n}`), revokeObjectURL: vi.fn() }));
});
afterEach(() => vi.unstubAllGlobals());

describe("Personnel page unlock (D-030)", () => {
  it("keeps the page closed until the password is accepted, and locks again when the server says so", async () => {
    const calls = mockApi([
      { method: "POST", url: /\/personnel\/unlock$/, body: { detail: "The current password is incorrect.", code: "CURRENT_PASSWORD_INCORRECT" }, status: 403 },
    ]);
    renderAs("ADMIN", <PersonnelGate><p>member data</p></PersonnelGate>);
    expect(screen.queryByText("member data")).toBeNull();
    fireEvent.change(screen.getByLabelText(/Current password/), { target: { value: "wrong" } });
    fireEvent.click(screen.getByRole("button", { name: "Unlock" }));
    expect(await screen.findByText("The current password is incorrect.")).toBeTruthy();
    expect(screen.queryByText("member data")).toBeNull();
    expect(sent(calls, "POST", /\/unlock$/)).toHaveLength(1);

    mockApi([{ method: "POST", url: /\/personnel\/unlock$/, body: { unlock_token: "grant", expires_at: SOON() } }]);
    fireEvent.change(screen.getByLabelText(/Current password/), { target: { value: "right" } });
    fireEvent.click(screen.getByRole("button", { name: "Unlock" }));
    expect(await screen.findByText("member data")).toBeTruthy();
    expect(getUnlock()?.token).toBe("grant");
    fireEvent.click(screen.getByRole("button", { name: "Lock now" }));
    await waitFor(() => expect(screen.queryByText("member data")).toBeNull());
  });

  it("sends the unlock with personnel requests and drops it on PERSONNEL_LOCKED", async () => {
    setUnlock("grant", Date.now() + 600000);
    const seen: Headers[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        seen.push(new Headers(init?.headers));
        return new Response(JSON.stringify({ detail: "Enter your password to unlock the Personnel page.", code: "PERSONNEL_LOCKED" }), {
          status: 403,
          headers: { "content-type": "application/json" },
        });
      }),
    );
    const { personnel } = await import("../features/personnel/api");
    await expect(personnel.details("p1")).rejects.toThrow("Enter your password");
    expect(seen[0].get("X-Personnel-Unlock")).toBe("grant");
    expect(getUnlock()).toBeNull();
  });
});

describe("Member IDs, removal and manual add (D-030)", () => {
  beforeEach(() => setUnlock("grant", Date.now() + 600000));

  it("shows the Member ID and Picture ID and removes a member with the renumbering explained", async () => {
    const calls = mockApi([
      { method: "GET", url: /\/personnel\/p1$/, body: { ...DETAIL, member_number: 11, member_id: "11", picture_id: 11 } },
      { method: "GET", url: /\/personnel\/p1\/history$/, body: [] },
      { method: "GET", url: /\/restricted-access\/personnel\/p1\/grants/, body: [] },
      { method: "DELETE", url: /\/personnel\/p1$/, body: { total_members: 11, last_used_id: 11, next_id: 12 } },
    ]);
    renderAs("ADMIN", <PersonnelDetailPage />, "/personnel/p1", "/personnel/:id");
    expect(await screen.findByText("Member ID")).toBeTruthy();
    expect(screen.getAllByText("11").length).toBeGreaterThanOrEqual(2); // Member ID and Picture ID
    fireEvent.click(screen.getByRole("button", { name: "Remove member" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/Member ID 11 is released and every later member moves down by one/)).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove member" }));
    await waitFor(() => expect(sent(calls, "DELETE", /\/personnel\/p1$/)).toHaveLength(1));
    expect(await screen.findByText("navigated away")).toBeTruthy(); // back to the directory
  });

  it("tells the Admin the next Member ID and uploads the picture after registering", async () => {
    const calls = mockApi([
      { method: "GET", url: /\/personnel\/summary$/, body: { total_members: 11, last_used_id: 11, next_id: 12 } },
      { method: "GET", url: /\/personnel\/fields$/, body: FIELDS },
      { method: "GET", url: /\/personnel\/categories$/, body: CATEGORIES },
      { method: "GET", url: /\/personnel\/custom-fields$/, body: [] },
      { method: "GET", url: /\/locations$/, body: [] },
      { method: "POST", url: /\/personnel$/, body: { personnel: { ...DETAIL, id: "p12", member_number: 12, member_id: "12" }, warnings: [] }, status: 201 },
      { method: "PUT", url: /\/personnel\/p12\/photo$/, body: { ...DETAIL, id: "p12", has_photo: true } },
    ]);
    renderAs("ADMIN", <PersonnelFormPage />, "/personnel/new", "/personnel/new");
    expect(await screen.findByText("12")).toBeTruthy();
    expect(screen.getByText(/gets Member ID/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText(/Full name/), { target: { value: "Yaseen" } });
    fireEvent.change(screen.getByLabelText(/Personnel category/), { target: { value: CATEGORIES[0].id } });
    fireEvent.change(screen.getByLabelText(/Institutional ID/), { target: { value: "STU-012" } });
    const picture = new File(["\xff\xd8\xff"], "yaseen.jpg", { type: "image/jpeg" });
    fireEvent.change(screen.getByLabelText(/Picture/), { target: { files: [picture] } });
    fireEvent.click(screen.getByRole("button", { name: "Register person" }));
    await waitFor(() => expect(sent(calls, "PUT", /\/personnel\/p12\/photo$/)).toHaveLength(1));
    expect(await screen.findByText(/Member ID 12 \(Picture ID 12\)/)).toBeTruthy();
  });

  it("uploads the information sheet and the pictures together", async () => {
    const calls = mockApi([
      { method: "GET", url: /\/personnel\/summary$/, body: { total_members: 11, last_used_id: 11, next_id: 12 } },
      { method: "POST", url: /\/personnel-imports$/, body: { batch: { id: "b1" } }, status: 201 },
    ]);
    const done = vi.fn();
    renderAs("ADMIN", <UploadStep onUploaded={done} />);
    expect(await screen.findByText(/from 12 \(11 member\(s\) already use 01–11\)/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText(/Information sheet/), { target: { files: [new File(["x"], "members.xlsx")] } });
    fireEvent.change(screen.getByLabelText("Pictures"), {
      target: { files: [new File(["a"], "12.jpg"), new File(["b"], "13.png")] },
    });
    // jsdom does not count a test-set file for "required" (see importWizard.test.tsx): submit the form itself.
    fireEvent.submit(screen.getByRole("button", { name: "Upload and read columns" }).closest("form") as HTMLFormElement);
    await waitFor(() => expect(done).toHaveBeenCalled());
    const form = sent(calls, "POST", /\/personnel-imports$/)[0].body as FormData;
    expect((form.getAll("pictures") as File[]).map((f) => f.name)).toEqual(["12.jpg", "13.png"]);
    expect((form.get("file") as File).name).toBe("members.xlsx");
  });
});

describe("Restricted-area access without personnel search for Supervisors (D-030)", () => {
  it("lets Supervisors open a person from an area's list, never through the personnel records", async () => {
    const calls = mockApi([
      { method: "GET", url: /\/restricted-access\/areas\?include_unrestricted=false$/, body: [AREA] },
      { method: "GET", url: /\/restricted-access\/areas\/a1\/grants/, body: [GRANT] },
      { method: "GET", url: /\/restricted-access\/personnel\/p1\/grants/, body: [GRANT] },
    ]);
    renderAs("SUPERVISOR", <RestrictedAccessPage />, "/restricted-access", "/restricted-access");
    expect(await screen.findByText(/Searching the personnel records is for Organization Admins/)).toBeTruthy();
    expect(screen.queryByRole("search")).toBeNull();
    fireEvent.change(await screen.findByLabelText("Restricted area"), { target: { value: "a1" } });
    fireEvent.click(await screen.findByRole("button", { name: "Ayesha Khan" }));
    expect(await screen.findByText(/Check access/i)).toBeTruthy();
    expect(calls.some((c) => /\/personnel\/p1$/.test(c.url))).toBe(false);
  });
});

// --- Live Cameras --------------------------------------------------------------------------------------------------

const OVERLAY: Overlay = {
  camera_id: "c1",
  captured_at: new Date().toISOString(),
  stale: false,
  frame_width: 640,
  frame_height: 480,
  modules: ["face_recognition"],
  recognition: true,
  known_count: 1,
  unknown_count: 1,
  detections: [
    { label: "person", confidence: 0.9, box: [0.1, 0.1, 0.3, 0.9], track_id: 1, module: "human_detection", identity: "KNOWN", member_number: 12, member_id: "12" },
    { label: "person", confidence: 0.8, box: [0.5, 0.1, 0.7, 0.9], track_id: 2, module: "human_detection", identity: "UNKNOWN", member_number: null, member_id: null },
    { label: "pistol", confidence: 0.7, box: [0.4, 0.4, 0.5, 0.5], track_id: null, module: "weapon_detection" },
  ],
};

describe("Known / Unknown recognition on Live Cameras (D-030)", () => {
  it("labels a member with the Member ID only and everyone else UNKNOWN", () => {
    render(<DetectionLayer overlay={OVERLAY} />);
    expect(screen.getByText("ID: 12")).toBeTruthy();
    expect(screen.getByText("UNKNOWN")).toBeTruthy();
    expect(screen.getByText("pistol 70%")).toBeTruthy();
    expect(detectionText({ ...OVERLAY.detections[0], member_id: null })).toBe("ID: 12");
  });

  const camera = (id: string, name: string, assigned = true): Camera => ({
    id, campus_id: "k1", display_name: name, connection_type: "RTSP", stream_url: null, environment: null, location: null,
    created_at: null, updated_at: null, mac_address: null, assignment_status: assigned ? "ASSIGNED" : "UNASSIGNED",
    camera_code: assigned ? `SEN-F01-LB-00${id.slice(1)}` : null,
  });
  const status = { state: "ONLINE" as const, last_error: null, last_seen_at: null, source: "INGESTION" as const, state_changed_at: null, reported_at: null };
  const LIVE: MonitoredCamera[] = [
    { camera: camera("c1", "Gate"), status },
    { camera: camera("c2", "Lobby"), status },
    { camera: camera("c3", "Spare", false), status },
  ];
  const cameraAi = (id: string, on: boolean) => ({
    camera_id: id, camera_name: id, location: null, customized: true, stream_state: "ONLINE", running: [], running_now: false,
    frames_per_second: null, last_error: null, reported_at: null, updated_by_name: null, updated_at: null,
    configured: { human_detection: false, person_reid: false, weapon_detection: false, fight_detection: false, face_recognition: on },
    effective: { human_detection: false, person_reid: false, weapon_detection: false, fight_detection: false, face_recognition: on },
  });
  const AI = {
    modules: [], platform: {}, campus: {}, campus_permitted: {}, campus_customized: true, campus_updated_at: null,
    campus_updated_by_name: null, alert_rules: [], org_blocked: {}, blocked_by_platform: [], supervisor_visible_modules: null,
    available_modules: ["face_recognition"], cameras: [cameraAi("c1", true), cameraAi("c2", false)],
  };

  function routes(extra: unknown[] = []) {
    return [
      { method: "GET", url: /\/locations$/, body: [] },
      { method: "POST", url: /\/live\/sessions$/, body: LIVE },
      { method: "GET", url: /\/live\/cameras$/, body: LIVE },
      { method: "GET", url: /\/ai-configuration$/, body: AI },
      { method: "GET", url: /\/live\/cameras\/c\d\/frame$/, body: "jpeg" },
      { method: "GET", url: /\/live\/cameras\/c1\/overlay$/, body: OVERLAY },
      { method: "GET", url: /\/live\/cameras\/c\d\/overlay$/, body: { ...OVERLAY, recognition: false, detections: [], known_count: 0, unknown_count: 0 } },
      ...extra,
    ] as Parameters<typeof mockApi>[0];
  }

  it("shows each camera's Known / Unknown counter and switches recognition for all assigned cameras with the password", async () => {
    const calls = mockApi(routes([{ method: "PUT", url: /\/ai-configuration\/cameras\/bulk$/, body: { mode: "ADD", updated_count: 2, cameras: [] } }]));
    renderAs("ADMIN", <LivePage />);
    expect(await screen.findByText("Known: 1 | Unknown: 1")).toBeTruthy();
    const all = await screen.findByLabelText(/Known \/ Unknown recognition \(all cameras\)/);
    expect((all as HTMLInputElement).checked).toBe(false); // the Lobby camera does not run it yet
    fireEvent.click(all);
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText(/Your password/), { target: { value: "pw" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Switch on" }));
    await waitFor(() => expect(sent(calls, "PUT", /\/cameras\/bulk$/)).toHaveLength(1));
    expect(sent(calls, "PUT", /\/cameras\/bulk$/)[0].body).toEqual({
      camera_ids: ["c1", "c2"], mode: "ADD", modules: { face_recognition: true }, current_password: "pw",
    }); // the unassigned camera is left out: it cannot run AI
  });

  it("switches one camera off from its tile", async () => {
    const calls = mockApi(routes([{ method: "PUT", url: /\/ai-configuration\/cameras\/bulk$/, body: { mode: "REMOVE", updated_count: 1, cameras: [] } }]));
    renderAs("SUPERVISOR", <LivePage />);
    const gate = await screen.findByLabelText("Known / Unknown recognition on Gate");
    expect((gate as HTMLInputElement).checked).toBe(true);
    expect(screen.queryByLabelText("Known / Unknown recognition on Spare")).toBeNull();
    fireEvent.click(gate);
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText(/Your password/), { target: { value: "pw" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Switch off" }));
    await waitFor(() => expect(sent(calls, "PUT", /\/cameras\/bulk$/)).toHaveLength(1));
    expect(sent(calls, "PUT", /\/cameras\/bulk$/)[0].body).toMatchObject({ camera_ids: ["c1"], mode: "REMOVE" });
  });
});
