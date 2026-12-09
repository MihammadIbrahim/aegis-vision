from typing import Protocol
from uuid import UUID

from src.domain.entities.notification import Notification, NotificationFilter


class INotificationRepository(Protocol):
    async def list_notifications(self, where: NotificationFilter) -> list[Notification]: ...
    async def mark_read(self, notification_id: UUID) -> bool: ...
    async def mark_all_read(self) -> int: ...
