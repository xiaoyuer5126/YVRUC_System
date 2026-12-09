"""岗位群二维码：活动联络群之外，某个岗位的人还要进的小群。

  · 只有活动管理者和这个岗位上正式报上名的人拿得到码（编号和图都是）；
  · 设了新码之后，管理者可以一键通知岗位上已报上名的人；
  · 调岗之后只给新岗位的码，旧岗位的图也取不到了；
  · 统一分配的批次，人还在「待分配」时不给，分到岗位后才给。
"""
from __future__ import annotations

from datetime import timedelta

from backend.integrations import msgcenter
from backend.models import Attachment, Enrollment, Position, now, uid
from conftest import (POSITION_TEXT, inbox, login, mk_shift, student_row,
                      upload_qr)


def _url(att_id: str) -> str:
    return f"/api/staff/contact-qr/{att_id}"


def _set(client, headers, position_id: str, qr: str):
    return client.put(f"/api/staff/positions/{position_id}/group-qr",
                      headers=headers, json={"group_qr": qr})


def _notify(client, headers, position_id: str):
    return client.post(f"/api/staff/positions/{position_id}/group-qr/notify",
                       headers=headers)


def _add_post(db, act, name: str, day: int = 1):
    """在活动里再加一个普通岗位（一岗一场），返回（场次, 岗位）。"""
    g = mk_shift(id=uid("g"), activity_id=act.id, name=name,
                 start_time=now() + timedelta(days=day),
                 end_time=now() + timedelta(days=day, hours=3),
                 mode="pick", sort=1, lock_hours=0)
    db.add(g)
    db.flush()
    p = Position(id=uid("p"), shift_id=g.id, name=name, quota=5,
                 waitlist_quota=3, sort=0, **POSITION_TEXT)
    db.add(p)
    db.commit()
    return g, p


def _seat(db, act, g, position_id: str, sid: str, status: str = "enrolled"):
    enr = Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                     user_id=student_row(db, sid).id, position_id=position_id,
                     status=status, joined_at=now())
    db.add(enr)
    db.commit()
    return enr


def _mine(client, tok, activity_id: str) -> dict:
    rows = client.get("/api/me/enrollments", headers=tok).json()
    return next(r for r in rows if r["activity"]["id"] == activity_id)


# ---------------------------------------------------------------- 设置与读取

def test_只有管理者和本岗位报上名的人拿得到码(client, admin, initiator, db,
                                                open_group, take_student):
    act, g = open_group(5)
    pid = g.test_position_id
    qr = upload_qr(client, admin)
    r = _set(client, admin, pid, qr)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "changed": True, "enrolled": 0}

    # 管理者在活动详情里看得到编号（岗位设置里改它），志愿者看的详情里没有
    detail = client.get(f"/api/activities/{act.id}", headers=admin).json()
    assert detail["shifts"][0]["positions"][0]["group_qr"] == qr
    assert client.get(_url(qr), headers=admin).status_code == 200

    mine_sid, other_sid, wait_sid = take_student(), take_student(), take_student()
    _seat(db, act, g, pid, mine_sid)
    g2, p2 = _add_post(db, act, "检录")
    _seat(db, act, g2, p2.id, other_sid)                   # 同一活动、别的岗位
    _seat(db, act, g, pid, wait_sid, status="waitlisted")  # 本岗位候补

    mine = login(client, mine_sid)
    pub = client.get(f"/api/activities/{act.id}", headers=mine).json()
    assert all("group_qr" not in p for s in pub["shifts"] for p in s["positions"])
    row = _mine(client, mine, act.id)
    assert row["position_group_qr"] == qr
    assert row["position_label"] == "测试场次·测试岗位"
    assert client.get(_url(qr), headers=mine).status_code == 200

    for sid in (other_sid, wait_sid):
        tok = login(client, sid)
        assert _mine(client, tok, act.id)["position_group_qr"] == ""
        assert client.get(_url(qr), headers=tok).status_code == 404
    # 有管理身份但不管这个活动的人、没登录的人
    assert client.get(_url(qr), headers=initiator).status_code == 404
    assert client.get(_url(qr)).status_code == 401
    # 改码也只有活动管理者能改
    assert _set(client, initiator, pid, "").status_code in (403, 404)


def test_只能挂本人刚传且没用过的图(client, admin, initiator, db, open_group):
    act, g = open_group(5)
    g2, p2 = _add_post(db, act, "检录")
    # 别人传的图
    theirs = upload_qr(client, initiator)
    r = _set(client, admin, g.test_position_id, theirs)
    assert r.status_code == 400 and r.json()["detail"] == "岗位群二维码无效，请重新上传"
    # 已经挂在另一个岗位上的图
    qr = upload_qr(client, admin)
    assert _set(client, admin, g.test_position_id, qr).status_code == 200
    assert _set(client, admin, p2.id, qr).status_code == 400
    # 已经是某个活动联络群的图
    other, _g = open_group(5)
    other.contact_group_qr = upload_qr(client, admin)
    db.commit()
    assert _set(client, admin, p2.id, other.contact_group_qr).status_code == 400
    # 原样再存一次不算改动
    r = _set(client, admin, g.test_position_id, qr)
    assert r.json() == {"ok": True, "changed": False, "enrolled": 0}


# ---------------------------------------------------------------- 通知

def test_换码后通知岗位上已报上名的人(client, admin, db, open_group, take_student):
    act, g = open_group(2, waitlist_quota=2)
    pid = g.test_position_id
    ins = [take_student(), take_student()]
    for sid in ins:
        _seat(db, act, g, pid, sid)
    waiting = take_student()
    _seat(db, act, g, pid, waiting, status="waitlisted")

    r = _set(client, admin, pid, upload_qr(client, admin))
    assert r.json() == {"ok": True, "changed": True, "enrolled": 2}
    r = _notify(client, admin, pid)
    assert r.status_code == 200 and r.json()["sent"] == 2

    for sid in ins:
        notes = inbox(db, sid, "请加入岗位群｜")
        assert len(notes) == 1
        assert notes[0].title == f"请加入岗位群｜{act.title}"
        assert notes[0].content == (
            f"你在「{act.title}」的岗位「测试场次·测试岗位」设有岗位群，"
            "请在「我的报名」中查看二维码并加入。")
    assert inbox(db, waiting, "请加入岗位群｜") == [], "候补的还看不到码，不发"
    assert msgcenter.page_for("position_group_qr", {"activity_id": act.id}) == "/my"

    # 换码：同样问要不要通知；移除：不用通知
    assert _set(client, admin, pid, upload_qr(client, admin)).json()["enrolled"] == 2
    r = _set(client, admin, pid, "")
    assert r.json() == {"ok": True, "changed": True, "enrolled": 0}
    db.expire_all()
    assert db.get(Position, pid).group_qr == ""
    assert _notify(client, admin, pid).json()["sent"] == 0, "没设码就没有可通知的"


# ---------------------------------------------------------------- 报名与转正

def test_报名成功和转正时一并给岗位群码(client, admin, db, open_group, take_student):
    act, g = open_group(1, waitlist_quota=2)
    pid = g.test_position_id
    qr = upload_qr(client, admin)
    _set(client, admin, pid, qr)
    url = f"/api/activities/{act.id}/shifts/{g.id}/enroll"

    first = login(client, take_student())
    d = client.post(url, headers=first, json={"position_id": pid}).json()
    assert d["status"] == "enrolled"
    assert d["position_group_qr"] == qr and d["position_label"] == "测试场次·测试岗位"

    second = login(client, take_student())
    d2 = client.post(url, headers=second, json={"position_id": pid}).json()
    assert d2["status"] == "waitlisted" and d2["position_group_qr"] == ""

    # 第一个人退出，第二个人转为待确认，确认后弹窗里有岗位群码
    assert client.delete(f"/api/activities/enrollments/{d['enrollment_id']}",
                         headers=first).status_code == 200
    db.expire_all()
    assert db.get(Enrollment, d2["enrollment_id"]).status == "pending_confirm"
    r = client.post(
        f"/api/activities/enrollments/{d2['enrollment_id']}/confirm-promotion",
        headers=second)
    assert r.status_code == 200, r.text
    assert r.json()["position_group_qr"] == qr


# ---------------------------------------------------------------- 调岗

def test_调岗后只给新岗位的码(client, admin, db, open_group, take_student):
    act, g = open_group(5)
    old_qr, new_qr = upload_qr(client, admin), upload_qr(client, admin)
    _set(client, admin, g.test_position_id, old_qr)
    g2, p2 = _add_post(db, act, "检录")
    _set(client, admin, p2.id, new_qr)
    g3, p3 = _add_post(db, act, "后勤", day=2)        # 没设岗位群
    sid = take_student()
    enr = _seat(db, act, g, g.test_position_id, sid)
    tok = login(client, sid)

    r = client.post(f"/api/staff/enrollments/{enr.id}/move", headers=admin,
                    json={"position_id": p2.id})
    assert r.status_code == 200, r.text
    row = _mine(client, tok, act.id)
    assert row["position_group_qr"] == new_qr and row["position_label"] == "检录"
    assert client.get(_url(new_qr), headers=tok).status_code == 200
    assert client.get(_url(old_qr), headers=tok).status_code == 404
    note = inbox(db, sid, "岗位调整通知")[-1]
    assert note.content.endswith(
        "\n新岗位设有岗位群，请在「我的报名」中查看二维码并加入。")

    # 调到没设岗位群的岗位：不给码，通知里也没有那一句
    r = client.post(f"/api/staff/enrollments/{enr.id}/move", headers=admin,
                    json={"position_id": p3.id, "confirm_conflict": True})
    assert r.status_code == 200, r.text
    assert _mine(client, tok, act.id)["position_group_qr"] == ""
    assert client.get(_url(new_qr), headers=tok).status_code == 404
    assert "岗位群" not in inbox(db, sid, "岗位调整通知")[-1].content


# ---------------------------------------------------------------- 统一分配

def test_统一分配_待分配时不给_分到岗位后才给(client, admin, db, open_group,
                                              take_student):
    act, g = open_group(5, mode="assign")
    holder = g.test_position_id
    real = Position(id=uid("p"), shift_id=g.id, name="甲", quota=5,
                    waitlist_quota=0, sort=1, **POSITION_TEXT)
    db.add(real)
    db.commit()
    qr = upload_qr(client, admin)
    assert _set(client, admin, real.id, qr).status_code == 200
    assert _set(client, admin, holder, upload_qr(client, admin)).status_code == 404, \
        "待分配不是岗位，不设岗位群"

    sid = take_student()
    tok = login(client, sid)
    d = client.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll",
                    headers=tok, json={}).json()
    assert d["status"] == "enrolled" and d["position_group_qr"] == ""
    assert _mine(client, tok, act.id)["position_group_qr"] == ""
    assert client.get(_url(qr), headers=tok).status_code == 404
    # 「待分配」上的人不算这个岗位的人，不在通知名单里
    assert _notify(client, admin, real.id).json()["sent"] == 0

    r = client.post(f"/api/staff/shifts/{g.id}/assign/apply", headers=admin,
                    json={"plan": [{"enrollment_id": d["enrollment_id"],
                                    "position_id": real.id}]})
    assert r.status_code == 200, r.text
    row = _mine(client, tok, act.id)
    assert row["position_group_qr"] == qr
    assert row["position_label"].endswith("甲")
    assert client.get(_url(qr), headers=tok).status_code == 200
    note = inbox(db, sid, "岗位分配通知")[-1]
    assert note.content.endswith(
        "\n新岗位设有岗位群，请在「我的报名」中查看二维码并加入。")


# ---------------------------------------------------------------- 清理

def test_挂在岗位上的码每日清理不删_摘下后才删(client, admin, db, open_group):
    from backend.scheduled import purge_orphan_attachments
    act, g = open_group(5)
    qr = upload_qr(client, admin)
    _set(client, admin, g.test_position_id, qr)
    db.expire_all()
    db.get(Attachment, qr).created_at = now() - timedelta(days=30)
    db.commit()

    purge_orphan_attachments(db)
    assert db.get(Attachment, qr) is not None, "还挂在岗位上，不能删"

    _set(client, admin, g.test_position_id, "")
    db.expire_all()
    purge_orphan_attachments(db)
    db.expire_all()
    assert db.get(Attachment, qr) is None
