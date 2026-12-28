"""Access-control adapter interface and door-command states."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum


class CommandState(StrEnum):
    REQUESTED = "requested"
    SENT = "sent"
    ACKNOWLEDGED = "acknowledged"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


FINAL_STATES = {CommandState.SUCCEEDED, CommandState.FAILED, CommandState.TIMEOUT, CommandState.CANCELLED}


@dataclass
class CommandResult:
    state: str
    external_command_id: str | None = None
    message: str | None = None
    simulated: bool = False
    acked: bool = False
    # True only after the controller confirms the physical operation
    confirmed: bool = False
    # Equipment state confirmed by the controller, if present
    lock_state: str | None = None
    door_state: str | None = None


class AccessControlAdapterError(RuntimeError):
    pass


class AccessControlAdapter(ABC):
    name = "base"
    simulated: bool = False

    @abstractmethod
    async def send_command(self, *, controller: dict, access_point: dict, command: str, open_seconds: int | None, command_id: str, reason: str) -> CommandResult:
        """Send an access-point command. An HTTP 200 response is not proof of physical operation."""

    @abstractmethod
    async def health(self, controller: dict) -> tuple[str, str]:
        """Return (connection_state, message). connection_state is online, offline or unknown."""

    async def simulate_tag_event(self, *, access_point: dict, direction: str, result: str) -> dict:
        """Optional: deliver a simulated access event (simulator only)."""
        raise NotImplementedError
