"""Camera background healthcheck: consecutive failures and next check time (exponential backoff).

Revision ID: 0003_camera_health
Revises: 0002_specialists_call
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa

revision = "0003_camera_health"
down_revision = "0002_specialists_call"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("cameras", sa.Column("health_failures", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("cameras", sa.Column("last_health_check_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("cameras", sa.Column("next_health_check_at", sa.DateTime(timezone=True), nullable=True))
    # Existing cameras are checked by the next background pass immediately (SQLite/PostgreSQL portable).
    op.execute(sa.text("UPDATE cameras SET next_health_check_at = CURRENT_TIMESTAMP"))


def downgrade() -> None:
    op.drop_column("cameras", "next_health_check_at")
    op.drop_column("cameras", "last_health_check_at")
    op.drop_column("cameras", "health_failures")
