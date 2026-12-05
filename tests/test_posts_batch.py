"""批量修改岗位：一个事务，要么全改、要么全不改；统一分配的批次项落到整批。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from backend.models import Activity, AuditLog, Position, Shift, now, uid
from conftest import POSITION_TEXT, editing, mk_post, upload_qr


@pytest.fixture
def draft(client, admin):
    r = client.post("/api/staff/activities", headers=admin,
                    json={"contact_group_qr": upload_qr(client, admin),
                          "title": f"批量修改 {uid('t')}", "organizer": "校青协",
                          "intro": "x", "location": "世纪馆",
                          "contacts": [{"name": "王", "phone": "13900000000"}],
                          "reg_start": (now() - timedelta(hours=1)).isoformat(),
                          "reg_end": (now() + timedelta(days=3)).isoformat()})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _assign(client, admin, aid, names):
    r = client.post(f"/api/staff/activities/{aid}/shifts", headers=admin,
                    json={"name": "统一分配场", "mode": "assign", "capacity": 6,
                          "waitlist_quota": 2,
                          "periods": [{"start_time": (now() + timedelta(days=6)).isoformat(),
                                       "end_time": (now() + timedelta(days=6, hours=4)).isoformat()}]})
    assert r.status_code == 200, r.text
    gid = r.json()["id"]
    ids = []
    for n in names:
        r = client.post(f"/api/staff/shifts/{gid}/positions", headers=admin,
                        json={"name": n, "quota": 2, **POSITION_TEXT})
        assert r.status_code == 200, r.text
        ids.append(r.json()["id"])
    return gid, ids


def _batch(client, admin, aid, items):
    return client.post(f"/api/staff/activities/{aid}/positions/batch", headers=admin,
                       json={"items": items})


def test_批量改几个岗位_各给各的值_名额时段不动(client, admin, db, draft):
    a = mk_post(client, admin, draft, name="考务", quota=3, days=9).json()
    b = mk_post(client, admin, draft, name="考务", quota=5, days=10).json()
    tags = {"性别": ["男"], "校区": ["通州校区"]}
    r = _batch(client, admin, draft, [
        {"id": a["id"], "fields": {"name": "考务（上午）", "location": "明德楼",
                                   "requirement_tags": tags, "lock_hours": 24}},
        {"id": b["id"], "fields": {"name": "考务（下午）", "location": "明德楼",
                                   "requirement_tags": tags, "lock_hours": 24}},
    ])
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 2
    db.expire_all()
    pa, pb = db.get(Position, a["id"]), db.get(Position, b["id"])
    assert (pa.name, pb.name) == ("考务（上午）", "考务（下午）")
    assert pa.shift.name == pa.name and pb.shift.name == pb.name   # 场次名跟着岗位名
    assert pa.location == pb.location == "明德楼"
    assert pa.requirement_tags["性别"] == ["男"] and pb.requirement_tags["校区"] == ["通州校区"]
    assert pa.shift.lock_hours == pb.shift.lock_hours == 24
    assert (pa.quota, pb.quota) == (3, 5)
    logs = db.query(AuditLog).filter(AuditLog.activity_id == draft,
                                     AuditLog.summary.like("批量修改岗位%")).all()
    assert len(logs) == 2


def test_中途有一个被拦下_一个都不改(client, admin, db, draft):
    a = mk_post(client, admin, draft, name="引导", days=9).json()
    b = mk_post(client, admin, draft, name="检录", days=10).json()
    r = _batch(client, admin, draft, [
        {"id": a["id"], "fields": {"location": "东门"}},
        # 要组长却没写组长任务：后端拦下
        {"id": b["id"], "fields": {"location": "东门", "needs_leader": True,
                                   "leader_task": ""}},
    ])
    assert r.status_code == 400
    assert "检录" in r.json()["detail"]
    db.expire_all()
    assert db.get(Position, a["id"]).location == "北门"
    assert db.get(Position, b["id"]).location == "北门"


def test_名额与时段不批量改(client, admin, draft):
    a = mk_post(client, admin, draft, days=9).json()
    for f in ({"quota": 9}, {"periods": []}):
        r = _batch(client, admin, draft, [{"id": a["id"], "fields": f}])
        assert r.status_code == 400 and "逐个岗位修改" in r.json()["detail"]


def test_统一分配里的岗位_改名重名拦下_批次项落到整批(client, admin, db, draft):
    gid, (x, y) = _assign(client, admin, draft, ["签到", "引导"])
    r = _batch(client, admin, draft, [{"id": x, "fields": {"name": "引导"}}])
    assert r.status_code == 400 and "不能重复" in r.json()["detail"]

    r = _batch(client, admin, draft, [
        {"id": x, "fields": {"lock_hours": 6, "attire": "own", "attire_note": "白上衣"}},
        {"id": y, "fields": {"lock_hours": 6, "attire": "own", "attire_note": "白上衣"}},
    ])
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.get(Shift, gid).lock_hours == 6
    assert db.get(Position, x).attire == db.get(Position, y).attire == "own"

    # 整批共用的一项，选中的两个岗位给了不同的值：分不清听谁的
    r = _batch(client, admin, draft, [
        {"id": x, "fields": {"lock_hours": 6}}, {"id": y, "fields": {"lock_hours": 12}}])
    assert r.status_code == 400 and "整批共用" in r.json()["detail"]


def test_已发布的要先进调整状态_别的活动的岗位不认(client, admin, db, draft):
    a = mk_post(client, admin, draft, days=9).json()
    db.get(Activity, draft).status = "published"
    db.commit()
    r = _batch(client, admin, draft, [{"id": a["id"], "fields": {"location": "西门"}}])
    assert r.status_code == 409
    with editing(client, admin, draft):
        r = _batch(client, admin, draft, [{"id": a["id"], "fields": {"location": "西门"}}])
        assert r.status_code == 200, r.text

    other = client.post("/api/staff/activities", headers=admin,
                        json={"contact_group_qr": upload_qr(client, admin),
                              "title": f"别的 {uid('t')}", "organizer": "校青协",
                              "intro": "x", "location": "世纪馆",
                              "contacts": [{"name": "王", "phone": "13900000000"}],
                              "reg_start": (now() - timedelta(hours=1)).isoformat(),
                              "reg_end": (now() + timedelta(days=3)).isoformat()}).json()["id"]
    r = _batch(client, admin, other, [{"id": a["id"], "fields": {"location": "西门"}}])
    assert r.status_code == 404
