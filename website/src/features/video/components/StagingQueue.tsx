import { Link } from "react-router-dom";

import { DataTable, ErrorState, StatusBadge, type Column } from "../../../components/ui";
import { useAsync } from "../../../hooks/useAsync";
import { formatDateTime } from "../../../lib/format";
import { VERDICT_LABELS } from "../../alerts/labels";
import type { Alert } from "../../alerts/types";
import { CameraIdLabel } from "../../cameras/components/CameraIdLabel";
import { evidence } from "../api";
import { VaultPromotion } from "./VaultPromotion";

/** "Last 24 Hours" (decision D-032): the campus's recent alerts. A detector snapshot is temporary and is erased 24
 * hours after the detection unless it is saved to the permanent vault (an independent, SHA-256-indexed copy). */
export function StagingQueue({ reloadKey = 0 }: { reloadKey?: number }) {
  const list = useAsync(() => evidence.staging(), [reloadKey]);
  const columns: Column<Alert>[] = [
    {
      key: "alert",
      header: "Alert",
      render: (a) => (
        <Link to={`/alerts/${a.id}`}>
          <StatusBadge status={a.alert_type} /> <strong>{a.camera_name}</strong>
        </Link>
      ),
    },
    { key: "camera", header: "Camera ID", render: (a) => <CameraIdLabel code={a.camera_code} id={a.camera_id} /> },
    { key: "detected", header: "Detected", render: (a) => formatDateTime(a.detected_at) },
    { key: "status", header: "Status", render: (a) => <StatusBadge status={a.status} /> },
    { key: "verdict", header: "Verdict", render: (a) => (a.verdict ? VERDICT_LABELS[a.verdict] : <span className="muted">—</span>) },
    { key: "vault", header: "Evidence", render: (a) => <VaultPromotion alert={a} onSaved={list.reload} /> },
  ];
  return (
    <>
      <p className="notice info">
        Detector snapshots are temporary: they are erased 24 hours after the detection unless you save them to the permanent
        vault. Alerts and their history are never deleted.
      </p>
      {list.error ? (
        <ErrorState error={list.error} onRetry={list.reload} />
      ) : (
        <DataTable
          caption="Last 24 Hours"
          columns={columns}
          rows={list.data ?? []}
          rowKey={(a) => a.id}
          loading={list.loading && !list.data}
          empty="No alerts in the last 24 hours."
        />
      )}
    </>
  );
}
