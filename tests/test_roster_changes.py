"""人员变动：流水、锁定后减员提醒、日报，以及组长联系方式的可见范围。"""
from __future__ import annotations

from datetime import timedelta

from backend import config, scheduled
from backend.models import (Enrollment, Notification, Position, Shift, now,
                            uid)
from conftest import mk_shift
from conftest import POSITION_TEXT, editing, login, student_row


def _enroll(client, act, g, sid, **body):
    # 不能用 setdefault：默认值会被提前求值，而 test_position_id 只有
    # open_group 造出来的场次才有
    if "position_id" not in body:
        body["position_id"] = g.test_position_id
    return client.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll",
                       headers=login(client, sid), json=body)


def test_报名与退选进人员变动流水(client, admin, db, open_group, take_student):
    """此前完全不留痕，活动前一天少了人只能到现场才发现。"""
    act, g = open_group(3, day_offset=0, start_in_hours=100)
    sid = take_student()
    enr_id = _enroll(client, act, g, sid).json()["enrollment_id"]
    client.delete(f"/api/activities/enrollments/{enr_id}",
                  headers=login(client, sid))

    roster = client.get(f"/api/staff/shifts/{g.id}/roster", headers=admin).json()
    actions = [c["action"] for c in roster["roster_changes"]]
    assert "enroll" in actions and "cancel" in actions
    assert any(sid in c["summary"] for c in roster["roster_changes"])


def test_候补与转正也记流水(client, admin, db, open_group, take_student):
    act, g = open_group(1, day_offset=0, start_in_hours=100)
    first = take_student()
    enr_id = _enroll(client, act, g, first).json()["enrollment_id"]
    queued = take_student()
    r = _enroll(client, act, g, queued)
    assert r.json()["status"] == "waitlisted"
    wl_id = r.json()["enrollment_id"]
    client.delete(f"/api/activities/enrollments/{enr_id}",
                  headers=login(client, first))
    # 名额空出来 → 候补第一位待确认，本人点确认才算转正
    r = client.post(f"/api/activities/enrollments/{wl_id}/confirm-promotion",
                    headers=login(client, queued))
    assert r.status_code == 200, r.text

    changes = client.get(f"/api/staff/shifts/{g.id}/roster",
                         headers=admin).json()["roster_changes"]
    assert any(c["action"] == "waitlist" and queued in c["summary"]
               for c in changes)
    assert any(c["action"] == "promote" and queued in c["summary"]
               for c in changes)


def _late_dropout_notices(db, act) -> int:
    return (db.query(Notification)
            .filter(Notification.title == f"志愿者退出提醒｜{act.title}").count())


def test_锁定后退出立刻提醒管理者(client, db, admin, open_group, take_student):
    act, g = open_group(3, day_offset=0, start_in_hours=5)
    sid = take_student()
    enr_id = _enroll(client, act, g, sid).json()["enrollment_id"]
    db.get(Shift, g.id).list_locked = True
    db.commit()
    client.delete(f"/api/activities/enrollments/{enr_id}",
                  headers=login(client, sid))
    assert _late_dropout_notices(db, act) == 1, \
        "名单锁定后的减员要立刻推给管理者：候补不会自动顶上"


def test_报名期的退选不打扰管理者(client, db, open_group, take_student):
    """报名期一天几十条变动，逐条推等于让老师关掉通知。"""
    act, g = open_group(3, day_offset=0, start_in_hours=100)
    sid = take_student()
    enr_id = _enroll(client, act, g, sid).json()["enrollment_id"]
    client.delete(f"/api/activities/enrollments/{enr_id}",
                  headers=login(client, sid))
    assert _late_dropout_notices(db, act) == 0


def test_人员变动日报每天一条(client, db, open_group, take_student, monkeypatch):
    act, g = open_group(3, day_offset=0, start_in_hours=40)
    _enroll(client, act, g, take_student())
    monkeypatch.setattr(config, "ROSTER_DIGEST_HOUR", 0)

    def digests():
        return (db.query(Notification)
                .filter(Notification.title == f"志愿活动人员变动日报｜{act.title}")
                .count())

    scheduled.send_roster_digests(db)
    assert digests() == 1          # 管理者只有 admin 一个
    scheduled.send_roster_digests(db)      # 同一天再跑不重复推
    assert digests() == 1


def test_日报不到点不发(client, db, open_group, take_student, monkeypatch):
    """扫描每分钟一跑，不定点的话零点整就发出去了。"""
    act, g = open_group(3, day_offset=0, start_in_hours=40)
    _enroll(client, act, g, take_student())
    fake = now().replace(hour=config.ROSTER_DIGEST_HOUR) - timedelta(hours=1)
    monkeypatch.setattr(scheduled, "now", lambda: fake)
    assert scheduled.send_roster_digests(db) == 0


def test_日报按日期取窗口每个活动每天一条(client, db, open_group, take_student,
                                  monkeypatch):
    """3 天后上午、下午各一场：9 点那条两场都在，下午再跑不再单发。

    以前窗口是「现在 + 3 天」，下午开始的场次到下午才进窗口，又单发一条。
    当天新建、9 点之后才进窗口的场次也留到第二天。
    """
    act, _far = open_group(3, day_offset=0, start_in_hours=24 * 20)
    day = now().replace(hour=0, minute=0, second=0, microsecond=0)
    target = day + timedelta(days=config.ROSTER_DIGEST_DAYS)

    def add(name, hour, minute):
        start = target.replace(hour=hour, minute=minute)
        g = mk_shift(id=uid("g"), activity_id=act.id, name=name,
                     start_time=start, end_time=start + timedelta(hours=2),
                     mode="pick", sort=1)
        db.add(g)
        db.flush()
        p = Position(id=uid("p"), shift_id=g.id, name="测试岗位", quota=3,
                     sort=0, **POSITION_TEXT)
        db.add(p)
        db.commit()
        g.test_position_id = p.id
        return g

    morning, afternoon = add("上午场", 8, 0), add("下午场", 13, 10)
    for g in (morning, afternoon):
        assert _enroll(client, act, g, take_student()).status_code == 200

    at9 = day.replace(hour=config.ROSTER_DIGEST_HOUR)
    monkeypatch.setattr(scheduled, "now", lambda: at9)
    scheduled.send_roster_digests(db)
    assert len(_digest_bodies(db, act)) == 1
    assert _digest_section(db, act, morning) and \
        _digest_section(db, act, afternoon), _digest_bodies(db, act)

    late = add("晚上场", 19, 0)        # 9 点之后才建的岗位
    assert _enroll(client, act, late, take_student()).status_code == 200
    monkeypatch.setattr(scheduled, "now", lambda: day.replace(hour=13, minute=30))
    scheduled.send_roster_digests(db)
    assert len(_digest_bodies(db, act)) == 1, "同一活动一天只发一条日报"


def test_放弃候补转正不算退出(client, db, open_group, take_student, monkeypatch):
    """待确认的人放弃转正：他从没进过名单，不进「退出」那一栏，单列一行。"""
    act, g = open_group(1, day_offset=0, start_in_hours=40)
    first, queued = take_student(), take_student()
    enr_id = _enroll(client, act, g, first).json()["enrollment_id"]
    wl_id = _enroll(client, act, g, queued).json()["enrollment_id"]
    # 正式那位退选 → 候补顶上待确认 → 他放弃转正
    client.delete(f"/api/activities/enrollments/{enr_id}", headers=login(client, first))
    r = client.delete(f"/api/activities/enrollments/{wl_id}", headers=login(client, queued))
    assert r.json()["effect"] == "abandoned", r.text
    monkeypatch.setattr(config, "ROSTER_DIGEST_HOUR", 0)

    scheduled.send_roster_digests(db)
    body = _digest_section(db, act, g)
    # 正式那位退选算「退出」；放弃转正的那位从没进过名单，只进自己那一行
    assert "新增 1 人，退出 1 人" in body, body
    assert "放弃候补转正：1 人。" in body, body
    assert "当前 0/1 人，缺 1 人。" in body, body


def _digest_bodies(db, act) -> list[str]:
    """发给管理者的日报：一个活动一条（这里的活动只有 admin 一个管理者）。"""
    return [n.content for n in db.query(Notification)
            .filter(Notification.title == f"志愿活动人员变动日报｜{act.title}")
            .all()]


def _digest_section(db, act, g) -> str:
    """日报正文里这一场那一段（以场次名开头）；没有这一段就是空串。"""
    bodies = _digest_bodies(db, act)
    assert len(bodies) <= 1, bodies
    for block in (bodies[0].split("\n\n") if bodies else []):
        if block.startswith(f"{g.name}（"):
            return block
    return ""


def _second_shift(db, act, g, name: str, *, hours_later: float) -> Shift:
    """同一活动里再加一场服务，岗位名额与第一场相同。"""
    g2 = mk_shift(id=uid("g"), activity_id=act.id, name=name,
               start_time=g.start_time + timedelta(hours=hours_later),
               end_time=g.end_time + timedelta(hours=hours_later),
               mode="pick", sort=1)
    db.add(g2)
    db.flush()
    p = Position(id=uid("p"), shift_id=g2.id, name="测试岗位", quota=3,
                 sort=0, **POSITION_TEXT)
    db.add(p)
    db.commit()
    g2.test_position_id = p.id
    return g2


def _add_training(client, admin, act, *, hours: float) -> Shift:
    start = now().replace(microsecond=0) + timedelta(hours=hours)
    with editing(client, admin, act.id):
        r = client.post(f"/api/staff/activities/{act.id}/shifts", headers=admin,
                        json={"name": "岗前培训", "kind": "training",
                              "applies_to_positions": [], "hours_mode": "fixed",
                              "location": "排练厅",
                              "periods": [{"start_time": start.isoformat(),
                              "end_time": (start + timedelta(hours=2)).isoformat()}]})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _excuse(client, db, shift_id, sid, excused, reason=""):
    u = student_row(db, sid)
    enr = (db.query(Enrollment)
           .filter(Enrollment.shift_id == shift_id, Enrollment.user_id == u.id)
           .one())
    r = client.post(f"/api/activities/enrollments/{enr.id}/excuse",
                    headers=login(client, sid),
                    json={"excused": excused, "reason": reason})
    assert r.status_code == 200, r.text
    return u


def test_日报一个活动一条按场次分段(client, db, open_group, take_student,
                             monkeypatch):
    """同一活动两场：合成一条通知，正文按场次分段，各报各的增减——
    不把整个活动的数字抄给每一场，也不按场次各发一条。"""
    act, g = open_group(3, day_offset=0, start_in_hours=30)
    g2 = _second_shift(db, act, g, "第二场", hours_later=10)
    quiet = _second_shift(db, act, g, "第三场", hours_later=20)
    for _ in range(2):
        assert _enroll(client, act, g, take_student()).status_code == 200
    gone = take_student()
    enr_id = _enroll(client, act, g2, gone).json()["enrollment_id"]
    client.delete(f"/api/activities/enrollments/{enr_id}",
                  headers=login(client, gone))
    assert _enroll(client, act, g2, take_student()).status_code == 200
    monkeypatch.setattr(config, "ROSTER_DIGEST_HOUR", 0)

    scheduled.send_roster_digests(db)
    # 一个活动一条，正文按场次分段
    assert len(_digest_bodies(db, act)) == 1
    first = _digest_section(db, act, g)
    assert "新增 2 人，退出 0 人" in first and "当前 2/3 人，缺 1 人" in first
    second = _digest_section(db, act, g2)
    assert "新增 2 人，退出 1 人" in second and "当前 1/3 人，缺 2 人" in second
    assert "请假" not in first + second     # 没有请假销假就没有这一段
    assert _digest_section(db, act, quiet) == "", "没变动的场次不占一段"


def test_培训请假进日报(client, admin, db, open_group, take_student,
                      monkeypatch):
    """培训/彩排只有请假销假时，正文只列这些，不出现「新增 0 人」。"""
    act, g = open_group(3, day_offset=0, start_in_hours=60)
    tid = _add_training(client, admin, act, hours=30)
    a, b, c = take_student(), take_student(), take_student()
    for sid in (a, b, c):
        assert _enroll(client, act, g, sid).status_code == 200
    ua = _excuse(client, db, tid, a, True, "与专业课冲突")
    ub = _excuse(client, db, tid, b, True, "临时有事")
    _excuse(client, db, tid, b, False)
    monkeypatch.setattr(config, "ROSTER_DIGEST_HOUR", 0)

    scheduled.send_roster_digests(db)
    training = db.get(Shift, tid)
    body = _digest_section(db, act, training)
    assert body.split("\n")[1:5] == [
        "请假/销假：",
        f"· {ua.name}（{ua.student_id}）请假「岗前培训」：与专业课冲突",
        f"· {ub.name}（{ub.student_id}）请假「岗前培训」：临时有事",
        f"· {ub.name}（{ub.student_id}）销假「岗前培训」",
    ]
    assert "新增" not in body and "退出" not in body
    assert "当前在册 3 人，其中请假 1 人。" in body
    # 服务场次照常报增减，培训的请假不混进来
    service = _digest_section(db, act, g)
    assert "新增 3 人，退出 0 人" in service and "请假" not in service


def test_日报没有变动不发(client, db, open_group, take_student, monkeypatch):
    """24 小时之前的变动和候补的进出都不算。"""
    act, g = open_group(1, day_offset=0, start_in_hours=40)
    _enroll(client, act, g, take_student())
    from backend.models import AuditLog
    (db.query(AuditLog).filter(AuditLog.activity_id == act.id)
     .update({AuditLog.created_at: now() - timedelta(days=2)}))
    db.commit()
    assert _enroll(client, act, g, take_student()).json()["status"] == "waitlisted"
    monkeypatch.setattr(config, "ROSTER_DIGEST_HOUR", 0)

    scheduled.send_roster_digests(db)
    assert _digest_bodies(db, act) == []


def test_请假不即时通知管理者(client, admin, db, open_group, take_student):
    """临近开始的请假也只进第二天的日报，不逐条推。"""
    act, g = open_group(3, day_offset=0, start_in_hours=60)
    tid = _add_training(client, admin, act, hours=5)
    sid = take_student()
    assert _enroll(client, act, g, sid).status_code == 200
    before = db.query(Notification).count()
    _excuse(client, db, tid, sid, True, "家里有事")
    assert db.query(Notification).count() == before


def test_组长联系方式只给同组正式志愿者(client, admin, db, enrolled_activity,
                                      take_student):
    act, shift, first = enrolled_activity
    pos = shift.positions[0]
    pos.needs_leader = True
    other = Position(id=uid("p"), shift_id=shift.id, name="别的组", quota=3,
                     group_name="西门", sort=1, **POSITION_TEXT)
    db.add(other)
    db.commit()

    leader_sid = take_student()
    assert _enroll(client, act, shift, leader_sid, position_id=pos.id,
                   leader_willing=True).status_code == 200
    # 组长由管理者指定
    from backend.models import User
    leader_uid = db.query(User).filter(User.student_id == leader_sid).one().id
    leader_enr = (db.query(Enrollment)
                  .filter(Enrollment.user_id == leader_uid,
                          Enrollment.shift_id == shift.id).one())
    assert client.post(f"/api/staff/enrollments/{leader_enr.id}/leader",
                       headers=admin, json={"is_leader": True}).status_code == 200

    def positions_seen_by(sid):
        d = client.get(f"/api/activities/{act.id}",
                       headers=login(client, sid)).json()
        return {p["name"]: p for p in d["shifts"][0]["positions"]}

    # 同组正式志愿者：看得到姓名与联系方式
    leader = db.get(User, leader_uid)
    mine = positions_seen_by(first.student_id)[pos.name]
    assert mine["leader_name"] == leader.name
    assert mine["leader_contact"] == {"phone": leader.phone,
                                      "wechat": leader.wechat}

    # 别的组的人：看得到姓名，拿不到联系方式
    outsider = take_student()
    assert _enroll(client, act, shift, outsider,
                   position_id=other.id).status_code == 200
    seen = positions_seen_by(outsider)[pos.name]
    assert seen["leader_name"] == leader.name
    assert seen["leader_contact"] is None

    # 完全没报名的人：连姓名都看不到
    stranger = positions_seen_by(take_student())[pos.name]
    assert stranger["leader_name"] == "" and stranger["leader_contact"] is None


def test_退选记录按退出时间排只取最近20条(client, admin, db, open_group,
                                         take_student):
    """此前按报名时间倒序取 20 条：报名早、刚退出的人排在后面甚至被挤掉。"""
    act, g = open_group(30, day_offset=0, start_in_hours=100)
    sids = [take_student() for _ in range(22)]
    for sid in sids:
        enr_id = _enroll(client, act, g, sid).json()["enrollment_id"]
        client.delete(f"/api/activities/enrollments/{enr_id}",
                      headers=login(client, sid))
    db.expire_all()
    t0 = now()
    by_sid = {student_row(db, s).id: s for s in sids}
    rows = {by_sid[e.user_id]: e for e in
            db.query(Enrollment).filter(Enrollment.shift_id == g.id).all()}
    for i, sid in enumerate(sids):
        e = rows[sid]
        e.joined_at = t0 - timedelta(days=30) + timedelta(hours=i)  # 越往后报名越晚
        e.cancelled_at = t0 - timedelta(hours=100 - i)              # 越往后退得越晚
    # 报名最早的人退得最晚；报名第二早的是没记退出时间的老记录
    rows[sids[0]].cancelled_at = t0
    rows[sids[1]].cancelled_at = None
    db.commit()

    cancelled = client.get(f"/api/staff/shifts/{g.id}/roster",
                           headers=admin).json()["cancelled"]
    got = [c["user"]["student_id"] for c in cancelled]
    assert len(got) == 20
    assert got[0] == sids[0], "报名早但退出最晚的人要排在最前"
    # 其余按退出时间从新到旧；退出最早的 sids[2] 和没时间的 sids[1] 被挤出
    assert got[1:] == list(reversed(sids[3:]))
    assert cancelled[0]["cancelled_at"]


def test_退选记录没有退出时间的排最后(client, admin, db, open_group, take_student):
    act, g = open_group(3, day_offset=0, start_in_hours=100)
    old, new = take_student(), take_student()
    for sid in (old, new):
        enr_id = _enroll(client, act, g, sid).json()["enrollment_id"]
        client.delete(f"/api/activities/enrollments/{enr_id}",
                      headers=login(client, sid))
    db.expire_all()
    e_old = (db.query(Enrollment)
             .filter(Enrollment.shift_id == g.id,
                     Enrollment.user_id == student_row(db, old).id).one())
    e_old.cancelled_at = None
    e_old.joined_at = now() + timedelta(hours=1)  # 报名更晚也不该排前面
    db.commit()

    cancelled = client.get(f"/api/staff/shifts/{g.id}/roster",
                           headers=admin).json()["cancelled"]
    assert [c["user"]["student_id"] for c in cancelled] == [new, old]
    assert cancelled[1]["cancelled_at"] is None


def test_退选记录区分退出候补(client, admin, db, open_group, take_student):
    """从候补里退出的和正常退选在报名记录上都是 normal，口径跟人员变动流水。"""
    act, g = open_group(1, day_offset=0, start_in_hours=100)
    first, queued = take_student(), take_student()
    enr_id = _enroll(client, act, g, first).json()["enrollment_id"]
    r = _enroll(client, act, g, queued)
    assert r.json()["status"] == "waitlisted"
    r = client.delete(f"/api/activities/enrollments/{r.json()['enrollment_id']}",
                      headers=login(client, queued))
    assert r.json()["effect"] == "quit_queue"
    client.delete(f"/api/activities/enrollments/{enr_id}",
                  headers=login(client, first))

    cancelled = client.get(f"/api/staff/shifts/{g.id}/roster",
                           headers=admin).json()["cancelled"]
    quit = {c["user"]["student_id"]: c["quit_queue"] for c in cancelled}
    assert quit == {first: False, queued: True}
    # 整个活动的名单是同一份口径
    act_roster = client.get(f"/api/staff/activities/{act.id}/roster",
                            headers=admin)
    assert act_roster.status_code == 200, act_roster.text
    assert {c["user"]["student_id"]: c["quit_queue"]
            for c in act_roster.json()["cancelled"]} == quit
