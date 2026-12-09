"""Push delivery to locked phones (decision D-025). Pushes carry no names, places or message text: only the kind of
event, IDs and (for alerts) the alert's type and priority, so the phone wakes up and the app reads the details over
the API.

Alert pushes are **data-only** (``data_only``): no notification block, so Android never shows them itself. They reach
the Guard app's background handler even when the app is killed or the phone is locked, and the app rings a looping
alarm until the Guard acknowledges. Other pushes (a case-chat invitation) stay ordinary notifications."""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol


class PushOutcome(StrEnum):
    SENT = "SENT"
    INVALID_TOKEN = "INVALID_TOKEN"  # the token is no longer valid: forget it
    FAILED = "FAILED"  # temporary or configuration problem


@dataclass(frozen=True, slots=True)
class PushMessage:
    title: str
    body: str
    data: dict[str, str] = field(default_factory=dict)
    channel_id: str = "security-alarm"  # the Android channel the Guard app creates (loud, bypasses Do Not Disturb)
    data_only: bool = False  # True: a high-priority data message handled by the app (the looping alarm)


class IPushSender(Protocol):
    @property
    def mode(self) -> str: ...  # "none" or "fcm"

    async def send(self, token: str, message: PushMessage) -> PushOutcome: ...
