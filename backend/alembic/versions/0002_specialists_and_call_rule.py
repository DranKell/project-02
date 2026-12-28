"""Specialist alarm calling: user phone + alarm_call_enabled, delivery last_message, default call rule.

Revision ID: 0002_specialists_call
Revises: 0001_initial
Create Date: 2026-12-29
"""
import uuid
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0002_specialists_call"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    op.add_column("users", sa.Column("phone", sa.String(32), nullable=True))
    op.add_column("users", sa.Column("alarm_call_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))

    op.add_column("notification_deliveries", sa.Column("last_message", sa.String(512), nullable=True))

    # Default alarm calling rule (enabled, but the MikoPBX adapter itself is disabled by default).
    rules = sa.table(
        "notification_rules",
        sa.column("id", sa.Uuid()),
        sa.column("code", sa.String()),
        sa.column("name", sa.String()),
        sa.column("event_type", sa.String()),
        sa.column("enabled", sa.Boolean()),
        sa.column("channels", JSON),
        sa.column("recipients", sa.Text()),
        sa.column("template", sa.Text()),
        sa.column("throttle_seconds", sa.Integer()),
        sa.column("updated_by", sa.Uuid()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    exists = bind.execute(sa.select(rules.c.id).where(rules.c.code == "call")).first()
    if exists is None:
        now = datetime.now(timezone.utc)
        bind.execute(
            rules.insert().values(
                id=uuid.uuid4(),
                code="call",
                name="Обзвон специалистов при аварии",
                event_type="alarm",
                enabled=True,
                channels=["miko_pbx"],
                recipients="",
                template="{title}: {message} · {house}",
                throttle_seconds=120,
                updated_by=None,
                created_at=now,
                updated_at=now,
            )
        )
    _ = is_pg


def downgrade() -> None:
    bind = op.get_bind()
    rules = sa.table("notification_rules", sa.column("code", sa.String()))
    bind.execute(rules.delete().where(rules.c.code == "call"))
    op.drop_column("notification_deliveries", "last_message")
    op.drop_column("users", "alarm_call_enabled")
    op.drop_column("users", "phone")
