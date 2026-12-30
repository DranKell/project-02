"""SMTP e-mail adapter."""
import asyncio
import smtplib
from email.message import EmailMessage

from app.core.config import get_settings
from app.core.logging import redact_text
from app.integrations.notifications.base import NotificationChannel, SendResult


class SmtpEmailChannel(NotificationChannel):
    channel = "email"

    async def send(self, *, recipient: str, subject: str, body: str, phrase_text: str | None = None) -> SendResult:
        s = get_settings()
        if not s.SMTP_HOST:
            return SendResult(ok=False, message="SMTP_HOST не задан: отправка e-mail недоступна")
        return await asyncio.to_thread(self._send_sync, s, recipient, subject, body)

    def _send_sync(self, s, recipient: str, subject: str, body: str) -> SendResult:
        msg = EmailMessage()
        msg["From"] = s.SMTP_FROM
        msg["To"] = recipient
        msg["Subject"] = subject
        msg.set_content(body)
        try:
            with smtplib.SMTP(s.SMTP_HOST, s.SMTP_PORT, timeout=10) as client:
                if s.SMTP_USE_TLS:
                    client.starttls()
                if s.SMTP_USERNAME and s.SMTP_PASSWORD:
                    client.login(s.SMTP_USERNAME, s.SMTP_PASSWORD)
                client.send_message(msg)
            return SendResult(ok=True, message="sent")
        except Exception as exc:
            return SendResult(ok=False, message=redact_text(f"SMTP error: {type(exc).__name__}"))


smtp_channel = SmtpEmailChannel()
