import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import { DirectoryPage } from "../features/personnel/pages/DirectoryPage";
import { clearUnlock, setUnlock } from "../lib/personnelUnlock";
import { mockApi, renderAs, sent } from "./helpers";

const row = {
  id: "p1",
  personnel_id: "PSN-ABCDEFGHJK",
  external_id: "STU-001",
  full_name: "Ayesha Khan",
  category: { id: "c1", code: "STUDENT", label: "Student" },
  department: "CS",
  designation: null,
  status: "ACTIVE",
  start_date: null,
  end_date: null,
  assigned_location: null,
  member_number: 3,
  member_id: "03",
  picture_id: 3,
};
const SUMMARY = { total_members: 11, last_used_id: 11, next_id: 12 };

describe("personnel directory", () => {
  beforeEach(() => clearUnlock());

  // Decision D-030: Organization Admins only (the route), and the page asks for the password before any member data.
  it("shows the member counter at once and asks the Admin's password before loading members", async () => {
    const calls = mockApi([
      [/\/personnel\/summary/, SUMMARY],
      [/\/personnel\/unlock/, { unlock_token: "grant", expires_at: new Date(Date.now() + 600000).toISOString() }],
      [/\/personnel\/categories/, [{ id: "c1", code: "STUDENT", label: "Student" }]],
      [/\/personnel\?/, { items: [{ ...row, email: "a@example.com", phone: null }], total: 1, limit: 25, offset: 0 }],
    ]);
    renderAs("ADMIN", <DirectoryPage />);
    await waitFor(() => expect(screen.getByText("12")).toBeTruthy()); // next ID
    expect(screen.getByText("Total members")).toBeTruthy();
    expect(screen.queryByText("Ayesha Khan")).toBeNull();
    expect(sent(calls, "GET", /\/personnel\?/)).toHaveLength(0); // nothing personal before the unlock
    expect(screen.queryByRole("link", { name: "Add member" })).toBeNull();
    fireEvent.change(screen.getByLabelText(/Current password/), { target: { value: "my-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Unlock" }));
    await waitFor(() => expect(screen.getByText("Ayesha Khan")).toBeTruthy());
    expect(sent(calls, "POST", /\/personnel\/unlock/)[0].body).toEqual({ current_password: "my-password" });
    expect(screen.getByText("03")).toBeTruthy(); // the Member ID column
    expect(screen.getByRole("columnheader", { name: "Member ID" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Lock now" })).toBeTruthy();
  });

  it("offers Admins registration, import and removal once unlocked", async () => {
    setUnlock("grant", Date.now() + 600000);
    const calls = mockApi([
      [/\/personnel\/summary/, SUMMARY],
      [/\/personnel\/categories/, []],
      { method: "DELETE", url: /\/personnel\/p1$/, body: { total_members: 10, last_used_id: 10, next_id: 11 } },
      [/\/personnel\?/, { items: [{ ...row, email: "a@example.com", phone: null }], total: 1, limit: 25, offset: 0 }],
    ]);
    renderAs("ADMIN", <DirectoryPage />);
    await waitFor(() => expect(screen.getByText("a@example.com")).toBeTruthy());
    expect(screen.getByRole("link", { name: "Add member" })).toBeTruthy();
    expect(screen.getByRole("link", { name: "Bulk import" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Remove Ayesha Khan" }));
    expect(await screen.findByText(/Member ID 03 is released and every later member moves down by one/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Remove member" }));
    await waitFor(() => expect(sent(calls, "DELETE", /\/personnel\/p1$/)).toHaveLength(1));
  });
});
