"""签到码的「调整签到对象」：取消的那一行记下取消时间

checkin_tasks.removed_at：一张码可以生成后再增减签到对象。取消的行不删
（签到记录还挂在它下面，组里第一行还决定二维码），留在组里标上取消时间。

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-31
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("checkin_tasks",
                  sa.Column("removed_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("checkin_tasks", "removed_at")
