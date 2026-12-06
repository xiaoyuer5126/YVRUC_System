"""报名成功通知里的岗位一行：岗位没填地点用活动地点，不出现空括号；
普通岗位一岗一场，岗位名已经写在「· 场次名」里，这一行只写地点。"""
from __future__ import annotations

from conftest import approve, inbox, login, make_draft, mk_post

from backend.models import Activity


def _enroll(client, sid, aid, post):
    r = client.post(f"/api/activities/{aid}/shifts/{post['shift_id']}/enroll",
                    headers=login(client, sid), json={"position_id": post["id"]})
    assert r.status_code == 200, r.text


def test_岗位不填地点_报名成功通知不出现空括号(client, db, admin, take_student):
    aid = make_draft(client, admin)
    r = mk_post(client, admin, aid, name="第二场", quota=3, location="")
    assert r.status_code == 200, r.text
    post = r.json()
    approve(client, admin, aid)
    sid = take_student()
    _enroll(client, sid, aid, post)

    title = db.get(Activity, aid).title
    [note] = inbox(db, sid, f"志愿活动报名成功｜{title}")
    assert "（）" not in note.content
    assert "· 第二场" in note.content
    assert "岗位：第二场" not in note.content
    assert "地点：世纪馆" in note.content       # make_draft 的活动地点


def test_岗位填了地点_通知写岗位地点(client, db, admin, take_student):
    aid = make_draft(client, admin)
    r = mk_post(client, admin, aid, name="检票", quota=3, location="东门")
    post = r.json()
    approve(client, admin, aid)
    sid = take_student()
    _enroll(client, sid, aid, post)
    [note] = inbox(db, sid, f"志愿活动报名成功｜{db.get(Activity, aid).title}")
    assert "地点：东门" in note.content and "（）" not in note.content
