"""Parameter definitions, house parameters, current values, raw samples and aggregates."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, utcnow


class ParameterDefinition(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "parameter_definitions"

    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    data_type: Mapped[str] = mapped_column(String(16), nullable=False, default="number")
    default_decimals: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)


class HouseParameter(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "house_parameters"
    __table_args__ = (
        UniqueConstraint("house_id", "code", name="uq_house_parameters_house_code"),
        Index("ix_house_parameters_house_order", "house_id", "sort_order"),
    )

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False, index=True)
    boiler_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("boilers.id", ondelete="SET NULL"), nullable=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    data_type: Mapped[str] = mapped_column(String(16), nullable=False, default="number")
    decimals: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source_tag: Mapped[str] = mapped_column(String(128), nullable=False)
    min_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    warn_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    warn_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    alarm_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    alarm_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    base_value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    simulator_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="real")  # real | simulated


class TelemetryCurrent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "telemetry_current"
    __table_args__ = (UniqueConstraint("parameter_id", name="uq_telemetry_current_parameter"),)

    parameter_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("house_parameters.id", ondelete="CASCADE"), nullable=False, index=True)
    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False, index=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    quality: Mapped[str] = mapped_column(String(16), nullable=False, default="good")
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="normal")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="simulator")
    source_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TelemetrySample(Base):
    """Time-partitioned raw telemetry. Time columns are part of the primary key."""
    __tablename__ = "telemetry_samples"
    __table_args__ = (
        Index("ix_telemetry_samples_param_ts", "parameter_id", "source_ts"),
        Index("ix_telemetry_samples_house_ts", "house_id", "source_ts"),
        {"postgresql_partition_by": "RANGE (source_ts)"},
    )

    parameter_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("house_parameters.id", ondelete="RESTRICT"), primary_key=True)
    source_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    quality: Mapped[str] = mapped_column(String(16), nullable=False, default="good")
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="normal")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="simulator")
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0, primary_key=True)


class TelemetryAggregate(Base):
    __tablename__ = "telemetry_aggregates"
    __table_args__ = (
        Index("ix_telemetry_aggregates_param_bucket", "parameter_id", "bucket_start"),
        Index("ix_telemetry_aggregates_house_bucket", "house_id", "bucket_start"),
    )

    parameter_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("house_parameters.id", ondelete="RESTRICT"), primary_key=True)
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False)
    interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    min_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
