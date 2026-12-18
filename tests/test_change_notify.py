"""「志愿活动信息变更」只发影响志愿者的改动（清单见 notify.NOTIFY_FIELDS）。

活动页的变更记录照旧全列；通知按项挑：一条改动里混着发和不发的字段只念要发的，
某人挑完一项不剩就不给他发。
"""
from __future__ import annotations

from datetime import timedelta

from backend.models import Enrollment, Notification, Position, now, uid
from conftest import (POSITION_TEXT, editing, login, mk_shift, student_row)


def _changed(db, user_id, act):
    db.expire_all()
    return (db.query(Notification)
            .filter(Notification.user_id == user_id,
                    Notification.title == f"志愿活动信息变更｜{act.title}")
            .all())


def _clear(db, *users):
    """清掉这几个人已有的通知，只看下一轮发了什么。"""
    (db.query(Notification)
     .filter(Notification.user_id.in_([x.id for x in users]))
     .delete(synchronize_session=False))
    db.commit()


def _enroll(db, act, shift, pos, sid, *, leader=False):
    v = student_row(db, sid)
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=shift.id,
                      user_id=v.id, position_id=pos.id, status="enrolled",
                      is_leader=leader, joined_at=now()))
    db.commit()
    return v


def _second_position(db, act, shift, take_student, name="检录"):
    g = mk_shift(id=uid("s"), activity_id=act.id, name=name,
                 start_time=shift.end_time + timedelta(hours=1),
                 end_time=shift.end_time + timedelta(hours=4),
                 mode="pick", sort=1)
    db.add(g)
    db.flush()
    pos = Position(id=uid("p"), shift_id=g.id, name=name, quota=5,
                   waitlist_quota=2, sort=0, **POSITION_TEXT)
    db.add(pos)
    db.commit()
    return pos, _enroll(db, act, g, pos, take_student())


# ======================= 活动信息：不在编辑态时即时发 =======================

def test_活动名称简介联系人改了不发(client, admin, db, enrolled_activity):
    act, _shift, u = enrolled_activity
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"intro": "新的简介", "organizer": "校青协",
                           "contacts": [{"name": "李", "phone": "13800000000"}],
                           "location_point": {"lng": 116.31, "lat": 39.97}})
    assert r.status_code == 200, r.text
    assert len(r.json()["changes"]) >= 3
    assert _changed(db, u.id, act) == []
    # 变更记录照旧全列
    detail = client.get(f"/api/activities/{act.id}",
                        headers=login(client, u.student_id)).json()
    labels = {c["label"] for log in detail["change_logs"] for c in log["changes"]}
    assert {"简介", "联系人", "地点定位"} <= labels, labels


def test_活动地点和名称一起改只念地点(client, admin, db, enrolled_activity):
    act, _shift, u = enrolled_activity
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"location": "明德楼", "intro": "换了个简介",
                           "precautions": "带好学生证"})
    assert r.status_code == 200, r.text
    got = _changed(db, u.id, act)
    assert len(got) == 1
    assert "世纪馆→明德楼" in got[0].content
    assert "带好学生证" in got[0].content
    assert "简介" not in got[0].content


# ======================= 岗位：编辑态结束时汇总 =======================

def test_岗位备注名额改了不发_服务任务照发(client, admin, db, enrolled_activity,
                                    take_student):
    act, shift, u = enrolled_activity
    pos = shift.positions[0]
    pos2, v = _second_position(db, act, shift, take_student)
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/posts/{pos.id}", headers=admin,
                         json={"note": "内部备注", "quota": 6,
                               "waitlist_quota": 4, "lock_hours": 24})
        assert r.status_code == 200, r.text
        r = client.patch(f"/api/staff/posts/{pos2.id}", headers=admin,
                         json={"note": "另一条备注", "attire": "issued", "attire_note": "红马甲"})
        assert r.status_code == 200, r.text
    # 只改了不发的项：一项不剩就不发
    assert _changed(db, u.id, act) == []
    got = _changed(db, v.id, act)
    assert len(got) == 1
    assert "志愿服装" in got[0].content and "红马甲" in got[0].content
    assert "另一条备注" not in got[0].content


def test_组长任务只发组长(client, admin, db, enrolled_activity, take_student):
    act, shift, u = enrolled_activity
    pos = shift.positions[0]
    row = db.get(Position, pos.id)
    row.needs_leader, row.leader_count = True, 1
    row.leader_task = "清点人数"
    db.commit()
    head = _enroll(db, act, shift, pos, take_student(), leader=True)
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/posts/{pos.id}", headers=admin,
                         json={"leader_task": "带队进场", "location": "东门"})
        assert r.status_code == 200, r.text
    mine = _changed(db, u.id, act)
    assert len(mine) == 1
    assert "北门→东门" in mine[0].content and "带队进场" not in mine[0].content
    theirs = _changed(db, head.id, act)
    assert len(theirs) == 1
    assert "北门→东门" in theirs[0].content and "带队进场" in theirs[0].content


# ======================= 培训/彩排 =======================

def _training(client, admin, act, applies, **kw):
    start = now().replace(microsecond=0) + timedelta(days=2)
    body = {"name": "岗前培训", "kind": "training",
            "applies_to_positions": applies, "hours_mode": "fixed",
            "location": "排练厅",
            "periods": [{"start_time": start.isoformat(),
                         "end_time": (start + timedelta(hours=2)).isoformat()}],
            **kw}
    r = client.post(f"/api/staff/activities/{act.id}/shifts", headers=admin,
                    json=body)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_培训改参加范围_圈进来和移出去的人各收一句(client, admin, db,
                                          enrolled_activity, take_student):
    act, shift, u = enrolled_activity
    pos = shift.positions[0]
    pos2, v = _second_position(db, act, shift, take_student)
    with editing(client, admin, act.id):
        tid = _training(client, admin, act, [pos.id])
    got = _changed(db, u.id, act)
    assert len(got) == 1 and "岗前培训" in got[0].content
    assert _changed(db, v.id, act) == []

    _clear(db, u, v)
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/shifts/{tid}", headers=admin,
                         json={"applies_to_positions": [pos2.id]})
        assert r.status_code == 200, r.text
    joined = _changed(db, v.id, act)
    assert len(joined) == 1
    assert "需要参加培训「岗前培训」" in joined[0].content
    assert "排练厅" in joined[0].content
    left = _changed(db, u.id, act)
    assert len(left) == 1
    assert "不用参加培训「岗前培训」了" in left[0].content
    # 记的人不进变更明细
    detail = client.get(f"/api/activities/{act.id}",
                        headers=login(client, u.student_id)).json()
    assert not any(c["field"].startswith("_")
                   for log in detail["change_logs"] for c in log["changes"])


def test_同一次调整里圈进来又不用去了_不发需要参加(client, admin, db,
                                       enrolled_activity, take_student):
    """改范围那一刻记下的名单，到保存发布时可能已经不对：范围又改了回去、
    人被调去了别的岗位。按调整前后比，兜一圈回到原样的什么都不说。"""
    act, shift, u = enrolled_activity
    pos = shift.positions[0]
    pos2, v = _second_position(db, act, shift, take_student)
    pos3, _w = _second_position(db, act, shift, take_student, name="安检")
    with editing(client, admin, act.id):
        tid = _training(client, admin, act, [pos.id])
    _clear(db, u, v)

    # 范围圈进 v 的岗位又改回去
    with editing(client, admin, act.id):
        for scope in ([pos.id, pos2.id], [pos.id]):
            r = client.patch(f"/api/staff/shifts/{tid}", headers=admin,
                             json={"applies_to_positions": scope})
            assert r.status_code == 200, r.text
    assert not any("培训" in n.content for n in _changed(db, v.id, act))
    assert not any("培训" in n.content for n in _changed(db, u.id, act))

    # 圈进 v 的岗位后，又把 v 调到了不用去培训的岗位
    _clear(db, u, v)
    enr = (db.query(Enrollment)
           .filter(Enrollment.user_id == v.id, Enrollment.position_id == pos2.id).one())
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/shifts/{tid}", headers=admin,
                         json={"applies_to_positions": [pos.id, pos2.id]})
        assert r.status_code == 200, r.text
        r = client.post(f"/api/staff/enrollments/{enr.id}/move", headers=admin,
                        json={"position_id": pos3.id, "force": True,
                              "confirm_conflict": True})
        assert r.status_code == 200, r.text
    assert not any("需要参加" in n.content for n in _changed(db, v.id, act))


def test_培训名称不发_备注照发(client, admin, db, enrolled_activity):
    act, _shift, u = enrolled_activity
    with editing(client, admin, act.id):
        tid = _training(client, admin, act, [])
    _clear(db, u)
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/shifts/{tid}", headers=admin,
                         json={"name": "第一次培训"})
        assert r.status_code == 200, r.text
    assert _changed(db, u.id, act) == []
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/shifts/{tid}", headers=admin,
                         json={"note": "19:00 到排练厅", "name": "第二次培训"})
        assert r.status_code == 200, r.text
    got = _changed(db, u.id, act)
    assert len(got) == 1
    assert "19:00 到排练厅" in got[0].content
    assert "名称" not in got[0].content
