from typing import Protocol
from uuid import UUID

from src.domain.entities.camera import AssignmentRecord, Camera
from src.domain.entities.location import LocationTarget
from src.domain.value_objects.camera_code import PlaceKey


class ICameraRepository(Protocol):
    """Cameras of one campus, their Camera ID counters and their assignment history (D-012, D-029). The database
    (Row-Level Security) repeats the campus rule, and lets only Admins and Supervisors write."""

    async def list_cameras(self, organization_id: UUID, campus_id: UUID) -> list[Camera]: ...

    async def get_camera(self, camera_id: UUID, organization_id: UUID, campus_id: UUID) -> Camera | None: ...

    async def lock_camera(self, camera_id: UUID, organization_id: UUID, campus_id: UUID) -> bool:
        """Locks the camera's row until the transaction ends (one lifecycle change at a time); False if missing."""
        ...

    async def mac_in_use(
        self, organization_id: UUID, campus_id: UUID, mac_address: str, except_camera: UUID | None = None
    ) -> bool:
        """Whether another camera of the campus already has this (canonical) MAC address."""
        ...

    async def add_camera(self, camera: Camera) -> None:
        """Registers a camera in the campus inventory (UNASSIGNED, no location, no Camera ID)."""
        ...

    async def update_camera(self, camera: Camera) -> None:
        """Saves the details: display name, connection type, stream URL, MAC address (never the location)."""
        ...

    async def set_assignment(
        self,
        camera_id: UUID,
        organization_id: UUID,
        campus_id: UUID,
        location: LocationTarget | None,
        camera_code: str | None,
    ) -> None:
        """ASSIGNED with this location and Camera ID, or UNASSIGNED when both are None."""
        ...

    async def next_sequence(
        self, organization_id: UUID, campus_id: UUID, place: PlaceKey, base_prefix: str
    ) -> tuple[str, int]:
        """Moves the place's counter forward by one and returns (its prefix, the new number). A place without a
        counter gets one: ``base_prefix``, or its next free variant when another place already has that prefix (an
        unowned counter with that prefix, from before migration 0035, is claimed with its number kept)."""
        ...

    async def place_sequence(self, organization_id: UUID, campus_id: UUID, place: PlaceKey) -> tuple[str, int] | None:
        """(prefix, highest number handed out) of the place's counter; None if it has none yet."""
        ...

    async def code_ever_used(self, organization_id: UUID, campus_id: UUID, camera_code: str) -> bool:
        """Whether the Camera ID is active on a camera or appears in the assignment history."""
        ...

    async def add_history(self, organization_id: UUID, campus_id: UUID, record: AssignmentRecord) -> None: ...

    async def history(self, camera_id: UUID, organization_id: UUID, campus_id: UUID) -> list[AssignmentRecord]:
        """The camera's history entries, newest first."""
        ...

    async def delete_camera(self, camera_id: UUID, organization_id: UUID, campus_id: UUID) -> bool: ...
