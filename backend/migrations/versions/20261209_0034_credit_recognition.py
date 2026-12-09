"""学分认定：认定批次、开放名单、管理人、志愿北京绑定、导入情况、导入明细

全是新表，不动已有数据。

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "credit_batches",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("deadline", sa.DateTime(), nullable=True),
        sa.Column("range_start", sa.Date(), nullable=False),
        sa.Column("range_end", sa.Date(), nullable=False),
        sa.Column("rule_count_on", sa.Boolean(), nullable=False),
        sa.Column("rule_count", sa.Integer(), nullable=False),
        sa.Column("rule_hours_on", sa.Boolean(), nullable=False),
        sa.Column("rule_hours", sa.Float(), nullable=False),
        sa.Column("rule_single_on", sa.Boolean(), nullable=False),
        sa.Column("rule_single_hours", sa.Float(), nullable=False),
        sa.Column("rule_single_times", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("opened_at", sa.DateTime(), nullable=True),
        sa.Column("closed_at", sa.DateTime(), nullable=True),
        sa.Column("reminded_for", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_credit_batches_status"), "credit_batches", ["status"])

    op.create_table(
        "credit_batch_students",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("batch_id", sa.String(length=32), nullable=False),
        sa.Column("student_id", sa.String(length=32), nullable=False),
        sa.Column("added_by", sa.String(length=32), nullable=True),
        sa.Column("added_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["batch_id"], ["credit_batches.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("batch_id", "student_id", name="uq_credit_batch_student"),
    )
    op.create_index(op.f("ix_credit_batch_students_batch_id"), "credit_batch_students",
                    ["batch_id"])
    op.create_index(op.f("ix_credit_batch_students_student_id"), "credit_batch_students",
                    ["student_id"])

    op.create_table(
        "credit_managers",
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("added_by", sa.String(length=32), nullable=True),
        sa.Column("added_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )

    op.create_table(
        "bv_bindings",
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("bv_uid", sa.String(length=32), nullable=False),
        sa.Column("bound_at", sa.DateTime(), nullable=False),
        sa.Column("bound_by", sa.String(length=32), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
        sa.UniqueConstraint("bv_uid"),
    )

    op.create_table(
        "credit_imports",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("batch_id", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("imported_at", sa.DateTime(), nullable=True),
        sa.Column("import_count", sa.Integer(), nullable=False),
        sa.Column("counted", sa.Integer(), nullable=False),
        sa.Column("counted_hours", sa.Float(), nullable=False),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("judged_at", sa.DateTime(), nullable=True),
        sa.Column("judged_by", sa.String(length=32), nullable=True),
        sa.ForeignKeyConstraint(["batch_id"], ["credit_batches.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("batch_id", "user_id", name="uq_credit_import"),
    )
    op.create_index(op.f("ix_credit_imports_batch_id"), "credit_imports", ["batch_id"])
    op.create_index(op.f("ix_credit_imports_user_id"), "credit_imports", ["user_id"])

    op.create_table(
        "credit_records",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("batch_id", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("source", sa.String(length=8), nullable=False),
        sa.Column("bv_record_id", sa.String(length=64), nullable=True),
        sa.Column("bv_activity_id", sa.String(length=64), nullable=False),
        sa.Column("activity_name", sa.String(length=255), nullable=False),
        sa.Column("org_name", sa.String(length=255), nullable=False),
        sa.Column("service_date", sa.Date(), nullable=True),
        sa.Column("activity_end", sa.Date(), nullable=True),
        sa.Column("hours", sa.Float(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("bv_record_type", sa.String(length=8), nullable=False),
        sa.Column("bv_state", sa.String(length=8), nullable=False),
        sa.Column("bv_publicity", sa.String(length=8), nullable=False),
        sa.Column("bv_updated_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("added_by", sa.String(length=32), nullable=True),
        sa.Column("add_reason", sa.Text(), nullable=False),
        sa.Column("excluded", sa.Boolean(), nullable=False),
        sa.Column("exclude_reason", sa.Text(), nullable=False),
        sa.Column("excluded_by", sa.String(length=32), nullable=True),
        sa.Column("excluded_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["batch_id"], ["credit_batches.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_credit_records_batch_user", "credit_records",
                    ["batch_id", "user_id"])


def downgrade() -> None:
    op.drop_index("ix_credit_records_batch_user", table_name="credit_records")
    op.drop_table("credit_records")
    op.drop_index(op.f("ix_credit_imports_user_id"), table_name="credit_imports")
    op.drop_index(op.f("ix_credit_imports_batch_id"), table_name="credit_imports")
    op.drop_table("credit_imports")
    op.drop_table("bv_bindings")
    op.drop_table("credit_managers")
    op.drop_index(op.f("ix_credit_batch_students_student_id"),
                  table_name="credit_batch_students")
    op.drop_index(op.f("ix_credit_batch_students_batch_id"),
                  table_name="credit_batch_students")
    op.drop_table("credit_batch_students")
    op.drop_index(op.f("ix_credit_batches_status"), table_name="credit_batches")
    op.drop_table("credit_batches")
