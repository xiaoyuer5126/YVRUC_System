"""positions.group_qr：岗位群二维码（一张 activity_qr 文件的编号），空 = 不设

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("positions", sa.Column("group_qr", sa.String(length=32),
                                         nullable=False, server_default=""))
    op.alter_column("positions", "group_qr", server_default=None)


def downgrade() -> None:
    op.drop_column("positions", "group_qr")
