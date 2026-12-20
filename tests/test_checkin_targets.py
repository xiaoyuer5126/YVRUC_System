"""「生成签到码」下拉里哪些签到对象已经有开着的码（排到最后、灰着）。

「开着」= 码的开关开着，不管过没过可签截止，跟生成时的冲突检查同一个口径：
下拉灰掉的对象生成会被挡，没灰的生成得了。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from backend.models import (Activity, ActivityManager, CheckinTask, Position,
                            User, now, uid)
from conftest import ADMIN, mk_shift


@pytest.fixture
def act3(db):
    """一个活动：单时段岗位「引导」、两天两段的岗位「搬运」、一场培训。"""
    admin_user = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"签到对象 {uid('t')}",
                   intro="x", location="世纪馆", organizer="校青协",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   status="published", reg_start=now() - timedelta(days=1),
                   reg_end=now() + timedelta(days=1), created_by=admin_user.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin_user.id, added_by=admin_user.id))
    one = mk_shift(id=uid("g"), activity_id=act.id, name="引导",
                   start_time=now() + timedelta(days=2),
                   end_time=now() + timedelta(days=2, hours=4), mode="pick", sort=0)
    d2, d3 = now() + timedelta(days=2), now() + timedelta(days=3)
    two = mk_shift(id=uid("g"), activity_id=act.id, name="搬运", mode="pick", sort=1,
                   periods=[{"start_time": d2, "end_time": d2 + timedelta(hours=3)},
                            {"start_time": d3, "end_time": d3 + timedelta(hours=3)}])
    train = mk_shift(id=uid("g"), activity_id=act.id, name="赛前培训",
                     kind="training", start_time=now() + timedelta(days=1),
                     end_time=now() + timedelta(days=1, hours=2),
                     mode="pick", hours_mode="checkin", sort=2)
    db.add_all([one, two, train])
    db.flush()
    p1 = Position(id=uid("p"), shift_id=one.id, name="引导", quota=5, sort=0)
    p2 = Position(id=uid("p"), shift_id=two.id, name="搬运", quota=5, sort=0)
    db.add_all([p1, p2])
    db.commit()
    return act, p1, p2, train, (f"{d2:%Y-%m-%d}", f"{d3:%Y-%m-%d}")


def targets(client, admin, act):
    r = client.get(f"/api/staff/activities/{act.id}/checkin-targets", headers=admin)
    assert r.status_code == 200, r.text
    return r.json()["targets"]


def gen(client, admin, act, **body):
    return client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                       headers=admin, json=body)


def test_没开码时没有对象灰着(client, admin, act3):
    assert targets(client, admin, act3[0]) == {}


def test_开了码的岗位和培训整个灰掉(client, admin, act3):
    act, p1, _p2, train, _days = act3
    assert gen(client, admin, act, position_ids=[p1.id]).status_code == 200
    assert gen(client, admin, act, shift_ids=[train.id]).status_code == 200
    t = targets(client, admin, act)
    assert set(t) == {f"p:{p1.id}", f"s:{train.id}"}
    assert t[f"p:{p1.id}"]["all_open"] and t[f"s:{train.id}"]["all_open"]


def test_多时段的岗位按天灰_全开才整个灰(client, admin, act3):
    act, _p1, p2, _train, (day2, day3) = act3
    assert gen(client, admin, act, position_ids=[p2.id], date=day2).status_code == 200
    t = targets(client, admin, act)[f"p:{p2.id}"]
    assert t == {"all_open": False, "open_dates": [day2]}
    # 另一天照样能生成
    assert gen(client, admin, act, position_ids=[p2.id], date=day3).status_code == 200
    t = targets(client, admin, act)[f"p:{p2.id}"]
    assert t == {"all_open": True, "open_dates": [day2, day3]}


def test_关掉的码不算开着_能再生成(client, admin, act3):
    act, p1, *_ = act3
    tid = gen(client, admin, act, position_ids=[p1.id]).json()["id"]
    assert client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                        json={"active": False}).status_code == 200
    assert targets(client, admin, act) == {}
    assert gen(client, admin, act, position_ids=[p1.id]).status_code == 200


def test_过了截止没关的码仍算开着_先关掉才能再生成(client, admin, db, act3):
    """开关没关、已经过了可签截止：仍算开着，灰着、生成被挡。
    一个对象同一时间只能有一张开着的码，要重新生成先关旧码（2026-12-19 定）。"""
    act, p1, *_ = act3
    tid = gen(client, admin, act, position_ids=[p1.id]).json()["id"]
    t = db.get(CheckinTask, tid)
    t.valid_from, t.valid_to = now() - timedelta(hours=2), now() - timedelta(minutes=1)
    db.commit()
    assert targets(client, admin, act)[f"p:{p1.id}"]["all_open"]
    assert gen(client, admin, act, position_ids=[p1.id]).status_code == 409
    # 关掉旧码就能再生成
    assert client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                        json={"active": False}).status_code == 200
    assert targets(client, admin, act) == {}
    assert gen(client, admin, act, position_ids=[p1.id]).status_code == 200


def test_灰着的对象生成会被挡(client, admin, act3):
    """下拉和后端同一个口径：灰掉的就是生成时会撞的。"""
    act, p1, *_ = act3
    gen(client, admin, act, position_ids=[p1.id])
    assert targets(client, admin, act)[f"p:{p1.id}"]["all_open"]
    assert gen(client, admin, act, position_ids=[p1.id]).status_code == 409


def test_不是管理者看不到(client, act3, initiator):
    act = act3[0]
    r = client.get(f"/api/staff/activities/{act.id}/checkin-targets",
                   headers=initiator)
    assert r.status_code == 403


def test_签到码列表给出已签和应签_请假没来的不算应签(client, admin, db, act3,
                                                take_student):
    """表头写「已签/应签」：应签口径同签到大屏的应到岗。

    四个人报了「引导」：一人签到、一人请假没来、一人请假但来签了到、
    一人没来也没请假；另有一人候补，不算。应签 = 3，已签 = 2。
    """
    from backend.models import CheckinRecord, Enrollment
    act, p1, *_ = act3
    tid = gen(client, admin, act, position_ids=[p1.id]).json()["id"]
    task = db.get(CheckinTask, tid)

    def enroll(excused=False, status="enrolled"):
        u = db.query(User).filter(User.student_id == take_student()).one()
        db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=p1.shift_id,
                          position_id=p1.id, user_id=u.id, status=status,
                          excused=excused))
        return u

    came, _excused, excused_came, _absent = (
        enroll(), enroll(excused=True), enroll(excused=True), enroll())
    enroll(status="waitlisted")
    for u in (came, excused_came):
        db.add(CheckinRecord(id=uid("ckr"), task_id=tid, activity_id=act.id,
                             shift_id=p1.shift_id, period_id=task.period_id,
                             position_id=p1.id, user_id=u.id, method="manual"))
    db.commit()

    r = client.get(f"/api/staff/activities/{act.id}/checkin-tasks", headers=admin)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json() if x["id"] == tid)
    assert (row["count"], row["expected"]) == (2, 3)
    assert row["members"][0]["expected"] == 3
