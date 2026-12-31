"""Shift and duty schedule entries: who works when, and who is the on-duty specialist first in line."""
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ScheduleEntry(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A scheduled work shift (смена) or duty (дежурство) of a user.

    ``house_id`` is NULL for an all-objects entry. Times are stored in UTC; the API interprets naive input in
    ``SHIFT_TIMEZONE`` and renders local times for the admin panel.
    """

    __tablename__ = "schedule_entries"
    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="period"),
        CheckConstraint("kind IN ('shift', 'duty')", name="kind"),
        Index("ix_schedule_entries_period", "starts_at", "ends_at"),
        Index("ix_schedule_entries_user_period", "user_id", "starts_at", "ends_at"),
        Index("ix_schedule_entries_house_period", "house_id", "starts_at", "ends_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    house_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="shift")  # shift | duty
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    note: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
