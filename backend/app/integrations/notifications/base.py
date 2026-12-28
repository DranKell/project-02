"""Notification channel adapter interface."""
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class SendResult:
    ok: bool
    message: str = ""
    # Optional delivery status hint. For calls: "queued" means the PBX accepted Originate,
    # but the subscriber answer is NOT confirmed. Empty -> "sent" for ok results.
    status: str = ""


class NotificationChannel(ABC):
    channel: str = "base"

    @abstractmethod
    async def send(self, *, recipient: str, subject: str, body: str) -> SendResult:
        """Deliver one message. Never raise for a delivery failure; return SendResult(ok=False, message=...)."""
