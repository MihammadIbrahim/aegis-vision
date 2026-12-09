"""Known / Unknown recognition on the Live page (decision D-030, migration 0036).

* ``member_numbers``: the current Member ID of the people a vision worker recognised (Admins and Supervisors of
  the campus; only the number, never a name or a picture).
* ``service_gallery``: for a vision worker (service token), the ACTIVE members with a photo in the camera's campus,
  only while face recognition is effective for that camera, and whether the camera's area is restricted.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Uuid, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class GalleryMember:
    personnel_id: UUID
    photo_path: str
    photo_content_type: str
    photo_version: str  # opaque: changes when the photo is replaced


@dataclass(frozen=True, slots=True)
class MemberGallery:
    organization_id: UUID
    campus_id: UUID
    restricted_area: bool
    members: list[GalleryMember]


class SqlMemberRecognitionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def member_numbers(self, personnel_ids: Sequence[UUID]) -> dict[UUID, int]:
        if not personnel_ids:
            return {}
        rows = await self._session.execute(
            text("SELECT id, member_number FROM app_member_numbers(:ids)").bindparams(
                bindparam("ids", type_=ARRAY(Uuid))
            ),
            {"ids": list(dict.fromkeys(personnel_ids))},
        )
        return {r.id: r.member_number for r in rows}

    async def service_gallery(self, camera_id: UUID) -> MemberGallery | None:
        """None when the camera does not exist, is unassigned or may not run face recognition now."""
        rows = (
            await self._session.execute(
                text("SELECT * FROM app_service_member_gallery(:camera)").bindparams(bindparam("camera", type_=Uuid)),
                {"camera": camera_id},
            )
        ).all()
        if not rows:
            return None
        members = [
            GalleryMember(
                r.personnel_id,
                r.photo_path,
                r.photo_content_type,
                hashlib.sha256(r.photo_path.encode()).hexdigest()[:16],
            )
            for r in rows
            if r.personnel_id is not None
        ]
        first = rows[0]
        return MemberGallery(first.organization_id, first.campus_id, bool(first.restricted_area), members)
