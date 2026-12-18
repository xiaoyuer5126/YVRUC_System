"""已发布、离报名开始还超过 1 小时、名单上没人：岗位和报名问卷都直接改，不进调整状态。

到报名开始前 1 小时、或者名单上有了人，就和报名开始后一样：改岗位要先进调整
状态，报名问卷不能再改。
"""
from __future__ import annotations

from datetime import timedelta

from backend.models import Activity, Enrollment, now, uid
from conftest import approve, make_draft, student_row

FORM = {"questions": [{"kind": "text", "title": "新题"}]}


def _published(client, admin, db, *, reg_in: timedelta):
    """审批通过即发布，再把报名开始挪到 reg_in 之后。"""
    aid = make_draft(client, admin)
    approve(client, admin, aid)
    act = db.get(Activity, aid)
    assert act.status == "published"
    act.reg_start = now() + reg_in
    db.commit()
    g = act.main_shifts()[0]
    return act, g, g.positions[0]


def test_报名前直接改岗位和问卷(client, admin, db):
    act, _g, pos = _published(client, admin, db, reg_in=timedelta(days=2))
    detail = client.get(f"/api/activities/{act.id}", headers=admin).json()
    assert detail["prereg_lock_at"]

    r = client.patch(f"/api/staff/posts/{pos.id}", headers=admin, json={"quota": 7})
    assert r.status_code == 200, r.text
    r = client.put(f"/api/staff/activities/{act.id}/form", headers=admin, json=FORM)
    assert r.status_code == 200, r.text
    form = client.get(f"/api/staff/activities/{act.id}/form", headers=admin).json()
    assert form["editable"] is True and len(form["questions"]) == 1

    # 能直接改时不必进调整状态
    r = client.post(f"/api/staff/activities/{act.id}/edit-lock", headers=admin)
    assert r.status_code == 409
    db.expire_all()
    assert db.get(Activity, act.id).editing_since is None


def test_报名开始前一小时内锁定(client, admin, db):
    act, _g, pos = _published(client, admin, db, reg_in=timedelta(minutes=50))
    detail = client.get(f"/api/activities/{act.id}", headers=admin).json()
    assert detail["prereg_lock_at"] is None

    r = client.patch(f"/api/staff/posts/{pos.id}", headers=admin, json={"quota": 7})
    assert r.status_code == 409 and "调整岗位" in r.json()["detail"]
    r = client.put(f"/api/staff/activities/{act.id}/form", headers=admin, json=FORM)
    assert r.status_code == 409
    assert client.get(f"/api/staff/activities/{act.id}/form",
                      headers=admin).json()["editable"] is False
    # 要改岗位就进调整状态
    r = client.post(f"/api/staff/activities/{act.id}/edit-lock", headers=admin)
    assert r.status_code == 200, r.text
    client.post(f"/api/staff/activities/{act.id}/discard-changes", headers=admin)


def test_名单上有人就不能直接改(client, admin, db, take_student):
    act, g, pos = _published(client, admin, db, reg_in=timedelta(days=2))
    u = student_row(db, take_student())
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                      user_id=u.id, position_id=pos.id, status="enrolled",
                      joined_at=now()))
    db.commit()

    assert client.get(f"/api/activities/{act.id}",
                      headers=admin).json()["prereg_lock_at"] is None
    r = client.patch(f"/api/staff/posts/{pos.id}", headers=admin, json={"quota": 7})
    assert r.status_code == 409
    r = client.put(f"/api/staff/activities/{act.id}/form", headers=admin, json=FORM)
    assert r.status_code == 409



def test_调整状态里把报名开始往后挪_仍按调整状态走(client, admin, db):
    """A 进了调整状态、把报名开始挪到两天后：名单上没人，但不能因此变成
    「报名前直接改」，不然 B 的改动不经调整状态，A 放弃改动时又被一并撤掉。"""
    act, _g, _pos = _published(client, admin, db, reg_in=timedelta(minutes=50))
    r = client.post(f"/api/staff/activities/{act.id}/edit-lock", headers=admin)
    assert r.status_code == 200, r.text
    try:
        db.get(Activity, act.id).reg_start = now() + timedelta(days=2)
        db.commit()
        assert client.get(f"/api/activities/{act.id}",
                          headers=admin).json()["prereg_lock_at"] is None
        # 报名问卷照调整状态的规矩：已公开就不能改
        r = client.put(f"/api/staff/activities/{act.id}/form", headers=admin, json=FORM)
        assert r.status_code == 409
        r = client.post(f"/api/staff/activities/{act.id}/edit-lock", headers=admin)
        assert r.status_code == 409 and "正在编辑" in r.json()["detail"], r.text
    finally:
        client.post(f"/api/staff/activities/{act.id}/discard-changes", headers=admin)
