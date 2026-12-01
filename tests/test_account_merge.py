"""学号变更后的账号转接：本人自助（核对资料 + 短信验证码）、管理员手动、数据怎么并。

验证码真实发送走学校消息中心，用例里把发送那一层换掉，记下发出去的码。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import login, student_row


@pytest.fixture
def sms(monkeypatch):
    """换掉发短信：记下发给谁、什么码，返回送达。"""
    sent: list[dict] = []

    def fake(phone, old_sid, code):
        sent.append({"phone": phone, "old": old_sid, "code": code})
        return True
    monkeypatch.setattr("backend.account_merge.send_code", fake)
    return sent


@pytest.fixture
def pair(db, take_student):
    """一对账号：旧学号资料齐全；新学号刚建、还没填资料（升学后第一次登录）。"""
    old_sid, new_sid = take_student(), take_student()
    new = student_row(db, new_sid)
    new.phone = new.wechat = new.campus = new.id_card = ""
    db.commit()
    return student_row(db, old_sid), new


def _check(client, headers, old, **over):
    body = {"old_student_id": old.student_id, "wechat": old.wechat,
            "id_card": old.id_card, **over}
    return client.post("/api/me/transfer/check", headers=headers, json=body)


def _transfer(client, db, old, new, sms) -> dict:
    h = login(client, new.student_id)
    r = _check(client, h, old)
    assert r.status_code == 200, r.text
    r = client.post("/api/me/transfer/confirm", headers=h,
                    json={"code": sms[-1]["code"]})
    assert r.status_code == 200, r.text
    db.expire_all()
    return r.json()


def test_自助转接_数据搬到新账号_资料补齐(client, db, pair, sms, open_group):
    from backend.models import Enrollment, Notification
    old, new = pair
    act, g = open_group(3)
    db.add(Enrollment(id="enr_mg_" + old.id[-8:], activity_id=act.id, shift_id=g.id,
                      user_id=old.id, position_id=g.test_position_id,
                      status="enrolled"))
    db.commit()

    h = login(client, new.student_id)
    r = _check(client, h, old)
    assert r.status_code == 200, r.text
    assert r.json()["masked_phone"] == f"{old.phone[:3]}****{old.phone[-4:]}"
    assert sms[-1]["phone"] == old.phone

    r = client.post("/api/me/transfer/confirm", headers=h,
                    json={"code": sms[-1]["code"]})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["profile_complete"] is True
    db.expire_all()
    assert db.query(Enrollment).filter(Enrollment.shift_id == g.id).one().user_id == new.id
    assert old.merged_into_id == new.id
    assert new.wechat == old.wechat and new.id_card == old.id_card
    assert db.query(Notification).filter(Notification.user_id == new.id,
                                         Notification.title == "账号转接完成").count() == 1


def test_资料不符一律同一句话(client, pair, sms):
    old, new = pair
    h = login(client, new.student_id)
    wrong_wechat = _check(client, h, old, wechat="nobody")
    no_such = _check(client, h, old, old_student_id="9999999999")
    wrong_card = _check(client, h, old, id_card="110101200001010000")
    for r in (wrong_wechat, no_such, wrong_card):
        assert r.status_code == 400
        assert r.json()["detail"] == wrong_wechat.json()["detail"]
    assert sms == []


def test_新账号自己填的身份证号和旧的不一致_不让并(client, db, pair, sms, take_student):
    old, new = pair
    new.id_card = student_row(db, take_student()).id_card
    db.commit()
    r = _check(client, login(client, new.student_id), old)
    assert r.status_code == 400
    assert sms == []


def test_旧账号没填身份证_靠微信号和短信也能转(client, db, pair, sms):
    old, new = pair
    old.id_card, old.no_mainland_id = "", True
    db.commit()
    _transfer(client, db, old, new, sms)
    assert old.merged_into_id == new.id
    assert new.no_mainland_id is True


def test_验证码输错五次作废(client, pair, sms):
    old, new = pair
    h = login(client, new.student_id)
    assert _check(client, h, old).status_code == 200
    for _ in range(5):
        r = client.post("/api/me/transfer/confirm", headers=h, json={"code": "x"})
        assert r.status_code == 400
    r = client.post("/api/me/transfer/confirm", headers=h,
                    json={"code": sms[-1]["code"]})
    assert r.status_code == 400 and "过期" in r.json()["detail"]


def test_短信通道没接通_请找管理员(client, pair):
    old, new = pair
    r = _check(client, login(client, new.student_id), old)
    assert r.status_code == 409 and "管理员" in r.json()["detail"]


def test_旧账号登录只能看我是谁(client, db, pair, sms):
    old, new = pair
    _transfer(client, db, old, new, sms)
    h = login(client, old.student_id)
    me = client.get("/api/auth/me", headers=h)
    assert me.status_code == 200 and me.json()["user"]["merged_to"] == new.student_id
    r = client.get("/api/me/enrollments", headers=h)
    assert r.status_code == 403 and "新学号" in r.json()["detail"]


def test_同一场两边都报了_留进度靠后的_空位让候补递补(client, db, pair, sms, open_group,
                                       take_student):
    from backend.models import Enrollment, now
    old, new = pair
    act, g = open_group(2, waitlist_quota=3)
    waiter = student_row(db, take_student())
    t = now()
    db.add_all([
        Enrollment(id="enr_mo_" + old.id[-8:], activity_id=act.id, shift_id=g.id,
                   user_id=old.id, position_id=g.test_position_id,
                   status="enrolled", joined_at=t - timedelta(days=3)),
        Enrollment(id="enr_mn_" + new.id[-8:], activity_id=act.id, shift_id=g.id,
                   user_id=new.id, position_id=g.test_position_id,
                   status="enrolled", joined_at=t - timedelta(days=1)),
        Enrollment(id="enr_mw_" + waiter.id[-8:], activity_id=act.id, shift_id=g.id,
                   user_id=waiter.id, position_id=g.test_position_id,
                   status="waitlisted", joined_at=t),
    ])
    db.commit()
    _transfer(client, db, old, new, sms)

    mine = db.query(Enrollment).filter(Enrollment.shift_id == g.id,
                                       Enrollment.user_id == new.id).all()
    live = [e for e in mine if e.status == "enrolled"]
    dropped = [e for e in mine if e.status == "cancelled"]
    assert [e.id for e in live] == ["enr_mo_" + old.id[-8:]]      # 先报的那条留下
    assert dropped[0].cancel_type == "merged"
    w = db.query(Enrollment).filter(Enrollment.user_id == waiter.id).one()
    assert w.status == "pending_confirm"


def test_跟身份挂钩的不转_旧账号清掉身份(client, db, pair, sms, open_group):
    from backend.models import ActivityManager, Department, uid
    old, new = pair
    act, _g = open_group(1)
    dept = Department(id=uid("dep"), name=f"转接测试部{uid('n')[-4:]}",
                      duty_enabled=True)
    db.add(dept)
    db.flush()
    old.roles = ["student", "qingxie"]
    old.department_id, old.qingxie_post = dept.id, "core"
    dept.duty_user_id = old.id
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id, user_id=old.id,
                           added_by=old.id))
    db.commit()
    _transfer(client, db, old, new, sms)

    assert dept.duty_user_id is None
    assert old.roles == [] and old.department_id is None
    assert new.roles == ["student"]
    assert db.query(ActivityManager).filter(
        ActivityManager.user_id.in_([old.id, new.id])).count() == 0


def test_提示分只算新学号建号以后的记录(client, db, pair, sms):
    from backend import scoring
    from backend.models import ViolationRecord, now, uid
    old, new = pair
    db.add(ViolationRecord(id=uid("vio"), user_id=old.id, activity_id="act_x",
                           activity_title="升学前的活动", kind="leave",
                           created_at=now() - timedelta(days=60)))
    db.commit()
    assert scoring.score_of(db, old.id) < 100
    _transfer(client, db, old, new, sms)
    assert scoring.score_of(db, new.id) == 100
    detail = scoring.detail(db, new)
    assert "不计分" in detail["items"][0]["label"]


def test_旧学号查人落到新账号(client, db, pair, sms):
    from backend.account_merge import resolve_student_id, resolve_student_ids
    old, new = pair
    _transfer(client, db, old, new, sms)
    assert resolve_student_id(db, old.student_id).id == new.id
    assert resolve_student_ids(db, [old.student_id])[old.student_id].id == new.id


def test_管理员手动转接(client, db, pair, admin):
    old, new = pair
    q = f"old_student_id={old.student_id}&new_student_id={new.student_id}"
    r = client.get(f"/api/staff/transfer/preview?{q}", headers=admin)
    assert r.status_code == 200, r.text
    r = client.post("/api/staff/transfer", headers=admin,
                    json={"old_student_id": old.student_id,
                          "new_student_id": new.student_id})
    assert r.status_code == 200, r.text
    db.expire_all()
    assert old.merged_into_id == new.id
    again = client.post("/api/staff/transfer", headers=admin,
                        json={"old_student_id": old.student_id,
                              "new_student_id": new.student_id})
    assert again.status_code == 409


def test_手动转接只有管理员能做(client, pair):
    old, new = pair
    r = client.post("/api/staff/transfer", headers=login(client, new.student_id),
                    json={"old_student_id": old.student_id,
                          "new_student_id": new.student_id})
    assert r.status_code == 403
