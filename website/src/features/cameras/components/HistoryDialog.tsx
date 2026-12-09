import { DataTable, Dialog, ErrorState, StatusBadge, type Column } from "../../../components/ui";
import { useAsync } from "../../../hooks/useAsync";
import { formatDateTime } from "../../../lib/format";
import { cameras } from "../api";
import type { Camera, CameraHistoryEntry } from "../types";

/** The camera's Camera Assignment / ID History (decision D-029), newest first: every Camera ID it had, where, who
 * changed it and when. Entries are permanent, so old IDs stay traceable to this camera and its MAC address. */
export function HistoryDialog({ camera, onClose }: { camera: Camera; onClose: () => void }) {
  const history = useAsync(() => cameras.history(camera.id), [camera.id]);
  const columns: Column<CameraHistoryEntry>[] = [
    { key: "when", header: "When", render: (h) => formatDateTime(h.acted_at) },
    { key: "action", header: "Action", render: (h) => <StatusBadge status={h.action} /> },
    { key: "code", header: "Camera ID", render: (h) => <span className="mono small" style={{ whiteSpace: "nowrap" }}>{h.camera_code}</span> },
    { key: "where", header: "Location", render: (h) => h.location },
    {
      key: "replaced",
      header: "Replaced",
      render: (h) =>
        h.previous_camera_code ? (
          <span>
            <span className="mono small" style={{ whiteSpace: "nowrap" }}>{h.previous_camera_code}</span> · {h.previous_location}
          </span>
        ) : (
          <span className="muted">—</span>
        ),
    },
    { key: "mac", header: "MAC address", render: (h) => <span className="mono small">{h.mac_address ?? "—"}</span> },
    { key: "by", header: "By", render: (h) => [h.acted_by_name, h.acted_by_role?.toLowerCase()].filter(Boolean).join(" · ") },
  ];
  return (
    <Dialog open title={`Camera ID history of ${camera.display_name}`} onClose={onClose}>
      <p className="dialog-message">
        Unassigned and replaced Camera IDs stay here for good. Alerts, recordings, evidence and incidents stay linked to the camera itself.
      </p>
      {history.error ? (
        <ErrorState error={history.error} onRetry={history.reload} />
      ) : (
        <DataTable
          caption="Camera ID history"
          columns={columns}
          rows={history.data ?? []}
          rowKey={(h) => h.id}
          loading={history.loading && !history.data}
          empty="This camera has never been assigned."
        />
      )}
    </Dialog>
  );
}
