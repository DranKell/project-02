"""Access control: controllers, access points, people, cards, grants, events, visits, commands."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, false, text, true
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, utcnow
from app.models.accounts import JSONType


class AccessController(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "access_controllers"
    __table_args__ = (UniqueConstraint("house_id", "code", name="uq_access_controllers_house_code"),)

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    vendor: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    adapter_type: Mapped[str] = mapped_column(String(32), nullable=False, default="simulator")  # simulator | perco | webhook
    connection_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    connection_state: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")  # online | offline | unknown
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(255), nullable=True)


class AccessPoint(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "access_points"
    __table_args__ = (
        UniqueConstraint("house_id", "code", name="uq_access_points_house_code"),
        CheckConstraint("default_open_seconds >= 1 AND default_open_seconds <= 30", name="open_seconds_range"),
    )

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False, index=True)
    controller_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("access_controllers.id", ondelete="CASCADE"), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="door")  # door | turnstile | gate
    location: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    remote_open_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    default_open_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    connection_state: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    lock_state: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    door_state: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lock_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    # Remote door opening restrictions (section 11): access group, explicit prohibition and allowed time window.
    access_group: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    remote_open_blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    remote_open_window_start: Mapped[str | None] = mapped_column(String(5), nullable=True)
    remote_open_window_end: Mapped[str | None] = mapped_column(String(5), nullable=True)


class Person(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "people"

    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    position: Mapped[str | None] = mapped_column(String(255), nullable=True)
    organization: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class AccessCard(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "access_cards"

    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), nullable=False, index=True)
    card_hash: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    card_masked: Mapped[str] = mapped_column(String(32), nullable=False, default="****")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AccessGrant(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "access_grants"
    __table_args__ = (UniqueConstraint("card_id", "access_point_id", name="uq_access_grants_card_point"),)

    card_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("access_cards.id", ondelete="CASCADE"), nullable=False, index=True)
    access_point_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("access_points.id", ondelete="CASCADE"), nullable=False, index=True)
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class AccessEvent(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "access_events"
    __table_args__ = (
        UniqueConstraint("controller_id", "external_event_id", name="uq_access_events_controller_external"),
        Index("ix_access_events_house_ts", "house_id", "event_ts"),
        Index("ix_access_events_point_ts", "access_point_id", "event_ts"),
        Index("ix_access_events_result_ts", "result", "event_ts"),
    )

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False)
    controller_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("access_controllers.id", ondelete="RESTRICT"), nullable=False)
    access_point_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("access_points.id", ondelete="RESTRICT"), nullable=False)
    person_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("people.id", ondelete="SET NULL"), nullable=True)
    external_event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    direction: Mapped[str] = mapped_column(String(16), nullable=False, default="in")  # in | out | none
    result: Mapped[str] = mapped_column(String(16), nullable=False, default="denied")  # granted | denied
    method: Mapped[str] = mapped_column(String(32), nullable=False, default="card")
    cause: Mapped[str | None] = mapped_column(String(128), nullable=True)
    event_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw_payload: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    is_anomaly: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    anomaly_note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class Visit(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "visits"
    __table_args__ = (
        Index("ix_visits_house_open", "house_id", "exited_at"),
        Index("ix_visits_person_house", "person_id", "house_id", "exited_at"),
        # one open visit per person and boiler house
        Index("uq_visits_open_person_house", "person_id", "house_id", unique=True, postgresql_where=text("exited_at IS NULL"), sqlite_where=text("exited_at IS NULL")),
        Index("ix_visits_opened_at", "opened_at"),
        Index("ix_visits_person_open", "person_id", postgresql_where=text("exited_at IS NULL"), sqlite_where=text("exited_at IS NULL")),
        Index("ix_visits_exit_recent", "house_id", "exited_at"),
    )

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False)
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    entered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    entry_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("access_events.id", ondelete="SET NULL"), nullable=True)
    exit_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("access_events.id", ondelete="SET NULL"), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class DoorCommand(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "door_commands"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_door_commands_idempotency"),
        Index("ix_door_commands_point_created", "access_point_id", "created_at"),
    )

    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False, index=True)
    access_point_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("access_points.id", ondelete="RESTRICT"), nullable=False)
    controller_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("access_controllers.id", ondelete="RESTRICT"), nullable=False)
    command: Mapped[str] = mapped_column(String(16), nullable=False)  # open | close
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="requested")
    requested_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    requested_by_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    reason: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    open_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    external_command_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
