"""Energy readings and aggregates."""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKeyMixin, utcnow


class EnergyReading(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "energy_readings"
    __table_args__ = (Index("ix_energy_readings_house_ts", "house_id", "reading_ts"),)

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False)
    boiler_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("boilers.id", ondelete="SET NULL"), nullable=True)
    reading_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    electric_power_kw: Mapped[float | None] = mapped_column(Float, nullable=True)
    thermal_power_gcalh: Mapped[float | None] = mapped_column(Float, nullable=True)
    gas_m3h: Mapped[float | None] = mapped_column(Float, nullable=True)
    specific_gas: Mapped[float | None] = mapped_column(Float, nullable=True)
    efficiency_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    makeup_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    shift_kwh: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="calculated")  # measured | calculated | simulated
    turbine_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    turbine_generation_kw: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class EnergyAggregate(Base):
    __tablename__ = "energy_aggregates"
    __table_args__ = (
        Index("ix_energy_aggregates_house_bucket", "house_id", "bucket_start"),
        Index("uq_energy_aggregates_house_boiler_bucket", "house_id", "boiler_id", "bucket_start", unique=True),
    )

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="RESTRICT"), primary_key=True)
    boiler_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("boilers.id", ondelete="SET NULL"), primary_key=True, nullable=True)
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    electric_kwh: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    thermal_gcal: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    gas_m3: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    turbine_kwh: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="calculated")
    bucket_start_key: Mapped[str] = mapped_column(String(40), nullable=False, default="")
