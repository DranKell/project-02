"""Notification rules and delivery records."""
import uuid
from datetime import datetime
from typing import ClassVar

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, utcnow
from app.models.accounts import JSONType


class NotificationRule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "notification_rules"
    __table_args__ = (UniqueConstraint("code", name="uq_notification_rules_code"),)

    code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)  # alarm | warn | skud | energy
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    channels: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    recipients: Mapped[str] = mapped_column(Text, nullable=False, default="")
    template: Mapped[str] = mapped_column(Text, nullable=False, default="")
    throttle_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class NotificationDelivery(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "notification_deliveries"
    __table_args__ = (Index("ix_notification_deliveries_created", "created_at"), Index("ix_notification_deliveries_rule", "rule_id", "created_at"), Index("ix_notification_deliveries_call_state", "channel", "call_state"), Index("ix_notification_deliveries_alarm", "alarm_id", "repeat_index"))

    rule_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("notification_rules.id", ondelete="SET NULL"), nullable=True)
    house_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("boiler_houses.id", ondelete="SET NULL"), nullable=True)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    recipient: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    subject: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")  # pending | sent | failed | retrying
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Adapter response summary (for calls: e.g. "Originate queued, answer not confirmed"), never contains secrets.
    last_message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    # Call confirmation: answer/end from AMI events (None for non-call channels and for calls without confirmation).
    call_state: Mapped[str | None] = mapped_column(String(16), nullable=True)  # pending | answered | no_answer | busy | failed
    call_answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    call_ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    call_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    call_hangup_cause: Mapped[str | None] = mapped_column(String(64), nullable=True)
    escalation_level: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Deterministic order inside an escalation ring (on-duty specialist first, then call_level, by name).
    call_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    specialist_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Direct link to the alarm (preferred over the legacy tts_text/nearest-alarm fallback) and repeat cycle index:
    # 0 = initial notification, 1..N = repeat notification cycles for an unacknowledged active alarm.
    alarm_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("alarms.id", ondelete="SET NULL"), nullable=True)
    repeat_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    # Not a DB column: the spoken phrase handed to the miko_pbx TTS channel when the delivery is sent.
    tts_text: ClassVar[str | None] = None


class CallConfirmation(UUIDPrimaryKeyMixin, Base):
    """Answer confirmation of an alarm call: who really picked up the phone (from AMI events)."""

    __tablename__ = "call_confirmations"
    __table_args__ = (UniqueConstraint("delivery_id", name="uq_call_confirmations_delivery"),)

    delivery_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("notification_deliveries.id", ondelete="CASCADE"), nullable=False)
    house_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("boiler_houses.id", ondelete="SET NULL"), nullable=True)
    recipient: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    specialist_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    call_state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")  # pending | answered | no_answer | failed | busy
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hangup_cause: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=True)


class AlarmCall(UUIDPrimaryKeyMixin, Base):
    """Sequential escalation state of alarm calling per alarm: ring index, attempts and who answered."""

    __tablename__ = "alarm_calls"
    __table_args__ = (UniqueConstraint("alarm_id", name="uq_alarm_calls_alarm"),)

    alarm_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("alarms.id", ondelete="CASCADE"), nullable=False)
    house_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("boiler_houses.id", ondelete="SET NULL"), nullable=True)
    escalation_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="dialing")  # dialing | waiting | answered | exhausted | closed
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    answered_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    answered_delivery_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("notification_deliveries.id", ondelete="SET NULL"), nullable=True)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Why the call escalation was stopped externally: acked | recovered | downgraded | alarm_deleted.
    close_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

