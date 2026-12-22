"""报名窗口：每个场次在自己开场时关闸，活动的报名截止不得晚于最后一场开始。

活动的报名窗可以跨很多天（支教连办八周），所以「活动还在报名期」不等于
「每一场都还收人」。两条规则合起来才说得通：
  · 场次级：min(活动报名截止, 本场开场) —— 开过场的那一场谁也报不进去；
  · 活动级：报名截止 ≤ 最后一场开始 —— 再往后是一段谁都报不进来的死窗口。
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from backend.models import Activity, Shift, now, uid
from conftest import set_shift_time, upload_qr
from conftest import mk_shift
from conftest import POSITION_TEXT, login, mk_post


@pytest.fixture
def two_shifts(client, admin, db):
    """一个草稿 + 两个服务场次（第 3 天、第 9 天），报名截止在第 5 天。"""
    r = client.post("/api/staff/activities", headers=admin,
                    json={"contact_group_qr": upload_qr(client, admin), "title": f"报名窗口 {uid('t')}", "organizer": "校青协",
                          "intro": "x", "location": "世纪馆",
                          "contacts": [{"name": "王", "phone": "13900000000"}],
                          "reg_start": (now() - timedelta(days=1)).isoformat(),
                          "reg_end": (now() + timedelta(days=5)).isoformat()})
    aid = r.json()["id"]
    for day in (3, 9):
        r = mk_post(client, admin, aid, name=f"第 {day} 天", quota=3, days=day)
        assert r.status_code == 200, r.text
    return aid


# ======================= 活动级：不得晚于最后一场开始 =======================

def test_报名截止晚于最后一场开始就发不出去(client, admin, db, two_shifts):
    act = db.get(Activity, two_shifts)
    act.reg_end = now() + timedelta(days=20)      # 比第 9 天那场还晚
    db.commit()

    r = client.get(f"/api/staff/activities/{two_shifts}/submit-check", headers=admin)
    assert r.status_code == 400 and "晚于最后一个场次" in r.json()["detail"]


def test_截止落在两场之间是允许的(client, admin, db, two_shifts):
    """第一场开过了、后面还有场次，这时继续收人是正常需求，不该拦。"""
    r = client.patch(f"/api/staff/activities/{two_shifts}", headers=admin,
                     json={"reg_end": (now() + timedelta(days=7)).isoformat()})
    assert r.status_code == 200, r.text
    assert client.get(f"/api/staff/activities/{two_shifts}/submit-check",
                      headers=admin).status_code == 200


def test_改基本信息时也拦(client, admin, two_shifts):
    r = client.patch(f"/api/staff/activities/{two_shifts}", headers=admin,
                     json={"reg_end": (now() + timedelta(days=30)).isoformat()})
    assert r.status_code == 400 and "晚于最后一个场次" in r.json()["detail"]


def test_恢复报名同样按最后一场算(client, admin, db, two_shifts):
    act = db.get(Activity, two_shifts)
    act.status = "closed"
    db.commit()

    r = client.post(f"/api/staff/activities/{two_shifts}/reopen", headers=admin,
                    json={"reg_end": (now() + timedelta(days=30)).isoformat()})
    assert r.status_code == 400 and "最后一个场次" in r.json()["detail"]

    # 第一场之后、最后一场之前：还有场次能补人，允许恢复
    r = client.post(f"/api/staff/activities/{two_shifts}/reopen", headers=admin,
                    json={"reg_end": (now() + timedelta(days=6)).isoformat()})
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.get(Activity, two_shifts).status == "published"


def test_所有场次都开过了就不给恢复报名(client, admin, db, two_shifts):
    act = db.get(Activity, two_shifts)
    act.status = "closed"
    for g in act.shifts:
        set_shift_time(db, g, now() - timedelta(hours=5),
                       now() - timedelta(hours=2))
    db.commit()

    r = client.post(f"/api/staff/activities/{two_shifts}/reopen", headers=admin,
                    json={"reg_end": (now() + timedelta(days=1)).isoformat()})
    assert r.status_code == 409 and "所有场次都已开始" in r.json()["detail"]


# ======================= 场次级：开场即关闸 =======================

def test_场次开过了就报不进去_同活动没开场的照常报(client, db, open_group,
                                            take_student):
    """活动的报名截止还远在天边，但这一场昨天就结束了。

    报进去的后果是死结：签不了到，也退不了选（活动已开始一律不许退），
    最后挂在名单上算一个未签到。同一个活动里还没开场的那一场不受影响。
    """
    from backend.models import Position

    act, g = open_group(3, day_offset=0, start_in_hours=5)
    past = mk_shift(id=uid("g"), activity_id=act.id, name="昨天那场",
                 start_time=now() - timedelta(days=1, hours=3),
                 end_time=now() - timedelta(days=1), mode="assign",
                 sort=1)
    db.add(past)
    db.flush()
    # 给它配上「待分配」占位岗位：结构齐全，409 只能是因为开过场了
    db.add(Position(id=uid("p"), shift_id=past.id, name="待分配",
                    is_placeholder=True, quota=3, sort=-1, **POSITION_TEXT))
    db.commit()
    assert act.reg_end > now()                    # 活动整体还在报名期

    t = login(client, take_student())
    r = client.post(f"/api/activities/{act.id}/shifts/{past.id}/enroll",
                    headers=t, json={})
    assert r.status_code == 409 and "开场" in r.json()["detail"]
    assert client.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll",
                       headers=t,
                       json={"position_id": g.test_position_id}).status_code == 200


def test_详情里给出每场自己的报名闸门(client, db, open_group, take_student):
    """前端据此灰按钮，不能让人点了才知道这一场早过了。"""
    act, g = open_group(3, day_offset=0, start_in_hours=5)
    past = mk_shift(id=uid("g"), activity_id=act.id, name="昨天那场",
                 start_time=now() - timedelta(days=1, hours=3),
                 end_time=now() - timedelta(days=1), mode="assign",
                 sort=1)
    db.add(past)
    db.commit()

    t = login(client, take_student())
    shifts = {s["name"]: s
              for s in client.get(f"/api/activities/{act.id}", headers=t).json()["shifts"]}
    assert shifts["昨天那场"]["enroll_open"] is False
    assert shifts["昨天那场"]["started"] is True
    assert shifts["测试场次"]["enroll_open"] is True
    # 活动的报名截止远在一年后，闸门要按本场开场时间算
    assert shifts["测试场次"]["enroll_deadline"][:10] == \
        f"{(now() + timedelta(hours=5)):%Y-%m-%d}"


# ======================= 报名还没开始 =======================

def test_报名开始前按钮不该是活的(client, db, open_group, take_student):
    """活动一发布 status 就是 published，但那不等于现在能报。

    前端判的是这个 enroll_open，判错了就是让人点下去才收到「报名尚未开始」。
    """
    act, g = open_group(3, day_offset=0, start_in_hours=5)
    act.reg_start = now() + timedelta(hours=2)
    db.commit()

    t = login(client, take_student())
    d = client.get(f"/api/activities/{act.id}", headers=t).json()
    assert d["status"] == "published" and d["display_label"] == "未开始报名"
    assert d["shifts"][0]["enroll_open"] is False
    # 倒计时用的是服务端算好的秒数，前端不拿 reg_start 自己减
    assert 7000 < d["opens_in"] <= 7200

    r = client.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll",
                    headers=t, json={"position_id": g.test_position_id})
    assert r.status_code == 409 and "报名尚未开始" in r.json()["detail"]


def test_到点之后重拉就开了(client, db, open_group, take_student):
    """倒计时归零时前端重拉一次，以服务端为准——这里模拟那一次重拉。"""
    act, g = open_group(3, day_offset=0, start_in_hours=5)
    act.reg_start = now() + timedelta(hours=2)
    db.commit()
    t = login(client, take_student())
    assert client.get(f"/api/activities/{act.id}",
                      headers=t).json()["shifts"][0]["enroll_open"] is False

    act.reg_start = now() - timedelta(minutes=1)
    db.commit()
    d = client.get(f"/api/activities/{act.id}", headers=t).json()
    assert d["opens_in"] == 0 and d["shifts"][0]["enroll_open"] is True
    assert client.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll",
                       headers=t,
                       json={"position_id": g.test_position_id}).status_code == 200


# ======================= 结束活动是终态 =======================

def test_报名中不能直接结束(client, admin, db, two_shifts):
    """报名还开着就宣布结束，等于让正在报名的人报进一个已经收摊的活动。"""
    act = db.get(Activity, two_shifts)
    act.status = "published"
    db.commit()
    r = client.post(f"/api/staff/activities/{two_shifts}/finish", headers=admin)
    assert r.status_code == 409 and "不允许该操作" in r.json()["detail"]

    # 先截止再结束
    assert client.post(f"/api/staff/activities/{two_shifts}/close",
                       headers=admin).status_code == 200
    assert client.post(f"/api/staff/activities/{two_shifts}/finish",
                       headers=admin).status_code == 200
    db.expire_all()
    assert db.get(Activity, two_shifts).status == "finished"


def test_已结束的活动改不了任何东西(client, admin, db, two_shifts):
    act = db.get(Activity, two_shifts)
    act.status = "finished"
    db.commit()
    pid = act.shifts[0].positions[0].id

    def refused(r):
        return r.status_code == 409 and "活动已结束" in r.json()["detail"]

    # 活动信息在时长提交审核前仍可改，类型、招募范围和报名时间除外
    # （见 test_pay_mode）
    r = client.patch(f"/api/staff/activities/{two_shifts}", headers=admin,
                     json={"recruit_colleges": ["文学院"]})
    assert r.status_code == 400 and "活动已结束" in r.json()["detail"]
    # 不进调整状态：结束后没有报名可暂停
    assert refused(client.post(f"/api/staff/activities/{two_shifts}/edit-lock",
                               headers=admin))
    # 已有岗位只能改时段、时长认定、劳务和说明文字（见 test_after_finish_edit）
    r = client.patch(f"/api/staff/posts/{pid}", headers=admin, json={"quota": 9})
    assert r.status_code == 400 and "活动已结束" in r.json()["detail"]
    assert refused(mk_post(client, admin, two_shifts, name="新岗", quota=1))
    assert refused(client.delete(f"/api/staff/posts/{pid}", headers=admin))


# ======================= 报名截止不能早于此刻、不能早于报名开始 =======================

def _new_activity(client, admin, reg_start, reg_end):
    return client.post("/api/staff/activities", headers=admin,
                       json={"contact_group_qr": upload_qr(client, admin), "title": f"报名时间 {uid('t')}",
                             "organizer": "校青协", "intro": "x", "location": "世纪馆",
                             "contacts": [{"name": "王", "phone": "13900000000"}],
                             "reg_start": reg_start.isoformat(),
                             "reg_end": reg_end.isoformat()})


def test_新建时截止早于此刻或早于开始都拦(client, admin):
    r = _new_activity(client, admin, now() - timedelta(days=3),
                      now() - timedelta(hours=1))
    assert r.status_code == 400 and "已过" in r.json()["detail"]
    r = _new_activity(client, admin, now() + timedelta(days=3),
                      now() + timedelta(days=2))
    assert r.status_code == 400 and "须晚于报名开始" in r.json()["detail"]


def test_改报名时间时也拦(client, admin, two_shifts):
    url = f"/api/staff/activities/{two_shifts}"
    r = client.patch(url, headers=admin,
                     json={"reg_end": (now() - timedelta(hours=1)).isoformat()})
    assert r.status_code == 400 and "已过" in r.json()["detail"]
    r = client.patch(url, headers=admin,
                     json={"reg_start": (now() + timedelta(days=6)).isoformat()})
    assert r.status_code == 400 and "须晚于报名开始" in r.json()["detail"]


def test_截止已过的活动提交审批和审批通过都拦(client, admin, db, two_shifts):
    from conftest import upload_proposal
    act = db.get(Activity, two_shifts)
    act.reg_end = now() - timedelta(minutes=5)
    db.commit()
    r = client.get(f"/api/staff/activities/{two_shifts}/submit-check", headers=admin)
    assert r.status_code == 400 and "已过" in r.json()["detail"]

    # 提交时还没过，审批时过了：通过即发布的活动不能就这样发出去
    act.reg_end = now() + timedelta(days=5)
    db.commit()
    upload_proposal(client, admin, two_shifts)
    depts = [d for d in client.get("/api/staff/departments", headers=admin).json()
             if d["has_head"]]
    r = client.post(f"/api/staff/activities/{two_shifts}/submit", headers=admin,
                    json={"department_id": depts[0]["id"]})
    assert r.status_code == 200, r.text
    db.expire_all()
    act = db.get(Activity, two_shifts)
    act.reg_end = now() - timedelta(minutes=5)
    db.commit()
    r = client.post(f"/api/staff/activities/{two_shifts}/decide", headers=admin,
                    json={"approve": True})
    assert r.status_code == 400 and "已过" in r.json()["detail"]
    db.expire_all()
    assert db.get(Activity, two_shifts).status == "pending"


def test_报名截止后只改开始时间不被已过的截止拦(client, admin, db, two_shifts):
    act = db.get(Activity, two_shifts)
    act.reg_start = now() - timedelta(days=3)
    act.reg_end = now() - timedelta(hours=1)
    db.commit()
    r = client.patch(f"/api/staff/activities/{two_shifts}", headers=admin,
                     json={"reg_start": (now() - timedelta(days=2)).isoformat()})
    assert r.status_code == 200, r.text


# ======================= 发布后改岗位时间也守住这一条 =======================

REG_END_MSG = "报名截止时间晚于最后一个岗位的开始时间，请先调整报名截止时间"


def _day_periods(day: int, hours: int = 3) -> list[dict]:
    start = now() + timedelta(days=day)
    return [{"start_time": start.isoformat(),
             "end_time": (start + timedelta(hours=hours)).isoformat()}]


def _posts_of(db, aid) -> dict[str, str]:
    """岗位名 → 岗位 id。"""
    db.expire_all()
    return {g.name: g.positions[0].id
            for g in db.get(Activity, aid).main_shifts()
            if not g.needs_assign()}


def _publish_and_edit(client, admin, db, aid):
    act = db.get(Activity, aid)
    act.status = "published"
    db.commit()
    r = client.post(f"/api/staff/activities/{aid}/edit-lock", headers=admin)
    assert r.status_code == 200, r.text


def test_已发布活动把最后一个岗位提前到报名截止之前被拦(client, admin, db, two_shifts):
    _publish_and_edit(client, admin, db, two_shifts)
    pid = _posts_of(db, two_shifts)["第 9 天"]
    r = client.patch(f"/api/staff/posts/{pid}", headers=admin,
                     json={"periods": _day_periods(4)})   # 截止在第 5 天
    assert r.status_code == 400 and r.json()["detail"] == REG_END_MSG
    db.expire_all()
    assert db.get(Activity, two_shifts).last_shift_start() > now() + timedelta(days=8)

    # 挪到截止之后照常保存
    r = client.patch(f"/api/staff/posts/{pid}", headers=admin,
                     json={"periods": _day_periods(6)})
    assert r.status_code == 200, r.text


def test_待发布和审批中的活动同样拦(client, admin, db, two_shifts):
    pid = _posts_of(db, two_shifts)["第 9 天"]
    for status in ("approved", "pending"):
        act = db.get(Activity, two_shifts)
        act.status = status
        db.commit()
        r = client.patch(f"/api/staff/posts/{pid}", headers=admin,
                         json={"periods": _day_periods(4)})
        assert r.status_code == 400 and r.json()["detail"] == REG_END_MSG, status


def test_草稿改岗位时间不拦(client, admin, db, two_shifts):
    """草稿随便改，提交审批时的发布前检查兜底。"""
    pid = _posts_of(db, two_shifts)["第 9 天"]
    r = client.patch(f"/api/staff/posts/{pid}", headers=admin,
                     json={"periods": _day_periods(4)})
    assert r.status_code == 200, r.text


def test_删掉最晚的岗位导致报名截止越界被拦(client, admin, db, two_shifts):
    _publish_and_edit(client, admin, db, two_shifts)
    posts = _posts_of(db, two_shifts)
    r = client.delete(f"/api/staff/posts/{posts['第 9 天']}", headers=admin)
    assert r.status_code == 400 and r.json()["detail"] == REG_END_MSG
    assert set(_posts_of(db, two_shifts)) == {"第 3 天", "第 9 天"}

    # 删第 3 天那个不影响最后一个岗位，照常删
    r = client.delete(f"/api/staff/posts/{posts['第 3 天']}", headers=admin)
    assert r.status_code == 200, r.text


def test_统一分配批次改时间同样拦(client, admin, db, two_shifts):
    _publish_and_edit(client, admin, db, two_shifts)
    r = client.post(f"/api/staff/activities/{two_shifts}/shifts", headers=admin,
                    json={"name": "收尾批", "mode": "assign", "capacity": 3,
                          "periods": _day_periods(10)})
    assert r.status_code == 200, r.text
    gid = r.json()["id"]
    # 收尾批在第 10 天兜着，删第 9 天的岗位不越界
    r = client.delete(f"/api/staff/posts/{_posts_of(db, two_shifts)['第 9 天']}",
                      headers=admin)
    assert r.status_code == 200, r.text
    r = client.patch(f"/api/staff/shifts/{gid}", headers=admin,
                     json={"periods": _day_periods(4)})
    assert r.status_code == 400 and r.json()["detail"] == REG_END_MSG


def test_培训彩排不算最后一个岗位(client, admin, db, two_shifts):
    """只剩培训排在截止之后时，照样算越界。"""
    _publish_and_edit(client, admin, db, two_shifts)
    r = client.post(f"/api/staff/activities/{two_shifts}/shifts", headers=admin,
                    json={"name": "彩排", "kind": "rehearsal",
                          "periods": _day_periods(10)})
    assert r.status_code == 200, r.text
    pid = _posts_of(db, two_shifts)["第 9 天"]
    r = client.patch(f"/api/staff/posts/{pid}", headers=admin,
                     json={"periods": _day_periods(4)})
    assert r.status_code == 400 and r.json()["detail"] == REG_END_MSG


def test_原本就越界的老数据改别的不拦(client, admin, db, two_shifts):
    """只拦这次把最后一个岗位提前的改动；早就越界的活动改名额照常保存。"""
    act = db.get(Activity, two_shifts)
    act.reg_end = now() + timedelta(days=20)
    db.commit()
    _publish_and_edit(client, admin, db, two_shifts)
    pid = _posts_of(db, two_shifts)["第 9 天"]
    r = client.patch(f"/api/staff/posts/{pid}", headers=admin, json={"quota": 5})
    assert r.status_code == 200, r.text
