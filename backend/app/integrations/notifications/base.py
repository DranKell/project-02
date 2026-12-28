"""Notification channel adapter interface."""
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class SendResult:
    ok: bool
    message: str = ""


class NotificationChannel(ABC):
    channel: str = "base"

    @abstractmethod
    async def send(self, *, recipient: str, subject: str, body: str) -> SendResult:
        """Deliver one message. Never raise for a delivery failure; return SendResult(ok=False, message=...)."""
