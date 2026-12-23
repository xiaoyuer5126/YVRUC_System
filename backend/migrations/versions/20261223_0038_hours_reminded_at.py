"""活动上记下管理者上一次手动提醒未确认时长的时间

activities.hours_reminded_at：「提醒未确认的人」隔 30 分钟才能再点一次。

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-23
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("activities",
                  sa.Column("hours_reminded_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("activities", "hours_reminded_at")
