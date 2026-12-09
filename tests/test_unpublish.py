"""撤回发布：报名中 / 已截止、且没有人报名、候补、待确认转正或申请中时，
退回「待发布」并从广场下架。

撤回后急招置顶取消、发布方式改成手动，岗位不动；其他管理者收到通知，
点的人自己不收；重新发布不再发上新提醒；志愿者打开旧链接看到「该活动暂未发布」。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from backend.models import (Activity, ActivityManager, AuditLog, Enrollment,
                            now, uid)

from conftest import ADMIN, INITIATOR, inbox, login, student_row
from test_activity_watch import TITLE as WATCH_TITLE
from test_activity_watch import _approved, _publish, _slots_of, _watch

NOTE = "活动已撤回发布｜"


def _url(act) -> str:
    return f"/api/staff/activities/{act.id}/unpublish"


def _listed(client, headers, act) -> bool:
    d = client.get("/api/activities", headers=headers,
                   params={"q": act.title, "status": ""}).json()
    return act.id in [i["id"] for i in d["items"]]


def _co_manager(db, act) -> None:
    """INITIATOR 也共管这个活动。"""
    admin = student_row(db, ADMIN)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=student_row(db, INITIATOR).id,
                           added_by=admin.id))
    db.commit()


def _enroll_row(db, g, sid, status, **kw) -> Enrollment:
    e = Enrollment(id=uid("enr"), activity_id=g.activity_id, shift_id=g.id,
                   user_id=student_row(db, sid).id, status=status,
                   position_id=g.test_position_id, **kw)
    db.add(e)
    db.commit()
    return e


def test_无人报名可撤回_字段复位_从广场下架(client, db, open_group, admin,
                                take_student):
    act, g = open_group(5)
    row = db.get(Activity, act.id)
    row.pinned_at = now()
    row.publish_mode, row.publish_at = "scheduled", now() + timedelta(days=1)
    row.new_alert_at = now() - timedelta(hours=1)
    alert_at = row.new_alert_at
    db.commit()
    stu = login(client, take_student())
    assert _listed(client, stu, act)

    d = client.get(f"/api/activities/{act.id}", headers=admin).json()
    assert d["unpublish_blockers"] == 0

    r = client.post(_url(act), headers=admin)
    assert r.status_code == 200, r.text

    db.expire_all()
    row = db.get(Activity, act.id)
    assert row.status == "approved"
    assert row.pinned_at is None
    assert row.publish_mode == "manual" and row.publish_at is None
    assert row.new_alert_at == alert_at
    # 岗位原样留着
    assert [s.id for s in row.shifts] == [g.id]
    assert [p.id for p in row.shifts[0].positions] == [g.test_position_id]
    assert not _listed(client, stu, act)
    log = (db.query(AuditLog).filter(AuditLog.activity_id == act.id,
                                     AuditLog.action == "unpublish").one())
    assert "撤回发布" in log.summary


def test_已截止的也能撤回_其他状态不行(client, db, open_group, admin):
    act, _g = open_group(5)
    db.get(Activity, act.id).status = "closed"
    db.commit()
    assert client.post(_url(act), headers=admin).status_code == 200

    # 已经是待发布了，再点一次被拦
    r = client.post(_url(act), headers=admin)
    assert r.status_code == 409 and "待发布" in r.json()["detail"]

    db.expire_all()
    db.get(Activity, act.id).status = "finished"
    db.commit()
    assert client.post(_url(act), headers=admin).status_code == 409


@pytest.mark.parametrize("status", ["enrolled", "waitlisted", "pending_confirm",
                                    "applied"])
def test_有人占名额或在流程中时被拦(client, db, open_group, admin, take_student,
                          status):
    act, g = open_group(5)
    kw = {"confirm_deadline": now() + timedelta(hours=2)} \
        if status == "pending_confirm" else {}
    _enroll_row(db, g, take_student(), status, **kw)

    d = client.get(f"/api/activities/{act.id}", headers=admin).json()
    assert d["unpublish_blockers"] == 1
    r = client.post(_url(act), headers=admin)
    assert r.status_code == 409
    assert r.json()["detail"] == "已有 1 人报名或候补，不能撤回发布"
    db.expire_all()
    assert db.get(Activity, act.id).status == "published"


def test_只有退出记录时可以撤回(client, db, open_group, admin, take_student):
    act, g = open_group(5)
    for cancel_type in ("normal", "locked", "rejected"):
        _enroll_row(db, g, take_student(), "cancelled", cancel_type=cancel_type,
                    cancelled_at=now())
    assert client.post(_url(act), headers=admin).status_code == 200


def test_不管这个活动的人不能撤回(client, db, open_group, initiator):
    act, _g = open_group(5)
    assert client.post(_url(act), headers=initiator).status_code == 403
    db.expire_all()
    assert db.get(Activity, act.id).status == "published"


def test_其他管理者收到通知_操作人自己不收(client, db, open_group, admin):
    act, _g = open_group(5)
    _co_manager(db, act)
    assert client.post(_url(act), headers=admin).status_code == 200

    got = inbox(db, INITIATOR, NOTE)
    assert len(got) == 1
    admin_name = student_row(db, ADMIN).name
    assert got[0].title == f"{NOTE}{act.title}"
    assert got[0].content == (f"「{act.title}」已由 {admin_name} 撤回发布，"
                              f"目前为待发布状态，可在活动管理页重新发布。")
    assert inbox(db, ADMIN, NOTE) == []


def test_撤回后立即发布可重新上架_不重发上新提醒(client, db, open_group, admin,
                                    take_student):
    act, g = _approved(db, open_group)
    sid = take_student()
    _watch(client, sid, slots=sorted(_slots_of(g)), organizers=[act.organizer])
    _publish(client, admin, act)
    assert len(inbox(db, sid, WATCH_TITLE + act.title)) == 1

    assert client.post(_url(act), headers=admin).status_code == 200
    h = login(client, sid)
    assert not _listed(client, h, act)

    _publish(client, admin, act)
    db.expire_all()
    assert db.get(Activity, act.id).status == "published"
    assert _listed(client, h, act)
    assert len(inbox(db, sid, WATCH_TITLE + act.title)) == 1


def test_志愿者打开旧链接看到暂未发布_报不了名(client, db, open_group, admin,
                                  take_student):
    act, g = open_group(5)
    db.get(Activity, act.id).new_alert_at = now()
    db.commit()
    sid = take_student()
    # 报过又退出的人：「我的报名」里的旧记录照常列出
    _enroll_row(db, g, sid, "cancelled", cancel_type="normal", cancelled_at=now())
    assert client.post(_url(act), headers=admin).status_code == 200

    h = login(client, sid)
    r = client.get(f"/api/activities/{act.id}", headers=h)
    assert r.status_code == 409
    assert r.json()["detail"] == {"code": "UNPUBLISHED", "message": "该活动暂未发布"}

    r = client.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll", headers=h,
                    json={"position_id": g.test_position_id})
    assert r.status_code in (404, 409)
    assert client.get("/api/me/enrollments", headers=h).status_code == 200


def test_从没发布过的活动对外仍是不存在(client, db, open_group, take_student):
    act, _g = open_group(5)
    db.get(Activity, act.id).status = "approved"
    db.commit()
    h = login(client, take_student())
    assert client.get(f"/api/activities/{act.id}", headers=h).status_code == 404
