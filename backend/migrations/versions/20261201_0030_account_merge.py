"""users 加 merged_into_id（学号变更后旧账号指向新账号）与 score_since（提示分起算时刻）

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-01
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("merged_into_id", sa.String(length=32), nullable=True))
    op.add_column("users", sa.Column("score_since", sa.DateTime(), nullable=True))
    op.create_index(op.f("ix_users_merged_into_id"), "users", ["merged_into_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_users_merged_into_id"), table_name="users")
    op.drop_column("users", "score_since")
    op.drop_column("users", "merged_into_id")
