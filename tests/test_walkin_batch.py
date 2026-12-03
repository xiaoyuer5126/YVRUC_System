"""批量补招：一批学号补进同一个岗位，先预览逐个结果，再确认真加。"""
from __future__ import annotations

from backend.models import AuditLog, Enrollment, Notification, User


def _walkins(client, admin, g, sids, **kw):
    return client.post(f"/api/staff/shifts/{g.id}/add-walkins", headers=admin,
                       json={"student_ids": sids, **kw})


def _count(db, g):
    db.expire_all()
    return (db.query(Enrollment)
            .filter(Enrollment.shift_id == g.id, Enrollment.status == "enrolled").count())


def _by_sid(r):
    return {i["student_id"]: i for i in r.json()["items"]}


def test_多个学号一次补招_预览不落库_部分失败其余照加(client, admin, db, open_group,
                                       take_student):
    act, g = open_group(5)
    a, b, c = take_student(), take_student(), take_student()
    r = client.post(f"/api/staff/shifts/{g.id}/add-walkin", headers=admin,
                    json={"student_id": c, "position_id": g.test_position_id})
    assert r.status_code == 200, r.text
    # 粘贴进来的一整段：换行、逗号、顿号、空格混着分隔，重复的只算一次
    pasted = [f"{a}\n{b}，{a}", f"{c}、0000000 "]
    body = {"position_id": g.test_position_id}

    r = _walkins(client, admin, g, pasted, preview=True, **body)
    assert r.status_code == 200, r.text
    items = _by_sid(r)
    assert list(items) == [a, b, c, "0000000"]
    assert items[a]["status"] == items[b]["status"] == "added"
    assert items[c]["status"] == "error" and "已有记录" in items[c]["message"]
    assert items["0000000"]["status"] == "error" and "不存在" in items["0000000"]["message"]
    assert r.json()["counts"] == {"added": 2, "clash": 0, "full": 0, "error": 2}
    # 预览不落库、不留痕、不通知
    assert _count(db, g) == 1
    ua = db.query(User).filter(User.student_id == a).one()
    assert db.query(Notification).filter(Notification.user_id == ua.id).count() == 0

    r = _walkins(client, admin, g, pasted, **body)
    assert r.status_code == 200, r.text
    assert r.json()["counts"]["added"] == 2 and r.json()["preview"] is False
    assert _count(db, g) == 3
    # 各自照单个补招的规矩通知、留痕
    assert (db.query(Notification)
            .filter(Notification.user_id == ua.id,
                    Notification.title.like("志愿活动报名成功%")).count() == 1)
    assert (db.query(AuditLog)
            .filter(AuditLog.activity_id == act.id,
                    AuditLog.summary.like(f"补招 %（{a}）%")).count() == 1)


def test_批量补招超名额只提示_勾强制才加_名额算上本批前面的人(client, admin, db,
                                              open_group, take_student):
    _act, g = open_group(2)
    sids = [take_student() for _ in range(3)]
    body = {"position_id": g.test_position_id}

    r = _walkins(client, admin, g, sids, preview=True, **body)
    items = _by_sid(r)
    assert [items[s]["status"] for s in sids] == ["added", "added", "full"]
    assert "名额已满" in items[sids[2]]["message"]

    r = _walkins(client, admin, g, sids, **body)
    assert [_by_sid(r)[s]["status"] for s in sids] == ["added", "added", "full"]
    assert _count(db, g) == 2

    # 再发一次带强制：已加的两个报「已有记录」，第三个超额加入并记下原因
    r = _walkins(client, admin, g, sids, force=True, **body)
    items = _by_sid(r)
    assert items[sids[0]]["status"] == "error"
    assert items[sids[2]]["status"] == "added" and "名额已满" in items[sids[2]]["message"]
    assert _count(db, g) == 3
    u = db.query(User).filter(User.student_id == sids[2]).one()
    enr = db.query(Enrollment).filter(Enrollment.shift_id == g.id,
                                      Enrollment.user_id == u.id).one()
    assert enr.assign_forced is True


def test_批量补招时段冲突只提示_确认后才加(client, admin, db, open_group, take_student):
    from test_enroll import overlapping_shift

    act, g1 = open_group(5, day_offset=430, start_in_hours=4)
    g2 = overlapping_shift(db, act, g1)
    busy, free = take_student(), take_student()
    r = client.post(f"/api/staff/shifts/{g1.id}/add-walkin", headers=admin,
                    json={"student_id": busy, "position_id": g1.test_position_id})
    assert r.status_code == 200, r.text
    body = {"position_id": g2.test_position_id}

    r = _walkins(client, admin, g2, [busy, free], **body)
    items = _by_sid(r)
    assert items[busy]["status"] == "clash" and "冲突" in items[busy]["message"]
    assert items[free]["status"] == "added"
    assert _count(db, g2) == 1

    r = _walkins(client, admin, g2, [busy], confirm_conflict=True, **body)
    assert _by_sid(r)[busy]["status"] == "added"
    assert _count(db, g2) == 2


def test_批量补招的整批检查(client, admin, open_group):
    _act, g = open_group(2)
    assert _walkins(client, admin, g, ["  ", ""]).status_code == 400
    many = [f"8{n:06d}" for n in range(201)]
    r = _walkins(client, admin, g, many, preview=True)
    assert r.status_code == 400 and "最多" in r.json()["detail"]
    r = _walkins(client, admin, g, ["8000001"], position_id="nope")
    assert r.status_code == 400


def test_批量补招招募范围外只提示不拦(client, admin, db, open_group, take_student):
    from backend import config
    from backend.models import Activity

    act, g = open_group(5)
    other = next(c for c in config.CAMPUSES if c != "中关村校区")
    db.get(Activity, act.id).recruit_campuses = [other]
    db.commit()
    sid = take_student()                 # 测试学生都在中关村校区
    r = _walkins(client, admin, g, [sid], position_id=g.test_position_id)
    item = _by_sid(r)[sid]
    assert item["status"] == "added" and "不在招募范围" in item["message"]
    assert _count(db, g) == 1
