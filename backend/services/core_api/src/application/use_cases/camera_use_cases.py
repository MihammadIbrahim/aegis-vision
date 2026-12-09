"""Camera Management (requirements Section 13; decisions D-012 and D-029).

Admins and Supervisors list, view, register, edit and remove the cameras of their own campus. Guards cannot.
Another campus's camera answers 404, exactly like a camera that does not exist. Buildings and perimeters themselves
stay Admin-only (Location Management, D-010). Stream addresses are never copied into an audit record.

Camera inventory and location-based Camera IDs (decision D-029):

1. **Register** one camera at a time into the campus inventory: MAC address (normalized to ``AA:BB:CC:DD:EE:FF``,
   unique per campus), RTSP / ONVIF, a stream URL without credentials, an optional display name. It starts
   ``UNASSIGNED``: no location, no Camera ID, no AI module (D-028).
2. **Generate ID** for a target Building / Perimeter → Floor → Area: the next location-based Camera ID of that
   place (``SEN-F02-BP-001``). The number is taken from a counter that only grows, so it is never handed out twice.
3. **Assign** (``UNASSIGNED`` → ``ASSIGNED``) with a generated ID: location, Camera ID and status are set in one
   transaction, the history gains an entry, every AI module stays off (explicit opt-in, D-028).
4. **Unassign** (``ASSIGNED`` → ``UNASSIGNED``): the Camera ID and location are archived in the history and cleared,
   every per-camera AI module is switched off. The UUID and all alerts, recordings, evidence and incidents stay.
5. **Reassign** (``ASSIGNED`` → new location and new ID): like Assign; the replaced ID and location are archived,
   and every AI module is switched off so the new location needs a new opt-in.

A Camera ID is accepted only for the place it was generated for, only once it has been generated, and never if it
was ever used before. Every step is audited (CAMERA_CREATED / _ASSIGNED / _UNASSIGNED / _REASSIGNED with the MAC
address, old / new Camera ID and old / new location; CAMERA_UPDATED; CAMERA_DELETED).
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import UUID, uuid4

from src.application.use_cases.location_use_cases import LocationResolver
from src.domain.entities.ai_configuration import NONE, ModuleSet
from src.domain.entities.camera import (
    AssignmentAction,
    AssignmentRecord,
    AssignmentStatus,
    Camera,
    ConnectionType,
    clean_display_name,
    clean_stream_url,
)
from src.domain.entities.location import LocationSelection, LocationTarget
from src.domain.entities.user import User
from src.domain.exceptions.domain_errors import Conflict, NotFound, ValidationFailed
from src.domain.repositories.i_audit_log_repo import IOrganizationAuditLog
from src.domain.repositories.i_camera_repo import ICameraRepository
from src.domain.repositories.i_location_repo import ILocationRepository
from src.domain.repositories.i_unit_of_work import ITransaction
from src.domain.services.permission_policy import (
    ensure_camera_manager,
    ensure_camera_viewer,
)
from src.domain.value_objects.camera_code import (
    PlaceKey,
    code_prefix,
    format_code,
    parse_code,
)
from src.domain.value_objects.location_path import LocationPath
from src.domain.value_objects.mac_address import mac_search_term, normalize_mac

CAMERA_CREATED = "CAMERA_CREATED"
CAMERA_UPDATED = "CAMERA_UPDATED"
CAMERA_DELETED = "CAMERA_DELETED"
CAMERA_ASSIGNED = "CAMERA_ASSIGNED"
CAMERA_UNASSIGNED = "CAMERA_UNASSIGNED"
CAMERA_REASSIGNED = "CAMERA_REASSIGNED"


def _summary(camera: Camera) -> dict[str, object]:
    """What the audit record keeps about a camera: never the stream address (it may hold credentials)."""
    return {
        "name": camera.display_name,
        "connection_type": camera.connection_type.value,
        "mac_address": camera.mac_address,
        "assignment_status": camera.assignment_status.value,
        "camera_code": camera.camera_code,
        "location": camera.location.label if camera.location is not None else None,
    }


def _missing() -> NotFound:
    # Same answer whether the camera is missing or belongs to another campus,
    # so a known ID reveals nothing.
    return NotFound("Camera not found.")


def _mac_taken() -> Conflict:
    return Conflict("Another camera in this campus already has this MAC address.", code="CAMERA_MAC_TAKEN")


def default_display_name(mac_address: str) -> str:
    """The name of a camera registered without one (display names stay required and unique in the database)."""
    return f"Camera {mac_address}"


@dataclass(frozen=True, slots=True)
class CameraFilter:
    """Search and filters of the camera list.

    ``text`` matches the display name, the location-based Camera ID, the MAC address (colons, dashes or any case:
    ``a4-14-37`` finds ``A4:14:37:2B:9C:01``), the stream address or the internal UUID. ``status`` keeps only
    ASSIGNED or UNASSIGNED cameras (None: all). The location filters keep cameras at or below that place."""

    text: str | None = None
    building_id: UUID | None = None
    floor_id: UUID | None = None
    area_id: UUID | None = None
    status: AssignmentStatus | None = None

    def matches(self, camera: Camera) -> bool:
        if self.status is not None and camera.assignment_status is not self.status:
            return False
        if self.text and self.text.strip():
            needle = self.text.strip().lower()
            haystack = " ".join(
                [
                    camera.display_name,
                    camera.camera_code or "",
                    camera.mac_address or "",
                    camera.stream_url or "",
                    str(camera.id),
                ]
            ).lower()
            mac = mac_search_term(self.text)
            by_mac = mac is not None and camera.mac_address is not None and mac in camera.mac_address
            if needle not in haystack and not by_mac:
                return False
        path = camera.location
        for level, wanted in (("BUILDING", self.building_id), ("FLOOR", self.floor_id), ("AREA", self.area_id)):
            if wanted is not None and (path is None or not path.is_within(level, wanted)):
                return False
        return True


@dataclass(frozen=True, slots=True)
class RegistrationDetails:
    """Step 1 of D-029: a camera for the campus inventory."""

    mac_address: str
    connection_type: ConnectionType
    stream_url: str
    display_name: str | None = None


@dataclass(frozen=True, slots=True)
class CameraDetails:
    """Edit Camera: the details only. The location changes with Assign / Reassign / Unassign (D-029)."""

    display_name: str
    connection_type: ConnectionType
    stream_url: str | None = None
    mac_address: str | None = None  # None: unchanged
    ai_modules: Mapping[str, bool] | None = None  # module key → selected; None: unchanged


@dataclass(frozen=True, slots=True)
class GeneratedCode:
    camera_code: str
    location: LocationSelection


class ICameraAiLink(Protocol):
    """The camera's AI switches (implemented by the AI Configuration use cases)."""

    async def resolve_for_camera(
        self, actor: User, requested: Mapping[str, bool] | None, camera_id: UUID | None
    ) -> ModuleSet | None: ...

    async def save_for_camera(
        self, actor: User, camera_id: UUID, camera_name: str, modules: ModuleSet, created: bool
    ) -> None: ...

    async def camera_modules(self, actor: User) -> dict[UUID, tuple[list[str], list[str]]]: ...

    async def switch_off_camera(self, actor: User, camera_id: UUID, camera_name: str) -> list[str]: ...


def _not_assigned_ai() -> Conflict:
    return Conflict(
        "An unassigned camera runs no AI feature. Assign it to a location first.", code="CAMERA_NOT_ASSIGNED"
    )


class ListCameras:
    def __init__(self, cameras: ICameraRepository) -> None:
        self._cameras = cameras

    async def execute(self, actor: User, where: CameraFilter | None = None) -> list[Camera]:
        ensure_camera_viewer(actor)
        cameras = await self._cameras.list_cameras(actor.organization_id, actor.campus_id)
        return [c for c in cameras if where is None or where.matches(c)]


class GetCamera:
    def __init__(self, cameras: ICameraRepository) -> None:
        self._cameras = cameras

    async def execute(self, actor: User, camera_id: UUID) -> Camera:
        ensure_camera_viewer(actor)
        camera = await self._cameras.get_camera(camera_id, actor.organization_id, actor.campus_id)
        if camera is None:
            raise _missing()
        return camera


class _Writer:
    def __init__(
        self,
        cameras: ICameraRepository,
        locations: ILocationRepository,
        transaction: ITransaction,
        audit: IOrganizationAuditLog | None = None,
        ai: ICameraAiLink | None = None,
    ) -> None:
        self._cameras = cameras
        self._locations = LocationResolver(locations, transaction)
        self._transaction = transaction
        self._audit = audit
        self._ai = ai
        # (selected, effective) AI module keys after the write, read before the commit (D-028).
        self.ai_state: tuple[list[str], list[str]] | None = None

    async def _record(self, actor: User, action: str, camera_id: UUID, details: dict[str, object]) -> None:
        if self._audit is not None:
            await self._audit.record(actor, action, "CAMERA", camera_id, details)

    async def _save_ai(self, actor: User, camera: Camera, modules: ModuleSet | None, created: bool) -> None:
        if self._ai is None:
            return
        if modules is not None:
            await self._ai.save_for_camera(actor, camera.id, camera.display_name, modules, created)
        self.ai_state = (await self._ai.camera_modules(actor)).get(camera.id)

    async def _read_back(self, actor: User, camera_id: UUID) -> Camera:
        camera = await self._cameras.get_camera(camera_id, actor.organization_id, actor.campus_id)
        if camera is None:
            raise _missing()
        return camera


class CreateCamera(_Writer):
    """Step 1 of D-029: registers one camera in the campus inventory as UNASSIGNED, with every AI module off."""

    async def execute(self, actor: User, details: RegistrationDetails) -> Camera:
        ensure_camera_manager(actor)
        mac = normalize_mac(details.mac_address)
        # Checked first: without a display name the default name would collide too, and the MAC is what matters.
        if await self._cameras.mac_in_use(actor.organization_id, actor.campus_id, mac):
            raise _mac_taken()
        url = clean_stream_url(details.connection_type, details.stream_url)
        if url is None:
            raise ValidationFailed("Enter the camera's stream URL.", code="STREAM_URL_REQUIRED")
        name = details.display_name
        camera = Camera(
            id=uuid4(),
            organization_id=actor.organization_id,
            campus_id=actor.campus_id,
            display_name=clean_display_name(name) if name is not None and name.strip() else default_display_name(mac),
            connection_type=details.connection_type,
            stream_url=url,
            mac_address=mac,
        )
        await self._cameras.add_camera(camera)
        created = await self._read_back(actor, camera.id)
        await self._record(actor, CAMERA_CREATED, created.id, _summary(created))
        await self._save_ai(actor, created, NONE, created=True)
        await self._transaction.commit()
        return created


class UpdateCamera(_Writer):
    """Replaces the camera's details (and the AI features it names). The location, Camera ID and status change
    only with Assign / Reassign / Unassign; an UNASSIGNED camera cannot have an AI feature switched on."""

    async def execute(self, actor: User, camera_id: UUID, details: CameraDetails) -> Camera:
        ensure_camera_manager(actor)
        current = await self._read_back(actor, camera_id)
        camera = replace(
            current,
            display_name=clean_display_name(details.display_name),
            connection_type=details.connection_type,
            stream_url=clean_stream_url(details.connection_type, details.stream_url),
            mac_address=current.mac_address if details.mac_address is None else normalize_mac(details.mac_address),
        )
        if camera.mac_address is not None and camera.mac_address != current.mac_address:
            if await self._cameras.mac_in_use(actor.organization_id, actor.campus_id, camera.mac_address, camera_id):
                raise _mac_taken()
        modules = None if self._ai is None else await self._ai.resolve_for_camera(actor, details.ai_modules, camera_id)
        if modules is not None and modules.enabled() and not current.assigned:
            raise _not_assigned_ai()
        await self._cameras.update_camera(camera)
        updated = await self._read_back(actor, camera_id)
        before, after = _summary(current), _summary(updated)
        changed = sorted(k for k in after if before[k] != after[k])
        if current.stream_url != updated.stream_url:
            changed.append("stream_address")
        await self._record(actor, CAMERA_UPDATED, camera_id, {**after, "changed": changed, "previous": before})
        await self._save_ai(actor, updated, modules, created=False)
        await self._transaction.commit()
        return updated


class GenerateCameraCode(_Writer):
    """Step 2 of D-029 ("Generate ID"): the next location-based Camera ID for a target place. Each call takes a
    new number from the place's counter, so two people generating at once get different IDs."""

    async def execute(self, actor: User, selection: LocationSelection) -> GeneratedCode:
        ensure_camera_manager(actor)
        _, place = await self._locations.describe(selection)
        prefix, sequence = await self._cameras.next_sequence(
            actor.organization_id, actor.campus_id, _place_key(selection), code_prefix(place)
        )
        await self._transaction.commit()
        return GeneratedCode(format_code(prefix, sequence), selection)


def _place_key(selection: LocationSelection) -> PlaceKey:
    return PlaceKey(selection.building_id, selection.floor_id, selection.area_id)


def _history_place(path: LocationPath) -> tuple[UUID, UUID | None, UUID | None, str]:
    return path.building_id, path.floor_id, path.area_id, path.label


class _Lifecycle(_Writer):
    """Shared by Assign, Unassign and Reassign: one camera, locked for the whole change."""

    async def _locked(self, actor: User, camera_id: UUID) -> Camera:
        ensure_camera_manager(actor)
        if not await self._cameras.lock_camera(camera_id, actor.organization_id, actor.campus_id):
            raise _missing()
        return await self._read_back(actor, camera_id)

    async def _checked_code(
        self, actor: User, selection: LocationSelection, raw_code: str
    ) -> tuple[LocationTarget, str]:
        """The target and the Camera ID, if this ID was generated for this place and was never used."""
        prefix, sequence = parse_code(raw_code)
        code = format_code(prefix, sequence)
        target, _ = await self._locations.describe(selection)
        counter = await self._cameras.place_sequence(actor.organization_id, actor.campus_id, _place_key(selection))
        if counter is None or prefix != counter[0]:
            raise Conflict(
                "This Camera ID was generated for another location. Generate an ID for the selected location.",
                code="CAMERA_CODE_LOCATION_MISMATCH",
            )
        if code != raw_code.strip().upper() or sequence > counter[1]:
            raise Conflict(
                "This Camera ID has not been generated. Use Generate ID first.", code="CAMERA_CODE_NOT_GENERATED"
            )
        if await self._cameras.code_ever_used(actor.organization_id, actor.campus_id, code):
            raise Conflict(
                "This Camera ID is already in use or was used before. Generate a new ID.",
                code="CAMERA_CODE_ALREADY_USED",
            )
        return target, code

    async def _ai_off(self, actor: User, camera: Camera) -> list[str]:
        """Switches every per-camera AI module off (hidden ones too); returns the ones that were on."""
        if self._ai is None:
            return []
        switched_off = await self._ai.switch_off_camera(actor, camera.id, camera.display_name)
        self.ai_state = (await self._ai.camera_modules(actor)).get(camera.id)
        return switched_off

    async def _history(
        self,
        actor: User,
        camera: Camera,
        action: AssignmentAction,
        code: str,
        path: LocationPath,
        previous: Camera | None = None,
    ) -> None:
        building, floor, area, label = _history_place(path)
        old = None if previous is None or previous.location is None else _history_place(previous.location)
        await self._cameras.add_history(
            actor.organization_id,
            actor.campus_id,
            AssignmentRecord(
                id=uuid4(),
                camera_id=camera.id,
                mac_address=camera.mac_address,
                action=action,
                camera_code=code,
                building_id=building,
                floor_id=floor,
                area_id=area,
                location_label=label,
                previous_camera_code=None if previous is None else previous.camera_code,
                previous_building_id=None if old is None else old[0],
                previous_floor_id=None if old is None else old[1],
                previous_area_id=None if old is None else old[2],
                previous_location_label=None if old is None else old[3],
                acted_by=actor.id,
                acted_by_name=actor.full_name,
                acted_by_role=actor.role.value,
            ),
        )


class AssignCamera(_Lifecycle):
    """Step 3 of D-029: UNASSIGNED → ASSIGNED with a generated Camera ID; every AI module stays off."""

    async def execute(self, actor: User, camera_id: UUID, selection: LocationSelection, camera_code: str) -> Camera:
        current = await self._locked(actor, camera_id)
        if current.assigned:
            raise Conflict("This camera is already assigned. Use Reassign to move it.", code="CAMERA_ALREADY_ASSIGNED")
        target, code = await self._checked_code(actor, selection, camera_code)
        await self._cameras.set_assignment(camera_id, actor.organization_id, actor.campus_id, target, code)
        assigned = await self._read_back(actor, camera_id)
        assert assigned.location is not None
        await self._history(actor, assigned, AssignmentAction.ASSIGNED, code, assigned.location)
        await self._ai_off(actor, assigned)
        await self._record(
            actor,
            CAMERA_ASSIGNED,
            camera_id,
            {
                "name": assigned.display_name,
                "mac_address": assigned.mac_address,
                "camera_code": code,
                "location": assigned.location.label,
                "ai_modules": [],
            },
        )
        await self._transaction.commit()
        return assigned


class UnassignCamera(_Lifecycle):
    """Step 5 of D-029: ASSIGNED → UNASSIGNED. Archives the Camera ID and location, clears them and switches every
    per-camera AI module off. The UUID and everything linked to it stay."""

    async def execute(self, actor: User, camera_id: UUID) -> Camera:
        current = await self._locked(actor, camera_id)
        if not current.assigned or current.location is None or current.camera_code is None:
            raise Conflict("This camera is not assigned to a location.", code="CAMERA_NOT_ASSIGNED")
        await self._history(actor, current, AssignmentAction.UNASSIGNED, current.camera_code, current.location)
        await self._cameras.set_assignment(camera_id, actor.organization_id, actor.campus_id, None, None)
        unassigned = await self._read_back(actor, camera_id)
        switched_off = await self._ai_off(actor, unassigned)
        await self._record(
            actor,
            CAMERA_UNASSIGNED,
            camera_id,
            {
                "name": unassigned.display_name,
                "mac_address": unassigned.mac_address,
                "previous_camera_code": current.camera_code,
                "previous_location": current.location.label,
                "ai_modules_switched_off": switched_off,
            },
        )
        await self._transaction.commit()
        return unassigned


class ReassignCamera(_Lifecycle):
    """Step 6 of D-029: ASSIGNED → a new location with a new generated Camera ID. Archives the replaced ID and
    location; every AI module is switched off, so the new location needs an explicit opt-in (D-028)."""

    async def execute(self, actor: User, camera_id: UUID, selection: LocationSelection, camera_code: str) -> Camera:
        current = await self._locked(actor, camera_id)
        if not current.assigned or current.location is None or current.camera_code is None:
            raise Conflict("This camera is not assigned to a location. Use Assign instead.", code="CAMERA_NOT_ASSIGNED")
        target, code = await self._checked_code(actor, selection, camera_code)
        await self._cameras.set_assignment(camera_id, actor.organization_id, actor.campus_id, target, code)
        moved = await self._read_back(actor, camera_id)
        assert moved.location is not None
        await self._history(actor, moved, AssignmentAction.REASSIGNED, code, moved.location, previous=current)
        switched_off = await self._ai_off(actor, moved)
        await self._record(
            actor,
            CAMERA_REASSIGNED,
            camera_id,
            {
                "name": moved.display_name,
                "mac_address": moved.mac_address,
                "previous_camera_code": current.camera_code,
                "previous_location": current.location.label,
                "camera_code": code,
                "location": moved.location.label,
                "ai_modules_switched_off": switched_off,
            },
        )
        await self._transaction.commit()
        return moved


class CameraHistory:
    """The Camera Assignment / ID History of one camera (Admins and Supervisors, own campus). It stays readable
    after the camera record is removed; an unknown camera without history answers 404."""

    def __init__(self, cameras: ICameraRepository) -> None:
        self._cameras = cameras

    async def execute(self, actor: User, camera_id: UUID) -> list[AssignmentRecord]:
        ensure_camera_viewer(actor)
        records = await self._cameras.history(camera_id, actor.organization_id, actor.campus_id)
        if not records and await self._cameras.get_camera(camera_id, actor.organization_id, actor.campus_id) is None:
            raise _missing()
        return records


class DeleteCamera:
    """Removes the camera record. A camera with alert history cannot be removed (409
    CAMERA_HAS_ALERTS, D-013); recordings and evidence must do the same once they exist (D-012)."""

    def __init__(
        self, cameras: ICameraRepository, transaction: ITransaction, audit: IOrganizationAuditLog | None = None
    ) -> None:
        self._cameras = cameras
        self._transaction = transaction
        self._audit = audit

    async def execute(self, actor: User, camera_id: UUID) -> None:
        ensure_camera_manager(actor)
        current = await self._cameras.get_camera(camera_id, actor.organization_id, actor.campus_id)
        if current is None or not await self._cameras.delete_camera(camera_id, actor.organization_id, actor.campus_id):
            raise _missing()
        if self._audit is not None:
            await self._audit.record(actor, CAMERA_DELETED, "CAMERA", camera_id, _summary(current))
        await self._transaction.commit()
