"""The signed-in user's own in-app notifications (Row-Level Security: own rows only)."""

from uuid import UUID

from sqlalchemy import Uuid, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.domain.entities.notification import Notification, NotificationFilter


class SqlNotificationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_notifications(self, where: NotificationFilter) -> list[Notification]:
        clauses: list[str] = []
        params: dict[str, object] = {"limit": where.limit}
        if where.unread_only:
            clauses.append("read_at IS NULL")
        if where.kind is not None:
            clauses.append("kind = :kind")
            params["kind"] = where.kind
        if where.since is not None:
            clauses.append("created_at >= :since")
            params["since"] = where.since
        if where.until is not None:
            clauses.append("created_at < :until")
            params["until"] = where.until
        condition = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._session.execute(
            text(
                "SELECT id, kind, title, alert_id, manual_report_id, created_at, read_at, subject_user_id, camera_id, "
                "incident_id, app_camera_code_at(camera_id, created_at) AS camera_code FROM user_notifications "
                f"{condition} ORDER BY created_at DESC, id LIMIT :limit"
            ),
            params,
        )
        return [Notification(*r) for r in rows]

    async def mark_read(self, notification_id: UUID) -> bool:
        statement = text(
            "UPDATE user_notifications SET read_at = COALESCE(read_at, now()) WHERE id = :id RETURNING id"
        ).bindparams(bindparam("id", type_=Uuid))
        return (await self._session.execute(statement, {"id": notification_id})).first() is not None

    async def mark_all_read(self) -> int:
        rows = await self._session.execute(
            text("UPDATE user_notifications SET read_at = now() WHERE read_at IS NULL RETURNING id")
        )
        return len(rows.all())
