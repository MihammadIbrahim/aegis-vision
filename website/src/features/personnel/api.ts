import { api, apiBlob, ApiError, type RequestOptions } from "../../api/client";
import { clearUnlock, unlockHeaders } from "./unlock";
import type {
  AuditEntry,
  Category,
  CustomField,
  Directory,
  FieldDefinition,
  MemberSummary,
  PersonnelDetail,
  PersonnelWrite,
  UnlockGrant,
} from "./types";

export interface DirectoryQuery {
  q?: string;
  category_id?: string;
  status?: string;
  department?: string;
  designation?: string;
  area_id?: string;
  limit?: number;
  offset?: number;
}

export interface PersonnelBody {
  full_name: string;
  category_id: string;
  external_id?: string | null;
  email?: string | null;
  phone?: string | null;
  department?: string | null;
  designation?: string | null;
  joining_date?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  address?: string | null;
  emergency_contact_name?: string | null;
  emergency_contact_phone?: string | null;
  emergency_contact_relation?: string | null;
  notes?: string | null;
  custom_attributes?: Record<string, string | number | boolean | null>;
  location?: { building_id: string; floor_id?: string | null; area_id?: string | null } | null;
}

/** A Personnel / import request with the page unlock (D-030); a PERSONNEL_LOCKED answer locks the page again. */
export async function unlocked<T>(call: (options: RequestOptions) => Promise<T>, options: RequestOptions = {}): Promise<T> {
  try {
    return await call({ ...options, headers: { ...options.headers, ...unlockHeaders() } });
  } catch (error) {
    if (error instanceof ApiError && error.code === "PERSONNEL_LOCKED") clearUnlock();
    throw error;
  }
}

const get = <T,>(path: string, options: RequestOptions = {}) => unlocked((o) => api<T>(path, o), options);

export const personnel = {
  /** The Admin's current password → the short-lived page unlock. */
  unlock: (current_password: string) => api<UnlockGrant>("/personnel/unlock", { json: { current_password } }),
  /** Total members, last used and next Member ID (no unlock needed). */
  summary: () => api<MemberSummary>("/personnel/summary"),
  fields: () => get<FieldDefinition[]>("/personnel/fields"),
  categories: () => get<Category[]>("/personnel/categories"),
  addCategory: (body: Partial<Category> & { code: string; label: string }) =>
    get<Category>("/personnel/categories", { json: body }),
  updateCategory: (id: string, body: Partial<Category>) =>
    get<Category>(`/personnel/categories/${id}`, { method: "PUT", json: body }),
  customFields: () => get<CustomField[]>("/personnel/custom-fields"),
  addCustomField: (body: Partial<CustomField> & { key: string; label: string; field_type: string }) =>
    get<CustomField>("/personnel/custom-fields", { json: body }),
  updateCustomField: (id: string, body: Partial<CustomField>) =>
    get<CustomField>(`/personnel/custom-fields/${id}`, { method: "PUT", json: body }),
  directory: (query: DirectoryQuery) => get<Directory>("/personnel", { query: { ...query } }),
  details: (id: string) => get<PersonnelDetail>(`/personnel/${id}`),
  create: (body: PersonnelBody) => get<PersonnelWrite>("/personnel", { json: body }),
  update: (id: string, body: PersonnelBody) => get<PersonnelWrite>(`/personnel/${id}`, { method: "PUT", json: body }),
  /** Removes a member: every later Member ID (and Picture ID) moves down by one. Returns the new counter. */
  remove: (id: string) => get<MemberSummary>(`/personnel/${id}`, { method: "DELETE" }),
  deactivate: (id: string, reason: string | null) =>
    get<PersonnelDetail>(`/personnel/${id}/deactivate`, { json: { reason } }),
  reactivate: (id: string) => get<PersonnelDetail>(`/personnel/${id}/reactivate`, { method: "POST" }),
  history: (id: string) => get<AuditEntry[]>(`/personnel/${id}/history`),
  photo: (id: string) => unlocked((o) => apiBlob(`/personnel/${id}/photo`, o)),
  uploadPhoto: (id: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return get<PersonnelDetail>(`/personnel/${id}/photo`, { method: "PUT", form });
  },
  removePhoto: (id: string) => get<void>(`/personnel/${id}/photo`, { method: "DELETE" }),
};
