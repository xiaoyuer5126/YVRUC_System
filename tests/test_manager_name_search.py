"""添加活动管理者：按姓名搜候选列在下面，仍只在有资格的人里找。

姓名会重名，所以结果必须带学号、也只能从候选里选人（不能拿名字当学号添加）。
"""
from __future__ import annotations

from datetime import timedelta

from backend.models import Department, now, uid
from conftest import login, student_row, upload_qr

HEAD = "2025004"        # 周砚，对外联络部部长


def _liaison_id(db):
    return db.query(Department).filter(Department.name == "对外联络部").one().id


def _make_qingxie(db, sid, name, post="member"):
    """把现造的学生改成有青协身份的人，好进候选池。"""
    u = student_row(db, sid)
    u.name = name
    u.roles = ["student", "qingxie"]
    u.department_id = _liaison_id(db)
    u.qingxie_post = post
    db.commit()
    return u


def _activity(client, headers):
    r = client.post("/api/staff/activities", headers=headers,
                    json={"contact_group_qr": upload_qr(client, headers),
                          "title": f"姓名搜候选 {uid('t')}", "organizer": "校青协",
                          "intro": "x", "location": "世纪馆",
                          "contacts": [{"name": "王", "phone": "13900000000"}],
                          "reg_start": (now() - timedelta(days=1)).isoformat(),
                          "reg_end": (now() + timedelta(days=5)).isoformat()})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _search(client, head, aid, q):
    r = client.get(f"/api/staff/activities/{aid}/manager-candidates",
                   headers=head, params={"q": q})
    assert r.status_code == 200, r.text
    return r.json()["groups"]


def _sids(groups):
    return {u["student_id"] for g in groups for u in g["users"]}


def test_按姓名搜候选带学号且只在有资格的人里(client, admin, db, take_student):
    """输入姓名模糊匹配有活动发起方/青协身份的人；结果带学号，重名也分得清。"""
    qx_sid = take_student()
    _make_qingxie(db, qx_sid, "陈曦同")
    # 同名但只有学生身份：不该被搜出来（列出来点了也会被后端拒）
    plain_sid = take_student()
    student_row(db, plain_sid).name = "陈曦同"
    db.commit()

    head = login(client, HEAD)
    aid = _activity(client, head)
    got = _sids(_search(client, head, aid, "陈曦同"))
    assert qx_sid in got
    assert plain_sid not in got
    for g in _search(client, head, aid, "陈曦同"):
        for u in g["users"]:
            assert u["student_id"]


def test_按姓名搜也排掉已在共管名单的人(client, admin, db, take_student):
    head = login(client, HEAD)
    aid = _activity(client, head)
    sid = take_student()
    _make_qingxie(db, sid, "赵候选")
    assert _sids(_search(client, head, aid, "赵候选")) == {sid}
    assert client.post(f"/api/staff/activities/{aid}/managers", headers=head,
                       json={"student_id": sid}).status_code == 200
    assert _sids(_search(client, head, aid, "赵候选")) == set()


def test_空搜索仍是原来的分层候选(client, admin, db, take_student):
    """带 q 是搜索，不带 q 照旧按层级分组——前端空着时给的还是那几组。"""
    head = login(client, HEAD)
    aid = _activity(client, head)
    plain = client.get(f"/api/staff/activities/{aid}/manager-candidates",
                       headers=head).json()["groups"]
    assert "会长团" in [g["label"] for g in plain]
    _make_qingxie(db, take_student(), "钱部长候选", post="head")
    got = _search(client, head, aid, "钱部长候选")
    assert [g["label"] for g in got] == ["搜索结果"]


def test_学号搜索也命中(client, admin, db, take_student):
    head = login(client, HEAD)
    aid = _activity(client, head)
    sid = take_student()
    _make_qingxie(db, sid, "孙学号")
    assert _sids(_search(client, head, aid, sid)) == {sid}
