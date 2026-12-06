"""发布方式：activities.auto_publish（布尔）换成 publish_mode + publish_at

publish_mode 取 auto（通过后立即发布）/ scheduled（定时发布）/ manual（通过后
手动发布）；publish_at 是定时发布的时刻，只在 scheduled 时有值。
已有的行：auto_publish 为真记 auto，为假记 manual。

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-06
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("activities", sa.Column("publish_mode", sa.String(length=16),
                                          nullable=True))
    op.add_column("activities", sa.Column("publish_at", sa.DateTime(), nullable=True))
    op.execute("UPDATE activities SET publish_mode = "
               "CASE WHEN auto_publish THEN 'auto' ELSE 'manual' END")
    op.alter_column("activities", "publish_mode", nullable=False)
    op.drop_column("activities", "auto_publish")


def downgrade() -> None:
    op.add_column("activities", sa.Column("auto_publish", sa.Boolean(), nullable=True))
    op.execute("UPDATE activities SET auto_publish = (publish_mode <> 'manual')")
    op.alter_column("activities", "auto_publish", nullable=False)
    op.drop_column("activities", "publish_at")
    op.drop_column("activities", "publish_mode")
