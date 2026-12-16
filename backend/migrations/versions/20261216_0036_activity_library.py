"""活动资料库

library_folders：资料库里的文件夹，system 非空的是两个默认文件夹
attachments.folder_id / visibility / visible_posts / by_volunteer：资料的位置和可见范围
activities.lib_upload_on / lib_upload_posts：志愿者上传开没开、开给哪些岗位

挂在岗位上的学习材料（owner_type=position）并进资料库：每个有材料的活动建一个
「岗位学习材料」默认文件夹，材料搬进去，可见范围是原来那个岗位。早年挂在场次上的
（owner_type=shift）同样搬，可见范围是那个场次下的岗位。岗位已经删掉的材料
改成仅管理者可见，不删：文件和记录一样不少。存盘文件不动，还在 files 卷里。

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-16
"""
from __future__ import annotations

import json
from datetime import datetime
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None

POSITION_FOLDER = "岗位学习材料"


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


def upgrade() -> None:
    op.create_table(
        "library_folders",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("activity_id", sa.String(length=32), nullable=False),
        sa.Column("parent_id", sa.String(length=32), nullable=True),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("system", sa.String(length=12), nullable=False),
        sa.Column("sort", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["activity_id"], ["activities.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_library_folders_activity_id", "library_folders",
                    ["activity_id"])

    op.add_column("attachments", sa.Column("folder_id", sa.String(length=32),
                                           nullable=True))
    op.create_index("ix_attachments_folder_id", "attachments", ["folder_id"])
    op.add_column("attachments", sa.Column("visibility", sa.String(length=8),
                                           nullable=False, server_default=""))
    op.alter_column("attachments", "visibility", server_default=None)
    op.add_column("attachments", sa.Column("visible_posts", sa.JSON(),
                                           nullable=False,
                                           server_default=sa.text("'[]'")))
    op.alter_column("attachments", "visible_posts", server_default=None)
    op.add_column("attachments", sa.Column("by_volunteer", sa.Boolean(),
                                           nullable=False,
                                           server_default=sa.false()))
    op.alter_column("attachments", "by_volunteer", server_default=None)

    op.add_column("activities", sa.Column("lib_upload_on", sa.Boolean(),
                                          nullable=False,
                                          server_default=sa.false()))
    op.alter_column("activities", "lib_upload_on", server_default=None)
    op.add_column("activities", sa.Column("lib_upload_posts", sa.JSON(),
                                          nullable=False,
                                          server_default=sa.text("'[]'")))
    op.alter_column("activities", "lib_upload_posts", server_default=None)

    _move_materials(op.get_bind())


def _move_materials(conn) -> None:
    rows = conn.execute(sa.text(
        "SELECT id, owner_type, owner_id, activity_id FROM attachments "
        "WHERE owner_type IN ('position', 'shift')")).all()
    if not rows:
        return
    positions = {pid: sid for pid, sid in conn.execute(sa.text(
        "SELECT id, shift_id FROM positions")).all()}
    by_shift: dict[str, list[str]] = {}
    for pid, sid in positions.items():
        by_shift.setdefault(sid, []).append(pid)
    activities = {r[0] for r in conn.execute(sa.text("SELECT id FROM activities")).all()}
    folders: dict[str, str] = {}
    now = datetime.now()
    for att_id, owner_type, owner_id, activity_id in rows:
        if activity_id not in activities:
            # 活动都删了的记录，留给原来的清理逻辑，不建文件夹（外键也建不了）
            continue
        if owner_type == "position":
            posts = [owner_id] if owner_id in positions else []
        else:
            posts = sorted(by_shift.get(owner_id, []))
        folder = folders.get(activity_id)
        if folder is None:
            folder = folders[activity_id] = _uid("lf")
            conn.execute(sa.text(
                "INSERT INTO library_folders (id, activity_id, parent_id, name, "
                "system, sort, created_at) VALUES (:id, :a, NULL, :n, 'position', "
                "1, :t)"), {"id": folder, "a": activity_id, "n": POSITION_FOLDER,
                            "t": now})
        conn.execute(sa.text(
            "UPDATE attachments SET owner_type = 'library', owner_id = :a, "
            "folder_id = :f, visibility = :v, visible_posts = CAST(:p AS json) "
            "WHERE id = :id"),
            {"a": activity_id, "f": folder, "v": "posts" if posts else "admin",
             "p": json.dumps(posts), "id": att_id})


def downgrade() -> None:
    # 搬进资料库的学习材料挂回第一个可见岗位；别的资料没有对应的旧形状，留着不动
    conn = op.get_bind()
    for att_id, posts in conn.execute(sa.text(
            "SELECT a.id, a.visible_posts FROM attachments a "
            "JOIN library_folders f ON f.id = a.folder_id "
            "WHERE a.owner_type = 'library' AND f.system = 'position'")).all():
        posts = posts if isinstance(posts, list) else json.loads(posts or "[]")
        if posts:
            conn.execute(sa.text(
                "UPDATE attachments SET owner_type = 'position', owner_id = :p "
                "WHERE id = :id"), {"p": posts[0], "id": att_id})
    op.drop_column("activities", "lib_upload_posts")
    op.drop_column("activities", "lib_upload_on")
    op.drop_column("attachments", "by_volunteer")
    op.drop_column("attachments", "visible_posts")
    op.drop_column("attachments", "visibility")
    op.drop_index("ix_attachments_folder_id", table_name="attachments")
    op.drop_column("attachments", "folder_id")
    op.drop_index("ix_library_folders_activity_id", table_name="library_folders")
    op.drop_table("library_folders")
