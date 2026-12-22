"""活动级报酬方式；培训彩排可选劳务；调整段可计入某一项

activities.pay_mode / pay_note：报酬方式（hours 只记志愿时长 / whole 整场统一选 /
position 按岗位分别选）与整场统一选时的劳务标准
shifts.pay_optional / pay_note：培训彩排的可选劳务
hours_segments.anchored / pay_optional / pay_note：手动加扣、核定、申诉调整段计入
哪一项，或不计入时能否单独选劳务

存量：有岗位开过可选劳务的活动设成按岗位分别选，其余只记志愿时长。已有的调整段
都算「没指定过」：本人只参加过一项的跟着那一项，多项的在时长表上标待指定。
培训彩排段上的劳务选择清掉：培训彩排此前没有劳务选项，记在上面的 pay 是跟着
服务岗位带过来的。

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-22
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def _add(table: str, column: sa.Column, default) -> None:
    # server_default 把存量行填上，填完去掉，插入必须显式给值（口径同模型）
    column.server_default = default
    op.add_column(table, column)
    op.alter_column(table, column.name, server_default=None)


def upgrade() -> None:
    _add("activities", sa.Column("pay_mode", sa.String(length=12),
                                 nullable=False), "hours")
    _add("activities", sa.Column("pay_note", sa.String(length=256),
                                 nullable=False), "")
    _add("shifts", sa.Column("pay_optional", sa.Boolean(), nullable=False),
         sa.false())
    _add("shifts", sa.Column("pay_note", sa.String(length=256),
                             nullable=False), "")
    _add("hours_segments", sa.Column("anchored", sa.Boolean(), nullable=False),
         sa.false())
    _add("hours_segments", sa.Column("pay_optional", sa.Boolean(),
                                     nullable=False), sa.false())
    _add("hours_segments", sa.Column("pay_note", sa.String(length=256),
                                     nullable=False), "")
    op.execute(
        "UPDATE activities SET pay_mode = 'position' WHERE id IN ("
        " SELECT s.activity_id FROM shifts s"
        " JOIN positions p ON p.shift_id = s.id"
        " WHERE p.pay_optional)")
    op.execute(
        "UPDATE hours_segments SET reward = '' WHERE kind = 'shift'"
        " AND shift_id IN (SELECT id FROM shifts WHERE kind <> 'service')")


def downgrade() -> None:
    op.drop_column("hours_segments", "pay_note")
    op.drop_column("hours_segments", "pay_optional")
    op.drop_column("hours_segments", "anchored")
    op.drop_column("shifts", "pay_note")
    op.drop_column("shifts", "pay_optional")
    op.drop_column("activities", "pay_note")
    op.drop_column("activities", "pay_mode")
