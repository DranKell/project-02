"""PERCo adapter. Disabled until official PERCo API documentation is available.

This module does not invent PERCo endpoints. Real door commands stay disabled by default
(SKUD_REAL_COMMANDS_ENABLED=false). Enable the adapter only after the vendor documents the API.
"""
from app.core.config import get_settings
from app.integrations.skud.base import AccessControlAdapter, CommandResult, CommandState


class PercoNotConfiguredError(RuntimeError):
    pass


class PercoAdapter(AccessControlAdapter):
    name = "perco"
    simulated = False

    def __init__(self, base_url: str = "", enabled: bool = False):
        self.base_url = (base_url or "").rstrip("/")
        self.enabled = enabled

    @classmethod
    def from_settings(cls) -> "PercoAdapter":
        s = get_settings()
        return cls(base_url=s.SKUD_PERCO_BASE_URL, enabled=(s.SKUD_ADAPTER == "perco" and s.SKUD_REAL_COMMANDS_ENABLED))

    def is_configured(self) -> bool:
        return bool(self.enabled and self.base_url)

    async def health(self, controller: dict) -> tuple[str, str]:
        if not self.is_configured():
            return "unknown", "Адаптер PERCo отключён: официальная документация API не предоставлена"
        return "unknown", "Документированные конечные точки PERCo не настроены в адаптере"

    async def send_command(self, *, controller: dict, access_point: dict, command: str, open_seconds: int | None, command_id: str, reason: str) -> CommandResult:
        if not self.is_configured():
            return CommandResult(state=CommandState.FAILED.value, message="Адаптер PERCo отключён. Реальные команды СКУД недоступны.", simulated=False, acked=False, confirmed=False)
        # No official endpoint is used here. Never report success without controller confirmation.
        return CommandResult(state=CommandState.FAILED.value, message="Документированные конечные точки PERCo не настроены. Команда не отправлена.", simulated=False, acked=False, confirmed=False)
