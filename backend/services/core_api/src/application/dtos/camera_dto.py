"""Camera bodies (decisions D-012 and D-029). No credentials are ever accepted or returned."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.application.dtos.location_dto import (
    LocationPathResponse,
    LocationSelectionRequest,
)
from src.application.use_cases.camera_use_cases import CameraDetails, GeneratedCode, RegistrationDetails
from src.domain.entities.ai_configuration import AiModule
from src.domain.entities.camera import AssignmentAction, AssignmentRecord, AssignmentStatus, Camera, ConnectionType

_MAC_HELP = "AA:BB:CC:DD:EE:FF; colons or dashes and any case are accepted and normalized"


class CameraRegistrationRequest(BaseModel):
    """Register one camera in the campus inventory (D-029 step 1). It starts UNASSIGNED: no location, no Camera ID
    and no AI module (D-028)."""

    model_config = ConfigDict(extra="forbid")

    mac_address: str = Field(max_length=40, description=_MAC_HELP)
    connection_type: ConnectionType = Field(description="RTSP or ONVIF")
    stream_url: str = Field(
        max_length=2048, description="rtsp(s):// for RTSP, http(s):// for ONVIF; no user name or password"
    )
    display_name: str | None = Field(
        default=None, max_length=200, description='Optional; "Camera <MAC address>" when left out'
    )

    def to_details(self) -> RegistrationDetails:
        return RegistrationDetails(self.mac_address, self.connection_type, self.stream_url, self.display_name)


class CameraRequest(BaseModel):
    """Edit a camera's details. The location, Camera ID and status change only with Assign, Reassign and
    Unassign (D-029)."""

    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(max_length=200)
    connection_type: ConnectionType = Field(description="RTSP or ONVIF")
    stream_url: str | None = Field(
        default=None,
        max_length=2048,
        description="rtsp(s):// for RTSP, http(s):// for ONVIF; no user name or password",
    )
    mac_address: str | None = Field(default=None, max_length=40, description=f"Omitted: unchanged. {_MAC_HELP}")
    ai_modules: dict[AiModule, bool] | None = Field(
        default=None,
        max_length=5,
        description="AI features for this camera (module key → selected). Omitted: unchanged; keys left out keep "
        "their value. Nothing can be switched on while the camera is UNASSIGNED (D-029)",
    )

    def to_details(self) -> CameraDetails:
        modules = None if self.ai_modules is None else {k.value: v for k, v in self.ai_modules.items()}
        return CameraDetails(self.display_name, self.connection_type, self.stream_url, self.mac_address, modules)


class GeneratedCodeResponse(BaseModel):
    """The result of "Generate ID": a new location-based Camera ID for the selected place, ready to copy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    camera_code: str
    location: LocationSelectionRequest

    @classmethod
    def of(cls, generated: GeneratedCode) -> "GeneratedCodeResponse":
        selection = generated.location
        return cls(
            camera_code=generated.camera_code,
            location=LocationSelectionRequest(
                building_id=selection.building_id, floor_id=selection.floor_id, area_id=selection.area_id
            ),
        )


class CameraAssignmentRequest(BaseModel):
    """Assign or Reassign: the target place and the Camera ID generated for it."""

    model_config = ConfigDict(extra="forbid")

    location: LocationSelectionRequest
    camera_code: str = Field(min_length=1, max_length=40, description="From Generate ID for this location")


class CameraResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID = Field(description="The internal camera ID: permanent, never changes (D-029)")
    campus_id: UUID
    display_name: str
    mac_address: str | None = Field(description="Canonical AA:BB:CC:DD:EE:FF; null only on cameras from before D-029")
    assignment_status: AssignmentStatus
    camera_code: str | None = Field(description="The location-based Camera ID; null while UNASSIGNED")
    connection_type: ConnectionType
    stream_url: str | None
    environment: Literal["INDOOR", "OUTDOOR"] | None = Field(description="From the linked building or perimeter")
    location: LocationPathResponse | None
    created_at: datetime | None
    updated_at: datetime | None
    ai_modules: list[AiModule] | None = Field(
        default=None, description="Admins and Supervisors: the AI features selected for this camera (visible to them)"
    )
    ai_effective_modules: list[AiModule] | None = Field(
        default=None, description="What it runs: platform AND NOT organization-blocked AND campus AND camera"
    )

    @classmethod
    def from_entity(cls, camera: Camera, ai: tuple[list[str], list[str]] | None = None) -> "CameraResponse":
        environment: Literal["INDOOR", "OUTDOOR"] | None = (
            None if camera.environment is None else "OUTDOOR" if camera.environment == "OUTDOOR" else "INDOOR"
        )
        return cls(
            id=camera.id,
            campus_id=camera.campus_id,
            display_name=camera.display_name,
            mac_address=camera.mac_address,
            assignment_status=camera.assignment_status,
            camera_code=camera.camera_code,
            connection_type=camera.connection_type,
            stream_url=camera.stream_url,
            environment=environment,
            location=None if camera.location is None else LocationPathResponse.of(camera.location),
            created_at=camera.created_at,
            updated_at=camera.updated_at,
            ai_modules=None if ai is None else [AiModule(m) for m in ai[0]],
            ai_effective_modules=None if ai is None else [AiModule(m) for m in ai[1]],
        )


class CameraHistoryEntryResponse(BaseModel):
    """One entry of the Camera Assignment / ID History. ``camera_code`` and the location are the new ones for
    ASSIGNED / REASSIGNED and the archived ones for UNASSIGNED; ``previous_*`` are the replaced ones on REASSIGNED."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    camera_id: UUID
    mac_address: str | None
    action: AssignmentAction
    camera_code: str
    building_id: UUID | None
    floor_id: UUID | None
    area_id: UUID | None
    location: str = Field(description="Building › Floor › Area as it was named then")
    previous_camera_code: str | None
    previous_building_id: UUID | None
    previous_floor_id: UUID | None
    previous_area_id: UUID | None
    previous_location: str | None
    acted_by_name: str | None
    acted_by_role: str | None
    acted_at: datetime | None

    @classmethod
    def of(cls, r: AssignmentRecord) -> "CameraHistoryEntryResponse":
        return cls(
            id=r.id,
            camera_id=r.camera_id,
            mac_address=r.mac_address,
            action=r.action,
            camera_code=r.camera_code,
            building_id=r.building_id,
            floor_id=r.floor_id,
            area_id=r.area_id,
            location=r.location_label,
            previous_camera_code=r.previous_camera_code,
            previous_building_id=r.previous_building_id,
            previous_floor_id=r.previous_floor_id,
            previous_area_id=r.previous_area_id,
            previous_location=r.previous_location_label,
            acted_by_name=r.acted_by_name,
            acted_by_role=r.acted_by_role,
            acted_at=r.acted_at,
        )
