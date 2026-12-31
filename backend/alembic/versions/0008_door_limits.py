"""Remote door opening restrictions: access point limits and employee schedule flag.

Revision ID: 0008_door_limits
Revises: 0007_shift_handover
Create Date: 2027-01-01
"""
from alembic import op
import sqlalchemy as sa

revision = "0008_door_limits"
down_revision = "0007_shift_handover"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("access_points", sa.Column("access_group", sa.String(64), nullable=False, server_default=""))
    op.add_column("access_points", sa.Column("remote_open_blocked", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("access_points", sa.Column("remote_open_window_start", sa.String(5), nullable=True))
    op.add_column("access_points", sa.Column("remote_open_window_end", sa.String(5), nullable=True))
    op.add_column("users", sa.Column("has_schedule", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("users", sa.Column("access_group", sa.String(64), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("users", "access_group")
    op.drop_column("users", "has_schedule")
    op.drop_column("access_points", "remote_open_window_end")
    op.drop_column("access_points", "remote_open_window_start")
    op.drop_column("access_points", "remote_open_blocked")
    op.drop_column("access_points", "access_group")
