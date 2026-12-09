"""The signed-in user's in-app notifications (decision D-013). Stored and listed only: nothing is
pushed to phones or browsers yet.

GET    /notifications               newest first (?unread_only=true&kind=&date_from=&date_to=; dates are whole days in
                                    the organization's time zone, date_to included)
POST   /notifications/{id}/read
POST   /notifications/read-all
"""

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Query

from src.application.dtos.notification_dto import NotificationResponse, ReadAllResponse
from src.application.use_cases.date_range import local_day_range
from src.application.use_cases.notification_use_cases import ManageNotifications
from src.domain.entities.notification import NotificationFilter
from src.infrastructure.database.repositories.notification_repository import (
    SqlNotificationRepository,
)
from src.infrastructure.database.repositories.organization_settings_repository import (
    SqlOrganizationSettingsRepository,
)
from src.infrastructure.database.unit_of_work import SqlTransaction
from src.presentation.dependencies import MemberDep, SessionDep

router = APIRouter(prefix="/notifications", tags=["Notifications"])


def _use_case(session) -> ManageNotifications:  # type: ignore[no-untyped-def]
    return ManageNotifications(SqlNotificationRepository(session), SqlTransaction(session))


@router.get("", response_model=list[NotificationResponse])
async def list_notifications(
    actor: MemberDep,
    session: SessionDep,
    unread_only: bool = False,
    limit: int = Query(default=50, ge=1, le=200),
    kind: str | None = Query(default=None, pattern=r"^[A-Z_]{3,64}$"),
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[NotificationResponse]:
    time_zone = None
    if date_from is not None or date_to is not None:
        settings = await SqlOrganizationSettingsRepository(session).load(actor.organization_id)
        time_zone = settings.time_zone if settings else None
    since, until = local_day_range(date_from, date_to, time_zone)
    where = NotificationFilter(unread_only=unread_only, kind=kind, since=since, until=until, limit=limit)
    return [NotificationResponse.of(n) for n in await _use_case(session).list(where)]


@router.post("/{notification_id}/read", status_code=204)
async def read(notification_id: UUID, actor: MemberDep, session: SessionDep) -> None:
    await _use_case(session).read(notification_id)


@router.post("/read-all", response_model=ReadAllResponse)
async def read_all(actor: MemberDep, session: SessionDep) -> ReadAllResponse:
    return ReadAllResponse(marked_read=await _use_case(session).read_all())
