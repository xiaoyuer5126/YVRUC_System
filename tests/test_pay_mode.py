"""活动的报酬方式：只记志愿时长 / 整场统一选择 / 按岗位分别选择。

整场统一选择：本人确认时只选一次，岗位、培训彩排、手动加扣、核定与申诉调整
全都跟着走。按岗位分别选择：岗位、培训彩排各自开可选劳务；手动加扣可以计入
某一项（跟着那一项走），也可以不计入、单独可选劳务；扣减必须计入某一项。
党校同学只记志愿时长。活动结束后、时长提交审核前，活动设置（含报酬方式）
可以改，改报酬方式撤销核准并清掉确认。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.hours import unit_key
from backend.models import (Activity, ActivityManager, CheckinRecord,
                            CheckinTask, Enrollment, HoursRecord, HoursRequest,
                            Notification, Position, User, new_checkin_token,
                            now, uid)
from conftest import mk_shift
from conftest import ADMIN, POSITION_TEXT, login, student_row

MANUAL_DATE = "2026-01-10"


def _checkin(db, act, g, u, pos, admin):
    task = CheckinTask(id=uid("tsk"), activity_id=act.id, shift_id=g.id,
                       period_id=g.periods[0].id, mode="shift",
                       token=new_checkin_token(), created_by=admin.id,
                       valid_from=g.start_time, valid_to=g.end_time)
    db.add(task)
    db.flush()
    db.add(CheckinRecord(id=uid("ckr"), task_id=task.id, activity_id=act.id,
                         shift_id=g.id, period_id=g.periods[0].id,
                         position_id=pos.id if pos else None, user_id=u.id,
                         method="manual", checkin_at=g.start_time,
                         checkout_at=g.end_time))


@pytest.fixture
def served(db, take_student):
    """已结束的活动：上午岗位 4 小时（可选劳务）、下午岗位 3 小时（不可选）、
    彩排 1 小时（可选劳务）。一名志愿者三处都签到签退过，一名党校同学只在上午。"""
    admin = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"报酬方式 {uid('t')}",
                   intro="x", location="世纪馆",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   status="finished", reg_start=now() - timedelta(days=10),
                   reg_end=now() - timedelta(days=5), vb_names=["报酬方式志愿服务"],
                   pay_mode="position", created_by=admin.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin.id, added_by=admin.id))
    day = now().replace(hour=8, minute=0, second=0, microsecond=0) - timedelta(days=2)
    am = mk_shift(id=uid("g"), activity_id=act.id, name="搬运", start_time=day,
                  end_time=day + timedelta(hours=4), mode="pick", sort=0)
    pm = mk_shift(id=uid("g"), activity_id=act.id, name="引导",
                  start_time=day + timedelta(hours=5),
                  end_time=day + timedelta(hours=8), mode="pick", sort=1)
    reh = mk_shift(id=uid("g"), activity_id=act.id, name="彩排", kind="rehearsal",
                   start_time=day - timedelta(days=1),
                   end_time=day - timedelta(days=1) + timedelta(hours=1),
                   mode="pick", sort=2, pay_optional=True, pay_note="50 元/次")
    db.add_all([am, pm, reh])
    db.flush()
    paid = Position(id=uid("p"), shift_id=am.id, name="搬运", quota=5, sort=0,
                    pay_optional=True, pay_note="100 元/天", **POSITION_TEXT)
    plain = Position(id=uid("p"), shift_id=pm.id, name="引导", quota=5, sort=0,
                     **POSITION_TEXT)
    db.add_all([paid, plain])
    db.flush()
    u = student_row(db, take_student())
    party = student_row(db, take_student())
    for g, pos in ((am, paid), (pm, plain)):
        db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                          user_id=u.id, position_id=pos.id, status="enrolled",
                          joined_at=now()))
        _checkin(db, act, g, u, pos, admin)
    _checkin(db, act, reh, u, None, admin)
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=am.id,
                      user_id=party.id, position_id=paid.id, status="enrolled",
                      source="party_school", joined_at=now()))
    _checkin(db, act, am, party, paid, admin)
    db.commit()
    return act, am, pm, reh, paid, plain, u, party


def _confirm_all(client, admin, act, *, approve=True):
    r = client.post(f"/api/staff/activities/{act.id}/hours/confirm",
                    headers=admin, json={})
    assert r.status_code == 200, r.text
    if approve:
        r = client.post(f"/api/staff/activities/{act.id}/hours/approve",
                        headers=admin, json={})
        assert r.status_code == 200, r.text


def _mine(client, h):
    return client.get("/api/me/hours", headers=h).json()["records"][0]


def _choose(client, h, rec_id, choices: dict):
    return client.post(f"/api/me/hours/{rec_id}/confirm", headers=h,
                       json={"choices": choices})


def _rec(db, act, u) -> HoursRecord:
    db.expire_all()
    return (db.query(HoursRecord).filter(HoursRecord.activity_id == act.id,
                                         HoursRecord.user_id == u.id).one())


def _manual(client, admin, act, u, hours, note="场外搬运", **extra):
    return client.post(f"/api/staff/activities/{act.id}/hours/manual",
                       headers=admin,
                       json={"items": [{"student_id": u.student_id,
                                        "hours": hours, "note": note}],
                             "date": MANUAL_DATE, **extra})


def _set_mode(db, act, mode, note=""):
    a = db.get(Activity, act.id)
    a.pay_mode, a.pay_note = mode, note
    db.commit()


# ======================= 整场统一选择 =======================

def test_整场统一选择_一次选定全部时长都按劳务计(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    _set_mode(db, act, "whole", "100 元/天，按实际服务时间计算")
    _confirm_all(client, admin, act, approve=False)
    assert _manual(client, admin, act, u, 2).status_code == 200
    assert _manual(client, admin, act, u, -1, "中途离场").status_code == 200
    _confirm_all(client, admin, act, approve=False)
    client.post(f"/api/staff/activities/{act.id}/hours/approve", headers=admin,
                json={})
    note = (db.query(Notification).filter(Notification.user_id == u.id)
            .order_by(Notification.created_at.desc()).first())
    assert "选择「志愿时长」或「劳务」" in note.content

    stu = login(client, u.student_id)
    rec = _mine(client, stu)
    assert rec["pay_mode"] == "whole" and rec["pay_allowed"]
    assert rec["choices"] == [{"key": "all", "note": "100 元/天，按实际服务时间计算"}]
    assert {p["key"] for p in rec["parts"]} == {"all"}
    r = _choose(client, stu, rec["id"], {"all": "pay"})
    assert r.status_code == 200, r.text
    # 岗位 4 + 3、彩排 1、手动 +2 -1：全部 9 小时都按劳务计
    assert (r.json()["counted_hours"], r.json()["pay_hours"]) == (0.0, 9.0)
    assert all(s.reward == "pay" for s in _rec(db, act, u).live_segments())

    # 改主意：全部回到志愿时长
    assert _choose(client, stu, rec["id"], {"all": "hours"}).status_code == 200
    assert _rec(db, act, u).split() == (9.0, 0.0)


def test_整场统一选择_按项选被拒(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    _set_mode(db, act, "whole", "100 元/天")
    _confirm_all(client, admin, act)
    stu = login(client, u.student_id)
    rec = _mine(client, stu)
    r = _choose(client, stu, rec["id"], {unit_key(am.id, paid.id): "pay"})
    assert r.status_code == 400 and "未开放劳务" in r.json()["detail"]


def test_只记志愿时长_没有可选的(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    _set_mode(db, act, "hours")
    _confirm_all(client, admin, act)
    stu = login(client, u.student_id)
    rec = _mine(client, stu)
    assert not rec["pay_allowed"] and rec["choices"] == []
    r = _choose(client, stu, rec["id"], {unit_key(am.id, paid.id): "pay"})
    assert r.status_code == 400


def test_党校同学_任何方式都只记志愿时长(client, admin, db, served):
    act, am, pm, reh, paid, plain, _u, party = served
    for mode in ("whole", "position"):
        _set_mode(db, act, mode, "100 元/天")
        # 核准一次就够：核准着不能再核准，换报酬方式只是为了看两种方式下都选不了
        _confirm_all(client, admin, act, approve=mode == "whole")
        h = login(client, party.student_id)
        rec = _mine(client, h)
        assert not rec["pay_allowed"]
        key = "all" if mode == "whole" else unit_key(am.id, paid.id)
        r = _choose(client, h, rec["id"], {key: "pay"})
        assert r.status_code == 400 and "党校" in r.json()["detail"]


# ======================= 按岗位分别选择 =======================

def test_按岗位分别选择_培训彩排也能选劳务(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    _confirm_all(client, admin, act)
    stu = login(client, u.student_id)
    rec = _mine(client, stu)
    keys = {c["key"]: c["note"] for c in rec["choices"]}
    assert keys == {unit_key(am.id, paid.id): "100 元/天",
                    unit_key(reh.id, None): "50 元/次"}
    r = _choose(client, stu, rec["id"], {unit_key(reh.id, None): "pay"})
    assert r.status_code == 200, r.text
    assert (r.json()["counted_hours"], r.json()["pay_hours"]) == (7.0, 1.0)


def test_扣减计入某一项_扣的是那一项所选的一边(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    _confirm_all(client, admin, act, approve=False)
    # 参加过多项：扣减不选计入哪一项被拦
    r = _manual(client, admin, act, u, -1, "中途离场")
    assert r.status_code == 400 and "扣减须选择岗位" in r.json()["detail"]
    r = _manual(client, admin, act, u, -1, "中途离场",
                unit=unit_key(am.id, paid.id))
    assert r.status_code == 200, r.text
    _confirm_all(client, admin, act)
    stu = login(client, u.student_id)
    rec = _mine(client, stu)
    seg = next(p for p in rec["parts"] if p["kind"] == "manual")
    assert seg["key"] == unit_key(am.id, paid.id)
    r = _choose(client, stu, rec["id"], {unit_key(am.id, paid.id): "pay"})
    assert r.status_code == 200
    # 上午 4 - 1 = 3 按劳务计；下午 3、彩排 1 记志愿时长
    assert _rec(db, act, u).split() == (4.0, 3.0)


def test_计入没参加过的项被拦(client, admin, db, served):
    act, am, pm, reh, paid, plain, _u, party = served
    _confirm_all(client, admin, act, approve=False)
    r = _manual(client, admin, act, party, 1, unit=unit_key(pm.id, plain.id))
    assert r.status_code == 400 and "未参加所选岗位" in r.json()["detail"]


def test_只参加一项的扣减自动跟着那一项(client, admin, db, served, take_student):
    act, am, pm, reh, paid, plain, _u, _party = served
    admin_u = db.query(User).filter(User.student_id == ADMIN).one()
    v = student_row(db, take_student())
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=am.id,
                      user_id=v.id, position_id=paid.id, status="enrolled",
                      joined_at=now()))
    _checkin(db, act, am, v, paid, admin_u)
    db.commit()
    _confirm_all(client, admin, act, approve=False)
    assert _manual(client, admin, act, v, -1, "中途离场").status_code == 200
    _confirm_all(client, admin, act)
    h = login(client, v.student_id)
    rec = _mine(client, h)
    assert _choose(client, h, rec["id"],
                   {unit_key(am.id, paid.id): "pay"}).status_code == 200
    assert _rec(db, act, v).split() == (0.0, 3.0)


def test_不计入的加时可单独选劳务(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    _confirm_all(client, admin, act, approve=False)
    r = _manual(client, admin, act, u, 2, "场外支援", pay_optional=True)
    assert r.status_code == 400 and "劳务备注" in r.json()["detail"]
    r = _manual(client, admin, act, u, 2, "场外支援", pay_optional=True,
                pay_note="80 元/次")
    assert r.status_code == 200, r.text
    # 不计入、不开劳务的加时：只记志愿时长
    assert _manual(client, admin, act, u, 1, "补签漏扫").status_code == 200
    _confirm_all(client, admin, act)
    stu = login(client, u.student_id)
    rec = _mine(client, stu)
    extra = next(p for p in rec["parts"] if p["label"] == "场外支援")
    assert extra["pay_ok"] and extra["pay_note"] == "80 元/次"
    plain_add = next(p for p in rec["parts"] if p["label"] == "补签漏扫")
    assert not plain_add["pay_ok"]
    r = _choose(client, stu, rec["id"], {extra["key"]: "pay"})
    assert r.status_code == 200, r.text
    # 岗位 4 + 3、彩排 1、补签 1 记志愿时长，场外支援 2 按劳务计
    assert _rec(db, act, u).split() == (9.0, 2.0)


def test_核定调整_多项的待指定_指定后跟着那一项(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    _confirm_all(client, admin, act, approve=False)
    r = client.post(f"/api/staff/activities/{act.id}/hours/confirm",
                    headers=admin,
                    json={"items": [{"student_id": u.student_id, "hours": 9}]})
    assert r.status_code == 200, r.text
    row = next(x for x in client.get(f"/api/staff/activities/{act.id}/hours",
                                     headers=admin).json()["items"]
               if x["user"]["id"] == u.id)
    adj = next(p for p in row["parts"] if p["kind"] == "override")
    assert adj["needs_anchor"] is True and adj["hours"] == 1.0
    assert {x["key"] for x in row["units"]} == {
        unit_key(am.id, paid.id), unit_key(pm.id, plain.id),
        unit_key(reh.id, None)}

    _confirm_all(client, admin, act, approve=False)
    client.post(f"/api/staff/activities/{act.id}/hours/approve", headers=admin,
                json={})
    rec = _rec(db, act, u)
    r = client.post(f"/api/staff/activities/{act.id}/hours/segments/"
                    f"{rec.id}/{adj['id']}/anchor", headers=admin,
                    json={"unit": unit_key(am.id, paid.id)})
    assert r.status_code == 200, r.text
    assert r.json()["reapproval_required"] is True
    rec = _rec(db, act, u)
    assert rec.confirmed_at is None and rec.approved_hours is None
    row = next(x for x in client.get(f"/api/staff/activities/{act.id}/hours",
                                     headers=admin).json()["items"]
               if x["user"]["id"] == u.id)
    adj = next(p for p in row["parts"] if p["kind"] == "override")
    assert adj["needs_anchor"] is False and "搬运" in adj["anchor_label"]

    client.post(f"/api/staff/activities/{act.id}/hours/approve", headers=admin,
                json={})
    stu = login(client, u.student_id)
    rec = _mine(client, stu)
    assert _choose(client, stu, rec["id"],
                   {unit_key(am.id, paid.id): "pay"}).status_code == 200
    # 上午 4 加核定调整 1 按劳务计
    assert _rec(db, act, u).split() == (4.0, 5.0)


def test_指定只在按岗位分别选择时可用(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    _confirm_all(client, admin, act, approve=False)
    assert _manual(client, admin, act, u, 1, "补签").status_code == 200
    _set_mode(db, act, "whole", "100 元/天")
    rec = _rec(db, act, u)
    seg = next(s for s in rec.live_segments() if s.kind == "manual")
    r = client.post(f"/api/staff/activities/{act.id}/hours/segments/"
                    f"{rec.id}/{seg.id}/anchor", headers=admin,
                    json={"unit": unit_key(am.id, paid.id)})
    assert r.status_code == 409


def test_关掉彩排的劳务_已选的退回志愿时长并清掉确认(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    _confirm_all(client, admin, act)
    stu = login(client, u.student_id)
    rec = _mine(client, stu)
    assert _choose(client, stu, rec["id"],
                   {unit_key(reh.id, None): "pay"}).status_code == 200
    r = client.patch(f"/api/staff/shifts/{reh.id}", headers=admin,
                     json={"pay_optional": False, "pay_note": ""})
    assert r.status_code == 200, r.text
    rec = _rec(db, act, u)
    assert rec.split() == (8.0, 0.0) and rec.confirmed_at is None
    assert db.get(Activity, act.id).hours_approved_at is None


# ======================= 结束后改活动设置 =======================

def test_结束后改报酬方式_撤销核准并清掉确认(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    _confirm_all(client, admin, act)
    stu = login(client, u.student_id)
    rec = _mine(client, stu)
    assert _choose(client, stu, rec["id"],
                   {unit_key(am.id, paid.id): "pay"}).status_code == 200
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"pay_mode": "whole"})
    assert r.status_code == 400 and "劳务备注" in r.json()["detail"]
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"pay_mode": "whole", "pay_note": "100 元/天"})
    assert r.status_code == 200, r.text
    assert r.json()["reapproval_required"] is True and r.json()["has_hours"]
    rec = _rec(db, act, u)
    assert rec.confirmed_at is None and rec.approved_hours is None
    assert rec.split() == (8.0, 0.0)
    assert db.get(Activity, act.id).hours_approved_at is None
    # 重新核准时通知到他，并请他选报酬方式
    client.post(f"/api/staff/activities/{act.id}/hours/approve", headers=admin,
                json={})
    note = (db.query(Notification).filter(Notification.user_id == u.id)
            .order_by(Notification.created_at.desc()).first())
    assert "选择「志愿时长」或「劳务」" in note.content


def test_结束后改活动信息_不通知_类型范围报名时间不得修改(client, admin, db, served):
    act, am, pm, reh, paid, plain, u, _party = served
    before = db.query(Notification).filter(Notification.user_id == u.id).count()
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"title": f"改名 {uid('t')}", "precautions": "带水杯",
                           # 表单整份发回来：没动的报名时间不算改
                           "reg_start": act.reg_start.isoformat(),
                           "reg_end": act.reg_end.isoformat(),
                           "recruit_mode": act.recruit_mode,
                           "recruit_campuses": []})
    assert r.status_code == 200, r.text
    assert db.query(Notification).filter(Notification.user_id == u.id).count() == before
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"reg_end": (act.reg_end + timedelta(days=1)).isoformat()})
    assert r.status_code == 400 and "报名截止" in r.json()["detail"]
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"recruit_campuses": ["中关村"]})
    assert r.status_code == 400 and "招募校区" in r.json()["detail"]


def test_提交审核后_锁定后_活动设置不能改(client, admin, db, served):
    act, *_rest = served
    db.add(HoursRequest(id=uid("hrq"), activity_id=act.id, kind="lock",
                        reason="测试", requested_by="system"))
    db.commit()
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"pay_mode": "hours"})
    assert r.status_code == 409 and "审批" in r.json()["detail"]
    db.query(HoursRequest).filter(HoursRequest.activity_id == act.id).delete()
    a = db.get(Activity, act.id)
    a.hours_locked_at = now()
    a.status = "vb_pending"
    db.commit()
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"title": f"再改 {uid('t')}"})
    assert r.status_code == 409


# ======================= 补记录活动 =======================

def test_补记录活动_结束后改活动时间_导入段跟着改(client, admin, db):
    admin_u = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"补记录报酬 {uid('t')}", intro="x",
                   organizer="文学院青年志愿者协会", recruit_mode="record",
                   location="人文楼", status="finished",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   held_periods=[{"start_time": "2025-11-01T09:00",
                                  "end_time": "2025-11-01T12:00"}],
                   created_by=admin_u.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin_u.id, added_by=admin_u.id))
    rec = HoursRecord(id=uid("hrs"), activity_id=act.id, user_id=admin_u.id,
                      source="import")
    db.add(rec)
    rec.add_segment(kind="import", date=datetime(2025, 11, 1), hours=3,
                    label="导入", time_text=act.held_text())
    db.commit()

    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"pay_mode": "position"})
    assert r.status_code == 400 and "补记录" in r.json()["detail"]
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"held_periods": [{"start_time": "2025-11-02T09:00",
                                             "end_time": "2025-11-02T12:00"}]})
    assert r.status_code == 200, r.text
    db.expire_all()
    seg = db.get(HoursRecord, rec.id).live_segments()[0]
    assert seg.date == datetime(2025, 11, 2)
    assert "2025-11-02" in seg.time_text
    r = client.patch(f"/api/staff/activities/{act.id}", headers=admin,
                     json={"pay_mode": "whole", "pay_note": "按项目标准发放"})
    assert r.status_code == 200, r.text


def test_明细标出计入的那一项_不能选劳务的项也标(client, admin, db, served):
    """确认弹窗按计入的那一项归组：计入不开劳务的岗位的扣时，key 为空，
    unit 仍指向那个岗位，才能并进那一项显示，不单独成行。"""
    act, am, pm, reh, paid, plain, u, _party = served
    _confirm_all(client, admin, act, approve=False)
    assert _manual(client, admin, act, u, -1, "中途离场",
                   unit=unit_key(pm.id, plain.id)).status_code == 200
    assert _manual(client, admin, act, u, 1, "提前到场",
                   unit=unit_key(am.id, paid.id)).status_code == 200
    assert _manual(client, admin, act, u, 2, "场外支援", pay_optional=True,
                   pay_note="80 元/次").status_code == 200
    _confirm_all(client, admin, act)
    rec = _mine(client, login(client, u.student_id))
    by_label = {p["label"]: p for p in rec["parts"]}
    off = by_label["中途离场"]
    assert off["key"] is None and off["unit"] == unit_key(pm.id, plain.id)
    early = by_label["提前到场"]
    assert early["key"] == early["unit"] == unit_key(am.id, paid.id)
    # 不计入、单独可选劳务的：自己一处，不归任何岗位
    extra = by_label["场外支援"]
    assert extra["unit"] is None and extra["key"].startswith("s:")
    assert by_label["引导"]["unit"] == unit_key(pm.id, plain.id)
