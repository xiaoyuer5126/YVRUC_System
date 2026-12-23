"""活动管理页的「活动概况」：各项数字的口径、权限、补记录活动、SQL 条数。"""
from __future__ import annotations

from datetime import timedelta

from backend.models import (Activity, ActivityManager, CheckinRecord, CheckinTask,
                            Enrollment, HoursRecord, Position, Shift,
                            ViolationRecord, day_of, now, uid)
from conftest import mk_shift
from conftest import ADMIN, POSITION_TEXT, login, student_row
from test_query_budget import sql_of

_days = iter(range(700, 10_000, 3))


def _activity(db, **kw) -> Activity:
    admin = student_row(db, ADMIN)
    act = Activity(id=uid("act"), title=f"概况 {uid('t')}", intro="x",
                   location="世纪馆", contact_group_qr="x",
                   contacts=[{"name": "王", "phone": "13900000000"}],
                   status="published", reg_start=now() - timedelta(days=1),
                   reg_end=now() + timedelta(days=1), created_by=admin.id, **kw)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin.id, added_by=admin.id))
    db.flush()
    return act


def _shift(db, act, name, start, **kw) -> Shift:
    g = mk_shift(id=uid("g"), activity_id=act.id, name=name, start_time=start,
              end_time=start + timedelta(hours=3), **kw)
    db.add(g)
    db.flush()
    return g


def _pos(db, g, name, quota, **kw) -> Position:
    p = Position(id=uid("p"), shift_id=g.id, name=name, quota=quota,
                 waitlist_quota=3, **POSITION_TEXT, **kw)
    db.add(p)
    db.flush()
    return p


def _enr(db, act, g, p, u, status="enrolled", **kw) -> Enrollment:
    e = Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                   position_id=p.id if p else None, user_id=u.id,
                   status=status, joined_at=now(), **kw)
    db.add(e)
    return e


def _checkin(db, act, g, task, u, out=False):
    db.add(CheckinRecord(id=uid("ck"), task_id=task.id, activity_id=act.id,
                         shift_id=g.id, period_id=g.periods[0].id, user_id=u.id,
                         checkin_at=now() - timedelta(minutes=30),
                         checkout_at=now() if out else None))



def _hours(db, act, u, hours, *, kind="manual", reward="", shift_id=None):
    """一笔时长，只有一段。"""
    rec = HoursRecord(id=uid("hrs"), activity_id=act.id, user_id=u.id,
                      source="import" if kind == "import" else "checkin")
    db.add(rec)
    rec.add_segment(kind=kind, date=day_of(now()), hours=hours, reward=reward,
                    shift_id=shift_id)
    return rec

def test_概况各项数字(client, admin, db, take_student):
    u1, u2, u3, u4, u5, u6, u7 = (student_row(db, take_student()) for _ in range(7))
    act = _activity(db)
    # 已开始的「报名即选岗位」场次：岗位甲 2 人满、岗位乙暂停报名并锁定名单
    s1 = _shift(db, act, "上午场", now() - timedelta(hours=1), mode="pick", sort=0)
    pa = _pos(db, s1, "岗位甲", 2, sort=0)
    pb = _pos(db, s1, "岗位乙", 3, sort=1, enroll_paused=True, list_locked=True)
    _enr(db, act, s1, pa, u1)
    _enr(db, act, s1, pa, u2)
    _enr(db, act, s1, pa, u3, "waitlisted")
    _enr(db, act, s1, pb, u4, source="party_school")
    _enr(db, act, s1, pb, u5, "cancelled", cancel_type="locked")
    # 还没开始的「截止后分配」场次：整场 4 个名额，另有一个 2 人的真实岗位
    day = next(_days)
    s2 = _shift(db, act, "下午场", now() + timedelta(days=day), mode="assign", sort=1)
    holder = _pos(db, s2, "待分配", 4, is_placeholder=True, sort=-1)
    real = _pos(db, s2, "引导", 2, sort=0)
    _enr(db, act, s2, holder, u1)
    _enr(db, act, s2, real, u6)
    _enr(db, act, s2, holder, u7, "pending_confirm")
    # 培训不进名额、报名、签到
    tr = _shift(db, act, "培训", now() - timedelta(hours=5), kind="training")
    _enr(db, act, tr, None, u1)
    _enr(db, act, tr, None, u3)

    task = CheckinTask(id=uid("ct"), activity_id=act.id, shift_id=s1.id,
                       period_id=s1.periods[0].id,
                       token=uid("t")[-12:], created_by=u1.id)
    db.add(task)
    db.flush()
    _checkin(db, act, s1, task, u1)               # 签了到没签退
    _checkin(db, act, s1, task, u2, out=True)
    _checkin(db, act, tr, task, u3)               # 培训的签到不算
    _hours(db, act, u1, 3)
    _hours(db, act, u2, 2, kind="shift", reward="pay", shift_id=s1.id)  # 选了劳务：不进志愿时长，进 pay
    _hours(db, act, u4, 1.5)
    db.add(ViolationRecord(id=uid("vio"), user_id=u4.id, activity_id=act.id,
                           kind="late"))
    db.commit()

    r = client.get(f"/api/staff/activities/{act.id}/overview", headers=admin)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["record"] is False
    assert d["enroll"] == {"count": 5, "people": 4, "capacity": 9, "occupied": 6,
                           "waitlist": 2, "applied": 0}
    assert d["checkin"] == {"due": 3, "arrived": 2, "rate": 0.6667,
                            "not_checked_out": 1}
    assert d["hours"] == {"total": 4.5, "party_school": 1.5, "records": 3, "pay": 2.0,
                          "approved": False, "locked": False}
    assert d["violations"] == 1 and d["locked_quit"] == 1

    assert [g["name"] for g in d["shifts"]] == ["上午场", "下午场"]
    g1, g2 = d["shifts"]
    assert (g1["enrolled"], g1["occupied"], g1["capacity"], g1["waitlist"],
            g1["full"], g1["started"]) == (3, 3, 5, 1, False, True)
    by = {p["name"]: p for p in g1["positions"]}
    assert (by["岗位甲"]["occupied"], by["岗位甲"]["quota"], by["岗位甲"]["full"],
            by["岗位甲"]["waitlist"]) == (2, 2, True, 1)
    assert by["岗位乙"]["paused"] is True and by["岗位乙"]["occupied"] == 1
    assert by["岗位乙"]["locked"] is True and by["岗位甲"]["locked"] is False
    assert by["岗位乙"]["full"] is False
    assert (g2["capacity"], g2["occupied"], g2["unassigned"], g2["full"],
            g2["started"]) == (4, 3, 1, False, False)
    assert [(p["name"], p["enrolled"], p["quota"]) for p in g2["positions"]] \
        == [("引导", 1, 2)]


def test_概况的权限(client, admin, initiator, db, take_student):
    act = _activity(db)
    db.commit()
    path = f"/api/staff/activities/{act.id}/overview"
    assert client.get(path, headers=initiator).status_code == 403
    assert client.get(path, headers=login(client, take_student())).status_code == 403
    assert client.get("/api/staff/activities/act_nope/overview",
                      headers=admin).status_code == 404


def test_补记录活动只给名单时长违规(client, admin, db, take_student):
    u1, u2 = (student_row(db, take_student()) for _ in range(2))
    act = _activity(db, recruit_mode="record")
    _hours(db, act, u1, 4, kind="import")
    _hours(db, act, u2, 2.5, kind="import")
    db.add(ViolationRecord(id=uid("vio"), user_id=u2.id, activity_id=act.id,
                           kind="other"))
    db.commit()
    d = client.get(f"/api/staff/activities/{act.id}/overview", headers=admin).json()
    assert d["record"] is True and d["roster"] == 2
    assert d["hours"]["total"] == 6.5 and d["violations"] == 1
    assert "enroll" not in d and "shifts" not in d


def _crowd(db, take_student, n: int) -> str:
    """两个场次、各 n 个岗位，每岗位一人报名并签到、一人候补、一笔时长。"""
    act = _activity(db)
    for k in range(2):
        g = _shift(db, act, f"场次{k}", now() - timedelta(days=next(_days) % 7 + 1),
                   mode="pick", sort=k)
        task = CheckinTask(id=uid("ct"), activity_id=act.id, shift_id=g.id,
                           period_id=g.periods[0].id,
                           token=uid("t")[-12:], created_by=act.created_by)
        db.add(task)
        db.flush()
        for i in range(n):
            p = _pos(db, g, f"岗位{i}", 1, sort=i)
            a, b = (student_row(db, take_student()) for _ in range(2))
            _enr(db, act, g, p, a)
            _enr(db, act, g, p, b, "waitlisted")
            _checkin(db, act, g, task, a)
            _hours(db, act, a, 1)
            db.add(ViolationRecord(id=uid("vio"), user_id=a.id,
                                   activity_id=act.id, kind="late"))
    db.commit()
    return act.id


def test_概况的条数不随人数涨(client, admin, db, take_student):
    few, many = _crowd(db, take_student, 1), _crowd(db, take_student, 8)
    path = "/api/staff/activities/{}/overview"
    assert sql_of(client, admin, path.format(few)) \
        == sql_of(client, admin, path.format(many))
    d = client.get(path.format(many), headers=admin).json()
    assert d["enroll"]["count"] == 16 and d["checkin"]["rate"] == 1


def test_概览按岗位合卡_同名岗位按时段分行(client, admin, db, take_student):
    """同名岗位的几个时段合成一张卡，卡里一个时段一行；统一分配自成一张卡。"""
    u1, u2, u3, u4, u5 = (student_row(db, take_student()) for _ in range(5))
    act = _activity(db)
    day = next(_days)
    # 引导：一个已开始的时段 + 一个还没开始的时段，各是一个看不见的场次
    s1 = _shift(db, act, "引导", now() - timedelta(hours=1), sort=0)
    p1 = _pos(db, s1, "引导", 3)
    s2 = _shift(db, act, "引导", now() + timedelta(days=day), sort=1)
    p2 = _pos(db, s2, "引导", 1, enroll_paused=True)
    s3 = _shift(db, act, "检录", now() + timedelta(days=day, hours=4), sort=2)
    _pos(db, s3, "检录", 3)
    s4 = _shift(db, act, "东门统一分配", now() + timedelta(days=day + 1),
                mode="assign", sort=3)
    holder = _pos(db, s4, "待分配", 4, is_placeholder=True, sort=-1)
    _pos(db, s4, "机动", 2, sort=0)
    _enr(db, act, s1, p1, u1)
    _enr(db, act, s1, p1, u2)
    _enr(db, act, s2, p2, u3)
    _enr(db, act, s2, p2, u5, "cancelled", cancel_type="locked")
    _enr(db, act, s4, holder, u4)
    task = CheckinTask(id=uid("ct"), activity_id=act.id, shift_id=s1.id,
                       period_id=s1.periods[0].id,
                       token=uid("t")[-12:], created_by=u1.id)
    db.add(task)
    db.flush()
    _checkin(db, act, s1, task, u1)              # 签了到没签退
    db.commit()

    d = client.get(f"/api/staff/activities/{act.id}/overview", headers=admin).json()
    cards = d["cards"]
    assert [(c["kind"], c["name"]) for c in cards] == [
        ("position", "引导"), ("position", "检录"), ("assign", "东门统一分配")]
    guide = cards[0]
    assert [x["shift_id"] for x in guide["slots"]] == [s1.id, s2.id]
    a, b = guide["slots"]
    assert (a["enrolled"], a["capacity"], a["due"], a["arrived"], a["rate"],
            a["not_checked_out"], a["full"], a["started"]) \
        == (2, 3, 2, 1, 0.5, 1, False, True)
    # 岗位暂停也算这个时段暂停；还没开始的时段不进签到的分母
    assert (b["enrolled"], b["capacity"], b["full"], b["paused"], b["due"],
            b["rate"], b["locked_quit"]) == (1, 1, True, True, 0, None, 1)
    assert guide["total"] == {"enrolled": 3, "occupied": 3, "capacity": 4,
                              "waitlist": 0, "due": 2, "arrived": 1, "rate": 0.5,
                              "not_checked_out": 1, "locked_quit": 1,
                              "full_slots": 1}
    assert guide["full"] is False
    pool = cards[2]
    assert pool["unassigned"] == 1 and pool["total"]["capacity"] == 4
    assert [p["name"] for p in pool["positions"]] == ["机动"]
    # 卡片的数和全活动的合计对得上
    assert sum(c["total"]["enrolled"] for c in cards) == d["enroll"]["count"]
    assert sum(c["total"]["not_checked_out"] for c in cards) \
        == d["checkin"]["not_checked_out"]


def test_概览合卡_各时段组名不同时卡头不写组名(client, admin, db):
    """同名岗位的几个时段分属不同岗位组时，卡头不写组名（以前只取第一个时段的组，
    组名里带着时间，像是这张卡只管那一个时段），组名留在每个时段那一行。"""
    act = _activity(db)
    day = next(_days)
    a1 = _shift(db, act, "后勤", now() + timedelta(days=day), sort=0)
    _pos(db, a1, "后勤", 4, group_name="后勤组 19日早")
    a2 = _shift(db, act, "后勤", now() + timedelta(days=day, hours=5), sort=1)
    _pos(db, a2, "后勤", 4, group_name="后勤组 19日午")
    b1 = _shift(db, act, "检录", now() + timedelta(days=day + 1), sort=2)
    _pos(db, b1, "检录", 2, group_name="检录组")
    b2 = _shift(db, act, "检录", now() + timedelta(days=day + 1, hours=5), sort=3)
    _pos(db, b2, "检录", 2, group_name="检录组")
    db.commit()

    cards = client.get(f"/api/staff/activities/{act.id}/overview",
                       headers=admin).json()["cards"]
    by = {c["name"]: c for c in cards}
    assert by["后勤"]["group"] == ""
    assert [x["group"] for x in by["后勤"]["slots"]] == ["后勤组 19日早", "后勤组 19日午"]
    # 各时段同属一组：卡头照旧写组名
    assert by["检录"]["group"] == "检录组"
