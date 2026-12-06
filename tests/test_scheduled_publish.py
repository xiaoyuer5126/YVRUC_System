"""定时发布：提交审批时选「定时发布」，审批通过后到点由定时任务发布。

发布时间要晚于此刻、不晚于报名开始；到点时已通过的走和「立即发布」同一条路并通知
管理者，还在审批中的改成「通过后立即发布」并通知管理者；只发一次。
"""
from __future__ import annotations

from datetime import timedelta

from backend import scheduled
from backend.models import Activity, AuditLog, now

from conftest import ADMIN, inbox, make_draft

PUBLISHED = "活动已按时发布｜"
MISSED = "定时发布未执行｜"


def _ts(t):
    return t.replace(second=0, microsecond=0).isoformat()


def _draft(client, admin, reg_in=timedelta(days=2)):
    """报名在 reg_in 之后开始的草稿。"""
    aid = make_draft(client, admin)
    r = client.patch(f"/api/staff/activities/{aid}", headers=admin,
                     json={"reg_start": _ts(now() + reg_in),
                           "reg_end": _ts(now() + timedelta(days=5))})
    assert r.status_code == 200, r.text
    return aid


def _dept(client, admin):
    return next(d for d in client.get("/api/staff/departments", headers=admin).json()
                if d["has_head"])["id"]


def _submit(client, admin, aid, at):
    return client.post(f"/api/staff/activities/{aid}/submit", headers=admin,
                       json={"department_id": _dept(client, admin),
                             "publish_mode": "scheduled", "publish_at": at})


def _decide(client, admin, aid):
    r = client.post(f"/api/staff/activities/{aid}/decide", headers=admin,
                    json={"approve": True})
    assert r.status_code == 200, r.text
    return r.json()


def _due(db, aid):
    """把定好的发布时间挪到一分钟前，等于到点了。"""
    db.expire_all()
    act = db.get(Activity, aid)
    act.publish_at = now() - timedelta(minutes=1)
    db.commit()


def test_发布时间要晚于此刻且不晚于报名开始(client, db, admin):
    aid = _draft(client, admin)
    r = _submit(client, admin, aid, _ts(now() - timedelta(hours=1)))
    assert r.status_code == 400 and r.json()["detail"] == "发布时间需晚于当前时间"

    reg = db.get(Activity, aid).reg_start
    r = _submit(client, admin, aid, _ts(reg + timedelta(hours=1)))
    assert r.status_code == 400
    assert r.json()["detail"] == f"发布时间不能晚于报名开始时间（{reg:%m-%d %H:%M}）"

    r = _submit(client, admin, aid, None)
    assert r.status_code == 400

    # 正好等于报名开始可以
    assert _submit(client, admin, aid, _ts(reg)).status_code == 200
    db.expire_all()
    act = db.get(Activity, aid)
    assert act.status == "pending" and act.publish_mode == "scheduled"
    assert act.publish_at == reg.replace(second=0, microsecond=0)


def test_审批通过后到点发布_只发一次(client, db, admin):
    aid = _draft(client, admin)
    at = now() + timedelta(days=1)
    assert _submit(client, admin, aid, _ts(at)).status_code == 200

    # 审批人的待审批卡片上看得到定的时间
    card = next(x for x in client.get("/api/staff/approvals", headers=admin).json()
                if x["id"] == aid)
    assert card["publish_at"] == _ts(at)[:16]

    assert _decide(client, admin, aid)["status"] == "approved"
    title = db.get(Activity, aid).title
    note = inbox(db, ADMIN, f"志愿活动审批通过｜{title}")[-1]
    assert "自动发布" in note.content

    # 没到点不发
    scheduled.publish_due_activities(db)
    db.expire_all()
    assert db.get(Activity, aid).status == "approved"

    _due(db, aid)
    assert scheduled.publish_due_activities(db) == 1
    db.expire_all()
    act = db.get(Activity, aid)
    assert act.status == "published" and act.new_alert_at is not None
    notes = inbox(db, ADMIN, PUBLISHED + title)
    assert len(notes) == 1
    assert "按设定时间在活动广场发布，报名将于" in notes[0].content
    assert db.query(AuditLog).filter(AuditLog.activity_id == aid,
                                     AuditLog.action == "publish").count() == 1

    # 下一分钟再跑：不再发布、不再通知
    assert scheduled.publish_due_activities(db) == 0
    assert len(inbox(db, ADMIN, PUBLISHED + title)) == 1


def test_到点仍在审批_改为通过后立即发布并通知(client, db, admin):
    aid = _draft(client, admin)
    assert _submit(client, admin, aid,
                   _ts(now() + timedelta(days=1))).status_code == 200
    _due(db, aid)
    assert scheduled.publish_due_activities(db) == 1
    db.expire_all()
    act = db.get(Activity, aid)
    assert act.status == "pending"
    assert act.publish_mode == "auto" and act.publish_at is None
    notes = inbox(db, ADMIN, MISSED + act.title)
    assert len(notes) == 1
    assert notes[0].content.endswith(
        "目前仍在审批中，已改为审批通过后立即发布，可到管理页修改发布方式。")

    assert scheduled.publish_due_activities(db) == 0
    assert _decide(client, admin, aid)["status"] == "published"


def test_待发布时定时_改时间_取消定时(client, db, admin):
    aid = _draft(client, admin)
    r = client.post(f"/api/staff/activities/{aid}/submit", headers=admin,
                    json={"department_id": _dept(client, admin),
                          "publish_mode": "manual"})
    assert r.status_code == 200, r.text
    assert _decide(client, admin, aid)["status"] == "approved"

    url = f"/api/staff/activities/{aid}/publish-mode"
    at = _ts(now() + timedelta(hours=3))
    r = client.post(url, headers=admin,
                    json={"publish_mode": "scheduled", "publish_at": at})
    assert r.status_code == 200, r.text
    act = client.get(f"/api/staff/activities", headers=admin,
                     params={"q": db.get(Activity, aid).title}).json()["items"][0]
    assert act["publish_at"] == at[:16]

    # 报名开始改得比发布时间还早：拦下
    early = now() + timedelta(hours=1)
    r = client.patch(f"/api/staff/activities/{aid}", headers=admin,
                     json={"reg_start": _ts(early)})
    assert r.status_code == 400
    assert r.json()["detail"].startswith("发布时间不能晚于报名开始时间")

    r = client.post(url, headers=admin, json={"publish_mode": "manual"})
    assert r.status_code == 200, r.text
    db.expire_all()
    act = db.get(Activity, aid)
    assert act.publish_mode == "manual" and act.publish_at is None
    # 取消定时之后到点也不发
    assert scheduled.publish_due_activities(db) == 0
    assert db.get(Activity, aid).status == "approved"


def test_定时之前点立即发布_到点不再发(client, db, admin):
    aid = _draft(client, admin)
    assert _submit(client, admin, aid,
                   _ts(now() + timedelta(days=1))).status_code == 200
    _decide(client, admin, aid)
    r = client.post(f"/api/staff/activities/{aid}/publish", headers=admin)
    assert r.status_code == 200, r.text
    _due(db, aid)
    assert scheduled.publish_due_activities(db) == 0
    assert inbox(db, ADMIN, PUBLISHED + db.get(Activity, aid).title) == []


def test_到点时报名截止已过_不发布_改手动并通知(client, db, admin):
    aid = _draft(client, admin)
    assert _submit(client, admin, aid,
                   _ts(now() + timedelta(days=1))).status_code == 200
    _decide(client, admin, aid)
    _due(db, aid)
    act = db.get(Activity, aid)
    act.reg_start = now() - timedelta(days=1)
    act.reg_end = now() - timedelta(minutes=5)       # 截止已过，发出去没人报得上
    db.commit()
    at_text = f"{act.publish_at:%Y-%m-%d}"

    assert scheduled.publish_due_activities(db) == 1
    db.expire_all()
    act = db.get(Activity, aid)
    assert act.status == "approved"
    assert act.publish_mode == "manual" and act.publish_at is None
    [note] = inbox(db, ADMIN, MISSED + act.title)
    assert at_text in note.content
    assert note.content.endswith(
        "发布，因报名截止时间已过，未自动发布，已改为通过后手动发布。"
        "请到管理页检查活动安排后再发布。")
    assert note.content.startswith(f"「{act.title}」原定于 ")

    # 已改成手动，下一分钟不再通知
    assert scheduled.publish_due_activities(db) == 0
    assert len(inbox(db, ADMIN, MISSED + act.title)) == 1


def test_不够格的原因按实际写(db, open_group):
    from backend.routers.staff_activities import unpublishable_reason

    act, g = open_group(3)
    act.reg_start = now() + timedelta(minutes=30)
    act.reg_end = g.periods[0].start_time - timedelta(hours=1)
    db.commit()
    assert unpublishable_reason(act) == "因活动安排不满足发布条件"
    act.reg_end = g.periods[0].start_time + timedelta(hours=1)
    assert unpublishable_reason(act) == "因报名截止时间晚于最后一个岗位的开始时间"
    act.reg_end = act.reg_start - timedelta(hours=1)
    assert unpublishable_reason(act) == "因报名截止时间早于报名开始时间"
    act.contact_group_qr = ""
    assert unpublishable_reason(act) == "因未上传志愿者联络群二维码"
    db.rollback()


def test_不够格的原因_场次下没有岗位():
    from backend.models import Activity, Shift
    from backend.routers.staff_activities import unpublishable_reason

    act = Activity(contact_group_qr="x")
    act.shifts = [Shift(name="上午场", kind="service", mode="pick", positions=[])]
    assert unpublishable_reason(act) == "因「上午场」下还没有设置岗位"
