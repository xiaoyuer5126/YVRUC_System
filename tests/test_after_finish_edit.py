"""活动结束后、时长提交审核前，进「调整岗位」改岗位设置。

能改的是决定时长的几项（时段、时长认定、可选劳务）和文字说明；名额、组长、
确认名单这些只跟报名有关的照旧不开放。保存时不通知志愿者、不递补候补；
核准过的时长撤销，要重新核准。提交审核之后要先申请解锁。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from backend import hours
from backend.models import (Activity, ActivityManager, CheckinRecord,
                            CheckinTask, Enrollment, HoursRecord, HoursRequest,
                            Notification, Position, User, new_checkin_token,
                            now, uid)
from conftest import mk_shift
from conftest import ADMIN, POSITION_TEXT, login, student_row


@pytest.fixture
def ended(db, take_student):
    """已结束的活动，一个普通岗位 8:00–12:00（不可选劳务），名额 5：
    一名志愿者签到签退过，另一名还在候补。"""
    admin = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"结束后调岗位 {uid('t')}",
                   intro="x", location="世纪馆",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   status="finished", reg_start=now() - timedelta(days=10),
                   reg_end=now() - timedelta(days=5), vb_names=["结束后调岗位志愿服务"],
                   created_by=admin.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin.id, added_by=admin.id))
    day = now().replace(hour=8, minute=0, second=0, microsecond=0) - timedelta(days=2)
    g = mk_shift(id=uid("g"), activity_id=act.id, name="搬运", start_time=day,
                 end_time=day + timedelta(hours=4), mode="pick", sort=0)
    db.add(g)
    db.flush()
    pos = Position(id=uid("p"), shift_id=g.id, name="搬运", quota=5, sort=0,
                   **POSITION_TEXT)
    db.add(pos)
    db.flush()
    u = student_row(db, take_student())
    w = student_row(db, take_student())
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                      user_id=u.id, position_id=pos.id, status="enrolled",
                      joined_at=now()))
    wait = Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                      user_id=w.id, position_id=pos.id, status="waitlisted",
                      joined_at=now())
    db.add(wait)
    task = CheckinTask(id=uid("tsk"), activity_id=act.id, shift_id=g.id,
                       period_id=g.periods[0].id, mode="shift",
                       token=new_checkin_token(), created_by=admin.id,
                       valid_from=g.start_time, valid_to=g.end_time)
    db.add(task)
    db.flush()
    db.add(CheckinRecord(id=uid("ckr"), task_id=task.id, activity_id=act.id,
                         shift_id=g.id, period_id=g.periods[0].id,
                         position_id=pos.id, user_id=u.id, method="manual",
                         checkin_at=g.start_time, checkout_at=g.end_time))
    db.commit()
    return act, g, pos, u, wait


def _lock(client, admin, act):
    return client.post(f"/api/staff/activities/{act.id}/edit-lock", headers=admin)


def _save(client, admin, act):
    r = client.post(f"/api/staff/activities/{act.id}/publish-changes", headers=admin)
    assert r.status_code == 200, r.text
    return r.json()


def _confirm(client, admin, act):
    r = client.post(f"/api/staff/activities/{act.id}/hours/confirm",
                    headers=admin, json={})
    assert r.status_code == 200, r.text


def _approve(client, admin, act):
    return client.post(f"/api/staff/activities/{act.id}/hours/approve",
                       headers=admin, json={})


def _open_pay(client, admin, pos):
    return client.patch(f"/api/staff/posts/{pos.id}", headers=admin,
                        json={"pay_optional": True, "pay_note": "100 元/天"})


def _notes(db, user_id):
    return db.query(Notification).filter(Notification.user_id == user_id).count()


def test_结束后打开劳务_不通知不递补_核准后能选劳务(client, admin, db, ended):
    act, g, pos, u, wait = ended
    before_u, before_w = _notes(db, u.id), _notes(db, wait.user_id)

    r = _lock(client, admin, act)
    assert r.status_code == 200, r.text
    detail = client.get(f"/api/activities/{act.id}", headers=admin).json()
    assert detail["editing"] is True
    r = _open_pay(client, admin, pos)
    assert r.status_code == 200, r.text
    d = _save(client, admin, act)
    assert d["after_finish"] is True and d["promoted"] == 0
    assert d["reapproval_required"] is False

    db.expire_all()
    assert db.get(Position, pos.id).pay_optional is True
    # 名额空着也不递补候补，谁都不通知
    assert db.get(Enrollment, wait.id).status == "waitlisted"
    assert _notes(db, u.id) == before_u and _notes(db, wait.user_id) == before_w
    assert db.get(Activity, act.id).editing_since is None

    _confirm(client, admin, act)
    r = _approve(client, admin, act)
    assert r.status_code == 200, r.text
    stu = login(client, u.student_id)
    rec = client.get("/api/me/hours", headers=stu).json()["records"][0]
    assert rec["parts"][0]["pay_ok"]
    r = client.post(f"/api/me/hours/{rec['id']}/confirm", headers=stu, json={
        "parts": [{"shift_id": g.id, "position_id": pos.id, "reward": "pay"}]})
    assert r.status_code == 200, r.text
    assert r.json()["pay_hours"] == 4.0


def test_核准后改劳务_撤销核准_重新核准通知到人(client, admin, db, ended):
    act, _g, pos, u, _wait = ended
    _confirm(client, admin, act)
    assert _approve(client, admin, act).status_code == 200
    assert _lock(client, admin, act).status_code == 200
    # 调整期间不能核准，也不能提交审核
    r = _approve(client, admin, act)
    assert r.status_code == 409 and "调整岗位" in r.json()["detail"]
    r = client.post(f"/api/staff/activities/{act.id}/hours/lock-request",
                    headers=admin, json={})
    assert r.status_code == 409 and "调整岗位" in r.json()["detail"]

    assert _open_pay(client, admin, pos).status_code == 200
    d = _save(client, admin, act)
    assert d["reapproval_required"] is True

    db.expire_all()
    a = db.get(Activity, act.id)
    assert a.hours_approved_at is None and a.appeal_deadline is None
    rec = db.query(HoursRecord).filter(HoursRecord.activity_id == act.id).one()
    assert rec.approved_hours is None and rec.confirmed_at is None

    # 时长数没变，也要通知到他去选报酬方式
    r = _approve(client, admin, act)
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 1


def test_关掉劳务_已选的劳务退回志愿时长(client, admin, db, ended):
    act, g, pos, u, _wait = ended
    pos.pay_optional, pos.pay_note = True, "100 元/天"
    db.commit()
    _confirm(client, admin, act)
    assert _approve(client, admin, act).status_code == 200
    stu = login(client, u.student_id)
    rec_id = client.get("/api/me/hours", headers=stu).json()["records"][0]["id"]
    r = client.post(f"/api/me/hours/{rec_id}/confirm", headers=stu, json={
        "parts": [{"shift_id": g.id, "position_id": pos.id, "reward": "pay"}]})
    assert r.json()["pay_hours"] == 4.0

    assert _lock(client, admin, act).status_code == 200
    r = client.patch(f"/api/staff/posts/{pos.id}", headers=admin,
                     json={"pay_optional": False, "pay_note": ""})
    assert r.status_code == 200, r.text
    _save(client, admin, act)
    db.expire_all()
    rec = db.get(HoursRecord, rec_id)
    assert rec.pay_hours() == 0 and rec.confirmed_at is None


def test_党校同学结束后开了劳务也不能选(client, admin, db, ended):
    act, g, pos, u, _wait = ended
    enr = (db.query(Enrollment)
           .filter(Enrollment.activity_id == act.id, Enrollment.user_id == u.id).one())
    enr.source = hours.PARTY_SCHOOL
    db.commit()
    _lock(client, admin, act)
    _open_pay(client, admin, pos)
    _save(client, admin, act)
    _confirm(client, admin, act)
    assert _approve(client, admin, act).status_code == 200
    stu = login(client, u.student_id)
    rec_id = client.get("/api/me/hours", headers=stu).json()["records"][0]["id"]
    r = client.post(f"/api/me/hours/{rec_id}/confirm", headers=stu, json={
        "parts": [{"shift_id": g.id, "position_id": pos.id, "reward": "pay"}]})
    assert r.status_code == 400 and "党校" in r.json()["detail"]


def test_改时段_时长按新时段算(client, admin, db, ended):
    act, g, pos, _u, _wait = ended
    start = g.start_time
    assert _lock(client, admin, act).status_code == 200
    r = client.patch(f"/api/staff/posts/{pos.id}", headers=admin, json={
        "hours_mode": "fixed",
        "periods": [{"start_time": f"{start:%Y-%m-%d %H:%M}",
                     "end_time": f"{start + timedelta(hours=3):%Y-%m-%d %H:%M}"}]})
    assert r.status_code == 200, r.text
    _save(client, admin, act)
    items = client.get(f"/api/staff/activities/{act.id}/hours",
                       headers=admin).json()["items"]
    assert items[0]["hours"] == 3.0


def test_结束后名额组长确认名单照旧不能改(client, admin, db, ended):
    act, g, pos, _u, _wait = ended
    assert _lock(client, admin, act).status_code == 200
    for body, word in (({"quota": 8}, "名额"),
                       ({"waitlist_quota": 9}, "候补名额"),
                       ({"needs_leader": True}, "需要组长"),
                       ({"lock_hours": 3}, "确认名单")):
        r = client.patch(f"/api/staff/posts/{pos.id}", headers=admin, json=body)
        assert r.status_code == 400, (body, r.text)
        assert "活动已结束" in r.json()["detail"] and word in r.json()["detail"]
    # 时段不能改到现在以后
    later = now() + timedelta(days=1)
    r = client.patch(f"/api/staff/posts/{pos.id}", headers=admin, json={
        "periods": [{"start_time": f"{later:%Y-%m-%d %H:%M}",
                     "end_time": f"{later + timedelta(hours=2):%Y-%m-%d %H:%M}"}]})
    assert r.status_code == 400 and "不能晚于现在" in r.json()["detail"]
    # 表单整份发回来、名额没动的照样能存
    r = client.patch(f"/api/staff/posts/{pos.id}", headers=admin,
                     json={"quota": 5, "name": "搬运物资"})
    assert r.status_code == 200, r.text
    # 新建、删除岗位，暂停与确认名单都还是拦着
    r = client.delete(f"/api/staff/posts/{pos.id}", headers=admin)
    assert r.status_code == 409
    r = client.post(f"/api/staff/posts/{pos.id}/pause", headers=admin,
                    json={"paused": True})
    assert r.status_code == 409
    r = client.post(f"/api/staff/posts/{pos.id}/lock", headers=admin,
                    json={"locked": True})
    assert r.status_code == 409
    db.expire_all()
    p = db.get(Position, pos.id)
    assert p.quota == 5 and p.name == "搬运物资"


def test_不进调整状态改不了(client, admin, db, ended):
    act, _g, pos, _u, _wait = ended
    r = _open_pay(client, admin, pos)
    assert r.status_code == 409 and "调整岗位" in r.json()["detail"]


def test_提交审核后不能调整(client, admin, db, ended):
    act, _g, _pos, _u, _wait = ended
    db.add(HoursRequest(id=uid("hrq"), activity_id=act.id, kind="lock",
                        reason="测试", requested_by="system"))
    db.commit()
    r = _lock(client, admin, act)
    assert r.status_code == 409 and "审批" in r.json()["detail"]
    detail = client.get(f"/api/activities/{act.id}", headers=admin).json()
    assert detail["after_finish_open"] is False


def test_锁定后不能调整(client, admin, db, ended):
    act, _g, _pos, _u, _wait = ended
    act.hours_locked_at = now()
    act.status = "vb_pending"
    db.commit()
    r = _lock(client, admin, act)
    assert r.status_code == 409 and "解锁" in r.json()["detail"]


def test_放弃改动_还原且不递补(client, admin, db, ended):
    act, _g, pos, _u, wait = ended
    _lock(client, admin, act)
    _open_pay(client, admin, pos)
    r = client.post(f"/api/staff/activities/{act.id}/discard-changes", headers=admin)
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.get(Position, pos.id).pay_optional is False
    assert db.get(Enrollment, wait.id).status == "waitlisted"
