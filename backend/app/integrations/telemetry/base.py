"""Read-only telemetry source adapter interface."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class TelemetryReading:
    source_tag: str
    value: float | None
    source_ts: datetime
    quality: str = "good"
    source: str = "api"


@dataclass
class AdapterResult:
    ok: bool
    readings: list[TelemetryReading] = field(default_factory=list)
    error: str | None = None
    simulated: bool = False


class TelemetrySourceAdapter(ABC):
    name: str = "base"
    read_only: bool = True

    @abstractmethod
    async def health(self) -> tuple[bool, str]:
        """Return (available, message). Never raise for a connection problem."""

    @abstractmethod
    async def read(self, tags: list[str], *, since: datetime | None = None) -> AdapterResult:
        """Read current values for the requested tags. This adapter never writes to the source."""
