"""Admin API schemas: users, boiler houses, full creation, children, audit, definitions, people."""
import re
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.exceptions import ValidationError
from app.schemas.common import ORMModel, StrictModel

CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,31}$")
TG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")


def _check_order(obj):
    pairs = [("min_value", "alarm_low"), ("alarm_low", "warn_low"), ("warn_low", "warn_high"), ("warn_high", "alarm_high"), ("alarm_high", "max_value")]
    for lo, hi in pairs:
        a, b = getattr(obj, lo), getattr(obj, hi)
        if a is not None and b is not None and a > b:
            raise ValueError(f"Нарушен порядок порогов: {lo} > {hi}")
    if obj.min_value is not None and obj.max_value is not None and obj.min_value >= obj.max_value:
        raise ValueError("min_value должен быть меньше max_value")
    return obj


# ---------------- Users ----------------
USER_ROLES = ("ADMIN", "SUPERVISOR", "DISPATCHER", "OBSERVER", "SPECIALIST")


class UserCreateRequest(StrictModel):
    login: str = Field(min_length=2, max_length=128, pattern=r"^[A-Za-z0-9_.@\-]+$")
    # Password is required for interactive roles; a SPECIALIST (alarm calls only) may be created without it.
    password: str | None = Field(default=None, min_length=8, max_length=256)
    full_name: str = Field(min_length=1, max_length=255)
    role: Literal["ADMIN", "SUPERVISOR", "DISPATCHER", "OBSERVER", "SPECIALIST"]
    is_active: bool = True
    # Alarm calling: phone number and opt-in flag (used for SPECIALIST users, optional for others).
    phone: str | None = Field(default=None, max_length=32)
    alarm_call_enabled: bool = False
    # Escalation ring for alarm calling (SPECIALIST): "main" — first ring, "backup" — second ring, ...
    call_level: str = Field(default="main", max_length=32)
    # Whether the employee has a work schedule (смены/дежурства): when false, remote door opening is not
    # restricted by time (no schedule is maintained for this employee, section 11).
    has_schedule: bool = False
    # Access group for remote door opening: when both the employee and an access point have a group set,
    # a mismatch is rejected (403 DOOR_ACCESS_GROUP_FORBIDDEN); empty = no group restriction.
    access_group: str = Field(default="", max_length=64)
    # Require the user to replace the initial password on first sign-in before accessing protected endpoints.
    must_change_password: bool = False

    @model_validator(mode="after")
    def _password_required(self):
        if self.role != "SPECIALIST" and not self.password:
            raise ValueError("Для этой роли пароль обязателен (минимум 8 символов)")
        return self


class UserUpdateRequest(StrictModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=255)
    role: Literal["ADMIN", "SUPERVISOR", "DISPATCHER", "OBSERVER", "SPECIALIST"] | None = None
    is_active: bool | None = None
    phone: str | None = Field(default=None, max_length=32)
    alarm_call_enabled: bool | None = None
    call_level: str | None = Field(default=None, max_length=32)
    has_schedule: bool | None = None
    access_group: str | None = Field(default=None, max_length=64)


class PasswordResetRequest(StrictModel):
    new_password: str = Field(min_length=8, max_length=256)
    must_change_password: bool = True


class HouseAccessPut(StrictModel):
    house_ids: list[UUID]


class HouseAccessBulkRequest(StrictModel):
    """Массовое назначение котельных нескольким пользователям (админка: «Мои объекты» / поиск / массовое назначение)."""
    user_ids: list[UUID] = Field(min_length=1, max_length=500)
    house_ids: list[UUID] = Field(default_factory=list, max_length=500)
    mode: Literal["add", "remove", "replace"] = "add"


class UserOut(ORMModel):
    id: UUID
    login: str
    full_name: str
    role: str
    is_active: bool
    must_change_password: bool = False
    phone: str | None = None
    alarm_call_enabled: bool = False
    call_level: str = "main"
    has_schedule: bool = False
    access_group: str = ""
    last_login_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    house_ids: list[UUID] = []


# ---------------- Boiler houses ----------------
class BoilerCreate(StrictModel):
    code: str = Field(pattern=CODE_RE.pattern, max_length=32)
    name: str = Field(min_length=1, max_length=255)
    model: str | None = Field(default=None, max_length=255)
    serial_number: str | None = Field(default=None, max_length=128)
    nominal_thermal_power_mw: float = Field(default=0.0, ge=0, le=1000)
    nominal_electric_power_kw: float = Field(default=0.0, ge=0, le=100000)
    load_share: float = Field(default=0.0, ge=0, le=1)
    sort_order: int = 0
    is_active: bool = True


class BoilerUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    model: str | None = Field(default=None, max_length=255)
    serial_number: str | None = Field(default=None, max_length=128)
    nominal_thermal_power_mw: float | None = Field(default=None, ge=0, le=1000)
    nominal_electric_power_kw: float | None = Field(default=None, ge=0, le=100000)
    load_share: float | None = Field(default=None, ge=0, le=1)
    sort_order: int | None = None
    is_active: bool | None = None


class ParameterCreate(StrictModel):
    code: str = Field(pattern=CODE_RE.pattern, max_length=64)
    name: str = Field(min_length=1, max_length=255)
    unit: str = Field(default="", max_length=32)
    data_type: Literal["number"] = "number"
    decimals: int = Field(default=1, ge=0, le=4)
    source_tag: str = Field(pattern=TG_RE.pattern, max_length=128)
    min_value: float | None = None
    max_value: float | None = None
    warn_low: float | None = None
    warn_high: float | None = None
    alarm_low: float | None = None
    alarm_high: float | None = None
    base_value: float = 0.0
    boiler_code: str | None = Field(default=None, pattern=CODE_RE.pattern)
    sort_order: int = 0

    _check_order = model_validator(mode="after")(_check_order)


class ParameterUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    unit: str | None = Field(default=None, max_length=32)
    decimals: int | None = Field(default=None, ge=0, le=4)
    source_tag: str | None = Field(default=None, pattern=TG_RE.pattern, max_length=128)
    min_value: float | None = None
    max_value: float | None = None
    warn_low: float | None = None
    warn_high: float | None = None
    alarm_low: float | None = None
    alarm_high: float | None = None
    base_value: float | None = None
    boiler_code: str | None = None
    sort_order: int | None = None
    simulator_mode: Literal["real", "simulated"] | None = None

    @model_validator(mode="after")
    def _validate_partial(self):
        vals = {k: getattr(self, k) for k in ("min_value", "max_value", "warn_low", "warn_high", "alarm_low", "alarm_high")}
        if any(v is not None for v in vals.values()):
            _check_order(self)
        return self


class CameraConnection(StrictModel):
    url: str = Field(min_length=1, max_length=1024)
    username: str | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, max_length=255)


class CameraCreate(StrictModel):
    code: str = Field(pattern=CODE_RE.pattern, max_length=32)
    name: str = Field(min_length=1, max_length=255)
    location: str = Field(default="", max_length=255)
    protocol: Literal["rtsp", "onvif", "hls", "webrtc", "simulator"] = "rtsp"
    connection: CameraConnection
    sort_order: int = 0
    is_simulated: bool = True


class CameraUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    location: str | None = Field(default=None, max_length=255)
    protocol: Literal["rtsp", "onvif", "hls", "webrtc", "simulator"] | None = None
    connection: CameraConnection | None = None
    sort_order: int | None = None
    is_simulated: bool | None = None


class AccessControllerConnection(StrictModel):
    base_url: str = Field(min_length=1, max_length=1024)
    username: str | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, max_length=255)


class AccessControllerCreate(StrictModel):
    code: str = Field(pattern=CODE_RE.pattern, max_length=32)
    name: str = Field(min_length=1, max_length=255)
    vendor: str = Field(default="", max_length=64)
    adapter_type: Literal["simulator", "webhook", "perco"] = "simulator"
    connection: AccessControllerConnection


class AccessControllerUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    vendor: str | None = Field(default=None, max_length=64)
    adapter_type: Literal["simulator", "webhook", "perco"] | None = None
    connection: AccessControllerConnection | None = None


HHMM_RE = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"


class AccessPointCreate(StrictModel):
    code: str = Field(pattern=CODE_RE.pattern, max_length=32)
    name: str = Field(min_length=1, max_length=255)
    kind: Literal["door", "turnstile", "gate"] = "door"
    location: str = Field(default="", max_length=255)
    remote_open_enabled: bool = False
    default_open_seconds: int = Field(default=5, ge=1, le=30)
    sort_order: int = 0
    # Remote opening restrictions (section 11): group, explicit block, allowed window in SHIFT_TIMEZONE.
    access_group: str = Field(default="", max_length=64)
    remote_open_blocked: bool = False
    remote_open_window_start: str | None = Field(default=None, pattern=HHMM_RE)
    remote_open_window_end: str | None = Field(default=None, pattern=HHMM_RE)

    @model_validator(mode="after")
    def _window_pair(self):
        a, b = self.remote_open_window_start, self.remote_open_window_end
        if (a is None) != (b is None):
            raise ValueError("Укажите обе границы окна удалённого открытия (или ни одной)")
        if a is not None and b is not None and a == b:
            raise ValueError("Начало и конец окна не могут совпадать")
        return self


class AccessPointUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    kind: Literal["door", "turnstile", "gate"] | None = None
    location: str | None = Field(default=None, max_length=255)
    remote_open_enabled: bool | None = None
    default_open_seconds: int | None = Field(default=None, ge=1, le=30)
    sort_order: int | None = None
    access_group: str | None = Field(default=None, max_length=64)
    remote_open_blocked: bool | None = None
    remote_open_window_start: str | None = Field(default=None, pattern=HHMM_RE)
    remote_open_window_end: str | None = Field(default=None, pattern=HHMM_RE)

    @model_validator(mode="after")
    def _window_pair(self):
        a, b = self.remote_open_window_start, self.remote_open_window_end
        if a is not None and b is not None and a == b:
            raise ValueError("Начало и конец окна не могут совпадать")
        return self


class SkudBlock(StrictModel):
    controller: AccessControllerCreate
    access_points: list[AccessPointCreate] = Field(default_factory=list, max_length=500)


class TurbineCreate(StrictModel):
    code: str = Field(pattern=CODE_RE.pattern, max_length=32)
    name: str = Field(min_length=1, max_length=255)
    rated_power_kw: float = Field(gt=0, le=100000)
    state: Literal["reserve", "on"] = "reserve"
    model: str | None = Field(default=None, max_length=255)
    sort_order: int = 0


class BoilerHouseFullCreate(StrictModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={
        "examples": [{
            "code": "KT-013", "name": "Котельная №13 «Новая»", "short_name": "Новая", "address": "ул. Примерная, 13",
            "latitude": 56.83, "longitude": 60.60, "map_x": 640, "map_y": 280, "timezone": "Asia/Yekaterinburg",
            "description": "Новый объект диспетчеризации",
            "boilers": [
                {"code": "B01", "name": "Котёл №1", "model": "Указать модель", "serial_number": "SN-001",
                 "nominal_thermal_power_mw": 2.5, "nominal_electric_power_kw": 45, "load_share": 0.56},
                {"code": "B02", "name": "Котёл №2", "model": "Указать модель", "serial_number": "SN-002",
                 "nominal_thermal_power_mw": 2.0, "nominal_electric_power_kw": 40, "load_share": 0.44},
            ],
            "parameters": [
                {"code": "gas_pressure", "name": "Давление газа", "unit": "кПа", "data_type": "number", "decimals": 2,
                 "source_tag": "KT13.GAS.PRESSURE", "min_value": 1.0, "max_value": 4.4, "warn_low": 1.7, "warn_high": 3.4,
                 "alarm_low": 1.4, "alarm_high": 3.8, "base_value": 2.48, "boiler_code": None, "sort_order": 10},
                {"code": "gas_flow", "name": "Расход газа", "unit": "м³/ч", "data_type": "number", "decimals": 1,
                 "source_tag": "KT13.H.GAS_FLOW", "min_value": 0, "max_value": 5000, "warn_low": 0, "warn_high": 5000,
                 "alarm_low": 0, "alarm_high": 5000, "base_value": 1500, "boiler_code": None, "sort_order": 90},
            ],
            "cameras": [
                {"code": "CAM-B01", "name": "Котёл №1 · общий план", "location": "Котельный зал", "protocol": "rtsp",
                 "connection": {"url": "rtsp://192.168.10.51:554/Streaming/Channels/101", "username": "CHANGE_ME", "password": "CHANGE_ME"}, "sort_order": 10},
            ],
            "skud": {"controller": {"code": "ACS-01", "name": "Контроллер СКУД объекта", "vendor": "PERCo", "adapter_type": "simulator",
                                     "connection": {"base_url": "https://skud.example.internal", "username": "CHANGE_ME", "password": "CHANGE_ME"}},
                     "access_points": [{"code": "KP1", "name": "КПП-1 · центральный вход", "kind": "turnstile", "location": "Центральный вход",
                                        "remote_open_enabled": True, "default_open_seconds": 5}]},
            "turbine": None,
        }]
    })

    code: str = Field(pattern=CODE_RE.pattern, max_length=32)
    name: str = Field(min_length=1, max_length=255)
    short_name: str = Field(min_length=1, max_length=95)
    address: str = Field(default="", max_length=255)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    map_x: float | None = Field(default=None, ge=0, le=2000)
    map_y: float | None = Field(default=None, ge=0, le=2000)
    timezone: str = Field(default="Asia/Yekaterinburg", max_length=64)
    description: str | None = Field(default=None, max_length=2000)
    boilers: list[BoilerCreate] = Field(min_length=1, max_length=64)
    parameters: list[ParameterCreate] = Field(min_length=1, max_length=256)
    cameras: list[CameraCreate] = Field(default_factory=list, max_length=128)
    skud: SkudBlock | None = None
    turbine: TurbineCreate | None = None

    @field_validator("timezone")
    @classmethod
    def _tz_valid(cls, v: str) -> str:
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(v)
        except Exception as exc:
            raise ValueError("Неизвестный часовой пояс") from exc
        return v

    @model_validator(mode="after")
    def _check_children(self):
        errors: list[dict] = []
        def dup_codes(items, label, field="code"):
            seen = set()
            for i, it in enumerate(items):
                c = getattr(it, field)
                if c in seen:
                    errors.append({"loc": [label, i, field], "msg": f"Дублирующийся код: {c}", "type": "duplicate_code"})
                seen.add(c)
        dup_codes(self.boilers, "boilers")
        dup_codes(self.parameters, "parameters")
        dup_codes(self.cameras, "cameras")
        if self.skud:
            dup_codes(self.skud.access_points, "skud.access_points")
        boiler_codes = {b.code for b in self.boilers}
        for i, p in enumerate(self.parameters):
            if p.boiler_code is not None and p.boiler_code not in boiler_codes:
                errors.append({"loc": ["parameters", i, "boiler_code"], "msg": f"Котёл не найден: {p.boiler_code}", "type": "unknown_boiler"})
        tags = [(p.source_tag, p.boiler_code) for p in self.parameters]
        if len(tags) != len(set(tags)):
            for i, p in enumerate(self.parameters):
                if tags.count((p.source_tag, p.boiler_code)) > 1:
                    errors.append({"loc": ["parameters", i, "source_tag"], "msg": f"Дублирующийся source_tag: {p.source_tag}", "type": "duplicate_tag"})
        active = [b for b in self.boilers if b.is_active]
        if active:
            total = sum(b.load_share for b in active)
            if abs(total - 1.0) > 1e-4:
                errors.append({"loc": ["boilers"], "msg": f"Сумма долей нагрузки активных котлов должна быть 1.0 (сейчас {total:.4f})", "type": "load_share_sum"})
        if errors:
            raise ValidationError("Ошибка валидации дочерних записей", errors)
        return self


class BoilerHouseUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    short_name: str | None = Field(default=None, min_length=1, max_length=95)
    address: str | None = Field(default=None, max_length=255)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    map_x: float | None = Field(default=None, ge=0, le=2000)
    map_y: float | None = Field(default=None, ge=0, le=2000)
    timezone: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=2000)
    state: str | None = Field(default=None, max_length=32)


class TurbineUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    rated_power_kw: float | None = Field(default=None, gt=0, le=100000)
    state: Literal["reserve", "on"] | None = None
    model: str | None = Field(default=None, max_length=255)
    sort_order: int | None = None


class BoilerBulkItem(BoilerUpdate):
    code: str


class ParameterBulkItem(ParameterUpdate):
    code: str


class AccessPointBulkItem(AccessPointUpdate):
    code: str


class BulkEditBoilers(StrictModel):
    boilers: list[BoilerBulkItem] = Field(max_length=64)


class BulkEditParameters(StrictModel):
    parameters: list[ParameterBulkItem] = Field(max_length=256)


class BulkEditAccessPoints(StrictModel):
    access_points: list[AccessPointBulkItem] = Field(max_length=500)


class FullCreateResponse(BaseModel):
    id: UUID
    code: str
    version: int
    boilers: list[dict]
    parameters: list[dict]
    cameras: list[dict]
    access_controller: dict | None = None
    access_points: list[dict] = []
    turbine: dict | None = None
    warnings: list[str] = []


# ---------------- People / cards / grants ----------------
class PersonCreate(StrictModel):
    full_name: str = Field(min_length=1, max_length=255)
    position: str | None = Field(default=None, max_length=255)
    organization: str | None = Field(default=None, max_length=255)
    is_active: bool = True


class PersonUpdate(StrictModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=255)
    position: str | None = Field(default=None, max_length=255)
    organization: str | None = Field(default=None, max_length=255)
    is_active: bool | None = None


class AccessCardCreate(StrictModel):
    person_id: UUID
    card_number: str = Field(min_length=4, max_length=64)
    is_active: bool = True


class AccessGrantCreate(StrictModel):
    card_id: UUID
    access_point_id: UUID
    is_active: bool = True


class ParameterDefinitionCreate(StrictModel):
    code: str = Field(pattern=CODE_RE.pattern, max_length=64)
    name: str = Field(min_length=1, max_length=255)
    unit: str = Field(default="", max_length=32)
    data_type: Literal["number"] = "number"
    default_decimals: int = Field(default=1, ge=0, le=4)
    description: str | None = Field(default=None, max_length=512)


class TestConnectionResponse(BaseModel):
    id: UUID
    state: str
    message: str
    checked_at: datetime
    simulated: bool = False
    # 202 + pending=True while the probe runs in a background task; the result is picked up by polling the status.
    task_id: str | None = None
    pending: bool = False


# ---------------- Shift and duty schedule ----------------
class ScheduleEntryCreate(StrictModel):
    user_id: UUID
    house_id: UUID | None = None  # None = all boiler houses
    kind: Literal["shift", "duty"] = "shift"
    # Naive datetimes are interpreted in SHIFT_TIMEZONE (default Asia/Yekaterinburg); aware values are converted to UTC.
    starts_at: datetime
    ends_at: datetime
    note: str = Field(default="", max_length=500)


class ScheduleEntryUpdate(StrictModel):
    user_id: UUID | None = None
    house_id: UUID | None = None
    kind: Literal["shift", "duty"] | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    note: str | None = Field(default=None, max_length=500)


# ---------------- Integration source monitoring ----------------
class IntegrationSourceUpdate(StrictModel):
    is_active: bool | None = None
    monitor_enabled: bool | None = None
    no_data_timeout_seconds: int | None = Field(default=None, ge=1, le=86400)


class AuditRecordOut(ORMModel):
    id: UUID
    actor_id: UUID | None = None
    actor_login: str | None = None
    actor_role: str | None = None
    action: str
    entity_type: str
    entity_id: str | None = None
    house_id: UUID | None = None
    before_data: dict | None = None
    after_data: dict | None = None
    request_id: str | None = None
    correlation_id: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    created_at: datetime


# ---------------- Infrastructure ----------------
class ReencryptConnectionsRequest(StrictModel):
    dry_run: bool = False


class RevokeAllSessionsRequest(StrictModel):
    keep_current: bool = True
    reason: str = Field(default="security_rotation", min_length=2, max_length=64)
