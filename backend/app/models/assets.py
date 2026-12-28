"""Boiler houses, boilers and turbines."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, utcnow


class BoilerHouse(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "boiler_houses"

    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    short_name: Mapped[str] = mapped_column(String(95), nullable=False)
    address: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    map_x: Mapped[float | None] = mapped_column(Float, nullable=True)
    map_y: Mapped[float | None] = mapped_column(Float, nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Yekaterinburg")
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="normal")
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="normal")
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Boiler(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "boilers"
    __table_args__ = (UniqueConstraint("house_id", "code", name="uq_boilers_house_code"),)

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    serial_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    nominal_thermal_power_mw: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    nominal_electric_power_kw: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    load_share: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Turbine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "turbines"
    __table_args__ = (UniqueConstraint("house_id", "code", name="uq_turbines_house_code"),)

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    rated_power_kw: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="reserve")
    generation_kw: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    coverage_percent: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
