import { useState } from "react";

import { Field, FormDialog } from "../../../components/ui";
import { NO_MODULES, type AiConfiguration, type ModuleSet } from "../../ai-config/api";
import type { Camera, CameraBody, ConnectionType } from "../types";
import { MAX_DISPLAY_NAME, MAX_STREAM_URL, macProblem, normalizeMac, streamUrlProblem } from "../validation";
import { AiFeaturesFieldset } from "./AiFeaturesFieldset";

function initialModules(camera: Camera): ModuleSet {
  const on = camera.ai_modules ?? [];
  return { ...NO_MODULES, ...Object.fromEntries(on.map((k) => [k, true])) };
}

/** Edit a camera's details (decisions D-012 and D-029). The location and Camera ID change only with Assign, Reassign
 * and Unassign. With the campus's AI configuration (``ai``) it also selects the camera's AI features, which needs an
 * assigned camera (D-028: explicit opt-in; an UNASSIGNED camera runs none). */
export function CameraDialog({
  camera,
  ai,
  onClose,
  onSave,
}: {
  camera: Camera;
  ai?: AiConfiguration | null;
  onClose: () => void;
  onSave: (body: CameraBody) => Promise<void>;
}) {
  const [name, setName] = useState(camera.display_name);
  const [type, setType] = useState<ConnectionType>(camera.connection_type);
  const [url, setUrl] = useState(camera.stream_url ?? "");
  const [mac, setMac] = useState(camera.mac_address ?? "");
  const [nameTouched, setNameTouched] = useState(false);
  const [modules, setModules] = useState<ModuleSet>(initialModules(camera));
  const visibleKeys = ai ? ai.modules.map((m) => m.key) : [];
  const urlError = streamUrlProblem(type, url);
  // A camera registered before D-029 may have no MAC address yet: it can be added here, never removed.
  const macError = mac.trim() || camera.mac_address ? macProblem(mac) : null;
  const canonical = normalizeMac(mac);
  const assigned = camera.assignment_status === "ASSIGNED";

  return (
    <FormDialog
      title={`Edit ${camera.display_name}`}
      submitLabel="Save changes"
      onClose={onClose}
      disabled={!name.trim() || urlError !== null || macError !== null}
      onSubmit={() =>
        onSave({
          display_name: name.trim(),
          connection_type: type,
          stream_url: url.trim() || null,
          ...(canonical && canonical !== camera.mac_address ? { mac_address: canonical } : {}),
          ...(ai && assigned ? { ai_modules: Object.fromEntries(visibleKeys.map((k) => [k, modules[k]])) } : {}),
        })
      }
    >
      <Field label="Display name" required hint="Unique in this campus." error={nameTouched && !name.trim() ? "Enter a display name." : undefined}>
        <input value={name} maxLength={MAX_DISPLAY_NAME} onChange={(e) => setName(e.target.value)} onBlur={() => setNameTouched(true)} />
      </Field>
      <Field label="MAC address" required={Boolean(camera.mac_address)} hint={canonical ? `Saved as ${canonical}. Unique in this campus.` : "Colons or dashes, any case."} error={macError ?? undefined}>
        <input className="mono" value={mac} maxLength={40} autoComplete="off" spellCheck={false} placeholder="A4:14:37:2B:9C:01" onChange={(e) => setMac(e.target.value)} />
      </Field>
      <Field label="Connection type" required>
        <select value={type} onChange={(e) => setType(e.target.value as ConnectionType)}>
          <option value="RTSP">RTSP</option>
          <option value="ONVIF">ONVIF</option>
        </select>
      </Field>
      <Field
        label="Stream URL / IP address"
        hint={`${type === "RTSP" ? "rtsp:// or rtsps://" : "http:// or https://"} address, unique in this campus. Never include a user name or password.`}
        error={urlError ?? undefined}
      >
        <input
          className="mono"
          value={url}
          maxLength={MAX_STREAM_URL}
          autoComplete="off"
          spellCheck={false}
          placeholder={type === "RTSP" ? "rtsp://192.168.1.20:554/stream1" : "http://192.168.1.20/onvif/device_service"}
          onChange={(e) => setUrl(e.target.value)}
        />
      </Field>
      <p className="hint">The location and Camera ID change with Assign, Reassign or Unassign.</p>
      {ai && assigned && <AiFeaturesFieldset ai={ai} value={modules} onChange={setModules} isNew={false} />}
      {ai && !assigned && <p className="notice info">AI features can be selected once the camera is assigned to a location.</p>}
    </FormDialog>
  );
}
