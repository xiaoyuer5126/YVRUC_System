"""岗位冲突：同一活动里手动把两个岗位设成不能同时报。

规矩与同活动的时段重叠一样：志愿者自己报名、排候补硬拦；管理者补招只提示，
确认后照加；已经同时报了两个的人不受影响。改冲突要进编辑态；复制活动、
复制岗位、开放选岗拆批时冲突跟着走；放弃改动时还原。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from backend.models import Activity, Enrollment, ShiftConflict, now, uid
from conftest import POSITION_TEXT, editing, login, upload_qr


def _post(client, admin, aid, name, day, quota=5, waitlist_quota=3):
    start = now() + timedelta(days=day)
    r = client.post(f"/api/staff/activities/{aid}/posts", headers=admin,
                    json={"name": name, "quota": quota,
                          "waitlist_quota": waitlist_quota, **POSITION_TEXT,
                          "periods": [{"start_time": start.isoformat(),
                                       "end_time": (start + timedelta(hours=3)).isoformat()}]})
    assert r.status_code == 200, r.text
    return r.json()        # {"id": 岗位, "shift_id": 场次}


@pytest.fixture
def act(client, admin, db):
    """草稿活动 + 三个时段互不重叠的普通岗位：甲（第 5 天）、乙（第 6 天）、丙（第 7 天）。
    返回 (活动 id, {名字: {"id", "shift_id"}}, publish)，publish() 把它改成报名中。"""
    r = client.post("/api/staff/activities", headers=admin,
                    json={"contact_group_qr": upload_qr(client, admin),
                          "title": f"岗位冲突 {uid('t')}",
                          "organizer": "校青协", "intro": "x", "location": "世纪馆",
                          "contacts": [{"name": "王", "phone": "13900000000"}],
                          "reg_start": (now() - timedelta(hours=1)).isoformat(),
                          "reg_end": (now() + timedelta(days=4)).isoformat()})
    assert r.status_code == 200, r.text
    aid = r.json()["id"]
    posts = {"甲": _post(client, admin, aid, "甲", 5, quota=1, waitlist_quota=2),
             "乙": _post(client, admin, aid, "乙", 6),
             "丙": _post(client, admin, aid, "丙", 7)}

    def publish():
        db.get(Activity, aid).status = "published"
        db.commit()
    return aid, posts, publish


def _set(client, admin, aid, pairs):
    return client.put(f"/api/staff/activities/{aid}/shift-conflicts", headers=admin,
                      json={"pairs": pairs})


def _enroll(client, aid, post, tok, **body):
    return client.post(f"/api/activities/{aid}/shifts/{post['shift_id']}/enroll",
                       headers=tok, json={"position_id": post["id"], **body})


def test_设冲突后报第二个被硬拦_确认也不放行(client, admin, act, take_student):
    aid, p, publish = act
    r = _set(client, admin, aid, [[p["乙"]["shift_id"], p["丙"]["shift_id"]]])
    assert r.status_code == 200, r.text
    assert len(r.json()["pairs"]) == 1
    publish()
    h = login(client, take_student())
    first = _enroll(client, aid, p["乙"], h)
    assert first.status_code == 200, first.text

    r = _enroll(client, aid, p["丙"], h)
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "same_activity_clash"
    assert "「乙」" in detail["message"] and "不能同时报名" in detail["message"]
    assert [c["enrollment_id"] for c in detail["conflicts"]] == [first.json()["enrollment_id"]]
    assert detail["conflicts"][0]["manual"] is True

    r = _enroll(client, aid, p["丙"], h, confirm_conflict=True)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "same_activity_clash"
    # 冲突是两头的：报甲不受影响
    assert _enroll(client, aid, p["甲"], h).status_code == 200


def test_排候补同样被拦(client, admin, act, take_student):
    aid, p, publish = act
    assert _set(client, admin, aid, [[p["甲"]["shift_id"], p["乙"]["shift_id"]]]).status_code == 200
    publish()
    # 甲只有 1 个名额，先让别人占上
    assert _enroll(client, aid, p["甲"], login(client, take_student())).json()["status"] == "enrolled"
    h = login(client, take_student())
    assert _enroll(client, aid, p["乙"], h).status_code == 200
    r = _enroll(client, aid, p["甲"], h)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "same_activity_clash", r.text

    # 反过来：先在甲排上候补，再报乙也被拦——候补也占着
    h2 = login(client, take_student())
    assert _enroll(client, aid, p["甲"], h2).json()["status"] == "waitlisted"
    r = _enroll(client, aid, p["乙"], h2)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "same_activity_clash", r.text


def test_补招只提示_确认后照加(client, admin, act, take_student):
    aid, p, publish = act
    assert _set(client, admin, aid, [[p["乙"]["shift_id"], p["丙"]["shift_id"]]]).status_code == 200
    publish()
    sid = take_student()
    assert _enroll(client, aid, p["乙"], login(client, sid)).status_code == 200
    url = f"/api/staff/shifts/{p['丙']['shift_id']}/add-walkin"
    r = client.post(url, headers=admin, json={"student_id": sid, "position_id": p["丙"]["id"]})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "time_conflict"
    assert "已设岗位冲突" in detail["message"] and "时段与" not in detail["message"]
    r = client.post(url, headers=admin, json={"student_id": sid, "position_id": p["丙"]["id"],
                                              "confirm_conflict": True})
    assert r.status_code == 200, r.text


def test_已经同时报了两个的人不受影响(client, admin, db, act, take_student):
    aid, p, publish = act
    publish()
    h = login(client, take_student())
    ids = [_enroll(client, aid, p[n], h).json()["enrollment_id"] for n in ("乙", "丙")]
    with editing(client, admin, aid):
        r = _set(client, admin, aid, [[p["丙"]["shift_id"], p["乙"]["shift_id"]]])
        assert r.status_code == 200, r.text
        assert r.json()["pairs"][0]["both_count"] == 1
    db.expire_all()
    assert [db.get(Enrollment, i).status for i in ids] == ["enrolled", "enrolled"]
    # 新来的人照拦
    h2 = login(client, take_student())
    assert _enroll(client, aid, p["乙"], h2).status_code == 200
    assert _enroll(client, aid, p["丙"], h2).status_code == 409


def test_发布后要进编辑态才能改_放弃改动时还原(client, admin, db, act):
    aid, p, publish = act
    assert _set(client, admin, aid, [[p["甲"]["shift_id"], p["乙"]["shift_id"]]]).status_code == 200
    publish()
    pair = [[p["乙"]["shift_id"], p["丙"]["shift_id"]]]
    r = _set(client, admin, aid, pair)
    assert r.status_code == 409 and "调整岗位" in r.json()["detail"]

    assert client.post(f"/api/staff/activities/{aid}/edit-lock", headers=admin).status_code == 200
    assert _set(client, admin, aid, pair).status_code == 200
    r = client.post(f"/api/staff/activities/{aid}/discard-changes", headers=admin)
    assert r.status_code == 200, r.text
    got = client.get(f"/api/staff/activities/{aid}/shift-conflicts", headers=admin).json()
    assert {frozenset((x["a"], x["b"])) for x in got["pairs"]} == {
        frozenset((p["甲"]["shift_id"], p["乙"]["shift_id"]))}


def test_不属于本活动的岗位和自己冲突自己都拒(client, admin, act):
    aid, p, _publish = act
    r = _set(client, admin, aid, [[p["甲"]["shift_id"], "g_not_here"]])
    assert r.status_code == 400
    r = _set(client, admin, aid, [[p["甲"]["shift_id"], p["甲"]["shift_id"]]])
    assert r.status_code == 400


def test_详情里列出冲突岗位_时段重叠的算自动(client, admin, act):
    aid, p, _publish = act
    # 再建一个和甲同名、同一时段的岗位：同名的要带时段，和甲时段重叠算自动冲突
    twin = _post(client, admin, aid, "甲", 5)
    assert _set(client, admin, aid, [[p["乙"]["shift_id"], p["甲"]["shift_id"]]]).status_code == 200
    d = client.get(f"/api/activities/{aid}", headers=admin).json()
    by_id = {g["id"]: g for g in d["shifts"]}
    yi = by_id[p["乙"]["shift_id"]]["conflicts_with"]
    assert [c["shift_id"] for c in yi] == [p["甲"]["shift_id"]]
    assert yi[0]["label"].startswith("甲（"), "同名岗位带时段"
    assert [c["shift_id"] for c in by_id[p["甲"]["shift_id"]]["conflicts_with"]] == [p["乙"]["shift_id"]]
    assert by_id[p["丙"]["shift_id"]]["conflicts_with"] == []

    v = client.get(f"/api/staff/activities/{aid}/shift-conflicts", headers=admin).json()
    assert {frozenset((x["a"], x["b"])) for x in v["auto"]} == {
        frozenset((p["甲"]["shift_id"], twin["shift_id"]))}


def test_复制岗位和复制活动时冲突跟着走(client, admin, db, act):
    aid, p, _publish = act
    assert _set(client, admin, aid, [[p["乙"]["shift_id"], p["丙"]["shift_id"]]]).status_code == 200
    r = client.post(f"/api/staff/posts/{p['乙']['id']}/copy", headers=admin, json={})
    assert r.status_code == 200, r.text
    copy_shift = r.json()["shift_id"]
    v = client.get(f"/api/staff/activities/{aid}/shift-conflicts", headers=admin).json()
    assert {frozenset((x["a"], x["b"])) for x in v["pairs"]} == {
        frozenset((p["乙"]["shift_id"], p["丙"]["shift_id"])),
        frozenset((copy_shift, p["丙"]["shift_id"]))}

    r = client.post(f"/api/staff/activities/{aid}/copy", headers=admin,
                    json={"shift_days": 1, "contact_group_qr": upload_qr(client, admin)})
    assert r.status_code == 200, r.text
    new_id = r.json()["id"]
    v = client.get(f"/api/staff/activities/{new_id}/shift-conflicts", headers=admin).json()
    names = {o["shift_id"]: o["label"] for o in v["options"]}
    assert len(v["pairs"]) == 2
    assert all(x["a"] in names and x["b"] in names for x in v["pairs"]), "映射到新活动的岗位"
    # 两个「乙」同名，标签带时段；两对都是某个乙 ⇄ 丙
    for x in v["pairs"]:
        pair = sorted([names[x["a"]], names[x["b"]]])
        assert pair[0] == "丙" and pair[1].startswith("乙（"), pair


def test_删岗位时相关冲突一并删掉(client, admin, db, act):
    aid, p, _publish = act
    assert _set(client, admin, aid, [[p["乙"]["shift_id"], p["丙"]["shift_id"]]]).status_code == 200
    r = client.delete(f"/api/staff/posts/{p['丙']['id']}", headers=admin)
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.query(ShiftConflict).filter(ShiftConflict.activity_id == aid).count() == 0


def test_开放选岗拆批后冲突展开到每个岗位(client, admin, db, act, take_student):
    aid, p, publish = act
    start = now() + timedelta(days=9)
    r = client.post(f"/api/staff/activities/{aid}/shifts", headers=admin,
                    json={"name": "统一分配场", "mode": "assign", "capacity": 4,
                          "waitlist_quota": 2,
                          "periods": [{"start_time": start.isoformat(),
                                       "end_time": (start + timedelta(hours=4)).isoformat()}]})
    assert r.status_code == 200, r.text
    batch = r.json()["id"]
    pos = []
    for name in ("东门", "西门"):
        r = client.post(f"/api/staff/shifts/{batch}/positions", headers=admin,
                        json={"name": name, "quota": 2, **POSITION_TEXT})
        assert r.status_code == 200, r.text
        pos.append(r.json()["id"])
    assert _set(client, admin, aid, [[batch, p["乙"]["shift_id"]]]).status_code == 200
    publish()

    r = client.post(f"/api/staff/shifts/{batch}/open-pick", headers=admin)
    assert r.status_code == 200, r.text
    new_ids = r.json()["shift_ids"]
    assert len(new_ids) == 2
    v = client.get(f"/api/staff/activities/{aid}/shift-conflicts", headers=admin).json()
    assert {frozenset((x["a"], x["b"])) for x in v["pairs"]} == {
        frozenset((g, p["乙"]["shift_id"])) for g in new_ids}

    # 拆出来的西门同样不能和乙同时报
    h = login(client, take_student())
    assert _enroll(client, aid, p["乙"], h).status_code == 200
    r = client.post(f"/api/activities/{aid}/shifts/{new_ids[1]}/enroll", headers=h,
                    json={"position_id": pos[1]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "same_activity_clash", r.text
