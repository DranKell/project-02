"""Access control API schemas."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.schemas.common import ORMModel


class AccessPointOut(ORMModel):
    id: UUID
    house_id: UUID
    controller_id: UUID
    code: str
    name: str
    kind: str
    location: str
    remote_open_enabled: bool
    default_open_seconds: int
    connection_state: str
    lock_state: str
    door_state: str
    lock_until: datetime | None = None
    simulated: bool = Field(validation_alias=AliasChoices("simulated", "is_simulated"))
    access_group: str = ""
    remote_open_blocked: bool = False
    remote_open_window_start: str | None = None
    remote_open_window_end: str | None = None


class AccessEventOut(ORMModel):
    id: UUID
    house_id: UUID
    access_point_id: UUID
    controller_id: UUID
    person_id: UUID | None = None
    external_event_id: str
    direction: str
    result: str
    method: str
    cause: str | None = None
    event_ts: datetime
    simulated: bool
    is_anomaly: bool = False
    anomaly_note: str | None = None


class PresenceOut(BaseModel):
    house_id: UUID
    inside: int
    people: list[dict] = []


class SkudSummaryOut(BaseModel):
    inside_now: int
    passed_today: int
    entered_today: int = 0
    exited_today: int = 0
    points_total: int
    points_online: int
    points_unknown: int
    locks_locked: int
    locks_unlocked: int
    locks_unknown: int
    doors_open: int
    doors_closed: int
    doors_unknown: int
    last_entry: dict | None = None
    last_exit: dict | None = None
    anomalies_today: int
    houses: list[dict] = []


class DoorCommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: bool = False
    reason: str = Field(min_length=3, max_length=500)
    password: str = Field(min_length=1, max_length=256)
    open_seconds: int | None = Field(default=None, ge=1, le=30)
    # Quiet hours (23:00-07:00 in SHIFT_TIMEZONE): the dispatcher explicitly confirms the emergency opening.
    confirm_quiet_hours: bool = False


class DoorCommandOut(ORMModel):
    id: UUID
    house_id: UUID
    access_point_id: UUID
    command: str
    state: str
    requested_by: UUID | None = None
    requested_by_name: str
    reason: str
    open_seconds: int | None = None
    idempotency_key: str
    external_command_id: str | None = None
    error_message: str | None = None
    simulated: bool
    sent_at: datetime | None = None
    acked_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


# Integration payloads
class SkudEventIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    external_event_id: str = Field(min_length=1, max_length=128)
    access_point_code: str | None = None
    access_point_id: UUID | None = None
    event_ts: datetime | None = None
    direction: Literal["in", "out", "none"] = "none"
    result: Literal["granted", "denied"] = "granted"
    method: str = Field(default="card", max_length=32)
    cause: str | None = Field(default=None, max_length=128)
    person_id: UUID | None = None
    card_number: str | None = None
    simulated: bool = True


class SkudEventsBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[SkudEventIn] = Field(min_length=1, max_length=1000)


class SkudStateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_point_code: str | None = None
    access_point_id: UUID | None = None
    controller_code: str | None = None
    connection_state: Literal["online", "offline", "unknown"] | None = None
    lock_state: Literal["locked", "unlocked", "unknown"] | None = None
    door_state: Literal["open", "closed", "unknown"] | None = None
    lock_until: datetime | None = None


class SkudStatesBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    states: list[SkudStateIn] = Field(min_length=1, max_length=1000)


class CameraStateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    camera_code: str | None = None
    camera_id: UUID | None = None
    state: Literal["online", "offline", "unknown"]
    last_seen_at: datetime | None = None
    error: str | None = None


class CameraStatesBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    states: list[CameraStateIn] = Field(min_length=1, max_length=1000)


class TelemetrySampleIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    source_tag: str = Field(min_length=1, max_length=128)
    value: float | None = None
    quality: Literal["good", "uncertain", "bad"] = "good"
    source_ts: datetime
    source: Literal["opc", "modbus", "api", "simulator", "manual"] = "simulator"


class TelemetryBatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    samples: list[TelemetrySampleIn] = Field(min_length=1, max_length=5000)
    source: str = Field(default="api", min_length=1, max_length=32)
