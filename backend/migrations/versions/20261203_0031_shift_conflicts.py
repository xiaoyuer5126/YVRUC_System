"""岗位冲突：shift_conflicts 存同一活动里手动设的「不能同时报」的一对场次

编辑态的结构快照（activities.editing_snapshot）里多一项 conflicts，正在编辑的
活动补上进入编辑时的样子（那时还没有冲突，即空表），放弃改动才还原得了。

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-03
"""
from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "shift_conflicts",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("activity_id", sa.String(length=32), nullable=False),
        sa.Column("shift_a_id", sa.String(length=32), nullable=False),
        sa.Column("shift_b_id", sa.String(length=32), nullable=False),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["activity_id"], ["activities.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["shift_a_id"], ["shifts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["shift_b_id"], ["shifts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_shift_conflicts_activity_id"), "shift_conflicts",
                    ["activity_id"], unique=False)
    op.create_index(op.f("ix_shift_conflicts_shift_a_id"), "shift_conflicts",
                    ["shift_a_id"], unique=False)
    op.create_index(op.f("ix_shift_conflicts_shift_b_id"), "shift_conflicts",
                    ["shift_b_id"], unique=False)
    op.create_index("ux_shift_conflict_pair", "shift_conflicts",
                    ["shift_a_id", "shift_b_id"], unique=True)

    conn = op.get_bind()
    rows = conn.execute(sa.text(
        "SELECT id, editing_snapshot FROM activities "
        "WHERE editing_snapshot IS NOT NULL")).all()
    for act_id, snap in rows:
        if isinstance(snap, str):
            snap = json.loads(snap)
        if not isinstance(snap, dict):
            continue
        snap["conflicts"] = []
        conn.execute(sa.text("UPDATE activities SET editing_snapshot = CAST(:s AS json) "
                             "WHERE id = :i"),
                     {"s": json.dumps(snap, ensure_ascii=False), "i": act_id})


def downgrade() -> None:
    op.drop_index("ux_shift_conflict_pair", table_name="shift_conflicts")
    op.drop_index(op.f("ix_shift_conflicts_shift_b_id"), table_name="shift_conflicts")
    op.drop_index(op.f("ix_shift_conflicts_shift_a_id"), table_name="shift_conflicts")
    op.drop_index(op.f("ix_shift_conflicts_activity_id"), table_name="shift_conflicts")
    op.drop_table("shift_conflicts")
