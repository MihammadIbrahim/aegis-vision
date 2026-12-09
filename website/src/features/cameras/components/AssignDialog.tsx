import { Check, Copy, KeyRound, MapPin } from "lucide-react";
import { useState } from "react";

import { Button, Dialog, Field, useToast } from "../../../components/ui";
import { formatLocationPath } from "../../../lib/format";
import { LocationPicker, NO_LOCATION, type BuildingNode, type LocationSelection, type LocationValue } from "../../locations";
import { cameras } from "../api";
import type { Camera } from "../types";

export type AssignMode = "assign" | "reassign";

/** Whether an UNASSIGNED camera matches what was typed: its MAC address (colons or dashes, any case) or its name. */
export function matchesCamera(camera: Camera, typed: string): boolean {
  const text = typed.trim();
  if (!text) return true;
  const mac = text.replace(/-/g, ":").toUpperCase();
  return (camera.mac_address ?? "").includes(mac) || camera.display_name.toLowerCase().includes(text.toLowerCase());
}

function cameraPlace(camera: Camera): string {
  const l = camera.location;
  return l ? formatLocationPath(l.building_name, l.floor_name, l.area_name) : "";
}

/** Assign (UNASSIGNED → ASSIGNED) or Reassign (ASSIGNED → a new place) a camera (decision D-029): select the camera
 * (Assign, by MAC address from the network sheet), then Building / Perimeter → Floor → Area, then **Generate ID**
 * (shown with a one-click Copy), then **Assign**, which stays disabled until an ID has been generated for the chosen
 * place. Changing the place clears the ID, so it always matches the place it was generated for. */
export function AssignDialog({
  mode,
  camera,
  candidates = [],
  tree,
  onClose,
  onDone,
}: {
  mode: AssignMode;
  /** The camera, when the dialog is opened from its row (always for Reassign). */
  camera?: Camera;
  /** Assign without a preselected camera: the UNASSIGNED cameras to choose from. */
  candidates?: Camera[];
  tree: BuildingNode[];
  onClose: () => void;
  onDone: (camera: Camera) => void;
}) {
  const toast = useToast();
  const [cameraId, setCameraId] = useState(camera?.id ?? "");
  const [search, setSearch] = useState("");
  const [place, setPlace] = useState<LocationValue>(NO_LOCATION);
  const [code, setCode] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState<"generate" | "assign" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const reassign = mode === "reassign";
  const choices = candidates.filter((c) => c.id === cameraId || matchesCamera(c, search));
  const chosen = camera ?? candidates.find((c) => c.id === cameraId);
  const selection: LocationSelection | null = place.building_id
    ? { building_id: place.building_id, floor_id: place.floor_id || null, area_id: place.area_id || null }
    : null;

  function choosePlace(next: LocationValue) {
    setPlace(next);
    setCode(null);
    setCopied(false);
    setError(null);
  }

  async function generate() {
    if (!selection) return;
    setBusy("generate");
    setError(null);
    try {
      setCode((await cameras.generateId(selection)).camera_code);
      setCopied(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  }

  async function copy() {
    if (!code) return;
    try {
      if (!navigator.clipboard) throw new Error("no clipboard");
      await navigator.clipboard.writeText(code);
      setCopied(true);
      toast("success", `Camera ID ${code} copied.`);
    } catch {
      toast("error", "The Camera ID could not be copied. Select it and copy it by hand.");
    }
  }

  async function submit() {
    if (!chosen || !selection || !code) return;
    setBusy("assign");
    setError(null);
    try {
      const body = { location: selection, camera_code: code };
      onDone(reassign ? await cameras.reassign(chosen.id, body) : await cameras.assign(chosen.id, body));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setBusy(null);
    }
  }

  const title = reassign ? `Reassign ${camera?.display_name ?? "camera"}` : camera ? `Assign ${camera.display_name}` : "Assign camera";
  return (
    <Dialog
      open
      title={title}
      onClose={onClose}
      footer={
        <>
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button icon={MapPin} loading={busy === "assign"} disabled={!chosen || !selection || !code || busy !== null} onClick={() => void submit()}>
            Assign
          </Button>
        </>
      }
    >
      <div className="stack">
        {reassign && camera && (
          <p className="notice info" data-testid="replaced-assignment">
            Now: <strong>{cameraPlace(camera)}</strong> as <span className="mono">{camera.camera_code}</span>. This Camera ID and location are archived in the
            camera&apos;s history and replaced by the new ones. All AI features are switched off; select them again for the new location.
          </p>
        )}
        {!reassign && camera && (
          <p className="dialog-message">
            <strong>{camera.display_name}</strong> <span className="mono small">{camera.mac_address ?? "No MAC address"}</span>
          </p>
        )}
        {!camera && (
          <>
            <Field label="Find the camera" hint="MAC address from the network sheet (colons or dashes, any case) or name.">
              <input type="search" className="mono" value={search} maxLength={40} autoComplete="off" spellCheck={false} placeholder="A4:14:37:2B:9C:01" onChange={(e) => setSearch(e.target.value)} />
            </Field>
            <Field label="Unassigned camera" required hint={choices.length === 0 ? "No unassigned camera matches." : undefined}>
              <select value={cameraId} onChange={(e) => setCameraId(e.target.value)}>
                <option value="">Choose a camera</option>
                {choices.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.display_name} — {c.mac_address ?? "no MAC address"}
                  </option>
                ))}
              </select>
            </Field>
          </>
        )}
        <fieldset>
          <legend>{reassign ? "New location" : "Location"}</legend>
          <div className="row picker-row">
            <LocationPicker tree={tree} value={place} onChange={choosePlace} anyBuildingLabel="Choose a building or perimeter" idPrefix="assign" />
          </div>
          <p className="hint">Alerts from this camera go to the Guards assigned at its location.</p>
        </fieldset>
        <div className="row">
          <Button variant="outline" icon={KeyRound} loading={busy === "generate"} disabled={!chosen || !selection || busy !== null} onClick={() => void generate()}>
            Generate ID
          </Button>
        </div>
        {code && (
          <dl className="details" aria-live="polite">
            <dt>{reassign ? "New Camera ID" : "Camera ID"}</dt>
            <dd>
              <span className="mono" data-testid="generated-camera-id">
                {code}
              </span>{" "}
              <Button variant="ghost" size="sm" icon={copied ? Check : Copy} aria-label={`Copy Camera ID ${code}`} onClick={() => void copy()}>
                {copied ? "Copied" : "Copy"}
              </Button>
            </dd>
          </dl>
        )}
        {code && <p className="hint">Label the camera with this ID. Each Generate ID gives a new number; numbers are never reused.</p>}
        {!reassign && <p className="hint">The camera starts with no AI feature; select its features after assigning it.</p>}
        {error && (
          <p className="notice error" role="alert">
            {error}
          </p>
        )}
      </div>
    </Dialog>
  );
}
