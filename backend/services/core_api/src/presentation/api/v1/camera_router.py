"""Camera Management for the signed-in Admin or Supervisor's own campus (decisions D-012 and D-029).

GET    /cameras                     list; optional ?q= (display name, Camera ID, MAC address in any separator / case,
                                    stream address), ?assignment_status=ALL|ASSIGNED|UNASSIGNED and
                                    ?building_id= / ?floor_id= / ?area_id= (at or below that location)
GET    /cameras/{id}                details
POST   /cameras                     register a camera in the campus inventory (UNASSIGNED, no AI module)
PUT    /cameras/{id}                replace its details (and the AI features it names)
DELETE /cameras/{id}                remove it
POST   /cameras/generate-id         "Generate ID": the next location-based Camera ID for a building / floor / area
POST   /cameras/{id}/assign         UNASSIGNED → ASSIGNED with a generated Camera ID
POST   /cameras/{id}/unassign       ASSIGNED → UNASSIGNED (Camera ID and location archived, AI switched off)
POST   /cameras/{id}/reassign       ASSIGNED → a new location with a new generated Camera ID
GET    /cameras/{id}/history        the Camera Assignment / ID History

Guards and the Super Admin are refused (403).
"""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query, status

from src.application.dtos.camera_dto import (
    CameraAssignmentRequest,
    CameraHistoryEntryResponse,
    CameraRegistrationRequest,
    CameraRequest,
    CameraResponse,
    GeneratedCodeResponse,
)
from src.application.dtos.location_dto import LocationSelectionRequest
from src.application.use_cases.ai_config_use_cases import AiConfiguration
from src.application.use_cases.camera_use_cases import (
    AssignCamera,
    CameraFilter,
    CameraHistory,
    CreateCamera,
    DeleteCamera,
    GenerateCameraCode,
    GetCamera,
    ListCameras,
    ReassignCamera,
    UnassignCamera,
    UpdateCamera,
)
from src.domain.entities.camera import AssignmentStatus
from src.domain.entities.user import User
from src.infrastructure.database.repositories.ai_config_repository import SqlAiConfigRepository
from src.infrastructure.database.repositories.audit_log_repository import SqlOrganizationAuditLog
from src.infrastructure.database.repositories.camera_repository import (
    SqlCameraRepository,
)
from src.infrastructure.database.repositories.location_repository import (
    SqlLocationRepository,
)
from src.infrastructure.database.unit_of_work import SqlTransaction
from src.presentation.dependencies import ActorDep, CameraManagerDep, SessionDep

router = APIRouter(prefix="/cameras", tags=["Cameras"])


def _ai(actor: User, session: SessionDep) -> AiConfiguration:
    return AiConfiguration(SqlAiConfigRepository(session), SqlOrganizationAuditLog(session), SqlTransaction(session))


@router.get("", response_model=list[CameraResponse])
async def list_cameras(
    actor: ActorDep,
    session: SessionDep,
    q: str | None = Query(default=None, max_length=200),
    assignment_status: Literal["ALL", "ASSIGNED", "UNASSIGNED"] = "ALL",
    building_id: UUID | None = None,
    floor_id: UUID | None = None,
    area_id: UUID | None = None,
) -> list[CameraResponse]:
    wanted = None if assignment_status == "ALL" else AssignmentStatus(assignment_status)
    where = CameraFilter(q, building_id, floor_id, area_id, wanted)
    cameras = await ListCameras(SqlCameraRepository(session)).execute(actor, where)
    ai = await _ai(actor, session).camera_modules(actor)
    return [CameraResponse.from_entity(camera, ai.get(camera.id)) for camera in cameras]


def _writer_deps(actor, session):  # type: ignore[no-untyped-def]
    return (
        SqlCameraRepository(session),
        SqlLocationRepository(session, actor.organization_id, actor.campus_id),
        SqlTransaction(session),
        SqlOrganizationAuditLog(session),
        _ai(actor, session),
    )


@router.post("/generate-id", response_model=GeneratedCodeResponse)
async def generate_camera_code(
    body: LocationSelectionRequest, actor: CameraManagerDep, session: SessionDep
) -> GeneratedCodeResponse:
    generated = await GenerateCameraCode(*_writer_deps(actor, session)).execute(actor, body.to_selection())
    return GeneratedCodeResponse.of(generated)


@router.get("/{camera_id}", response_model=CameraResponse)
async def get_camera(camera_id: UUID, actor: ActorDep, session: SessionDep) -> CameraResponse:
    camera = await GetCamera(SqlCameraRepository(session)).execute(actor, camera_id)
    return CameraResponse.from_entity(camera, (await _ai(actor, session).camera_modules(actor)).get(camera.id))


@router.post("", status_code=status.HTTP_201_CREATED, response_model=CameraResponse)
async def register_camera(
    body: CameraRegistrationRequest, actor: CameraManagerDep, session: SessionDep
) -> CameraResponse:
    writer = CreateCamera(*_writer_deps(actor, session))
    camera = await writer.execute(actor, body.to_details())
    return CameraResponse.from_entity(camera, writer.ai_state)


@router.put("/{camera_id}", response_model=CameraResponse)
async def edit_camera(
    camera_id: UUID, body: CameraRequest, actor: CameraManagerDep, session: SessionDep
) -> CameraResponse:
    writer = UpdateCamera(*_writer_deps(actor, session))
    camera = await writer.execute(actor, camera_id, body.to_details())
    return CameraResponse.from_entity(camera, writer.ai_state)


@router.delete("/{camera_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_camera(camera_id: UUID, actor: CameraManagerDep, session: SessionDep) -> None:
    await DeleteCamera(SqlCameraRepository(session), SqlTransaction(session), SqlOrganizationAuditLog(session)).execute(
        actor, camera_id
    )


@router.post("/{camera_id}/assign", response_model=CameraResponse)
async def assign_camera(
    camera_id: UUID, body: CameraAssignmentRequest, actor: CameraManagerDep, session: SessionDep
) -> CameraResponse:
    writer = AssignCamera(*_writer_deps(actor, session))
    camera = await writer.execute(actor, camera_id, body.location.to_selection(), body.camera_code)
    return CameraResponse.from_entity(camera, writer.ai_state)


@router.post("/{camera_id}/unassign", response_model=CameraResponse)
async def unassign_camera(camera_id: UUID, actor: CameraManagerDep, session: SessionDep) -> CameraResponse:
    writer = UnassignCamera(*_writer_deps(actor, session))
    camera = await writer.execute(actor, camera_id)
    return CameraResponse.from_entity(camera, writer.ai_state)


@router.post("/{camera_id}/reassign", response_model=CameraResponse)
async def reassign_camera(
    camera_id: UUID, body: CameraAssignmentRequest, actor: CameraManagerDep, session: SessionDep
) -> CameraResponse:
    writer = ReassignCamera(*_writer_deps(actor, session))
    camera = await writer.execute(actor, camera_id, body.location.to_selection(), body.camera_code)
    return CameraResponse.from_entity(camera, writer.ai_state)


@router.get("/{camera_id}/history", response_model=list[CameraHistoryEntryResponse])
async def camera_history(camera_id: UUID, actor: ActorDep, session: SessionDep) -> list[CameraHistoryEntryResponse]:
    records = await CameraHistory(SqlCameraRepository(session)).execute(actor, camera_id)
    return [CameraHistoryEntryResponse.of(r) for r in records]
