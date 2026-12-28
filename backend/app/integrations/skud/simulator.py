"""Functional simulator adapter for access controllers."""
import asyncio
import secrets
from datetime import datetime, timezone

from app.core.config import get_settings
from app.integrations.skud.base import AccessControlAdapter, CommandResult, CommandState


class SimulatorAccessControlAdapter(AccessControlAdapter):
    name = "simulator"
    simulated = True

    def __init__(self, *, delay_seconds: float = 0.0, fail: bool = False, force_timeout: bool = False):
        self.delay_seconds = delay_seconds
        self.fail = fail
        self.force_timeout = force_timeout
        self.commands: dict[str, CommandResult] = {}

    async def health(self, controller: dict) -> tuple[str, str]:
        return self.simulated_state, "симулятор СКУД"

    @property
    def simulated_state(self) -> str:
        return "online"

    async def send_command(self, *, controller: dict, access_point: dict, command: str, open_seconds: int | None, command_id: str, reason: str) -> CommandResult:
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        ext_id = "SIM-" + secrets.token_hex(6).upper()
        if self.force_timeout:
            res = CommandResult(state=CommandState.TIMEOUT.value, external_command_id=ext_id, message="Контроллер не подтвердил команду за отведённое время", simulated=True, acked=False, confirmed=False, lock_state="unknown", door_state="unknown")
        elif self.fail:
            res = CommandResult(state=CommandState.FAILED.value, external_command_id=ext_id, message="Симулятор отклонил команду", simulated=True, acked=True, confirmed=False)
        else:
            if command == "open":
                lock, door = "unlocked", "closed"
            else:
                lock, door = "locked", "closed"
            res = CommandResult(state=CommandState.SUCCEEDED.value, external_command_id=ext_id, message="Симулятор подтвердил операцию", simulated=True, acked=True, confirmed=True, lock_state=lock, door_state=door)
        self.commands[command_id] = res
        return res


simulator_adapter = SimulatorAccessControlAdapter()
