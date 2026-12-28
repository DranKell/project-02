"""Common schema helpers."""
from datetime import datetime, timezone
from typing import Any, Generic, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErrorBody(BaseModel):
    code: str
    message: str
    details: list[Any] = Field(default_factory=list)
    request_id: str | None = None


class ErrorEnvelope(BaseModel):
    error: ErrorBody


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    page_size: int = 50


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_utc(dt: datetime | None) -> str | None:
    v = ensure_utc(dt)
    return v.isoformat().replace("+00:00", "Z") if v else None


class UTCModel(BaseModel):
    """Model that serializes naive database datetimes as UTC ISO 8601."""
    model_config = ConfigDict(from_attributes=True)

    @staticmethod
    def _utc(v: datetime | None) -> datetime | None:
        return ensure_utc(v)


COMMON_ERROR_RESPONSES = {
    400: {"model": ErrorEnvelope, "description": "Некорректный запрос"},
    401: {"model": ErrorEnvelope, "description": "Требуется аутентификация"},
    403: {"model": ErrorEnvelope, "description": "Недостаточно прав"},
    404: {"model": ErrorEnvelope, "description": "Объект не найден"},
    409: {"model": ErrorEnvelope, "description": "Конфликт данных"},
    422: {"model": ErrorEnvelope, "description": "Ошибка валидации"},
}


def uuid_str(v: UUID | str | None) -> str | None:
    return str(v) if v is not None else None
