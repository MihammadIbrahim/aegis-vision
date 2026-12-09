import { api } from "../../api/client";
import type { LocationSelection } from "../locations";
import type {
  Camera,
  CameraAssignmentBody,
  CameraBody,
  CameraHistoryEntry,
  CameraQuery,
  CameraRegistrationBody,
  GeneratedCameraCode,
} from "./types";

export const cameras = {
  list: (query: CameraQuery = {}) => api<Camera[]>("/cameras", { query: { ...query } }),
  get: (id: string) => api<Camera>(`/cameras/${id}`),
  /** D-029 step 1: register one camera in the campus inventory (UNASSIGNED). */
  register: (body: CameraRegistrationBody) => api<Camera>("/cameras", { json: body }),
  update: (id: string, body: CameraBody) => api<Camera>(`/cameras/${id}`, { method: "PUT", json: body }),
  remove: (id: string) => api<void>(`/cameras/${id}`, { method: "DELETE" }),
  /** D-029 step 2: the next location-based Camera ID for a place ("Generate ID"). */
  generateId: (location: LocationSelection) => api<GeneratedCameraCode>("/cameras/generate-id", { json: location }),
  assign: (id: string, body: CameraAssignmentBody) => api<Camera>(`/cameras/${id}/assign`, { json: body }),
  reassign: (id: string, body: CameraAssignmentBody) => api<Camera>(`/cameras/${id}/reassign`, { json: body }),
  unassign: (id: string) => api<Camera>(`/cameras/${id}/unassign`, { method: "POST" }),
  history: (id: string) => api<CameraHistoryEntry[]>(`/cameras/${id}/history`),
};
