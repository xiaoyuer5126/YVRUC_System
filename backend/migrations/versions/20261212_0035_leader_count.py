"""一个组可以有多位组长，并能按报名意愿自动设上

positions.leader_count：本组要几位组长（1～20），勾了「需要组长」时生效
positions.leader_auto：是否按报名意愿自动设置组长
enrollments.leader_unset：管理者手动撤过他的组长身份，自动设组长时跳过他

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-12
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 已有的岗位组都是一位组长，已有的报名都没被撤过组长：server_default
    # 把存量行填上，填完去掉默认值，让插入必须显式给值（口径同模型）
    op.add_column("positions", sa.Column("leader_count", sa.Integer(),
                                         nullable=False, server_default="1"))
    op.alter_column("positions", "leader_count", server_default=None)
    op.add_column("positions", sa.Column("leader_auto", sa.Boolean(),
                                         nullable=False,
                                         server_default=sa.false()))
    op.alter_column("positions", "leader_auto", server_default=None)
    op.add_column("enrollments", sa.Column("leader_unset", sa.Boolean(),
                                           nullable=False,
                                           server_default=sa.false()))
    op.alter_column("enrollments", "leader_unset", server_default=None)


def downgrade() -> None:
    op.drop_column("enrollments", "leader_unset")
    op.drop_column("positions", "leader_auto")
    op.drop_column("positions", "leader_count")
