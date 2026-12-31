"""Alarm notification repeats, delivery-to-alarm link and call close reason.

Revision ID: 0006_alarm_repeats
Revises: 0005_schedule
Create Date: 2026-12-31
"""
from alembic import op
import sqlalchemy as sa

revision = "0006_alarm_repeats"
down_revision = "0005_schedule"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Alarm repeat state (unacknowledged active alarms are repeatedly notified until acked/recovered).
    op.add_column("alarms", sa.Column("repeat_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("alarms", sa.Column("next_repeat_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alarms", sa.Column("last_repeat_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alarms", sa.Column("repeat_stopped_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alarms", sa.Column("repeat_stop_reason", sa.String(64), nullable=True))
    op.create_index("ix_alarms_next_repeat", "alarms", ["next_repeat_at"])

    # Direct alarm link and repeat cycle index of deliveries.
    op.add_column("notification_deliveries", sa.Column("alarm_id", sa.Uuid(), nullable=True))
    op.add_column("notification_deliveries", sa.Column("repeat_index", sa.Integer(), nullable=False, server_default="0"))
    op.create_foreign_key("fk_notification_deliveries_alarm", "notification_deliveries", "alarms", ["alarm_id"], ["id"], ondelete="SET NULL")
    op.create_index("ix_notification_deliveries_alarm", "notification_deliveries", ["alarm_id", "repeat_index"])

    # External stop reason of the sequential call escalation.
    op.add_column("alarm_calls", sa.Column("close_reason", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("alarm_calls", "close_reason")
    op.drop_index("ix_notification_deliveries_alarm", table_name="notification_deliveries")
    op.drop_constraint("fk_notification_deliveries_alarm", "notification_deliveries", type_="foreignkey")
    op.drop_column("notification_deliveries", "repeat_index")
    op.drop_column("notification_deliveries", "alarm_id")
    op.drop_index("ix_alarms_next_repeat", table_name="alarms")
    op.drop_column("alarms", "repeat_stop_reason")
    op.drop_column("alarms", "repeat_stopped_at")
    op.drop_column("alarms", "last_repeat_at")
    op.drop_column("alarms", "next_repeat_at")
    op.drop_column("alarms", "repeat_count")
