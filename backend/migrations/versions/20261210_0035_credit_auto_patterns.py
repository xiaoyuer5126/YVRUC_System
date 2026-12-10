"""学分认定批次加开放范围（学号通配写法列表），已有批次取空列表

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("credit_batches", sa.Column("auto_patterns", sa.JSON(), nullable=False,
                                              server_default=sa.text("'[]'::json")))
    op.alter_column("credit_batches", "auto_patterns", server_default=None)


def downgrade() -> None:
    op.drop_column("credit_batches", "auto_patterns")
