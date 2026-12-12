"""签退提醒：每一段结束前 CHECKOUT_REMINDER_MINUTES 分钟，提醒签了到还没签退的人。

「几点前」取这一段开着的码里最晚的截止；没有开着的码就请他找管理者。
时间待定/长期的场次、固定时长和不计时长的场次不提醒；每段只发一次。
"""
from __future__ import annotations

from datetime import timedelta

from backend import scheduled
from backend.models import (CheckinRecord, CheckinTask, Enrollment, Shift,
                            new_checkin_token, now, uid)
from conftest import ADMIN, inbox, student_row

TITLE = "志愿活动签退提醒｜"


def _ending(open_group, *, minutes_left=10):
    """一个 minutes_left 分钟后结束的场次。"""
    hours = -3 + minutes_left / 60
    return open_group(5, day_offset=0, start_in_hours=hours)


def _signed_in(db, act, g, sid, *, out=False):
    u = student_row(db, sid)
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                      user_id=u.id, position_id=g.test_position_id,
                      status="enrolled", joined_at=now()))
    task = db.query(CheckinTask).filter(CheckinTask.shift_id == g.id).first()
    db.add(CheckinRecord(id=uid("ckr"), task_id=task.id, activity_id=act.id,
                         shift_id=g.id, period_id=g.periods[0].id,
                         position_id=g.test_position_id, user_id=u.id,
                         method="scan", checkin_at=now() - timedelta(hours=2),
                         checkout_at=now() if out else None,
                         checkout_method="scan" if out else ""))
    db.commit()


def _task(db, act, g, *, until, active=True):
    admin = student_row(db, ADMIN)
    db.add(CheckinTask(id=uid("tsk"), activity_id=act.id, shift_id=g.id,
                       period_id=g.periods[0].id, mode="shift",
                       token=new_checkin_token(), created_by=admin.id,
                       valid_from=now() - timedelta(hours=4), valid_to=until,
                       active=active))
    db.commit()


def test_结束前提醒没签退的人_写明几点前能签退(db, open_group, take_student):
    act, g = _ending(open_group)
    until = now() + timedelta(minutes=40)
    _task(db, act, g, until=until)
    stay, gone = take_student(), take_student()
    _signed_in(db, act, g, stay)
    _signed_in(db, act, g, gone, out=True)

    assert scheduled.send_checkout_reminders(db) == 1
    msgs = inbox(db, stay, TITLE)
    assert len(msgs) == 1
    assert f"可在 {until:%H:%M} 前扫码签退" in msgs[0].content
    assert "调整可签时段" in msgs[0].content and "{" not in msgs[0].content
    assert inbox(db, gone, TITLE) == []
    # 每段只发一次
    assert scheduled.send_checkout_reminders(db) == 0
    assert len(inbox(db, stay, TITLE)) == 1


def test_没有开着的码时请他找管理者签退(db, open_group, take_student):
    act, g = _ending(open_group)
    _task(db, act, g, until=now() + timedelta(minutes=40), active=False)
    sid = take_student()
    _signed_in(db, act, g, sid)
    assert scheduled.send_checkout_reminders(db) == 1
    msgs = inbox(db, sid, TITLE)
    assert len(msgs) == 1 and "联系活动管理者为您签退" in msgs[0].content


def test_管理者补发签退提醒_只发开着的码上没签退的人(client, admin, db, open_group,
                                       take_student):
    """补发不看离结束多久，也不占定时提醒那一次；发给整个活动开着的码。"""
    act, g = _ending(open_group, minutes_left=60)
    until = now() + timedelta(hours=2)
    _task(db, act, g, until=until)
    stay, gone = take_student(), take_student()
    _signed_in(db, act, g, stay)
    _signed_in(db, act, g, gone, out=True)

    r = client.post(f"/api/staff/activities/{act.id}/checkout-reminder",
                    headers=admin)
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 1
    msgs = inbox(db, stay, TITLE)
    assert len(msgs) == 1
    assert f"将于 {g.periods[0].end_time:%H:%M} 结束" in msgs[0].content
    assert f"可在 {until:%H:%M} 前扫码签退" in msgs[0].content
    assert inbox(db, gone, TITLE) == []
    # 定时提醒照常在结束前发
    db.expire_all()
    assert db.get(Shift, g.id).periods[0].checkout_reminder_sent_at is None


def test_补发签退提醒_服务已结束写已于(client, admin, db, open_group, take_student):
    act, g = open_group(3, day_offset=0, start_in_hours=-4)   # 一小时前结束
    _task(db, act, g, until=now() + timedelta(minutes=20))
    sid = take_student()
    _signed_in(db, act, g, sid)
    r = client.post(f"/api/staff/activities/{act.id}/checkout-reminder",
                    headers=admin)
    assert r.status_code == 200, r.text
    msgs = inbox(db, sid, TITLE)
    assert len(msgs) == 1 and "已于" in msgs[0].content


def test_补发签退提醒_码关了或过了截止就没人可发(client, admin, db, open_group,
                                       take_student):
    # 离结束还远：不让这条记录留给后面用例里的定时提醒
    act, g = _ending(open_group, minutes_left=60)
    _task(db, act, g, until=now() + timedelta(minutes=40), active=False)
    sid = take_student()
    _signed_in(db, act, g, sid)
    url = f"/api/staff/activities/{act.id}/checkout-reminder"
    r = client.post(url, headers=admin)
    assert r.status_code == 400 and "暂无已签到、尚未签退" in r.json()["detail"]

    task = db.query(CheckinTask).filter(CheckinTask.shift_id == g.id).one()
    task.active, task.valid_to = True, now() - timedelta(minutes=1)
    db.commit()
    assert client.post(url, headers=admin).status_code == 400
    assert inbox(db, sid, TITLE) == []


def test_补发签退提醒_不管这个活动的人不能发(client, initiator, open_group):
    act, _ = _ending(open_group)
    r = client.post(f"/api/staff/activities/{act.id}/checkout-reminder",
                    headers=initiator)
    assert r.status_code == 403


def test_离结束还早不提醒(db, open_group, take_student):
    act, g = _ending(open_group, minutes_left=60)
    _task(db, act, g, until=now() + timedelta(hours=2))
    sid = take_student()
    _signed_in(db, act, g, sid)
    assert scheduled.send_checkout_reminders(db) == 0
    assert inbox(db, sid, TITLE) == []


def test_时间灵活和固定时长的场次不提醒(db, open_group, take_student):
    for field, value in (("flexible_time", True), ("hours_mode", "fixed")):
        act, g = _ending(open_group)
        setattr(db.get(Shift, g.id), field, value)
        db.commit()
        _task(db, act, g, until=now() + timedelta(minutes=40))
        sid = take_student()
        _signed_in(db, act, g, sid)
        scheduled.send_checkout_reminders(db)
        assert inbox(db, sid, TITLE) == [], field


def test_定位签到的码写定位签退(db, open_group, take_student):
    from backend.models import CheckinGeo
    act, g = _ending(open_group)
    _task(db, act, g, until=now() + timedelta(minutes=40))
    task = db.query(CheckinTask).filter(CheckinTask.shift_id == g.id).one()
    db.add(CheckinGeo(id=uid("geo"), task_id=task.id, lat=39.9, lng=116.3,
                      radius_m=100, set_by=student_row(db, ADMIN).id))
    db.commit()
    sid = take_student()
    _signed_in(db, act, g, sid)
    scheduled.send_checkout_reminders(db)
    msgs = inbox(db, sid, TITLE)
    assert len(msgs) == 1 and "前定位签退" in msgs[0].content


def test_签到码还开着时活动不自动结束(db, open_group):
    """最后一段已经结束，但签到码还没到截止：活动等码截止后才结束，管理者
    这段时间里还能延长签退时间。"""
    from backend.models import Activity
    act, g = open_group(3, day_offset=0, start_in_hours=-4)   # 一小时前结束
    a = db.get(Activity, act.id)
    a.status = "closed"
    db.commit()
    _task(db, act, g, until=now() + timedelta(minutes=20))
    scheduled.auto_advance_activities(db)
    db.refresh(a)
    assert a.status == "closed"

    task = db.query(CheckinTask).filter(CheckinTask.shift_id == g.id).one()
    task.valid_to = now() - timedelta(minutes=1)
    db.commit()
    scheduled.auto_advance_activities(db)
    db.refresh(a)
    assert a.status == "finished"
