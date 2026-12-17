"""详情页的 my_clash：本活动里和我已报的岗位撞上、报名时会被硬拦的岗位，
按钮灰掉并说原因。口径与报名接口的同活动硬拦一致：页面上带原因的岗位，
点了一定 409；不带的，不会因为这一条被拦。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from backend.models import Activity, now, uid
from conftest import POSITION_TEXT, login, upload_qr


def _post(client, admin, aid, name, start, hours=3, quota=5, waitlist_quota=3):
    r = client.post(f"/api/staff/activities/{aid}/posts", headers=admin,
                    json={"name": name, "quota": quota,
                          "waitlist_quota": waitlist_quota, **POSITION_TEXT,
                          "periods": [{"start_time": start.isoformat(),
                                       "end_time": (start + timedelta(hours=hours)).isoformat()}]})
    assert r.status_code == 200, r.text
    return r.json()        # {"id": 岗位, "shift_id": 场次}


@pytest.fixture
def act(client, admin, db):
    """报名中的活动：甲、乙时段重叠（第 5 天），丙、丁在第 7、8 天互不重叠，
    丙与甲手动设了「不能同时报」。甲只有 1 个名额。"""
    r = client.post("/api/staff/activities", headers=admin,
                    json={"contact_group_qr": upload_qr(client, admin),
                          "title": f"冲突置灰 {uid('t')}",
                          "organizer": "校青协", "intro": "x", "location": "世纪馆",
                          "contacts": [{"name": "王", "phone": "13900000000"}],
                          "reg_start": (now() - timedelta(hours=1)).isoformat(),
                          "reg_end": (now() + timedelta(days=4)).isoformat()})
    assert r.status_code == 200, r.text
    aid = r.json()["id"]
    d5 = now() + timedelta(days=5)
    p = {"甲": _post(client, admin, aid, "甲", d5, quota=1, waitlist_quota=2),
         "乙": _post(client, admin, aid, "乙", d5 + timedelta(hours=1)),
         "丙": _post(client, admin, aid, "丙", now() + timedelta(days=7)),
         "丁": _post(client, admin, aid, "丁", now() + timedelta(days=8))}
    r = client.put(f"/api/staff/activities/{aid}/shift-conflicts", headers=admin,
                   json={"pairs": [[p["甲"]["shift_id"], p["丙"]["shift_id"]]]})
    assert r.status_code == 200, r.text
    db.get(Activity, aid).status = "published"
    db.commit()
    return aid, p


def _enroll(client, aid, post, tok):
    return client.post(f"/api/activities/{aid}/shifts/{post['shift_id']}/enroll",
                       headers=tok, json={"position_id": post["id"]})


def _clash(client, aid, tok) -> dict:
    """{场次 id: my_clash}"""
    r = client.get(f"/api/activities/{aid}", headers=tok)
    assert r.status_code == 200, r.text
    return {g["id"]: g["my_clash"] for g in r.json()["shifts"]}


def test_没报任何岗位时都不灰(client, act, take_student):
    aid, p = act
    got = _clash(client, aid, login(client, take_student()))
    assert set(got.values()) == {""}


def test_报上后重叠和手动冲突的岗位带原因_且报名确实被拦(client, act, take_student):
    aid, p = act
    h = login(client, take_student())
    assert _enroll(client, aid, p["甲"], h).json()["status"] == "enrolled"
    got = _clash(client, aid, h)
    assert got[p["乙"]["shift_id"]] == "与您已报的「甲」时间重叠"
    assert got[p["丙"]["shift_id"]] == "与您已报的「甲」不能同时报名"
    assert got[p["丁"]["shift_id"]] == ""
    assert got[p["甲"]["shift_id"]] == ""       # 自己报上的那个不算
    # 带原因的点了一定被拦，不带的照常能报
    for name in ("乙", "丙"):
        r = _enroll(client, aid, p[name], h)
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "same_activity_clash"
    assert _enroll(client, aid, p["丁"], h).status_code == 200


def test_退掉之后恢复(client, act, take_student):
    aid, p = act
    h = login(client, take_student())
    enr = _enroll(client, aid, p["甲"], h).json()["enrollment_id"]
    assert _clash(client, aid, h)[p["乙"]["shift_id"]]
    assert client.delete(f"/api/activities/enrollments/{enr}", headers=h).status_code == 200
    assert set(_clash(client, aid, h).values()) == {""}


def test_候补中同样算占着(client, act, take_student):
    aid, p = act
    assert _enroll(client, aid, p["甲"], login(client, take_student())).json()["status"] == "enrolled"
    h = login(client, take_student())
    assert _enroll(client, aid, p["甲"], h).json()["status"] == "waitlisted"
    got = _clash(client, aid, h)
    assert got[p["乙"]["shift_id"]] == "与您已报的「甲」时间重叠"
    assert got[p["丙"]["shift_id"]] == "与您已报的「甲」不能同时报名"


def test_只对本人生效(client, act, take_student):
    aid, p = act
    assert _enroll(client, aid, p["甲"], login(client, take_student())).status_code == 200
    assert set(_clash(client, aid, login(client, take_student())).values()) == {""}


def test_统一分配批次的报名入口同样置灰(client, admin, db, act, take_student):
    aid, p = act
    db.get(Activity, aid).status = "draft"
    db.commit()
    start = now() + timedelta(days=9)
    r = client.post(f"/api/staff/activities/{aid}/shifts", headers=admin,
                    json={"name": "统一分配场", "mode": "assign", "capacity": 4,
                          "waitlist_quota": 2,
                          "periods": [{"start_time": start.isoformat(),
                                       "end_time": (start + timedelta(hours=4)).isoformat()}]})
    assert r.status_code == 200, r.text
    batch = r.json()["id"]
    for name in ("东门", "西门"):
        r = client.post(f"/api/staff/shifts/{batch}/positions", headers=admin,
                        json={"name": name, "quota": 2, **POSITION_TEXT})
        assert r.status_code == 200, r.text
    r = client.put(f"/api/staff/activities/{aid}/shift-conflicts", headers=admin,
                   json={"pairs": [[p["甲"]["shift_id"], p["丙"]["shift_id"]],
                                   [batch, p["丁"]["shift_id"]]]})
    assert r.status_code == 200, r.text
    db.get(Activity, aid).status = "published"
    db.commit()

    h = login(client, take_student())
    assert _enroll(client, aid, p["丁"], h).status_code == 200
    assert _clash(client, aid, h)[batch] == "与您已报的「丁」不能同时报名"
