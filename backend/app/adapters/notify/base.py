from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    body: str


class Notifier(Protocol):
    """Outbound notifications (D4). Email only for now; the in-app inbox arrives in phase 2."""

    async def send_email(self, message: EmailMessage) -> None: ...
