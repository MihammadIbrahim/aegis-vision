"""A CCTV camera of one campus (requirements Section 13; decisions D-012 and D-029).

- **Two IDs (D-029):** the internal ``id`` (UUID) is permanent: alerts, recordings, evidence, incidents, Re-ID
  observations and audit records stay linked to it. Users see the location-based Camera ID ``camera_code``
  (``SEN-F02-BP-001``), which exists only while the camera is ``ASSIGNED``.
- **Inventory (D-029):** a camera is registered one at a time as ``UNASSIGNED`` by its MAC address (canonical
  ``AA:BB:CC:DD:EE:FF``, unique per campus). Only cameras created before D-029 may lack a MAC address.
- **Location:** ``ASSIGNED`` cameras have exactly one building, floor or area of the same campus (migration 0013);
  ``UNASSIGNED`` cameras have none. "Indoor" or "outdoor" follows from the building's kind.
- **Stream URL:** never contains a user name or password; no secure credential storage exists. Cameras created
  before D-029 may have none.
"""

import ipaddress
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from urllib.parse import urlsplit
from uuid import UUID

from src.domain.exceptions.domain_errors import ValidationFailed
from src.domain.value_objects.location_path import LocationPath


class ConnectionType(StrEnum):
    RTSP = "RTSP"
    ONVIF = "ONVIF"


class AssignmentStatus(StrEnum):
    UNASSIGNED = "UNASSIGNED"
    ASSIGNED = "ASSIGNED"


class AssignmentAction(StrEnum):
    """One entry of the Camera Assignment / ID History (D-029)."""

    ASSIGNED = "ASSIGNED"  # UNASSIGNED → ASSIGNED: the new Camera ID and location
    UNASSIGNED = "UNASSIGNED"  # ASSIGNED → UNASSIGNED: the archived Camera ID and location
    REASSIGNED = "REASSIGNED"  # new Camera ID and location; the replaced ones in ``previous_*``


_SCHEMES = {ConnectionType.RTSP: ("rtsp", "rtsps"), ConnectionType.ONVIF: ("http", "https")}
_HOSTNAME = re.compile(
    r"^(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
MAX_STREAM_URL = 2048
MAX_DISPLAY_NAME = 120


def clean_display_name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > MAX_DISPLAY_NAME or any(ord(c) < 32 for c in name):
        raise ValidationFailed(f"The display name must be 1 to {MAX_DISPLAY_NAME} characters.", code="INVALID_NAME")
    return name


def clean_stream_url(connection_type: ConnectionType, value: str | None) -> str | None:
    """Checks scheme (by connection type), host or IP address, port, and that no credentials are
    embedded. Returns the trimmed URL, or None when no URL was given."""
    if value is None or not value.strip():
        return None
    url = value.strip()

    def invalid(message: str, code: str = "INVALID_STREAM_URL") -> ValidationFailed:
        return ValidationFailed(message, code=code)

    if len(url) > MAX_STREAM_URL or any(c.isspace() for c in url):
        raise invalid("The stream URL is too long or contains spaces.")
    parts = urlsplit(url)
    allowed = _SCHEMES[connection_type]
    if parts.scheme.lower() not in allowed:
        raise invalid(f"A {connection_type.value} camera needs a {' or '.join(s + '://' for s in allowed)} address.")
    if "@" in parts.netloc:
        raise invalid(
            "Do not put a user name or password in the stream URL. Camera credentials cannot be stored yet.",
            code="STREAM_CREDENTIALS_NOT_ALLOWED",
        )
    host = parts.hostname or ""
    try:
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError as error:
        raise invalid("The port in the stream URL is not valid.") from error
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not _HOSTNAME.match(host):
            raise invalid("The stream URL needs a valid IP address or host name.") from None
    return url


@dataclass(frozen=True, slots=True)
class Camera:
    id: UUID
    organization_id: UUID
    campus_id: UUID
    display_name: str
    connection_type: ConnectionType = ConnectionType.RTSP
    stream_url: str | None = None
    location: LocationPath | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    mac_address: str | None = None
    assignment_status: AssignmentStatus = AssignmentStatus.UNASSIGNED
    camera_code: str | None = None

    @property
    def assigned(self) -> bool:
        return self.assignment_status is AssignmentStatus.ASSIGNED

    @property
    def environment(self) -> str | None:
        """INDOOR or OUTDOOR, from the linked building or perimeter; None without a location."""
        if self.location is None:
            return None
        return "OUTDOOR" if self.location.building_kind == "OUTDOOR_PERIMETER" else "INDOOR"


@dataclass(frozen=True, slots=True)
class AssignmentRecord:
    """An immutable entry of a camera's Camera Assignment / ID History (D-029). Locations are kept as IDs and as
    the path people read at that time, so the entry stays readable if a place is later renamed or removed."""

    id: UUID
    camera_id: UUID
    mac_address: str | None
    action: AssignmentAction
    camera_code: str
    building_id: UUID | None
    floor_id: UUID | None
    area_id: UUID | None
    location_label: str
    previous_camera_code: str | None = None
    previous_building_id: UUID | None = None
    previous_floor_id: UUID | None = None
    previous_area_id: UUID | None = None
    previous_location_label: str | None = None
    acted_by: UUID | None = None
    acted_by_name: str | None = None
    acted_by_role: str | None = None
    acted_at: datetime | None = None
