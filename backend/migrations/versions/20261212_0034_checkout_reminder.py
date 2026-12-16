"""shift_periods.checkout_reminder_sent_at：这一段的签退提醒发过的时刻，空 = 没发过

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-12
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("shift_periods",
                  sa.Column("checkout_reminder_sent_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("shift_periods", "checkout_reminder_sent_at")
