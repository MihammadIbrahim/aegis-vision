import { api, apiBlob } from "../../api/client";
import type { ManualReport } from "./types";

/** Optional filters of GET /manual-reports (dates: whole days in the organization's time zone, date_to included). */
export interface ReportQuery {
  q?: string;
  report_type?: string;
  building_id?: string;
  floor_id?: string;
  area_id?: string;
  date_from?: string;
  date_to?: string;
}

/** The report types the Guard app offers (mobile ReportScreen.tsx). */
export const REPORT_TYPES = ["Suspicious Person", "Property Damage", "Trespassing", "Lost Item", "General Hazard"];

export const manualReports = {
  list: (limit: number, offset: number, filters: ReportQuery = {}) =>
    api<ManualReport[]>("/manual-reports", {
      query: Object.fromEntries(Object.entries({ limit, offset, ...filters }).filter(([, v]) => v !== "" && v !== undefined)),
    }),
  get: (id: string) => api<ManualReport>(`/manual-reports/${id}`),
  photo: (id: string) => apiBlob(`/manual-reports/${id}/photo`),
  review: (id: string, note: string | null) => api<ManualReport>(`/manual-reports/${id}/review`, { json: { note } }),
};
