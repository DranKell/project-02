"""Dashboard API schemas: houses, parameters, telemetry, alarms, events, activity, notes, cameras, energy."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.schemas.common import ORMModel


class HouseCounters(ORMModel):
    boilers: int = 0
    parameters: int = 0
    cameras: int = 0
    access_points: int = 0
    active_warn: int = 0
    active_alarms: int = 0
    unacked: int = 0
    has_turbine: bool = False


class BoilerOut(ORMModel):
    id: UUID
    code: str
    name: str
    model: str | None = None
    serial_number: str | None = None
    nominal_thermal_power_mw: float
    nominal_electric_power_kw: float
    load_share: float
    sort_order: int
    is_active: bool


class TurbineOut(ORMModel):
    id: UUID
    code: str
    name: str
    rated_power_kw: float
    state: str
    generation_kw: float
    coverage_percent: float


class HouseListOut(BaseModel):
    id: UUID
    code: str
    name: str
    short_name: str
    address: str
    latitude: float | None = None
    longitude: float | None = None
    map_x: float | None = None
    map_y: float | None = None
    timezone: str
    status: str
    state: str
    last_seen_at: datetime | None = None
    version: int
    counters: dict = Field(default_factory=dict)
    electric_power_kw: float | None = None
    power_source: str | None = None
    turbine: dict | None = None
    kwh_shift: float | None = None
    worst_message: str | None = None
    status_since: datetime | None = None


class ParameterCurrentOut(BaseModel):
    id: UUID
    code: str
    name: str
    unit: str
    decimals: int
    value: float | None = None
    quality: str | None = None
    stale: bool = False
    state: str
    state_since: datetime | None = None
    source: str | None = None
    source_ts: datetime | None = None
    received_at: datetime | None = None
    base_value: float
    min: float | None
    max: float | None
    warn_low: float | None
    warn_high: float | None
    alarm_low: float | None
    alarm_high: float | None
    boiler_id: UUID | None = None
    boiler_code: str | None = None
    source_tag: str
    sort_order: int
    history: list[dict] = Field(default_factory=list)


class HouseDetailOut(HouseListOut):
    description: str | None = None
    boilers: list[BoilerOut] = []
    turbine: TurbineOut | None = None
    parameters: list[ParameterCurrentOut] = []
    cameras: list[dict] = []
    access_points: list[dict] = []


class TelemetryPoint(BaseModel):
    ts: datetime
    value: float | None
    quality: str
    state: str
    source: str


class TelemetrySeriesOut(BaseModel):
    parameter_id: UUID
    code: str
    name: str
    unit: str
    interval_seconds: int
    from_ts: datetime
    to_ts: datetime
    points: list[dict]


class AckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AckBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alarm_ids: list[UUID] = Field(min_length=1, max_length=200)


class AlarmOut(ORMModel):
    id: UUID
    house_id: UUID
    parameter_id: UUID
    parameter_code: str
    level: str
    value: float | None = None
    threshold: float | None = None
    message: str
    raised_at: datetime
    acked_at: datetime | None = None
    acked_by: UUID | None = None
    acked_by_name: str | None = None
    recovered_at: datetime | None = None
    recovery_cause: str | None = None
    is_active: bool
    has_snapshot: bool = False
    snapshot_error: str | None = None
    # Repeats of the notification fan-out for unacknowledged active alarms
    repeat_count: int = 0
    next_repeat_at: datetime | None = None
    last_repeat_at: datetime | None = None
    repeat_stopped_at: datetime | None = None
    repeat_stop_reason: str | None = None


class EventOut(ORMModel):
    id: UUID
    house_id: UUID
    parameter_id: UUID | None = None
    kind: str
    severity: str
    title: str
    message: str
    created_at: datetime


class ActivityOut(ORMModel):
    id: UUID
    house_id: UUID | None = None
    type: str
    actor_id: UUID | None = None
    actor_name: str
    actor_role: str | None = None
    text: str
    created_at: datetime


class ShiftNoteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    house_id: UUID | None = None
    text: str = Field(min_length=1, max_length=2000)


class ShiftNoteOut(ORMModel):
    id: UUID
    house_id: UUID | None = None
    author_id: UUID | None = None
    author_name: str
    author_role: str | None = None
    text: str
    created_at: datetime


class CameraOut(BaseModel):
    id: UUID
    house_id: UUID
    code: str
    name: str
    location: str
    protocol: str
    state: str
    last_seen_at: datetime | None
    sort_order: int
    simulated: bool = Field(validation_alias=AliasChoices("simulated", "is_simulated"))
    last_check_error: str | None = None


class PlaybackTokenOut(BaseModel):
    camera_id: UUID
    token: str
    url: str
    protocol: str
    expires_in: int
    simulated: bool


class EnergyUnitOut(BaseModel):
    boiler_id: UUID
    code: str
    name: str
    share: float
    power_kw: float
    kwh_shift: float
    source: str = "calculated"


class HouseEnergyOut(BaseModel):
    house_id: UUID
    code: str
    num: str
    name: str
    short_name: str
    thermal_power_gcalh: float
    gas_m3h: float
    specific_gas: float
    efficiency_pct: float
    makeup_pct: float
    plan_gcal: float
    fact_gcal: float
    plan_pct: float
    electric_power_kw: float
    electric_kwh_shift: float
    # Учёт газа по счётчику ПЛК (параметр gas_flow, м³/ч): час/минута, накоплено за сутки и прогноз.
    gas_metered: bool = False
    gas_flow_m3h: float = 0.0
    gas_flow_m3_min: float = 0.0
    gas_flow_m3_day: float = 0.0
    gas_flow_m3_day_forecast: float = 0.0
    gas_m3_day_estimated: float = 0.0
    units: list[EnergyUnitOut]
    power_mode: str  # grid | reserve | turbine | mixed
    power_source: str
    turbine: dict | None = None
    source: str = "calculated"


class EnergySummaryOut(BaseModel):
    houses: list[HouseEnergyOut]
    total_electric_kw: float
    total_electric_kwh: float
    avg_specific_gas: float
    total_gas_m3h: float
    total_thermal_gcalh: float
    total_gas_flow_m3h: float = 0.0
    total_gas_flow_m3_min: float = 0.0
    total_gas_m3_day: float = 0.0
    total_gas_flow_m3_day_forecast: float = 0.0
    total_gas_m3_day_estimated: float = 0.0
    gas_metered_houses: int = 0
    plan_pct: float
    source: str = "calculated"


class ShiftInfoOut(BaseModel):
    shift: str
    label: str
    start: datetime
    end: datetime
    progress: float
    timezone: str


class ShiftReportOut(BaseModel):
    generated_at: datetime
    role: str
    user: str
    shift: dict
    houses: list[dict]
    alarms: list[dict]
    actions: list[dict]
    skud: dict
    energy: dict
    weather: dict | None = None
    notes: list[dict]
    kpis: dict
