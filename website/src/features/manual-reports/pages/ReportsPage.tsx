import { Image, RotateCw } from "lucide-react";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";

import { Button, DataTable, ErrorState, PageHeader, Pagination, StatusBadge, type Column } from "../../../components/ui";
import { useAsync } from "../../../hooks/useAsync";
import { formatDateTime, formatLocationPath } from "../../../lib/format";
import { LocationPicker, locations, NO_LOCATION, type LocationValue } from "../../locations";
import { manualReports, REPORT_TYPES, type ReportQuery } from "../api";
import type { ManualReport } from "../types";

const PAGE = 25;
/** How long typing pauses before the search is sent. */
export const SEARCH_DELAY_MS = 300;

const COLUMNS: Column<ManualReport>[] = [
  { key: "type", header: "Report", render: (r) => <Link to={`/manual-reports/${r.id}`}>{r.report_type}</Link> },
  {
    key: "guard",
    header: "Submitted by",
    render: (r) => (
      <>
        {r.guard_name} <span className="mono muted">{r.guard_id}</span>
      </>
    ),
  },
  { key: "location", header: "Location", render: (r) => formatLocationPath(r.building_name, r.floor_name, r.area_name) },
  { key: "occurred", header: "Occurred", render: (r) => formatDateTime(r.occurred_at) },
  { key: "received", header: "Received", render: (r) => formatDateTime(r.created_at) },
  {
    key: "photo",
    header: "Photo",
    render: (r) =>
      r.has_photo ? (
        <span className="inline-icon">
          <Image className="icon" aria-hidden="true" />
          Yes
        </span>
      ) : (
        "No"
      ),
  },
  { key: "status", header: "Status", render: (r) => <StatusBadge status={r.status} /> },
];

/** Manual security reports filed by this campus's Guards, newest first. Kept apart from AI alerts. */
export function ReportsPage() {
  const [offset, setOffset] = useState(0);
  const tree = useAsync(() => locations.tree(), []);
  const [text, setText] = useState("");
  const [q, setQ] = useState("");
  const [type, setType] = useState("");
  const [place, setPlace] = useState<LocationValue>(NO_LOCATION);
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  useEffect(() => {
    const timer = window.setTimeout(() => setQ(text.trim()), SEARCH_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [text]);
  const filters: ReportQuery = {
    q,
    report_type: type,
    building_id: place.building_id,
    floor_id: place.floor_id,
    area_id: place.area_id,
    date_from: dateFrom,
    date_to: dateTo,
  };
  const key = JSON.stringify(filters);
  useEffect(() => setOffset(0), [key]);
  const list = useAsync(() => manualReports.list(PAGE + 1, offset, filters), [offset, key]);
  const rows = (list.data ?? []).slice(0, PAGE);
  const filtered = Boolean(q || type || place.building_id || dateFrom || dateTo);
  return (
    <section>
      <PageHeader
        title="Manual Reports"
        description="Reports written by this campus's Guards in the mobile app. They are not AI alerts."
        actions={
          <Button variant="secondary" icon={RotateCw} onClick={list.reload} loading={list.loading && Boolean(list.data)}>
            Refresh
          </Button>
        }
      />
      <div className="filters" role="search" aria-label="Find reports">
        <input type="search" aria-label="Search" placeholder="Guard name or ID, or description" value={text} maxLength={200} onChange={(e) => setText(e.target.value)} />
        <select aria-label="Report type" value={type} onChange={(e) => setType(e.target.value)}>
          <option value="">All types</option>
          {REPORT_TYPES.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </select>
        <LocationPicker tree={tree.data ?? []} value={place} onChange={setPlace} idPrefix="report" />
        <label className="small">
          From <input type="date" aria-label="From date" value={dateFrom} max={dateTo || undefined} onChange={(e) => setDateFrom(e.target.value)} />
        </label>
        <label className="small">
          To <input type="date" aria-label="To date" value={dateTo} min={dateFrom || undefined} onChange={(e) => setDateTo(e.target.value)} />
        </label>
        {(filtered || text) && (
          <Button
            variant="ghost"
            onClick={() => {
              setText("");
              setQ("");
              setType("");
              setPlace(NO_LOCATION);
              setDateFrom("");
              setDateTo("");
            }}
          >
            Clear
          </Button>
        )}
      </div>
      {list.error ? (
        <ErrorState error={list.error} onRetry={list.reload} />
      ) : (
        <>
          <DataTable
            caption="Manual reports"
            columns={COLUMNS}
            rows={rows}
            rowKey={(r) => r.id}
            loading={list.loading && !list.data}
            empty={filtered ? "No reports match." : "No manual reports yet."}
          />
          {list.data && (offset > 0 || list.data.length > PAGE) && (
            <Pagination count={rows.length} hasMore={list.data.length > PAGE} limit={PAGE} offset={offset} onChange={setOffset} />
          )}
        </>
      )}
    </section>
  );
}
