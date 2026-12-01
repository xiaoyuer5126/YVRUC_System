"""users.legal_version / legal_agreed_at: 用户协议与隐私政策的同意记录

已有用户补成空版本（没同意过），下次进平台时弹窗请他同意。

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-01
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 先带默认值把已有行补成空串，再去掉默认值，和模型一致（由 ORM 填 default）
    op.add_column("users",
                  sa.Column("legal_version", sa.String(length=32), nullable=False,
                            server_default=""))
    op.alter_column("users", "legal_version", server_default=None)
    op.add_column("users", sa.Column("legal_agreed_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "legal_agreed_at")
    op.drop_column("users", "legal_version")
