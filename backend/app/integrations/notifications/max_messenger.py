"""MAX messenger adapter. Disabled until official MAX API documentation is available.

The adapter does not invent MAX endpoints. It reports a clear failure, so the delivery record keeps
the real status.
"""
from app.core.config import get_settings
from app.integrations.notifications.base import NotificationChannel, SendResult


class MaxMessengerChannel(NotificationChannel):
    channel = "max"

    def __init__(self, enabled: bool = False, api_base_url: str = "", token: str = ""):
        self.enabled = enabled
        self.api_base_url = (api_base_url or "").rstrip("/")
        self._token = token

    @classmethod
    def from_settings(cls) -> "MaxMessengerChannel":
        s = get_settings()
        return cls(enabled=(s.MAX_ADAPTER == "api" and bool(s.MAX_API_BASE_URL) and bool(s.MAX_API_TOKEN)), api_base_url=s.MAX_API_BASE_URL, token=s.MAX_API_TOKEN)

    def is_configured(self) -> bool:
        return bool(self.enabled and self.api_base_url and self._token)

    async def send(self, *, recipient: str, subject: str, body: str, phrase_text: str | None = None) -> SendResult:
        if not self.is_configured():
            return SendResult(ok=False, message="Адаптер MAX отключён: официальная документация API не предоставлена")
        # No documented MAX API is available in this project. Never report success without a confirmed response.
        return SendResult(ok=False, message="Документированные конечные точки MAX не настроены в адаптере")


max_channel = MaxMessengerChannel()
