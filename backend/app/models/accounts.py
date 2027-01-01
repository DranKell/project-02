"""Accounts, refresh sessions, house access, audit log, integration credentials."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, false, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, utcnow

JSONType = JSON().with_variant(JSONB(), "postgresql")


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"

    login: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    role: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Specialist alarm calling: a phone number and a flag. SPECIALIST users are not dashboard/monitoring participants.
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    alarm_call_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Escalation ring for alarm calling of SPECIALIST users: main (first ring), backup (second ring), ...
    call_level: Mapped[str] = mapped_column(String(32), nullable=False, default="main")
    # Is there a schedule entry for this user at all: when the schedule is maintained, an employee who is not on
    # shift/duty cannot open doors remotely (section 11); an employee with an empty schedule is not restricted by time.
    has_schedule: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # Access group for remote door opening (empty = no group restriction; filled = must match the point's group).
    access_group: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    __table_args__ = (Index("ix_auth_sessions_user_active", "user_id", "revoked_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    realm: Mapped[str] = mapped_column(String(16), nullable=False)
    refresh_hash: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    family_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    rotated_from_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)


class UserHouseAccess(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "user_house_access"
    __table_args__ = (UniqueConstraint("user_id", "house_id", name="uq_user_house_access_user_house"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    house_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False, index=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_created", "created_at"),
        Index("ix_audit_log_entity", "entity_type", "entity_id"),
        Index("ix_audit_log_actor", "actor_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_login: Mapped[str | None] = mapped_column(String(128), nullable=True)
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    action: Mapped[str] = mapped_column(String(96), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    house_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True, index=True)
    before_data: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    after_data: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class IntegrationCredential(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "integration_credentials"

    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    scopes: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    house_ids: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Monitoring of the data source (section 10 of README): heartbeat, last accepted telemetry, error diagnostics.
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_telemetry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Request/data counters (no secrets are stored here).
    request_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    auth_failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    heartbeat_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    telemetry_batches: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    samples_accepted: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    samples_rejected: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Alert "нет данных с ПЛК": state ok | no_data, raised/resolved timestamps.
    monitor_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    no_data_timeout_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    alert_state: Mapped[str] = mapped_column(String(16), nullable=False, default="ok", server_default="ok")
    alert_raised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    alert_resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
