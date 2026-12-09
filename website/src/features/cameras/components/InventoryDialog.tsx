import { useState } from "react";

import { Field, FormDialog } from "../../../components/ui";
import type { CameraRegistrationBody, ConnectionType } from "../types";
import { MAX_DISPLAY_NAME, MAX_STREAM_URL, macProblem, normalizeMac, streamUrlProblem } from "../validation";

/** Add to Inventory (decision D-029, step 1): one camera into the campus inventory, UNASSIGNED. It gets its
 * location and location-based Camera ID later with Assign, and runs no AI feature until then. */
export function InventoryDialog({ onClose, onSave }: { onClose: () => void; onSave: (body: CameraRegistrationBody) => Promise<void> }) {
  const [mac, setMac] = useState("");
  const [type, setType] = useState<ConnectionType>("RTSP");
  const [url, setUrl] = useState("");
  const [name, setName] = useState("");
  const [macTouched, setMacTouched] = useState(false);
  const [urlTouched, setUrlTouched] = useState(false);
  const macError = macProblem(mac);
  const urlError = streamUrlProblem(type, url, true);
  const canonical = normalizeMac(mac);

  return (
    <FormDialog
      title="Add camera to inventory"
      submitLabel="Add to inventory"
      onClose={onClose}
      disabled={macError !== null || urlError !== null}
      onSubmit={() =>
        onSave({
          mac_address: canonical ?? mac.trim(),
          connection_type: type,
          stream_url: url.trim(),
          ...(name.trim() ? { display_name: name.trim() } : {}),
        })
      }
    >
      <p className="dialog-message">
        The camera is added as <strong>Unassigned</strong>: no location, no Camera ID and no AI feature. Use Assign to place it and give it its
        location-based Camera ID.
      </p>
      <Field
        label="MAC address"
        required
        hint={canonical ? `Saved as ${canonical}. Unique in this campus.` : "From the network sheet. Colons or dashes, any case."}
        error={macTouched || mac ? (macError ?? undefined) : undefined}
      >
        <input
          className="mono"
          value={mac}
          maxLength={40}
          autoComplete="off"
          spellCheck={false}
          placeholder="A4:14:37:2B:9C:01"
          onChange={(e) => setMac(e.target.value)}
          onBlur={() => setMacTouched(true)}
        />
      </Field>
      <Field label="Connection type" required>
        <select value={type} onChange={(e) => setType(e.target.value as ConnectionType)}>
          <option value="RTSP">RTSP</option>
          <option value="ONVIF">ONVIF</option>
        </select>
      </Field>
      <Field
        label="Stream URL / IP address"
        required
        hint={`${type === "RTSP" ? "rtsp:// or rtsps://" : "http:// or https://"} address, unique in this campus. Never include a user name or password.`}
        error={urlTouched || url ? (urlError ?? undefined) : undefined}
      >
        <input
          className="mono"
          value={url}
          maxLength={MAX_STREAM_URL}
          autoComplete="off"
          spellCheck={false}
          placeholder={type === "RTSP" ? "rtsp://192.168.1.20:554/stream1" : "http://192.168.1.20/onvif/device_service"}
          onChange={(e) => setUrl(e.target.value)}
          onBlur={() => setUrlTouched(true)}
        />
      </Field>
      <Field label="Display name" hint={canonical ? `Left empty: "Camera ${canonical}".` : "Unique in this campus."}>
        <input value={name} maxLength={MAX_DISPLAY_NAME} onChange={(e) => setName(e.target.value)} />
      </Field>
    </FormDialog>
  );
}
