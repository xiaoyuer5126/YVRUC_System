"""场次名、岗位名拼成一段时不重复、不留空括号。

一岗一场之后普通岗位的场次名就是岗位名，报名动态里出现过
「考务志愿者（中关村校区上午）·考务志愿者（中关村校区上午）」。
"""
from __future__ import annotations

from backend.models import (AuditLog, Position, Shift, join_names, paren,
                            where_text)
from conftest import login


def test_拼名规则():
    assert join_names("东门引导", "东门引导") == "东门引导"
    assert join_names("上午场", "检录") == "上午场·检录"
    assert join_names("上午场", "", None) == "上午场"
    assert join_names("", "检录") == "检录"
    assert join_names("活动", "东门", "东门", sep="/") == "活动/东门"
    assert paren("东门引导", "") == "东门引导"
    assert paren("东门引导", "10:00-12:00") == "东门引导（10:00-12:00）"


def test_拼场次与岗位_占位岗位不当岗位名():
    post = Shift(name="东门引导", mode="pick", kind="service")
    batch = Shift(name="上午场", mode="assign", kind="service")
    assert where_text(post, Position(name="东门引导", is_placeholder=False)) == "东门引导"
    assert where_text(batch, Position(name="检录", is_placeholder=False)) == "上午场·检录"
    assert where_text(batch, Position(name="待分配", is_placeholder=True)) == "上午场"
    assert where_text(batch, None, volunteer=True) == "上午场志愿者"


def test_报名动态里普通岗位名只写一次(client, db, open_group, take_student):
    act, g = open_group(5)
    p = db.get(Position, g.test_position_id)
    g.name = p.name = "考务志愿者（中关村校区上午）"       # 一岗一场：场次名 = 岗位名
    db.commit()
    sid = take_student()
    r = client.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll",
                    json={"position_id": p.id}, headers=login(client, sid))
    assert r.status_code == 200, r.text
    log = (db.query(AuditLog)
           .filter(AuditLog.activity_id == act.id, AuditLog.action == "enroll")
           .one())
    assert log.summary.endswith("报名「考务志愿者（中关村校区上午）」"), log.summary
