// Camera Management (GET/POST/PUT/DELETE /cameras; decisions D-012 and D-029). Field names are the Core API's
// (camera_dto.py). No credentials are ever sent or returned.
import type { LocationPath, LocationSelection } from "../locations";

export type ConnectionType = "RTSP" | "ONVIF";

/** D-029: a camera enters the campus inventory UNASSIGNED and becomes ASSIGNED with a location-based Camera ID. */
export type AssignmentStatus = "UNASSIGNED" | "ASSIGNED";

/** CameraResponse. ``environment`` comes from the linked building or perimeter. */
export interface Camera {
  /** The internal camera ID: permanent, never shown as the Camera ID (D-029). */
  id: string;
  campus_id: string;
  display_name: string;
  /** Canonical AA:BB:CC:DD:EE:FF; null only on cameras registered before D-029. */
  mac_address: string | null;
  assignment_status: AssignmentStatus;
  /** The location-based Camera ID (e.g. SEN-F02-BP-001); null while UNASSIGNED. */
  camera_code: string | null;
  connection_type: ConnectionType;
  stream_url: string | null;
  environment: "INDOOR" | "OUTDOOR" | null;
  location: LocationPath | null;
  created_at: string | null;
  updated_at: string | null;
  /** Admins and Supervisors: the AI features selected for this camera (those visible to them; D-028). */
  ai_modules?: AiModuleKey[] | null;
  /** What it runs: platform AND NOT organization-blocked AND campus AND camera. */
  ai_effective_modules?: AiModuleKey[] | null;
}

export type AiModuleKey = "human_detection" | "person_reid" | "weapon_detection" | "fight_detection" | "face_recognition";

/** CameraRegistrationRequest for POST /cameras: one camera into the campus inventory, UNASSIGNED, no AI (D-029). */
export interface CameraRegistrationBody {
  mac_address: string;
  connection_type: ConnectionType;
  stream_url: string;
  display_name?: string;
}

/** CameraRequest for PUT /cameras/{id}: the details only. The location changes with Assign / Reassign / Unassign. */
export interface CameraBody {
  display_name: string;
  connection_type: ConnectionType;
  stream_url: string | null;
  /** Omitted: unchanged. */
  mac_address?: string;
  /** Module key → selected. Omitted: unchanged. Nothing can be switched on while UNASSIGNED. */
  ai_modules?: Partial<Record<AiModuleKey, boolean>>;
}

/** GET /cameras query: ``q`` matches the display name, the Camera ID, the MAC address (any separator or case) or
 * the stream address; the location filters match cameras at or below that building, floor or area. */
export interface CameraQuery {
  q?: string;
  assignment_status?: "ASSIGNED" | "UNASSIGNED";
  building_id?: string;
  floor_id?: string;
  area_id?: string;
}

/** POST /cameras/generate-id result: a new Camera ID for the selected place. */
export interface GeneratedCameraCode {
  camera_code: string;
  location: LocationSelection;
}

/** POST /cameras/{id}/assign and /reassign. */
export interface CameraAssignmentBody {
  location: LocationSelection;
  camera_code: string;
}

export type AssignmentAction = "ASSIGNED" | "UNASSIGNED" | "REASSIGNED";

/** One entry of GET /cameras/{id}/history (newest first). ``camera_code`` and ``location`` are the new ones for
 * ASSIGNED / REASSIGNED and the archived ones for UNASSIGNED; ``previous_*`` are the replaced ones on REASSIGNED. */
export interface CameraHistoryEntry {
  id: string;
  camera_id: string;
  mac_address: string | null;
  action: AssignmentAction;
  camera_code: string;
  building_id: string | null;
  floor_id: string | null;
  area_id: string | null;
  location: string;
  previous_camera_code: string | null;
  previous_building_id: string | null;
  previous_floor_id: string | null;
  previous_area_id: string | null;
  previous_location: string | null;
  acted_by_name: string | null;
  acted_by_role: string | null;
  acted_at: string | null;
}
