// Decision D-032: alert verdicts, the 24-hour evidence staging queue, "Save to Permanent Vault" and chatbot thumbs.
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";

import type { Alert } from "../features/alerts";
import { AlertDetailPage } from "../features/alerts/pages/AlertDetailPage";
import { MessageView } from "../features/assistant/components/AnswerCard";
import type { AssistantMessage } from "../features/assistant/types";
import { expiresIn, VaultBadge } from "../features/video/components/VaultPromotion";
import { EvidencePage } from "../features/video/pages/EvidencePage";
import type { EvidenceItem } from "../features/video/types";
import { mockApi, renderAs, sent } from "./helpers";

const IN_3H = new Date(Date.now() + (3 * 60 + 5) * 60_000 + 30_000).toISOString();

function alert(overrides: Partial<Alert> = {}): Alert {
  return {
    id: "al1", alert_type: "WEAPON", priority: "HIGH", status: "NEW", camera_id: "c1", camera_name: "Gate Camera",
    location: {
      building_id: "b1", building_name: "Admin Block", building_kind: "INDOOR",
      floor_id: null, floor_name: null, area_id: null, area_name: null,
    },
    confidence: "0.9100", detected_at: "2026-11-01T10:00:00Z", last_detected_at: "2026-11-01T10:00:00Z",
    detection_count: 1, close_note: null, closed_at: null, created_at: "2026-11-01T10:00:00Z",
    updated_at: "2026-11-01T10:00:00Z", recipients: [], has_snapshot: true, snapshot_expired: false,
    snapshot_expires_at: IN_3H, ml_feedback_retained_until: null, vault_snapshot_id: null, vault_clip_id: null,
    verdict: null, model_version: "weapon_yolo11-1.2.0", detection_raw_label: "knife",
    ...overrides,
  } as Alert;
}

const ITEM = { id: "e9", kind: "SNAPSHOT", title: "Weapon at Gate Camera", alert_id: "al1" } as EvidenceItem;
const DETAIL = (a: Alert) => [
  { method: "GET", url: /\/alerts\/al1$/, body: a },
  { method: "GET", url: /\/alerts\/al1\/history$/, body: [] },
  { method: "GET", url: /\/alerts\/al1\/messages$/, body: [] },
  { method: "GET", url: /\/locations$/, body: [] },
];

describe("alert verdicts", () => {
  it("sends CONFIRMED_THREAT with a resolve when chosen", async () => {
    const calls = mockApi([...DETAIL(alert()), { method: "POST", url: /resolve$/, body: alert({ status: "RESOLVED" }) }]);
    renderAs("SUPERVISOR", <AlertDetailPage />, "/alerts/al1", "/alerts/:id");
    fireEvent.click(await screen.findByRole("button", { name: "Resolve" }));
    const dialog = screen.getByRole("dialog", { name: "Resolve this alert?" });
    const verdict = within(dialog).getByLabelText(/^Verdict/) as HTMLSelectElement;
    expect(Array.from(verdict.options).map((o) => o.value)).toEqual(["", "CONFIRMED_THREAT"]);
    fireEvent.change(verdict, { target: { value: "CONFIRMED_THREAT" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Resolve alert" }));
    await waitFor(() => expect(sent(calls, "POST", /resolve$/)).toHaveLength(1));
    expect(sent(calls, "POST", /resolve$/)[0].body).toEqual({
      note: null, verdict: "CONFIRMED_THREAT", client_action_id: expect.any(String),
    });
  });

  it("offers FALSE_ALARM, DUPLICATE and TEST on a dismiss", async () => {
    const calls = mockApi([...DETAIL(alert()), { method: "POST", url: /dismiss$/, body: alert({ status: "DISMISSED" }) }]);
    renderAs("ADMIN", <AlertDetailPage />, "/alerts/al1", "/alerts/:id");
    fireEvent.click(await screen.findByRole("button", { name: "Dismiss" }));
    const dialog = screen.getByRole("dialog", { name: "Dismiss this alert?" });
    const verdict = within(dialog).getByLabelText(/^Verdict/) as HTMLSelectElement;
    expect(Array.from(verdict.options).map((o) => o.value)).toEqual(["", "FALSE_ALARM", "DUPLICATE", "TEST"]);
    fireEvent.change(verdict, { target: { value: "FALSE_ALARM" } });
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: "Umbrella" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Dismiss alert" }));
    await waitFor(() => expect(sent(calls, "POST", /dismiss$/)).toHaveLength(1));
    expect(sent(calls, "POST", /dismiss$/)[0].body).toEqual({
      reason: "Umbrella", verdict: "FALSE_ALARM", client_action_id: expect.any(String),
    });
  });

  it("shows the verdict and the detector of a closed alert", async () => {
    mockApi(DETAIL(alert({ status: "DISMISSED", closed_at: "2026-11-01T10:05:00Z", verdict: "TEST", close_note: "Drill" })));
    renderAs("ADMIN", <AlertDetailPage />, "/alerts/al1", "/alerts/:id");
    expect(await screen.findByText("Test / drill")).toBeTruthy();
    expect(screen.getByText("knife · weapon_yolo11-1.2.0")).toBeTruthy();
  });
});

describe("Save to Permanent Vault", () => {
  it("promotes a temporary snapshot from the alert page and then links to the vault item", async () => {
    const calls = mockApi([
      ...DETAIL(alert()),
      { method: "POST", url: /\/evidence\/promote-alert$/, body: { created: true, evidence: ITEM } },
    ]);
    renderAs("SUPERVISOR", <AlertDetailPage />, "/alerts/al1", "/alerts/:id");
    expect(await screen.findByText(/Temporary · Expires in 3h 0[45]m/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Save to Permanent Vault" }));
    await waitFor(() => expect(sent(calls, "POST", /promote-alert$/)).toHaveLength(1));
    expect(sent(calls, "POST", /promote-alert$/)[0].body).toEqual({ alert_id: "al1", kind: "SNAPSHOT" });
    expect(await screen.findByText("Saved to the permanent vault.")).toBeTruthy();
    expect(screen.getByText("In Permanent Vault")).toBeTruthy();
    expect(screen.getByRole("link", { name: "View in Vault" }).getAttribute("href")).toBe("/evidence/e9");
  });

  it("shows an alert already in the vault without a save button", async () => {
    mockApi(DETAIL(alert({ vault_snapshot_id: "e9" })));
    renderAs("ADMIN", <AlertDetailPage />, "/alerts/al1", "/alerts/:id");
    expect(await screen.findByText("In Permanent Vault")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Save to Permanent Vault" })).toBeNull();
  });

  it("describes held, expired and missing snapshots", () => {
    const now = Date.parse("2026-12-08T10:00:00Z");
    expect(expiresIn("2026-12-08T13:05:00Z", now)).toBe("3h 05m");
    expect(expiresIn("2026-12-08T09:00:00Z", now)).toBe("0h 00m");
    const { rerender } = render(
      <VaultBadge
        now={now}
        alert={{ id: "a", has_snapshot: true, snapshot_expires_at: "2026-12-08T13:00:00Z", ml_feedback_retained_until: "2027-01-07T10:00:00Z" }}
      />,
    );
    expect(screen.getByText(/Kept for model review until/)).toBeTruthy();
    rerender(<VaultBadge now={now} alert={{ id: "a", has_snapshot: true, snapshot_expired: true }} />);
    expect(screen.getByText("Temporary snapshot expired")).toBeTruthy();
    rerender(<VaultBadge now={now} alert={{ id: "a", has_snapshot: false }} />);
    expect(screen.getByText("No detector snapshot")).toBeTruthy();
  });
});

describe("Evidence page tabs", () => {
  it("keeps the vault as the default tab and lists the last 24 hours on the other", async () => {
    const calls = mockApi([
      { method: "GET", url: /\/evidence\/staging\?limit=200$/, body: [alert(), alert({ id: "al2", vault_snapshot_id: "e1" })] },
      { method: "POST", url: /\/evidence\/promote-alert$/, body: { created: false, evidence: ITEM } },
      { method: "GET", url: /\/evidence(\?.*)?$/, body: [] },
      { method: "GET", url: /\/v1\/cameras$/, body: [] },
      { method: "GET", url: /\/locations$/, body: [] },
      { method: "GET", url: /\/incidents/, body: { items: [], total: 0, limit: 100, offset: 0, counts: {} } },
    ]);
    renderAs("ADMIN", <EvidencePage />, "/evidence");
    const tabs = screen.getByRole("tablist", { name: "Evidence" });
    expect(within(tabs).getByRole("tab", { name: "Permanent Evidence Vault" }).getAttribute("aria-selected")).toBe("true");
    expect(await screen.findByRole("table", { name: "Evidence" })).toBeTruthy();
    expect(sent(calls, "GET", /staging/)).toHaveLength(0);

    fireEvent.click(within(tabs).getByRole("tab", { name: "Last 24 Hours" }));
    const table = await screen.findByRole("table", { name: "Last 24 Hours" });
    expect(await within(table).findByText("In Permanent Vault")).toBeTruthy();
    expect(within(table).getByText(/Temporary · Expires in/)).toBeTruthy();
    fireEvent.click(within(table).getByRole("button", { name: "Save to Permanent Vault" }));
    expect(await screen.findByText("Already in the permanent vault.")).toBeTruthy();
    expect(within(table).getAllByRole("link", { name: "View in Vault" }).map((l) => l.getAttribute("href"))).toEqual([
      "/evidence/e9",
      "/evidence/e1",
    ]);
  });
});

describe("chatbot thumbs", () => {
  const message: AssistantMessage = {
    id: "m1", session_id: "s1", role: "ASSISTANT", content: "3 weapon alerts this month.", tool_calls: [], blocks: [],
    insufficient_evidence: false, provider: null, model_name: null, created_at: "2026-11-01T10:00:00Z", citations: [],
    user_feedback: null,
  };

  it("sends UP, clears it on a second click and switches to DOWN", async () => {
    const calls = mockApi([
      { method: "PATCH", url: /\/assistant\/messages\/m1\/feedback$/, body: { ...message, user_feedback: "UP" } },
    ]);
    render(<MemoryRouter><MessageView message={message} /></MemoryRouter>);
    const group = screen.getByRole("group", { name: "Was this answer helpful?" });
    const up = within(group).getByRole("button", { name: "Helpful" });
    expect(up.getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(up);
    await waitFor(() => expect(up.getAttribute("aria-pressed")).toBe("true"));
    expect(sent(calls, "PATCH", /feedback$/)[0].body).toEqual({ feedback: "UP" });
    fireEvent.click(up);
    await waitFor(() => expect(sent(calls, "PATCH", /feedback$/)).toHaveLength(2));
    expect(sent(calls, "PATCH", /feedback$/)[1].body).toEqual({ feedback: null });
  });

  it("shows a saved thumb and has none on the user's own question", () => {
    mockApi([]);
    const { rerender } = render(<MemoryRouter><MessageView message={{ ...message, user_feedback: "DOWN" }} /></MemoryRouter>);
    expect(screen.getByRole("button", { name: "Not helpful" }).getAttribute("aria-pressed")).toBe("true");
    rerender(<MemoryRouter><MessageView message={{ ...message, role: "USER" }} /></MemoryRouter>);
    expect(screen.queryByRole("group", { name: "Was this answer helpful?" })).toBeNull();
  });
});
