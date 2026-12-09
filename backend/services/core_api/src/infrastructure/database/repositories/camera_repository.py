"""Cameras of one campus (migrations 0001, 0013, 0014 and 0034), their Camera ID counters and their assignment
history (decision D-029).

Queries filter by organization and campus explicitly; Row-Level Security enforces the same rule
again in the database, and lets only Admins and Supervisors write. History rows can only be added."""

from typing import Any
from uuid import UUID

from sqlalchemy import Uuid, bindparam, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.entities.camera import (
    AssignmentAction,
    AssignmentRecord,
    AssignmentStatus,
    Camera,
    ConnectionType,
)
from src.domain.entities.location import LocationTarget
from src.domain.exceptions.domain_errors import Conflict, ValidationFailed
from src.domain.value_objects.camera_code import PlaceKey, prefix_variants
from src.domain.value_objects.location_path import LocationPath

_COLUMNS = """x.id, x.organization_id, x.campus_id, x.display_name, x.connection_type, x.stream_url,
       x.created_at, x.updated_at, x.mac_address, x.assignment_status, x.camera_code,
       b.id AS building_id, b.name AS building_name, b.kind AS building_kind,
       f.id AS floor_id, f.name AS floor_name, a.id AS area_id, a.name AS area_name"""
# The location is optional, so every join is a LEFT JOIN.
_JOINS = """LEFT JOIN areas a ON a.id = x.area_id
            LEFT JOIN floors f ON f.id = COALESCE(x.floor_id, a.floor_id)
            LEFT JOIN buildings b ON b.id = COALESCE(x.building_id, f.building_id, a.building_id)"""
_SCOPE = "x.organization_id = :org AND x.campus_id = :campus"
_UUIDS = (
    "id",
    "org",
    "campus",
    "camera",
    "actor",
    "building_id",
    "floor_id",
    "area_id",
    "previous_building_id",
    "previous_floor_id",
    "previous_area_id",
)

_CONFLICTS = {
    "uq_cameras_name": ("CAMERA_NAME_TAKEN", "A camera with this display name already exists in this campus."),
    "uq_cameras_stream": ("CAMERA_STREAM_TAKEN", "Another camera in this campus already uses this stream URL."),
    "uq_cameras_mac": ("CAMERA_MAC_TAKEN", "Another camera in this campus already has this MAC address."),
    "uq_cameras_code": ("CAMERA_CODE_TAKEN", "Another camera in this campus already uses this Camera ID."),
    # Alerts keep their camera (D-012, D-013): a camera with alert history cannot be deleted.
    "fk_alerts_camera": ("CAMERA_HAS_ALERTS", "This camera has alert history, so it cannot be deleted."),
}


def _sql(statement: str, params: dict[str, Any]):  # type: ignore[no-untyped-def]
    return text(statement).bindparams(*(bindparam(n, type_=Uuid) for n in _UUIDS if n in params))


def _constraint(error: IntegrityError) -> str | None:
    cause = getattr(error.orig, "__cause__", None)
    return getattr(cause, "constraint_name", None)


def _to_entity(row: Any) -> Camera:
    location = None
    if row.building_id is not None:
        location = LocationPath(
            row.building_id,
            row.building_name,
            row.building_kind,
            row.floor_id,
            row.floor_name,
            row.area_id,
            row.area_name,
        )
    return Camera(
        id=row.id,
        organization_id=row.organization_id,
        campus_id=row.campus_id,
        display_name=row.display_name,
        connection_type=ConnectionType(row.connection_type),
        stream_url=row.stream_url,
        location=location,
        created_at=row.created_at,
        updated_at=row.updated_at,
        mac_address=row.mac_address,
        assignment_status=AssignmentStatus(row.assignment_status),
        camera_code=row.camera_code,
    )


def _to_record(row: Any) -> AssignmentRecord:
    return AssignmentRecord(
        id=row.id,
        camera_id=row.camera_id,
        mac_address=row.mac_address,
        action=AssignmentAction(row.action),
        camera_code=row.camera_code,
        building_id=row.building_id,
        floor_id=row.floor_id,
        area_id=row.area_id,
        location_label=row.location_label,
        previous_camera_code=row.previous_camera_code,
        previous_building_id=row.previous_building_id,
        previous_floor_id=row.previous_floor_id,
        previous_area_id=row.previous_area_id,
        previous_location_label=row.previous_location_label,
        acted_by=row.acted_by,
        acted_by_name=row.acted_by_name,
        acted_by_role=row.acted_by_role,
        acted_at=row.acted_at,
    )


_PLACE = """organization_id = :org AND campus_id = :campus AND building_id = :building_id
    AND floor_id IS NOT DISTINCT FROM :floor_id AND area_id IS NOT DISTINCT FROM :area_id"""


def _place(place: PlaceKey) -> dict[str, UUID | None]:
    return {"building_id": place.building_id, "floor_id": place.floor_id, "area_id": place.area_id}


def _link(location: LocationTarget | None) -> dict[str, UUID | None]:
    ids: dict[str, UUID | None] = {"building_id": None, "floor_id": None, "area_id": None}
    if location is not None:
        ids[f"{location.level.value.lower()}_id"] = location.id
    return ids


class SqlCameraRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _run(self, statement: str, params: dict[str, Any]) -> Any:
        try:
            return await self._session.execute(_sql(statement, params), params)
        except IntegrityError as error:
            name = _constraint(error)
            if name in _CONFLICTS:
                code, message = _CONFLICTS[name]
                raise Conflict(message, code=code) from error
            if name and name.startswith("ck_cameras_"):
                raise ValidationFailed("The camera details are not valid.", code="INVALID_CAMERA") from error
            raise Conflict("The camera's location is not valid.", code="INVALID_LOCATION") from error

    async def list_cameras(self, organization_id: UUID, campus_id: UUID) -> list[Camera]:
        rows = await self._run(
            f"SELECT {_COLUMNS} FROM cameras x {_JOINS} WHERE {_SCOPE} ORDER BY x.display_name",
            {"org": organization_id, "campus": campus_id},
        )
        return [_to_entity(r) for r in rows]

    async def get_camera(self, camera_id: UUID, organization_id: UUID, campus_id: UUID) -> Camera | None:
        row = (
            await self._run(
                f"SELECT {_COLUMNS} FROM cameras x {_JOINS} WHERE {_SCOPE} AND x.id = :id",
                {"id": camera_id, "org": organization_id, "campus": campus_id},
            )
        ).one_or_none()
        return None if row is None else _to_entity(row)

    async def lock_camera(self, camera_id: UUID, organization_id: UUID, campus_id: UUID) -> bool:
        row = (
            await self._run(
                f"SELECT x.id FROM cameras x WHERE {_SCOPE} AND x.id = :id FOR UPDATE",
                {"id": camera_id, "org": organization_id, "campus": campus_id},
            )
        ).first()
        return row is not None

    async def mac_in_use(
        self, organization_id: UUID, campus_id: UUID, mac_address: str, except_camera: UUID | None = None
    ) -> bool:
        row = (
            await self._run(
                f"SELECT 1 FROM cameras x WHERE {_SCOPE} AND x.mac_address = :mac "
                "AND (CAST(:id AS uuid) IS NULL OR x.id <> :id)",
                {"org": organization_id, "campus": campus_id, "mac": mac_address, "id": except_camera},
            )
        ).first()
        return row is not None

    async def add_camera(self, camera: Camera) -> None:
        await self._run(
            "INSERT INTO cameras (id, organization_id, campus_id, display_name, connection_type, stream_url, "
            "mac_address, assignment_status) VALUES (:id, :org, :campus, :name, :type, :url, :mac, 'UNASSIGNED')",
            {
                "id": camera.id,
                "org": camera.organization_id,
                "campus": camera.campus_id,
                "name": camera.display_name,
                "type": camera.connection_type.value,
                "url": camera.stream_url,
                "mac": camera.mac_address,
            },
        )

    async def update_camera(self, camera: Camera) -> None:
        await self._run(
            "UPDATE cameras x SET display_name = :name, connection_type = :type, stream_url = :url, "
            f"mac_address = :mac, updated_at = now() WHERE {_SCOPE} AND x.id = :id",
            {
                "id": camera.id,
                "org": camera.organization_id,
                "campus": camera.campus_id,
                "name": camera.display_name,
                "type": camera.connection_type.value,
                "url": camera.stream_url,
                "mac": camera.mac_address,
            },
        )

    async def set_assignment(
        self,
        camera_id: UUID,
        organization_id: UUID,
        campus_id: UUID,
        location: LocationTarget | None,
        camera_code: str | None,
    ) -> None:
        status = AssignmentStatus.UNASSIGNED if location is None else AssignmentStatus.ASSIGNED
        await self._run(
            "UPDATE cameras x SET building_id = :building_id, floor_id = :floor_id, area_id = :area_id, "
            "camera_code = :code, assignment_status = :status, updated_at = now() "
            f"WHERE {_SCOPE} AND x.id = :id",
            {
                "id": camera_id,
                "org": organization_id,
                "campus": campus_id,
                "code": camera_code,
                "status": status.value,
                **_link(location),
            },
        )

    async def next_sequence(
        self, organization_id: UUID, campus_id: UUID, place: PlaceKey, base_prefix: str
    ) -> tuple[str, int]:
        scope = {"org": organization_id, "campus": campus_id, **_place(place)}
        for prefix in prefix_variants(base_prefix):
            row = await self._advance(scope)
            if row is not None:
                return row
            # A new counter for the place. DO NOTHING covers a prefix owned by another place and a concurrent
            # first Generate ID for the same place (the conflicting insert is waited for, then step 1 sees it).
            inserted = (
                await self._run(
                    "INSERT INTO camera_code_sequences (organization_id, campus_id, prefix, last_value, building_id, "
                    "floor_id, area_id) VALUES (:org, :campus, :prefix, 1, :building_id, :floor_id, :area_id) "
                    "ON CONFLICT DO NOTHING RETURNING prefix, last_value",
                    {**scope, "prefix": prefix},
                )
            ).first()
            if inserted is not None:
                return str(inserted.prefix), int(inserted.last_value)
            # An unowned counter with this prefix (from before migration 0035): claim it, keeping its numbers.
            claimed = (
                await self._run(
                    "UPDATE camera_code_sequences SET building_id = :building_id, floor_id = :floor_id, "
                    "area_id = :area_id, last_value = last_value + 1, updated_at = now() "
                    "WHERE organization_id = :org AND campus_id = :campus AND prefix = :prefix "
                    "AND building_id IS NULL RETURNING prefix, last_value",
                    {**scope, "prefix": prefix},
                )
            ).first()
            if claimed is not None:
                return str(claimed.prefix), int(claimed.last_value)
        raise Conflict("No free Camera ID prefix is left for this place.", code="CAMERA_CODE_PREFIX_EXHAUSTED")

    async def _advance(self, scope: dict[str, Any]) -> tuple[str, int] | None:
        row = (
            await self._run(
                f"UPDATE camera_code_sequences SET last_value = last_value + 1, updated_at = now() WHERE {_PLACE} "
                "RETURNING prefix, last_value",
                scope,
            )
        ).first()
        return None if row is None else (str(row.prefix), int(row.last_value))

    async def place_sequence(self, organization_id: UUID, campus_id: UUID, place: PlaceKey) -> tuple[str, int] | None:
        row = (
            await self._run(
                f"SELECT prefix, last_value FROM camera_code_sequences WHERE {_PLACE}",
                {"org": organization_id, "campus": campus_id, **_place(place)},
            )
        ).first()
        return None if row is None else (str(row.prefix), int(row.last_value))

    async def code_ever_used(self, organization_id: UUID, campus_id: UUID, camera_code: str) -> bool:
        row = (
            await self._run(
                f"""SELECT EXISTS (SELECT 1 FROM cameras x WHERE {_SCOPE} AND x.camera_code = :code)
                        OR EXISTS (SELECT 1 FROM camera_assignment_history h
                                    WHERE h.organization_id = :org AND h.campus_id = :campus
                                      AND (h.camera_code = :code OR h.previous_camera_code = :code)) AS used""",
                {"org": organization_id, "campus": campus_id, "code": camera_code},
            )
        ).one()
        return bool(row.used)

    async def add_history(self, organization_id: UUID, campus_id: UUID, record: AssignmentRecord) -> None:
        await self._run(
            """INSERT INTO camera_assignment_history
                   (id, organization_id, campus_id, camera_id, mac_address, action, camera_code,
                    building_id, floor_id, area_id, location_label,
                    previous_camera_code, previous_building_id, previous_floor_id, previous_area_id,
                    previous_location_label, acted_by, acted_by_name, acted_by_role)
               VALUES (:id, :org, :campus, :camera, :mac, :action, :code,
                       :building_id, :floor_id, :area_id, :label,
                       :previous_code, :previous_building_id, :previous_floor_id, :previous_area_id,
                       :previous_label, :actor, :actor_name, :actor_role)""",
            {
                "id": record.id,
                "org": organization_id,
                "campus": campus_id,
                "camera": record.camera_id,
                "mac": record.mac_address,
                "action": record.action.value,
                "code": record.camera_code,
                "building_id": record.building_id,
                "floor_id": record.floor_id,
                "area_id": record.area_id,
                "label": record.location_label[:400],
                "previous_code": record.previous_camera_code,
                "previous_building_id": record.previous_building_id,
                "previous_floor_id": record.previous_floor_id,
                "previous_area_id": record.previous_area_id,
                "previous_label": (
                    None if record.previous_location_label is None else record.previous_location_label[:400]
                ),
                "actor": record.acted_by,
                "actor_name": record.acted_by_name,
                "actor_role": record.acted_by_role,
            },
        )

    async def history(self, camera_id: UUID, organization_id: UUID, campus_id: UUID) -> list[AssignmentRecord]:
        rows = await self._run(
            "SELECT * FROM camera_assignment_history "
            "WHERE organization_id = :org AND campus_id = :campus AND camera_id = :camera "
            "ORDER BY acted_at DESC, id DESC",
            {"org": organization_id, "campus": campus_id, "camera": camera_id},
        )
        return [_to_record(r) for r in rows]

    async def delete_camera(self, camera_id: UUID, organization_id: UUID, campus_id: UUID) -> bool:
        result = await self._run(
            f"DELETE FROM cameras x WHERE {_SCOPE} AND x.id = :id RETURNING x.id",
            {"id": camera_id, "org": organization_id, "campus": campus_id},
        )
        return result.first() is not None
