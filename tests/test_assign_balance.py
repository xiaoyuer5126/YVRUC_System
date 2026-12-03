"""一键分配：人不够时名额按缺口均摊，需要组长的岗位从愿任组长的人里补一位。

均摊算法本身的对拍在 test_assign_match；这里从接口看试算出来的方案。
"""
from __future__ import annotations

from backend.models import Enrollment, Position, uid
from conftest import POSITION_TEXT, login


def _enroll(client, act, g, sid, **body):
    r = client.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll",
                    headers=login(client, sid), json=body)
    assert r.status_code == 200, r.text
    return r.json()["enrollment_id"]


def _preview(client, admin, g):
    r = client.post(f"/api/staff/shifts/{g.id}/assign/preview", headers=admin, json={})
    assert r.status_code == 200, r.text
    return r.json()


def test_人不够时三个岗位均摊(client, admin, db, open_group, take_student):
    """三个岗位各 4 人、来了 6 人：每个岗位 2 人，不是 4、2、0。"""
    act, g = open_group(12, mode="assign")
    ps = [Position(id=uid("p"), shift_id=g.id, name=n, quota=4, sort=i, **POSITION_TEXT)
          for i, n in enumerate(("甲", "乙", "丙"))]
    db.add_all(ps)
    db.commit()
    for _ in range(6):
        _enroll(client, act, g, take_student())
    d = _preview(client, admin, g)
    assert {s["name"]: s["planned"] for s in d["position_stats"]} == {"甲": 2, "乙": 2, "丙": 2}
    assert not d["unassigned"]


def test_组长从愿任的人里按报名先后补一位(client, admin, db, open_group, take_student):
    act, g = open_group(6, mode="assign")
    a = Position(id=uid("p"), shift_id=g.id, name="甲", quota=3, sort=0,
                 needs_leader=True, leader_task="带队", **POSITION_TEXT)
    db.add(a)
    db.commit()
    _enroll(client, act, g, take_student())                                 # 不愿意
    willing = _enroll(client, act, g, take_student(), leader_willing=True)  # 愿意、较早
    _enroll(client, act, g, take_student(), leader_willing=True)            # 愿意、较晚

    d = _preview(client, admin, g)
    assert d["leaders"] == [willing]
    assert [x["enrollment_id"] for x in d["plan"] if x["leader"]] == [willing]
    assert d["leader_picks"][0]["scope"].endswith("甲")
    assert db.get(Enrollment, willing).is_leader is False, "试算不落库"


def test_已有组长或不需要组长时不补(client, admin, db, open_group, take_student):
    act, g = open_group(6, mode="assign")
    a = Position(id=uid("p"), shift_id=g.id, name="甲", quota=3, sort=0,
                 needs_leader=True, leader_task="带队", **POSITION_TEXT)
    b = Position(id=uid("p"), shift_id=g.id, name="乙", quota=3, sort=1, **POSITION_TEXT)
    db.add_all([a, b])
    db.commit()
    head = _enroll(client, act, g, take_student(), leader_willing=True)
    for _ in range(3):
        _enroll(client, act, g, take_student(), leader_willing=True)
    # 先把 head 手动放进甲、设成组长
    assert client.post(f"/api/staff/shifts/{g.id}/assign/apply", headers=admin,
                       json={"source": "manual", "plan": [
                           {"enrollment_id": head, "position_id": a.id}]}).status_code == 200
    assert client.post(f"/api/staff/enrollments/{head}/leader", headers=admin,
                       json={"is_leader": True}).status_code == 200

    d = _preview(client, admin, g)
    assert d["leaders"] == [], "甲已有组长，乙不需要组长"
    assert not any(x["leader"] for x in d["plan"])
