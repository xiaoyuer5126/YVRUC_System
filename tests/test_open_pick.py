"""开放选岗：「截止后统一分配」的场次排完班后转成「报名即选岗位」。

条件是建了真实岗位、「待分配」里一个人都不挂（正式、候补、待确认、待筛选都算）；
转过去之后占位岗位删掉，新来的人按各岗位名额自己挑。不用进编辑态。
几个岗位的批次拆成各自的普通岗位（一岗一场），时段沿用这一批。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from backend.models import Activity, AuditLog, Enrollment, Position, Shift, now, uid
from conftest import POSITION_TEXT, editing, login, upload_qr


@pytest.fixture
def published(client, admin, db):
    """报名中的活动 + 一个 assign 场次（人数上限 3、候补 2）。"""
    r = client.post("/api/staff/activities", headers=admin,
                    json={"contact_group_qr": upload_qr(client, admin), "title": f"开放选岗 {uid('t')}",
                          "organizer": "校青协", "intro": "x", "location": "世纪馆",
                          "contacts": [{"name": "王", "phone": "13900000000"}],
                          "reg_start": (now() - timedelta(hours=1)).isoformat(),
                          "reg_end": (now() + timedelta(days=3)).isoformat()})
    aid = r.json()["id"]
    r = client.post(f"/api/staff/activities/{aid}/shifts", headers=admin,
                    json={"name": "统一分配场", "mode": "assign", "capacity": 3,
                          "waitlist_quota": 2,
                          "periods": [{"start_time": (now() + timedelta(days=6)).isoformat(),
                          "end_time": (now() + timedelta(days=6, hours=4)).isoformat()}]})
    assert r.status_code == 200, r.text
    db.get(Activity, aid).status = "published"
    db.commit()
    return aid, db.get(Shift, r.json()["id"])


def _enroll(client, aid, g, tok, **body):
    return client.post(f"/api/activities/{aid}/shifts/{g.id}/enroll",
                       headers=tok, json=body)


def _position(client, admin, aid, g, name, quota) -> str:
    with editing(client, admin, aid):
        r = client.post(f"/api/staff/shifts/{g.id}/positions", headers=admin,
                        json={"name": name, "quota": quota, **POSITION_TEXT})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _open(client, admin, g):
    return client.post(f"/api/staff/shifts/{g.id}/open-pick", headers=admin)


def test_排完班开放选岗_之后按岗位名额自选(client, admin, db, published, take_student):
    aid, g = published
    holder_id = g.placeholder().id
    toks = [login(client, take_student()) for _ in range(3)]
    ids = [_enroll(client, aid, g, t).json()["enrollment_id"] for t in toks]
    # 第三个人报了又退：「待分配」上留下一条历史记录
    assert client.delete(f"/api/activities/enrollments/{ids[2]}",
                         headers=toks[2]).status_code == 200
    a = _position(client, admin, aid, g, "甲", 3)
    assert client.post(f"/api/staff/shifts/{g.id}/assign/apply", headers=admin,
                       json={"plan": [{"enrollment_id": i, "position_id": a}
                                      for i in ids[:2]]}).status_code == 200

    r = _open(client, admin, g)          # 不进编辑态
    assert r.status_code == 200, r.text

    sh = client.get(f"/api/activities/{aid}", headers=admin).json()["shifts"][0]
    assert sh["mode"] == "pick"
    assert [p["id"] for p in sh["positions"]] == [a], "待分配删掉了"
    assert sh["name"] == "甲", "场次名跟岗位名对齐"
    db.expire_all()
    assert db.get(Position, holder_id) is None
    assert db.get(Enrollment, ids[2]).status == "cancelled", "历史记录还在"
    assert db.get(Enrollment, ids[2]).position_id is None
    assert {db.get(Enrollment, i).position_id for i in ids[:2]} == {a}, "分好的人不动"
    log = (db.query(AuditLog).filter(AuditLog.target_id == g.id)
           .order_by(AuditLog.created_at.desc()).first())
    assert "开放选岗" in log.summary

    # 不选岗位不能报了
    t = login(client, take_student())
    r = _enroll(client, aid, g, t)
    assert r.status_code == 400 and "请选择具体岗位" in r.json()["detail"]
    # 甲还空着一个位子，第三个位子给了他；再来的人进候补
    r = _enroll(client, aid, g, t, position_id=a)
    assert r.status_code == 200 and r.json()["status"] == "enrolled", r.text
    r = _enroll(client, aid, g, login(client, take_student()), position_id=a)
    assert r.status_code == 200 and r.json()["status"] == "waitlisted", r.text


def _training(client, admin, aid, scope):
    start = now() + timedelta(days=5)
    with editing(client, admin, aid):
        r = client.post(f"/api/staff/activities/{aid}/shifts", headers=admin,
                        json={"name": "岗前培训", "kind": "training",
                              "applies_to_positions": scope, "hours_mode": "none",
                              "location": "排练厅",
                              "periods": [{"start_time": start.isoformat(),
                              "end_time": (start + timedelta(hours=2)).isoformat()}]})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_几个岗位的批次开放选岗_拆成各自的普通岗位(client, admin, db, published,
                                         take_student):
    """一岗一场：每个岗位各成一条普通岗位，时段沿用这一批；人、组长、名额跟着
    各自的岗位走，候补从此各排各的。"""
    from backend.models import CheckinTask, new_checkin_token
    from conftest import student_row, ADMIN

    aid, g = published                       # 人数上限 3
    holder_id = g.placeholder().id
    with editing(client, admin, aid):
        r = client.post(f"/api/staff/shifts/{g.id}/positions", headers=admin,
                        json={"name": "甲", "quota": 3, "waitlist_quota": 1,
                              "needs_leader": True, "leader_task": "带队进场",
                              **POSITION_TEXT})
        assert r.status_code == 200, r.text
        a = r.json()["id"]
    b = _position(client, admin, aid, g, "乙", 2)
    training = _training(client, admin, aid, [holder_id])
    ids = [_enroll(client, aid, g, login(client, take_student())).json()["enrollment_id"]
           for _ in range(3)]
    assert client.post(f"/api/staff/shifts/{g.id}/assign/apply", headers=admin,
                       json={"plan": [{"enrollment_id": ids[0], "position_id": a},
                                      {"enrollment_id": ids[1], "position_id": a},
                                      {"enrollment_id": ids[2], "position_id": b}]}
                       ).status_code == 200
    assert client.post(f"/api/staff/enrollments/{ids[0]}/leader", headers=admin,
                       json={"is_leader": True}).status_code == 200
    # 乙岗位单独开过签到码：跟着乙走，时段换成新场次里的那一段
    task = CheckinTask(id=uid("tsk"), activity_id=aid, shift_id=g.id,
                       period_id=g.periods[0].id, position_id=b, mode="position",
                       token=new_checkin_token(),
                       created_by=student_row(db, ADMIN).id)
    db.add(task)
    db.commit()
    start, end = g.start_time, g.end_time

    r = _open(client, admin, g)
    assert r.status_code == 200, r.text
    assert r.json()["shift_ids"][0] == g.id and len(r.json()["shift_ids"]) == 2
    g2 = r.json()["shift_ids"][1]

    db.expire_all()
    s1, s2 = db.get(Shift, g.id), db.get(Shift, g2)
    assert (s1.mode, s1.name, [p.id for p in s1.positions]) == ("pick", "甲", [a])
    assert (s2.mode, s2.name, [p.id for p in s2.positions]) == ("pick", "乙", [b])
    assert (s2.start_time, s2.end_time) == (start, end), "时段沿用这一批"
    assert s2.lock_hours == s1.lock_hours and s2.hours_mode == s1.hours_mode
    assert db.get(Position, holder_id) is None
    e = [db.get(Enrollment, i) for i in ids]
    assert [(x.shift_id, x.position_id, x.status) for x in e] == [
        (g.id, a, "enrolled"), (g.id, a, "enrolled"), (g2, b, "enrolled")]
    assert e[0].is_leader, "组长身份保留"
    assert db.get(Position, a).quota == 3 and db.get(Position, b).quota == 2
    t = db.get(CheckinTask, task.id)
    assert t.shift_id == g2 and t.period_id == s2.periods[0].id
    assert sorted(db.get(Shift, training).applies_to_positions) == sorted([a, b]), \
        "圈着待分配的培训改圈这一批的岗位"
    log = (db.query(AuditLog).filter(AuditLog.target_id == g.id)
           .order_by(AuditLog.created_at.desc()).first())
    assert "拆成 2 个普通岗位" in log.summary and "「乙」（2 人）" in log.summary

    # 名额和候补各算各的：乙剩 1 个位子，再来的人在乙的候补里；甲还有空位
    r = _enroll(client, aid, s2, login(client, take_student()), position_id=b)
    assert r.status_code == 200 and r.json()["status"] == "enrolled", r.text
    r = _enroll(client, aid, s2, login(client, take_student()), position_id=b)
    assert r.status_code == 200 and r.json()["status"] == "waitlisted", r.text
    r = _enroll(client, aid, s1, login(client, take_student()), position_id=a)
    assert r.status_code == 200 and r.json()["status"] == "enrolled", r.text
    r = _enroll(client, aid, s1, login(client, take_student()), position_id=b)
    assert r.status_code >= 400, "乙不再属于原来这一场"


def test_几个岗位的批次开过整批签到码_先删再开放(client, admin, db, published):
    """整批一张的签到码拆开后只管得到一个岗位，先拦下。"""
    from backend.models import CheckinTask, new_checkin_token
    from conftest import student_row, ADMIN

    aid, g = published
    _position(client, admin, aid, g, "甲", 2)
    _position(client, admin, aid, g, "乙", 1)
    db.add(CheckinTask(id=uid("tsk"), activity_id=aid, shift_id=g.id,
                       period_id=g.periods[0].id, mode="shift",
                       token=new_checkin_token(),
                       created_by=student_row(db, ADMIN).id))
    db.commit()
    r = _open(client, admin, g)
    assert r.status_code == 409 and "整批的签到码" in r.json()["detail"]
    db.expire_all()
    assert db.get(Shift, g.id).mode == "assign"


def test_判完之后才报进来的待筛选报名不被清掉(client, admin, db, published,
                                       take_student, monkeypatch):
    """问卷申请那条路不拿场次锁：判「待分配没人」到删占位之间可能正好有人报进来。
    锁里再核一遍状态，宁可让他重试，也不把一条待筛选的报名静默清掉。"""
    from backend.models import Enrollment, uid
    from backend.routers import staff_activities as sa
    from conftest import student_row

    aid, g = published
    holder = g.placeholder().id
    sid = take_student()
    u = student_row(db, sid)
    enr_id = uid("e")
    db.add(Enrollment(id=enr_id, activity_id=aid, shift_id=g.id, user_id=u.id,
                      position_id=holder, status="applied"))
    db.commit()
    _position(client, admin, aid, g, "甲", 2)
    # 把锁内那道检查伪装成「已经判过、没人」：检查与更新之间有人报了名就是这个样子
    monkeypatch.setattr(sa, "_holder_occupants", lambda _db, _holder: "")

    r = _open(client, admin, g)
    assert r.status_code == 409 and "刚有人报了名" in r.json()["detail"], r.text
    db.expire_all()
    assert db.get(Enrollment, enr_id).position_id == holder, "待筛选的报名被清掉了"


def test_待分配还有人_409(client, admin, db, published, take_student):
    aid, g = published
    _position(client, admin, aid, g, "甲", 3)
    assert _enroll(client, aid, g, login(client, take_student())).status_code == 200
    r = _open(client, admin, g)
    assert r.status_code == 409
    assert "1 人还没分到岗位" in r.json()["detail"]
    assert "一键分配" in r.json()["detail"]
    db.expire_all()
    assert db.get(Shift, g.id).mode == "assign" and g.placeholder() is not None


def test_待分配上有候补_409(client, admin, db, published, take_student):
    """候补排在占位岗位上，一键分配挪不走他们：要先处理。"""
    aid, g = published                       # 人数上限 3
    a = _position(client, admin, aid, g, "甲", 3)
    ids = [_enroll(client, aid, g, login(client, take_student())).json()["enrollment_id"]
           for _ in range(4)]
    assert db.get(Enrollment, ids[3]).status == "waitlisted"
    assert client.post(f"/api/staff/shifts/{g.id}/assign/apply", headers=admin,
                       json={"plan": [{"enrollment_id": i, "position_id": a}
                                      for i in ids[:3]]}).status_code == 200
    r = _open(client, admin, g)
    assert r.status_code == 409
    assert "1 人在候补" in r.json()["detail"]


def test_还没建岗位_409(client, admin, published):
    _aid, g = published
    r = _open(client, admin, g)
    assert r.status_code == 409 and "还没建岗位" in r.json()["detail"]


def test_不是统一分配的场次_409(client, admin, open_group):
    _act, g = open_group(3)
    r = _open(client, admin, g)
    assert r.status_code == 409 and "报名即选岗位" in r.json()["detail"]


def test_锁里认出岗位已被删掉(db, published, take_student):
    """锁外落在「待分配」上的报名，排到锁里时它可能已被开放选岗删掉。"""
    from backend import enroll_logic as logic
    from backend.models import User

    aid, g = published
    u = db.query(User).filter(User.student_id == take_student()).one()
    assert not logic.enroll_ledger(db, aid, g.id, g.placeholder().id, u.id, [g]).gone
    assert logic.enroll_ledger(db, aid, g.id, "p_missing", u.id, [g]).gone


def test_圈着待分配的题换成圈这一场的岗位(client, admin, db, published):
    """「待分配」退场后这一场由真实岗位接着收人：只问这一场的题照样问报这一场
    的人，不会因为占位岗位没了就对谁都不显示。"""
    from backend.models import FormQuestion

    aid, g = published
    holder_id = g.placeholder().id
    other = FormQuestion(id=uid("q"), activity_id=aid, kind="text", title="别处",
                         sort=1, applies_to_positions=["p_elsewhere"])
    mine = FormQuestion(id=uid("q"), activity_id=aid, kind="text", title="这一场",
                        sort=0, applies_to_positions=[holder_id])
    db.add_all([mine, other])
    db.commit()
    a = _position(client, admin, aid, g, "甲", 2)
    assert _open(client, admin, g).status_code == 200
    db.expire_all()
    assert db.get(FormQuestion, mine.id).applies_to_positions == [a]
    assert db.get(FormQuestion, other.id).applies_to_positions == ["p_elsewhere"]


def test_单岗位批次开放选岗_圈着待分配的培训改圈这个岗位(client, admin, db, published):
    """只有一个岗位时「待分配」退场是删 1 补 1，个数不变：培训范围照样要改写，
    不然还圈着已删的「待分配」，谁也叫不到。"""
    aid, g = published
    holder_id = g.placeholder().id
    a = _position(client, admin, aid, g, "甲", 2)
    training = _training(client, admin, aid, [holder_id])
    assert _open(client, admin, g).status_code == 200
    db.expire_all()
    assert db.get(Shift, training).applies_to_positions == [a]


def test_同一批统一分配里岗位不能重名(client, admin, published):
    """导入排班按岗位名对应，同一批里两个同名岗位就认不出是哪一个。"""
    aid, g = published
    _position(client, admin, aid, g, "引导", 2)
    other = _position(client, admin, aid, g, "签到", 2)
    with editing(client, admin, aid):
        r = client.post(f"/api/staff/shifts/{g.id}/positions", headers=admin,
                        json={"name": "引导", "quota": 2, **POSITION_TEXT})
        assert r.status_code == 400 and "不能重复" in r.json()["detail"]
        r = client.patch(f"/api/staff/positions/{other}", headers=admin,
                         json={"name": "引导"})
        assert r.status_code == 400 and "不能重复" in r.json()["detail"]
