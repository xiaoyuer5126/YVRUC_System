"""岗位组：同一活动里组名相同的岗位共用组长，跨场次也算。

这里的组都按默认的「要一位组长、不自动设」：几位组长和按意愿自动设上
见 test_leader_count.py。
"""
from __future__ import annotations

from datetime import timedelta

from backend.models import Enrollment, Position, User, uid
from conftest import ADMIN, POSITION_TEXT, login, mk_post, mk_shift


def _group_of(client, admin, db, enrolled_activity, take_student, *,
              group_name="东门片区", n_each=2):
    """把已有岗位并入一个组，再加一个同组岗位（自带场次、时段相同），
    两边各报几个人。"""
    act, shift, first = enrolled_activity
    p1 = shift.positions[0]
    p1.group_name = group_name
    p1.needs_leader = True
    # 岗位自带时段：同组的第二个岗位在它自己那一场里，时段与第一个相同
    g2 = mk_shift(id=uid("g"), activity_id=act.id, name="东门检录",
                  start_time=shift.start_time, end_time=shift.end_time,
                  mode="pick", sort=1)
    db.add(g2)
    db.flush()
    p2 = Position(id=uid("p"), shift_id=g2.id, name="东门检录", quota=5,
                  waitlist_quota=2, group_name=group_name, sort=0,
                  **POSITION_TEXT)
    db.add(p2)
    db.commit()

    for pos in (p1, p2):
        for _ in range(n_each):
            t = login(client, take_student())
            r = client.post(f"/api/activities/{act.id}/shifts/"
                            f"{pos.shift_id}/enroll",
                            headers=t, json={"position_id": pos.id,
                                             "leader_willing": True})
            assert r.status_code == 200, r.text
    return act, shift, p1, p2


def _make_leader(client, admin, db, *positions):
    """组长不自动产生：测试里由管理者指定第一个有意愿的人。"""
    head = next(r for r in _enrolled(db, *positions) if r.leader_willing)
    assert _appoint(client, admin, head.id).status_code == 200
    db.expire_all()
    return db.get(Enrollment, head.id)


def _leaders(db, *positions):
    return (db.query(Enrollment)
            .filter(Enrollment.position_id.in_([p.id for p in positions]),
                    Enrollment.is_leader.is_(True),
                    Enrollment.status == "enrolled").all())


def _appoint(client, admin, enr_id, on=True):
    return client.post(f"/api/staff/enrollments/{enr_id}/leader",
                       headers=admin, json={"is_leader": on})


def _enrolled(db, *positions):
    return (db.query(Enrollment)
            .filter(Enrollment.position_id.in_([p.id for p in positions]),
                    Enrollment.status == "enrolled")
            .order_by(Enrollment.joined_at).all())


def _same_group_elsewhere(db, act, shift, group_name, *, name="下午引导",
                          hours_later=6):
    """同一活动的另一个场次里放一个同组岗位，返回 (场次, 岗位)。"""
    g2 = mk_shift(id=uid("g"), activity_id=act.id, name="下午场",
                  start_time=shift.start_time + timedelta(hours=hours_later),
                  end_time=shift.end_time + timedelta(hours=hours_later),
                  mode="pick", sort=1)
    db.add(g2)
    db.flush()
    p = Position(id=uid("p"), shift_id=g2.id, name=name, quota=5,
                 group_name=group_name, needs_leader=True, sort=0,
                 **POSITION_TEXT)
    db.add(p)
    db.commit()
    return g2, p


def test_同组岗位跨场次共用一名组长(client, admin, db, enrolled_activity,
                                take_student):
    """「东门片区」的引导在上午场、检录在下午场：还是一个组、共用那一位组长——
    岗位各带自己的时段，按场次分组就会给同一片区各派一套组长。"""
    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    g2, p3 = _same_group_elsewhere(db, act, shift, p1.group_name)
    t = login(client, take_student())
    r = client.post(f"/api/activities/{act.id}/shifts/{g2.id}/enroll", headers=t,
                    json={"position_id": p3.id, "leader_willing": True})
    assert r.status_code == 200, r.text

    # 指定上午场的人当组长，下午场那个岗位问到的是同一个人
    head = _make_leader(client, admin, db, p1)
    name = db.get(User, head.user_id).name
    d = client.get(f"/api/activities/{act.id}", headers=admin).json()
    pos = {p["name"]: p for g in d["shifts"] for p in g["positions"]}
    assert pos[p3.name]["leader_name"] == name
    assert set(pos[p3.name]["group_positions"]) == {p1.name, p2.name, p3.name}
    assert pos[p3.name]["needs_leader"] is True

    # 这个组只要一位组长：指定下午场的人，上午场那位跟着卸任
    later = _enrolled(db, p3)[0]
    assert _appoint(client, admin, later.id).status_code == 200
    db.expire_all()
    assert [x.id for x in _leaders(db, p1, p2, p3)] == [later.id]


def test_同组时段不同保存时提醒组长顾不全(client, admin, db, enrolled_activity,
                                    take_student):
    """一个人只站一个时段：同组岗位的时段不一样，保存照常，但要提醒一句。"""
    from conftest import editing

    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    note = "本组岗位时间不完全相同，组长可能无法全程在场"
    with editing(client, admin, act.id):
        # 同组的两个岗位时段相同，不提醒
        r = client.patch(f"/api/staff/posts/{p2.id}", headers=admin,
                         json={"location": "东门外侧"})
        assert r.status_code == 200 and not r.json()["warning"], r.text

        # 新岗位的时段不一样：照常建，带上提醒
        r = mk_post(client, admin, act.id, name="下午检录", quota=2,
                    group_name=p1.group_name,
                    periods=[{"start_time": (shift.start_time + timedelta(hours=6)).isoformat(),
                              "end_time": (shift.end_time + timedelta(hours=6)).isoformat()}])
        assert r.status_code == 200 and r.json()["warning"] == note, r.text
        # 改组里已有的岗位也照样提醒
        r = client.patch(f"/api/staff/posts/{p2.id}", headers=admin,
                         json={"location": "东门内侧"})
        assert r.status_code == 200 and r.json()["warning"] == note, r.text


def test_需要组长就必须写组长任务(client, admin, db, open_group):
    """任务说明是发给组长的：勾了不写，等于让他自己猜。"""
    from conftest import editing

    act, g = open_group(2)
    pos_id = g.test_position_id
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/posts/{pos_id}", headers=admin,
                         json={"needs_leader": True})
        assert r.status_code == 400 and "组长任务" in r.json()["detail"]
        r = client.patch(f"/api/staff/posts/{pos_id}", headers=admin,
                         json={"needs_leader": True,
                               "leader_task": "带队进场、清点人数"})
        assert r.status_code == 200, r.text


def test_任命组长通知带上组长任务(client, admin, db, enrolled_activity,
                                 take_student):
    """任命时把任务一并告诉他；「我的报名」里也留一份随时能翻回来。"""
    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    for pos in (p1, p2):
        pos.leader_task = "带队进场、清点人数"
    db.commit()
    head = next(r for r in _enrolled(db, p1, p2) if r.leader_willing)
    assert _appoint(client, admin, head.id).status_code == 200
    u = db.get(User, head.user_id)
    h = login(client, u.student_id)
    notes = client.get("/api/me/notifications", headers=h).json()["items"]
    n = next(x for x in notes if x["title"] == f"您已成为岗位组长｜{act.title}")
    assert "组长任务：带队进场、清点人数" in n["content"]
    row = next(r for r in client.get("/api/me/enrollments", headers=h).json()
               if r["id"] == head.id)
    assert row["is_leader"] and row["leader_task"] == "带队进场、清点人数"


def test_组长任务全组共用一份(client, admin, db, enrolled_activity, take_student):
    """组长任务整组一份：写在哪个岗位上都对齐到全组，念给组长听的也是
    这一份，不看他占的是组里哪个岗位。"""
    from conftest import editing

    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/posts/{p2.id}", headers=admin,
                         json={"leader_task": "带队进场、清点人数"})
        assert r.status_code == 200, r.text
        # 同组另一个岗位跟着对齐，留痕里写明动了几个
        db.expire_all()
        assert db.get(Position, p1.id).leader_task == "带队进场、清点人数"
        # 新加进这个组、自己没写任务的岗位沿用组里那一份
        r = mk_post(client, admin, act.id, name="东门医疗点", quota=2,
                    group_name=p1.group_name, needs_leader=True,
                    periods=[{"start_time": shift.start_time.isoformat(),
                              "end_time": shift.end_time.isoformat()}])
        assert r.status_code == 200, r.text
        p3 = db.get(Position, r.json()["id"])
        assert p3.leader_task == "带队进场、清点人数"

    # 组长占的是 p1，念的是组里那一份
    head = _make_leader(client, admin, db, p1)
    u = db.get(User, head.user_id)
    h = login(client, u.student_id)
    notes = client.get("/api/me/notifications", headers=h).json()["items"]
    n = next(x for x in notes if x["title"] == f"您已成为岗位组长｜{act.title}")
    assert "组长任务：带队进场、清点人数" in n["content"]


def test_改组长任务时组长在兄弟岗位上也收得到(client, admin, db,
                                          enrolled_activity, take_student):
    """组长任务全组共用一份，留痕却挂在被编辑的那个岗位上：组长占的是组里另一个
    岗位，只按岗位发他就收不到这条变更提醒。"""
    from conftest import editing

    act, _shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                    take_student)
    head = _make_leader(client, admin, db, p1)
    h = login(client, db.get(User, head.user_id).student_id)
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/posts/{p2.id}", headers=admin,
                         json={"leader_task": "带队进场、清点人数"})
        assert r.status_code == 200, r.text
    notes = client.get("/api/me/notifications", headers=h).json()["items"]
    n = next(x for x in notes if x["title"] == f"志愿活动信息变更｜{act.title}")
    assert "组长任务" in n["content"] and "带队进场、清点人数" in n["content"]


def test_没开自动设组长时报名不产生组长(client, admin, db, enrolled_activity,
                                      take_student):
    """没勾「按意愿自动设组长」的组，组长只由管理者指定：四个人都勾了愿意，
    也一个都不自动上，意愿只是给管理者的参考。"""
    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    assert _leaders(db, p1, p2) == []
    # 意愿保留着，给管理者看（_group_of 里四个人都勾了）
    assert sum(r.leader_willing for r in _enrolled(db, p1, p2)) == 4


def test_只要一位组长时同组始终只有一个(client, admin, db, enrolled_activity,
                                      take_student):
    """组长可以来自组里任一岗位；只要一位时指定新人会摘掉原组长。"""
    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    rows = _enrolled(db, p1, p2)
    a = next(r for r in rows if r.position_id == p1.id)
    b = next(r for r in rows if r.position_id == p2.id)

    assert _appoint(client, admin, a.id).status_code == 200
    db.expire_all()
    assert [x.id for x in _leaders(db, p1, p2)] == [a.id]

    assert _appoint(client, admin, b.id).status_code == 200
    db.expire_all()
    leaders = _leaders(db, p1, p2)
    assert len(leaders) == 1 and leaders[0].id == b.id


def test_没开自动设组长时退选只提醒管理者(client, admin, db,
                                        enrolled_activity, take_student):
    """没勾「按意愿自动设组长」的组，组长空出来不自动补，只提醒管理者。"""
    from backend.models import Notification, User

    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    leader = _enrolled(db, p1, p2)[0]
    assert _appoint(client, admin, leader.id).status_code == 200
    # 锁定前组长退选不提醒（锁定时统一提醒），这里测锁定后的
    assert client.post(f"/api/staff/shifts/{shift.id}/lock", headers=admin,
                       json={"locked": True}).status_code == 200
    u = db.get(User, leader.user_id)
    t = login(client, u.student_id)
    assert client.delete(f"/api/activities/enrollments/{leader.id}",
                         headers=t).status_code == 200
    db.expire_all()
    assert _leaders(db, p1, p2) == [], "不该有人自动顶上"
    admin_user = db.query(User).filter(User.student_id == ADMIN).one()
    n = (db.query(Notification)
         .filter(Notification.user_id == admin_user.id,
                 Notification.title == f"志愿活动组长空缺｜{act.title}").count())
    assert n == 1, "管理者要收到（且只收到一条）重新指定的提醒"


def test_取消组长身份不自动补位(client, admin, db, enrolled_activity,
                              take_student):
    """手动取消是管理者的决定：补位会把它在下一秒顶回去，所以不补。"""
    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    a = next(r for r in _enrolled(db, p1, p2) if r.leader_willing)
    _appoint(client, admin, a.id)
    assert _appoint(client, admin, a.id, on=False).status_code == 200
    db.expire_all()
    assert _leaders(db, p1, p2) == []
    # 意愿不动：取消组长不等于他不想当了，管理者改主意可以再指回来
    assert db.get(Enrollment, a.id).leader_willing is True


def test_不同组各有各的组长(client, admin, db, enrolled_activity, take_student):
    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    p3 = Position(id=uid("p"), shift_id=shift.id, name="南门引导", quota=5,
                  group_name="南门片区", needs_leader=True, sort=2,
                  **POSITION_TEXT)
    db.add(p3)
    db.commit()
    t = login(client, take_student())
    assert client.post(f"/api/activities/{act.id}/shifts/{shift.id}/enroll",
                       headers=t, json={"position_id": p3.id,
                                        "leader_willing": True}).status_code == 200
    x = _enrolled(db, p1, p2)[0]
    y = _enrolled(db, p3)[0]
    assert _appoint(client, admin, x.id).status_code == 200
    assert _appoint(client, admin, y.id).status_code == 200
    db.expire_all()
    # 指定南门的组长不会摘掉东门的
    assert [r.id for r in _leaders(db, p1, p2)] == [x.id]
    assert [r.id for r in _leaders(db, p3)] == [y.id]


def test_岗位详情展示同组岗位(client, admin, db, enrolled_activity, take_student):
    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    from backend.models import User

    leader = _make_leader(client, admin, db, p1, p2)
    name = db.get(User, leader.user_id).name
    d = client.get(f"/api/activities/{act.id}", headers=admin).json()
    # 同组的两个岗位各在自己那一场里：详情里按岗位名找
    pos = {p["name"]: p for g in d["shifts"] for p in g["positions"]}
    assert set(pos[p1.name]["group_positions"]) == {p1.name, p2.name}
    # 管理者看得到；组里任一岗位问到的都是同一个组长
    assert pos[p1.name]["leader_name"] == pos[p2.name]["leader_name"] == name


def test_组长可以看组员联系方式(client, admin, db, enrolled_activity,
                              take_student):
    """组长要在现场找得到人；这是把手机号给另一个同学，所以每次都留痕。"""
    from backend.models import AuditLog, User

    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    leader = _make_leader(client, admin, db, p1, p2)
    who = db.get(User, leader.user_id)
    h = login(client, who.student_id)

    r = client.get(f"/api/me/enrollments/{leader.id}/team", headers=h)
    assert r.status_code == 200, r.text
    d = r.json()
    # 同组两个岗位的人都在，且带着联系方式
    assert {m["position"] for m in d["members"]} == {p1.name, p2.name}
    expected = {u.student_id: (u.phone, u.wechat)
                for u in (db.get(User, e.user_id) for e in _enrolled(db, p1, p2))}
    assert {m["student_id"]: (m["phone"], m["wechat"])
            for m in d["members"]} == expected
    assert len(d["members"]) == len(expected)
    assert next(m for m in d["members"] if m["is_me"])["is_leader"] is True

    logs = db.query(AuditLog).filter(AuditLog.action == "view_team",
                                     AuditLog.activity_id == act.id).all()
    assert len(logs) == 1 and not logs[0].visible      # 志愿者侧看不到这条


def test_非组长不能看组员联系方式(client, admin, db, enrolled_activity,
                                take_student):
    from backend.models import User

    act, shift, p1, p2 = _group_of(client, admin, db, enrolled_activity,
                                   take_student)
    leader = _make_leader(client, admin, db, p1, p2)
    plain = (db.query(Enrollment)
             .filter(Enrollment.position_id.in_([p1.id, p2.id]),
                     Enrollment.is_leader.is_(False),
                     Enrollment.status == "enrolled").first())
    h = login(client, db.get(User, plain.user_id).student_id)

    assert client.get(f"/api/me/enrollments/{plain.id}/team",
                      headers=h).status_code == 403
    # 也不能拿组长的报名 id 去查
    assert client.get(f"/api/me/enrollments/{leader.id}/team",
                      headers=h).status_code == 404
