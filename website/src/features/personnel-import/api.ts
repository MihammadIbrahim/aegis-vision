import { api, download, type RequestOptions } from "../../api/client";
import { unlocked } from "../personnel";
import type { ImportBatch, ImportDetail, ImportIssue, PreviewRow } from "./types";

// Every import route needs the Personnel page unlock (decision D-030).
const call = <T,>(path: string, options: RequestOptions = {}) => unlocked((o) => api<T>(path, o), options);

export const imports = {
  /** The information sheet and, for a 2-file import (D-030), the members' pictures: one .zip or the image files,
   * each named after its Member ID (12.jpg). */
  upload: (file: File, sheetName: string, headerRow: number, pictures: File[] = []) => {
    const form = new FormData();
    form.append("file", file);
    if (sheetName) form.append("sheet_name", sheetName);
    form.append("header_row", String(headerRow));
    for (const picture of pictures) form.append("pictures", picture);
    return call<ImportDetail>("/personnel-imports", { form });
  },
  template: () => unlocked((o) => download("/personnel-imports/template.xlsx", "personnel-import-template.xlsx", o)),
  annotated: (id: string, filename: string) =>
    unlocked((o) => download(`/personnel-imports/${id}/annotated-workbook`, filename, o)),
  history: (limit = 50, offset = 0) => call<ImportBatch[]>("/personnel-imports", { query: { limit, offset } }),
  get: (id: string) => call<ImportDetail>(`/personnel-imports/${id}`),
  map: (id: string, columns: { index: number; target: string }[], saveProfileAs: string | null) =>
    call<ImportDetail>(`/personnel-imports/${id}/mapping`, {
      method: "PUT",
      json: { columns, save_profile_as: saveProfileAs },
    }),
  issues: (id: string, query: RequestOptions["query"] = {}) =>
    call<ImportIssue[]>(`/personnel-imports/${id}/issues`, { query }),
  preview: (id: string, limit = 50, offset = 0) =>
    call<PreviewRow[]>(`/personnel-imports/${id}/preview`, { query: { limit, offset } }),
  confirm: (id: string, acknowledgeWarnings: boolean) =>
    call<ImportDetail>(`/personnel-imports/${id}/confirm`, { json: { acknowledge_warnings: acknowledgeWarnings } }),
  rollback: (id: string, reason: string | null) =>
    call<ImportDetail>(`/personnel-imports/${id}/rollback`, { json: { reason } }),
  discard: (id: string) => call<void>(`/personnel-imports/${id}`, { method: "DELETE" }),
  /** Saved column mappings: applied automatically to later uploads with the same headers. */
  profiles: () => call<MappingProfile[]>("/personnel-imports/mapping-profiles"),
  deleteProfile: (id: string) => call<void>(`/personnel-imports/mapping-profiles/${id}`, { method: "DELETE" }),
};

export interface MappingProfile {
  id: string;
  name: string;
  /** Spreadsheet header → directory field (or IGNORE). */
  mapping: Record<string, string>;
}
