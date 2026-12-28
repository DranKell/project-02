"""OpenSCADA adapter (read-only). Disabled until official connection documentation is available.

The adapter does not invent OpenSCADA endpoints. It refuses to connect while OPENSCADA_ADAPTER_ENABLED
is false or the base URL is empty. When a vendor supplies documented endpoints, configure them through
OPENSCADA_BASE_URL user/password and set OPENSCADA_ADAPTER_ENABLED=true.
"""
from datetime import datetime

import httpx

from app.core.config import get_settings
from app.integrations.telemetry.base import AdapterResult, TelemetryReading, TelemetrySourceAdapter


class OpenScadaNotConfiguredError(RuntimeError):
    pass


class OpenScadaAdapter(TelemetrySourceAdapter):
    name = "openscada"
    read_only = True

    def __init__(self, base_url: str = "", username: str = "", password: str = "", enabled: bool = False, timeout: float = 5.0):
        self.base_url = (base_url or "").rstrip("/")
        self._username = username
        self._password = password
        self.enabled = enabled
        self.timeout = timeout

    @classmethod
    def from_settings(cls) -> "OpenScadaAdapter":
        s = get_settings()
        return cls(base_url=s.OPENSCADA_BASE_URL, username=s.OPENSCADA_USERNAME, password=s.OPENSCADA_PASSWORD, enabled=s.OPENSCADA_ADAPTER_ENABLED)

    def is_configured(self) -> bool:
        return bool(self.enabled and self.base_url and self._username)

    async def health(self) -> tuple[bool, str]:
        if not self.enabled:
            return False, "Адаптер OpenSCADA отключён: официальная документация подключения не предоставлена"
        if not self.base_url:
            return False, "Адаптер OpenSCADA включён, но OPENSCADA_BASE_URL не задан"
        try:
            async with httpx.AsyncClient(timeout=self.timeout, auth=(self._username, self._password)) as client:
                r = await client.get(self.base_url)
                return (r.status_code < 500), f"HTTP {r.status_code}"
        except Exception as exc:
            return False, f"Нет соединения: {type(exc).__name__}"

    async def read(self, tags: list[str], *, since: datetime | None = None) -> AdapterResult:
        if not self.is_configured():
            return AdapterResult(ok=False, error="Адаптер OpenSCADA отключён или не настроен. Используйте симулятор или интеграционный API.", simulated=False)
        # Official endpoints are not published here. Do not guess URLs.
        return AdapterResult(ok=False, error="Документированные конечные точки OpenSCADA не настроены в адаптере.", simulated=False)
