"""Alarms, operational events, activity log, shift notes and reports."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKeyMixin, utcnow
from app.models.accounts import JSONType


class Alarm(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "alarms"
    __table_args__ = (
        Index("ix_alarms_house_active", "house_id", "recovered_at"),
        Index("ix_alarms_house_raised", "house_id", "raised_at"),
        Index("ix_alarms_house_level", "house_id", "level"),
        Index("ix_alarms_next_repeat", "next_repeat_at"),
        # one active alarm record per parameter
        Index("uq_alarms_active_parameter", "parameter_id", unique=True, postgresql_where=text("is_active"), sqlite_where=text("is_active = 1")),
    )

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False)
    parameter_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("house_parameters.id", ondelete="RESTRICT"), nullable=False, index=True)
    parameter_code: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    level: Mapped[str] = mapped_column(String(16), nullable=False)  # warn | alarm
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    message: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    raised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acked_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    acked_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    recovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    recovery_cause: Mapped[str | None] = mapped_column(String(64), nullable=True)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    snapshot_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    # Repeats of the notification fan-out while an alarm stays active and unacknowledged.
    repeat_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_repeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_repeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    repeat_stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    repeat_stop_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)


class OperationalEvent(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "operational_events"
    __table_args__ = (Index("ix_operational_events_house_created", "house_id", "created_at"),)

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False)
    parameter_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("house_parameters.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="info")
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="info")  # info | ok | warn | alarm
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    message: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ActivityLog(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "activity_log"
    __table_args__ = (Index("ix_activity_log_created", "created_at"), Index("ix_activity_log_house", "house_id", "created_at"))

    house_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("boiler_houses.id", ondelete="SET NULL"), nullable=True)
    type: Mapped[str] = mapped_column(String(32), nullable=False, default="system")  # control | ack | note | skud | alarm | system | auth
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    text: Mapped[str] = mapped_column(String(1024), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ShiftNote(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "shift_notes"

    house_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("boiler_houses.id", ondelete="SET NULL"), nullable=True)
    author_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    author_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    author_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    text: Mapped[str] = mapped_column(String(2000), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)


class Report(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "reports"

    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="shift")
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Yekaterinburg")
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)


class ShiftHandover(UUIDPrimaryKeyMixin, Base):
    """Acceptance (приём) and handover (передача) of a duty shift.

    A shift has one acceptance and one handover at most; the shift report (kind="shift", state="handover")
    is attached to the handover record. Times are stored in UTC.
    """

    __tablename__ = "shift_handovers"
    __table_args__ = (
        CheckConstraint("kind IN ('accept', 'handover')", name="kind"),
        CheckConstraint("state IN ('draft', 'accepted', 'handed_over')", name="state"),
        Index("ix_shift_handovers_house_created", "house_id", "created_at"),
        Index("ix_shift_handovers_shift_start", "shift_start"),
        Index("ix_shift_handovers_period", "period_start", "period_end"),
    )

    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="accept")  # accept | handover
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")  # draft | accepted | handed_over
    house_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("boiler_houses.id", ondelete="SET NULL"), nullable=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    user_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    user_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    shift_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    shift_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Yekaterinburg")
    comment: Mapped[str] = mapped_column(String(2000), nullable=False, default="")
    notes: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    checklists: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    summary: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    report_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("reports.id", ondelete="SET NULL"), nullable=True)
    received_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    received_by_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
