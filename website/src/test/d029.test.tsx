// Decision D-029: MAC-based camera inventory and location-based Camera IDs on the Cameras page (Admins and
// Supervisors): search by MAC address (any separator / case) or Camera ID, the status filter and badges, Add to
// Inventory, Assign (Generate ID → Copy → Assign), Unassign with confirmation, Reassign and the Camera ID history;
// and the Locations page's camera list. Mocked URLs and bodies are the Core API's (camera_router.py).
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Camera, CameraHistoryEntry } from "../features/cameras";
import { matchesCamera } from "../features/cameras/components/AssignDialog";
import { CamerasPage } from "../features/cameras/pages/CamerasPage";
import { MAC_MESSAGE, macProblem, normalizeMac } from "../features/cameras/validation";
import { LocationLinks } from "../features/locations/components/LocationLinks";
import { mockApi, renderAs, sent } from "./helpers";

const area = (id: string, name: string, floor_id: string | null, building_id = "b1") => ({
  id, building_id, floor_id, name, boundary_direction: null, boundary_name: null, boundary_side: null, camera_count: 0, guard_count: 0,
});
const TREE = [
  {
    id: "b1", name: "Senate", kind: "INDOOR", camera_count: 1, guard_count: 0,
    floors: [{ id: "f2", building_id: "b1", name: "Second Floor", level: 2, camera_count: 1, guard_count: 0, areas: [area("a1", "Basement Parking", "f2")] }],
    areas: [],
  },
  { id: "b2", name: "Perimeter", kind: "OUTDOOR_PERIMETER", camera_count: 0, guard_count: 0, floors: [], areas: [area("a2", "Main Gate", null, "b2")] },
];
const PARKING = { level: "AREA", building_id: "b1", building_name: "Senate", building_kind: "INDOOR", floor_id: "f2", floor_name: "Second Floor", area_id: "a1", area_name: "Basement Parking" } as const;
const GATE = { level: "AREA", building_id: "b2", building_name: "Perimeter", building_kind: "OUTDOOR_PERIMETER", floor_id: null, floor_name: null, area_id: "a2", area_name: "Main Gate" } as const;

const base: Pick<Camera, "campus_id" | "connection_type" | "created_at" | "updated_at" | "ai_modules" | "ai_effective_modules"> = {
  campus_id: "k1", connection_type: "RTSP", created_at: null, updated_at: null, ai_modules: [], ai_effective_modules: [],
};
const ASSIGNED: Camera = {
  ...base, id: "c1", display_name: "Parking Cam", stream_url: "rtsp://10.0.0.5/p", environment: "INDOOR", location: PARKING,
  mac_address: "A4:14:37:2B:9C:01", assignment_status: "ASSIGNED", camera_code: "SEN-F02-BP-001", ai_modules: ["weapon_detection"],
};
const SPARE: Camera = {
  ...base, id: "c2", display_name: "Camera A4:14:37:2B:9C:02", stream_url: "rtsp://10.0.0.6/s", environment: null, location: null,
  mac_address: "A4:14:37:2B:9C:02", assignment_status: "UNASSIGNED", camera_code: null,
};
const OTHER: Camera = { ...SPARE, id: "c3", display_name: "Dock Cam", mac_address: "02:00:00:00:00:03", stream_url: "rtsp://10.0.0.7/d" };
const CAMERAS = [ASSIGNED, SPARE, OTHER];

const treeRoute = { method: "GET", url: /\/locations$/, body: TREE };
const poolRoute = { method: "GET", url: /\/v1\/cameras\?assignment_status=UNASSIGNED$/, body: [SPARE, OTHER] };
const listRoute = { method: "GET", url: /\/v1\/cameras(\?.*)?$/, body: CAMERAS };

function stubClipboard() {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
  return writeText;
}

afterEach(() => {
  Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
});

describe("MAC addresses (mirrors the server's mac_address.py)", () => {
  it("normalizes colons, dashes and any case to AA:BB:CC:DD:EE:FF and refuses anything else", () => {
    for (const typed of ["a4:14:37:2b:9c:01", "A4-14-37-2B-9C-01", " a4-14-37-2B-9c-01 "]) expect(normalizeMac(typed)).toBe("A4:14:37:2B:9C:01");
    for (const typed of ["A4:14:37:2B:9C", "A4:14-37:2B:9C:01", "A414372B9C01", "G4:14:37:2B:9C:01"]) expect(macProblem(typed)).toBe(MAC_MESSAGE);
    expect(macProblem("")).toBe("Enter the camera's MAC address.");
  });

  it("finds an unassigned camera by MAC address with any separator or case, or by name", () => {
    expect(matchesCamera(SPARE, "a4-14-37-2b-9c-02")).toBe(true);
    expect(matchesCamera(SPARE, "a4:14:37")).toBe(true);
    expect(matchesCamera(OTHER, "a4-14")).toBe(false);
    expect(matchesCamera(OTHER, "dock")).toBe(true);
  });
});

describe("Cameras page: inventory, search and status", () => {
  it("shows ASSIGNED with its Camera ID and full path, or UNASSIGNED, on every row", async () => {
    mockApi([treeRoute, poolRoute, listRoute]);
    renderAs("SUPERVISOR", <CamerasPage />);
    const table = await screen.findByRole("table", { name: "Cameras" });
    const [, parking, spare] = within(table).getAllByRole("row");
    expect(within(parking).getByText("Assigned")).toBeTruthy();
    expect(within(parking).getByText("SEN-F02-BP-001")).toBeTruthy();
    expect(within(parking).getByText("Senate › Second Floor › Basement Parking")).toBeTruthy();
    expect(within(spare).getByText("Unassigned")).toBeTruthy();
    expect(within(spare).getAllByText("A4:14:37:2B:9C:02").length).toBeGreaterThan(0);
    // Assigned cameras offer Reassign and Unassign; unassigned ones offer Assign. Both have the history.
    expect(within(parking).getByRole("button", { name: "Reassign Parking Cam" })).toBeTruthy();
    expect(within(parking).getByRole("button", { name: "Unassign Parking Cam" })).toBeTruthy();
    expect(within(parking).queryByRole("button", { name: "Assign Parking Cam" })).toBeNull();
    expect(within(spare).getByRole("button", { name: `Assign ${SPARE.display_name}` })).toBeTruthy();
    expect(within(spare).queryByRole("button", { name: /^Unassign/ })).toBeNull();
    expect(within(spare).getByRole("button", { name: `Camera ID history of ${SPARE.display_name}` })).toBeTruthy();
  });

  it("searches by MAC address or Camera ID as typed and filters by status (GET /cameras?q=&assignment_status=)", async () => {
    const calls = mockApi([treeRoute, poolRoute, listRoute]);
    renderAs("ADMIN", <CamerasPage />);
    await screen.findByText("Parking Cam");
    const search = screen.getByLabelText("Search");
    expect(search.getAttribute("placeholder")).toBe("MAC address, Camera ID, name or stream URL");
    fireEvent.change(search, { target: { value: "a4-14-37-2b-9c-01" } });
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/cameras?q=a4-14-37-2b-9c-01"))).toBe(true));
    fireEvent.change(search, { target: { value: "SEN-F02-BP-001" } });
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/cameras?q=SEN-F02-BP-001"))).toBe(true));
    const status = screen.getByLabelText("Assignment status") as HTMLSelectElement;
    expect([...status.options].map((o) => o.text)).toEqual(["All", "Assigned", "Unassigned"]);
    fireEvent.change(status, { target: { value: "UNASSIGNED" } });
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/cameras?q=SEN-F02-BP-001&assignment_status=UNASSIGNED"))).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    await waitFor(() => expect(calls[calls.length - 1].url).toMatch(/\/cameras$/));
    expect(status.value).toBe("ALL");
  });

  it("adds a camera to the inventory with its MAC address normalized and refuses a bad one", async () => {
    const calls = mockApi([treeRoute, poolRoute, listRoute,
      { method: "POST", url: /\/cameras$/, status: 409, body: { detail: "Another camera in this campus already has this MAC address.", code: "CAMERA_MAC_TAKEN" } }]);
    renderAs("ADMIN", <CamerasPage />);
    await screen.findByText("Parking Cam");
    fireEvent.click(screen.getByRole("button", { name: "Add to inventory" }));
    const dialog = screen.getByRole("dialog", { name: "Add camera to inventory" });
    const add = within(dialog).getByRole("button", { name: "Add to inventory" }) as HTMLButtonElement;
    const mac = within(dialog).getByLabelText(/^MAC address/);
    fireEvent.change(mac, { target: { value: "A4:14:37-2B:9C:01" } });
    expect(within(dialog).getByText(MAC_MESSAGE)).toBeTruthy();
    expect(add.disabled).toBe(true);
    fireEvent.change(mac, { target: { value: "a4-14-37-2b-9c-01" } });
    expect(within(dialog).getByText("Saved as A4:14:37:2B:9C:01. Unique in this campus.")).toBeTruthy();
    expect(add.disabled).toBe(true); // the stream URL is required too
    fireEvent.change(within(dialog).getByLabelText(/^Connection type/), { target: { value: "ONVIF" } });
    fireEvent.change(within(dialog).getByLabelText(/^Stream URL/), { target: { value: "http://10.0.0.8/onvif/device_service" } });
    expect(add.disabled).toBe(false);
    fireEvent.click(add);
    await waitFor(() => expect(sent(calls, "POST", /\/cameras$/)).toHaveLength(1));
    expect(sent(calls, "POST", /\/cameras$/)[0].body).toEqual({
      mac_address: "A4:14:37:2B:9C:01", connection_type: "ONVIF", stream_url: "http://10.0.0.8/onvif/device_service",
    });
    expect(await within(dialog).findByText("Another camera in this campus already has this MAC address.")).toBeTruthy();
  });
});

describe("Assign, Unassign and Reassign", () => {
  it("assigns an unassigned camera found by MAC address: Generate ID, Copy, then Assign", async () => {
    const writeText = stubClipboard();
    const assigned: Camera = { ...SPARE, assignment_status: "ASSIGNED", camera_code: "SEN-F02-BP-002", location: PARKING, environment: "INDOOR" };
    const calls = mockApi([treeRoute, poolRoute, listRoute,
      { method: "POST", url: /\/cameras\/generate-id$/, body: { camera_code: "SEN-F02-BP-002", location: { building_id: "b1", floor_id: "f2", area_id: "a1" } } },
      { method: "POST", url: /\/cameras\/c2\/assign$/, body: assigned }]);
    renderAs("SUPERVISOR", <CamerasPage />);
    await screen.findByText("Parking Cam");
    fireEvent.click(screen.getByRole("button", { name: "Assign camera" }));
    const dialog = screen.getByRole("dialog", { name: "Assign camera" });
    const assign = within(dialog).getByRole("button", { name: "Assign" }) as HTMLButtonElement;
    const generate = within(dialog).getByRole("button", { name: "Generate ID" }) as HTMLButtonElement;
    expect(assign.disabled).toBe(true);
    expect(generate.disabled).toBe(true); // a camera and a place come first

    // 1. Find the camera by the MAC address from the network sheet (dashes, lower case) and select it.
    fireEvent.change(within(dialog).getByLabelText(/^Find the camera/), { target: { value: "a4-14-37-2b-9c-02" } });
    const pick = within(dialog).getByLabelText(/^Unassigned camera/) as HTMLSelectElement;
    expect([...pick.options].map((o) => o.text)).toEqual(["Choose a camera", "Camera A4:14:37:2B:9C:02 — A4:14:37:2B:9C:02"]);
    fireEvent.change(pick, { target: { value: "c2" } });
    // 2. Building / Perimeter → Floor → Area.
    fireEvent.change(within(dialog).getByLabelText("Building"), { target: { value: "b1" } });
    fireEvent.change(within(dialog).getByLabelText("Floor"), { target: { value: "f2" } });
    fireEvent.change(within(dialog).getByLabelText("Area"), { target: { value: "a1" } });
    expect(assign.disabled).toBe(true); // still no ID
    // 3. Generate ID: shown with a one-click Copy.
    fireEvent.click(generate);
    expect(await within(dialog).findByTestId("generated-camera-id")).toHaveProperty("textContent", "SEN-F02-BP-002");
    expect(sent(calls, "POST", /generate-id$/)[0].body).toEqual({ building_id: "b1", floor_id: "f2", area_id: "a1" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Copy Camera ID SEN-F02-BP-002" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("SEN-F02-BP-002"));
    expect(await screen.findByText("Camera ID SEN-F02-BP-002 copied.")).toBeTruthy();
    expect(within(dialog).getByRole("button", { name: "Copy Camera ID SEN-F02-BP-002" }).textContent).toContain("Copied");
    // 4. Assign, now enabled.
    expect(assign.disabled).toBe(false);
    fireEvent.click(assign);
    await waitFor(() => expect(sent(calls, "POST", /\/c2\/assign$/)).toHaveLength(1));
    expect(sent(calls, "POST", /\/c2\/assign$/)[0].body).toEqual({
      location: { building_id: "b1", floor_id: "f2", area_id: "a1" }, camera_code: "SEN-F02-BP-002",
    });
    expect(await screen.findByText(`${SPARE.display_name} assigned as SEN-F02-BP-002.`)).toBeTruthy();
    expect(screen.queryByRole("dialog", { name: "Assign camera" })).toBeNull();
  });

  it("needs a new ID when the place changes after Generate ID, and shows the server's refusal", async () => {
    const calls = mockApi([treeRoute, poolRoute, listRoute,
      { method: "POST", url: /\/cameras\/generate-id$/, body: { camera_code: "PER-OUT-MG-001", location: { building_id: "b2", floor_id: null, area_id: "a2" } } },
      { method: "POST", url: /\/cameras\/c3\/assign$/, status: 409, body: { detail: "This Camera ID is already in use or was used before. Generate a new ID.", code: "CAMERA_CODE_ALREADY_USED" } }]);
    renderAs("ADMIN", <CamerasPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Assign Dock Cam" }));
    const dialog = screen.getByRole("dialog", { name: "Assign Dock Cam" });
    expect(within(dialog).queryByLabelText(/^Unassigned camera/)).toBeNull(); // opened from its row: already chosen
    fireEvent.change(within(dialog).getByLabelText("Building"), { target: { value: "b2" } });
    expect(within(dialog).queryByLabelText("Floor")).toBeNull(); // a perimeter has no floors
    fireEvent.change(within(dialog).getByLabelText("Area"), { target: { value: "a2" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Generate ID" }));
    expect(await within(dialog).findByText("PER-OUT-MG-001")).toBeTruthy();
    const assign = within(dialog).getByRole("button", { name: "Assign" }) as HTMLButtonElement;
    expect(assign.disabled).toBe(false);
    fireEvent.change(within(dialog).getByLabelText("Area"), { target: { value: "" } });
    expect(within(dialog).queryByText("PER-OUT-MG-001")).toBeNull();
    expect(assign.disabled).toBe(true);
    fireEvent.change(within(dialog).getByLabelText("Area"), { target: { value: "a2" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Generate ID" }));
    await within(dialog).findByText("PER-OUT-MG-001");
    fireEvent.click(assign);
    expect(await within(dialog).findByText("This Camera ID is already in use or was used before. Generate a new ID.")).toBeTruthy();
    expect(sent(calls, "POST", /generate-id$/)).toHaveLength(2);
  });

  it("unassigns only after a confirmation that explains what is cleared and what is kept", async () => {
    const calls = mockApi([treeRoute, poolRoute, listRoute,
      { method: "POST", url: /\/cameras\/c1\/unassign$/, body: { ...ASSIGNED, assignment_status: "UNASSIGNED", camera_code: null, location: null, ai_modules: [] } }]);
    renderAs("ADMIN", <CamerasPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Unassign Parking Cam" }));
    let dialog = screen.getByRole("dialog", { name: "Unassign Parking Cam?" });
    const message = dialog.textContent ?? "";
    expect(message).toContain("Senate › Second Floor › Basement Parking");
    expect(message).toContain("SEN-F02-BP-001");
    expect(message).toContain("switches off all its AI features");
    expect(message).toContain("Camera ID history, alerts, recordings, evidence and incidents are kept");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sent(calls, "POST", /unassign$/)).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: "Unassign Parking Cam" }));
    dialog = screen.getByRole("dialog", { name: "Unassign Parking Cam?" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Unassign" }));
    await waitFor(() => expect(sent(calls, "POST", /\/c1\/unassign$/)).toHaveLength(1));
    expect(await screen.findByText("Parking Cam is unassigned; SEN-F02-BP-001 is kept in its history.")).toBeTruthy();
  });

  it("reassigns with the same Generate ID → Copy → Assign steps, showing what is replaced", async () => {
    const writeText = stubClipboard();
    const moved: Camera = { ...ASSIGNED, location: GATE, environment: "OUTDOOR", camera_code: "PER-OUT-MG-001", ai_modules: [] };
    const calls = mockApi([treeRoute, poolRoute, listRoute,
      { method: "POST", url: /\/cameras\/generate-id$/, body: { camera_code: "PER-OUT-MG-001", location: { building_id: "b2", floor_id: null, area_id: "a2" } } },
      { method: "POST", url: /\/cameras\/c1\/reassign$/, body: moved }]);
    renderAs("SUPERVISOR", <CamerasPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Reassign Parking Cam" }));
    const dialog = screen.getByRole("dialog", { name: "Reassign Parking Cam" });
    const replaced = within(dialog).getByTestId("replaced-assignment").textContent ?? "";
    expect(replaced).toContain("Senate › Second Floor › Basement Parking");
    expect(replaced).toContain("SEN-F02-BP-001");
    expect(replaced).toContain("All AI features are switched off");
    expect(within(dialog).getByRole("group", { name: "New location" })).toBeTruthy();
    const assign = within(dialog).getByRole("button", { name: "Assign" }) as HTMLButtonElement;
    fireEvent.change(within(dialog).getByLabelText("Building"), { target: { value: "b2" } });
    fireEvent.change(within(dialog).getByLabelText("Area"), { target: { value: "a2" } });
    expect(assign.disabled).toBe(true);
    fireEvent.click(within(dialog).getByRole("button", { name: "Generate ID" }));
    expect(await within(dialog).findByText("New Camera ID")).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("button", { name: "Copy Camera ID PER-OUT-MG-001" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("PER-OUT-MG-001"));
    fireEvent.click(assign);
    await waitFor(() => expect(sent(calls, "POST", /\/c1\/reassign$/)).toHaveLength(1));
    expect(sent(calls, "POST", /\/c1\/reassign$/)[0].body).toEqual({
      location: { building_id: "b2", floor_id: null, area_id: "a2" }, camera_code: "PER-OUT-MG-001",
    });
    expect(await screen.findByText("Parking Cam reassigned as PER-OUT-MG-001.")).toBeTruthy();
  });

  it("says so when the Camera ID cannot be copied", async () => {
    mockApi([treeRoute, poolRoute, listRoute,
      { method: "POST", url: /\/cameras\/generate-id$/, body: { camera_code: "SEN-ALL-GEN-001", location: { building_id: "b1", floor_id: null, area_id: null } } }]);
    renderAs("ADMIN", <CamerasPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Assign Dock Cam" }));
    const dialog = screen.getByRole("dialog", { name: "Assign Dock Cam" });
    fireEvent.change(within(dialog).getByLabelText("Building"), { target: { value: "b1" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Generate ID" }));
    fireEvent.click(await within(dialog).findByRole("button", { name: "Copy Camera ID SEN-ALL-GEN-001" }));
    expect(await screen.findByText("The Camera ID could not be copied. Select it and copy it by hand.")).toBeTruthy();
  });
});

describe("Camera ID history and the Locations page", () => {
  it("shows a camera's past Camera IDs and locations, newest first (GET /cameras/{id}/history)", async () => {
    const entry = (over: Partial<CameraHistoryEntry>): CameraHistoryEntry => ({
      id: "h", camera_id: "c1", mac_address: "A4:14:37:2B:9C:01", action: "ASSIGNED", camera_code: "SEN-F02-BP-001",
      building_id: "b1", floor_id: "f2", area_id: "a1", location: "Senate › Second Floor › Basement Parking",
      previous_camera_code: null, previous_building_id: null, previous_floor_id: null, previous_area_id: null, previous_location: null,
      acted_by_name: "Sana Supervisor", acted_by_role: "SUPERVISOR", acted_at: "2026-11-30T09:00:00Z", ...over,
    });
    const calls = mockApi([treeRoute, poolRoute, listRoute, { method: "GET", url: /\/cameras\/c1\/history$/, body: [
      entry({ id: "h2", action: "REASSIGNED", camera_code: "PER-OUT-MG-001", location: "Perimeter › Main Gate", previous_camera_code: "SEN-F02-BP-001",
        previous_location: "Senate › Second Floor › Basement Parking", acted_by_name: "Ayesha Admin", acted_by_role: "ADMIN" }),
      entry({ id: "h1" }),
    ] }]);
    renderAs("ADMIN", <CamerasPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Camera ID history of Parking Cam" }));
    const dialog = screen.getByRole("dialog", { name: "Camera ID history of Parking Cam" });
    const table = await within(dialog).findByRole("table", { name: "Camera ID history" });
    const [, newest, oldest] = within(table).getAllByRole("row");
    expect(within(newest).getByText("Reassigned")).toBeTruthy();
    expect(within(newest).getByText("PER-OUT-MG-001")).toBeTruthy();
    expect(within(newest).getByText("SEN-F02-BP-001")).toBeTruthy(); // the replaced ID
    expect(within(newest).getByText("Ayesha Admin · admin")).toBeTruthy();
    expect(within(oldest).getByText("Assigned")).toBeTruthy();
    expect(within(oldest).getByText("Senate › Second Floor › Basement Parking")).toBeTruthy();
    expect(sent(calls, "GET", /\/c1\/history$/)).toHaveLength(1);
  });

  it("lists cameras with their Camera ID on the Locations page and sends lifecycle changes to the Cameras page", async () => {
    mockApi([
      { method: "GET", url: /\/locations\/camera-links$/, body: [{ camera_id: "c1", display_name: "Parking Cam", camera_code: "SEN-F02-BP-001", location: PARKING }] },
      { method: "GET", url: /\/locations\/guard-assignments$/, body: [] },
    ]);
    renderAs("SUPERVISOR", <LocationLinks tree={[]} />);
    const table = await screen.findByRole("table", { name: "Cameras with a location" });
    expect(await within(table).findByText("SEN-F02-BP-001")).toBeTruthy();
    expect(within(table).queryByRole("button")).toBeNull(); // no Change / Remove for cameras here any more
    expect(screen.getByRole("link", { name: "Cameras page" }).getAttribute("href")).toBe("/cameras");
  });
});
