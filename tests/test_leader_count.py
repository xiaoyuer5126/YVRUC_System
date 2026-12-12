"""一个组可以要好几位组长，也可以按报名意愿自动设上。

「本组要几位组长」（leader_count）和「按意愿自动设组长」（leader_auto）记在岗位上、
整组共用一份。组长不足要的位数就算空缺：锁定时提醒管理者，开了自动设组长的组
先从组里愿意带队的人里按报名先后补。管理者手动取消过的人不再被自动设上
（leader_unset），手动取消本身也不触发补位——不然他刚撤掉的人下一秒就回来了。
"""
from __future__ import annotations

from backend.models import AuditLog, Enrollment, Position, User
from conftest import ADMIN, editing, inbox, login, mk_post

LEADER_TITLE = "您已成为岗位组长"


def _setup(db, g, *, count: int = 1, auto: bool = False):
    """把这一场的岗位设成「需要组长」，并定下要几位、要不要自动设。"""
    for p in db.query(Position).filter(Position.shift_id == g.id).all():
        p.needs_leader = True
        p.leader_task = "带队进场、清点人数"
        p.leader_count = count
        p.leader_auto = auto
    db.commit()


def _enroll(client, act, g, sid, *, willing: bool = True, pid=None) -> str:
    r = client.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll",
                    headers=login(client, sid),
                    json={"position_id": pid or g.test_position_id,
                          "leader_willing": willing})
    assert r.status_code == 200, r.text
    return r.json()["enrollment_id"]


def _set_leader(client, admin, enr_id, on: bool = True):
    return client.post(f"/api/staff/enrollments/{enr_id}/leader", headers=admin,
                       json={"is_leader": on})


def _quit(client, db, enr_id):
    u = db.get(User, _row(db, enr_id).user_id)
    r = client.delete(f"/api/activities/enrollments/{enr_id}",
                      headers=login(client, u.student_id))
    assert r.status_code == 200, r.text


def _row(db, enr_id) -> Enrollment:
    """接口在另一个会话里改过这条记录，读之前先过期。"""
    db.expire_all()
    return db.get(Enrollment, enr_id)


def _is_leader(db, enr_id) -> bool:
    return _row(db, enr_id).is_leader


def _alerts(db, act):
    return inbox(db, ADMIN, f"志愿活动组长空缺｜{act.title}")


def _auto_notes(db, sid):
    """他收到的「自动设为组长」通知；管理者指定的那条模板不同，不算在内。"""
    return [n for n in inbox(db, sid, LEADER_TITLE)
            if n.template_key == "leader_auto"]


def _lock(client, admin, g):
    r = client.post(f"/api/staff/shifts/{g.id}/lock", headers=admin,
                    json={"locked": True})
    assert r.status_code == 200, r.text


# ======================= 岗位上的设置 =======================

def test_岗位接口能改组长人数与自动设组长(client, admin, db, open_group):
    act, g = open_group(5, needs_leader=True)
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/posts/{g.test_position_id}",
                         headers=admin,
                         json={"needs_leader": True, "leader_task": "带队进场",
                               "leader_count": 3, "leader_auto": True})
        assert r.status_code == 200, r.text
    p = db.get(Position, g.test_position_id)
    db.refresh(p)
    assert (p.leader_count, p.leader_auto) == (3, True)


def test_组长人数超出范围被拦下(client, admin, db, open_group):
    act, g = open_group(5, needs_leader=True)
    url = f"/api/staff/posts/{g.test_position_id}"
    base = {"needs_leader": True, "leader_task": "带队进场"}
    with editing(client, admin, act.id):
        for bad in (0, -1, 21):
            r = client.patch(url, headers=admin, json={**base, "leader_count": bad})
            assert r.status_code == 400, (bad, r.text)
            assert "组长人数" in r.text
        r = client.patch(url, headers=admin, json={**base, "leader_count": "两"})
        assert r.status_code == 400, r.text
    p = db.get(Position, g.test_position_id)
    db.refresh(p)
    assert p.leader_count == 1, "拦下来的值不该落库"


def test_同组岗位共用一份组长设置(client, admin, db, open_group):
    """组长人数是整组一份：改一个岗位，同组另一个跟着改；往组里加岗位时，
    新岗位没点名这两项就沿用这个组现有的那份，不把它抹回默认值。"""
    act, g = open_group(5, needs_leader=True)
    first = db.get(Position, g.test_position_id)
    first.group_name = "东门片区"
    first.leader_task = "带队进场"
    db.commit()
    with editing(client, admin, act.id):
        r = mk_post(client, admin, act.id, name="东门检录", days=9,
                    group_name="东门片区", needs_leader=True,
                    leader_task="带队进场", leader_count=2, leader_auto=True)
        assert r.status_code == 200, r.text
        second_id = r.json()["id"]
        # 第三个岗位不提这两项：沿用组里的 2 位、自动设上
        r = mk_post(client, admin, act.id, name="东门医疗点", days=10,
                    group_name="东门片区", needs_leader=True,
                    leader_task="带队进场")
        assert r.status_code == 200, r.text
        third_id = r.json()["id"]
    db.expire_all()
    for pid in (g.test_position_id, second_id, third_id):
        p = db.get(Position, pid)
        assert (p.leader_count, p.leader_auto) == (2, True), p.name


# ======================= 管理者手动指定 =======================

def test_两位组长可以都指定上_第三位被拦下(client, admin, db, open_group,
                                        take_student):
    act, g = open_group(5, needs_leader=True)
    _setup(db, g, count=2)
    a = _enroll(client, act, g, take_student(), willing=False)
    b = _enroll(client, act, g, take_student(), willing=False)
    c = _enroll(client, act, g, take_student(), willing=False)
    assert _set_leader(client, admin, a).status_code == 200
    assert _set_leader(client, admin, b).status_code == 200
    r = _set_leader(client, admin, c)
    assert r.status_code == 409, r.text
    assert "本组已有 2 位组长，请先取消一位组长的设置" in r.text
    assert [_is_leader(db, x) for x in (a, b, c)] == [True, True, False]


def test_只要一位组长时再指定就是换人(client, admin, db, open_group, take_student):
    act, g = open_group(5, needs_leader=True)
    _setup(db, g, count=1)
    a = _enroll(client, act, g, take_student(), willing=False)
    b = _enroll(client, act, g, take_student(), willing=False)
    assert _set_leader(client, admin, a).status_code == 200
    assert _set_leader(client, admin, b).status_code == 200, "一位组长时照旧换人"
    assert [_is_leader(db, x) for x in (a, b)] == [False, True]


def test_取消一位之后又能再指定一位(client, admin, db, open_group, take_student):
    act, g = open_group(5, needs_leader=True)
    _setup(db, g, count=2)
    a = _enroll(client, act, g, take_student(), willing=False)
    b = _enroll(client, act, g, take_student(), willing=False)
    c = _enroll(client, act, g, take_student(), willing=False)
    for x in (a, b):
        assert _set_leader(client, admin, x).status_code == 200
    assert _set_leader(client, admin, c).status_code == 409
    assert _set_leader(client, admin, b, on=False).status_code == 200
    assert _set_leader(client, admin, c).status_code == 200
    assert [_is_leader(db, x) for x in (a, b, c)] == [True, False, True]
    assert _row(db, c).leader_unset is False, "手动指定要清掉「撤过他」的记号"


# ======================= 空缺按「少于 N 位」判断 =======================

def test_锁定时组长不足就提醒(client, admin, db, open_group, take_student):
    act, g = open_group(5, needs_leader=True)
    _setup(db, g, count=2)
    assert _set_leader(
        client, admin,
        _enroll(client, act, g, take_student(), willing=False)).status_code == 200
    _lock(client, admin, g)
    rows = _alerts(db, act)
    assert len(rows) == 1, rows
    assert "组长人数不足" in rows[0].content
    assert f"「测试岗位（{g.span_text()}）」" in rows[0].content


def test_锁定时组长够数就不提醒(client, admin, db, open_group, take_student):
    act, g = open_group(5, needs_leader=True)
    _setup(db, g, count=2)
    for _ in range(2):
        enr = _enroll(client, act, g, take_student(), willing=False)
        assert _set_leader(client, admin, enr).status_code == 200
    _lock(client, admin, g)
    assert _alerts(db, act) == []


# ======================= 按报名意愿自动设组长 =======================

def test_愿意的人报上名就是组长_满了不再设_不愿意的不设(client, admin, db,
                                                     open_group, take_student):
    act, g = open_group(5, needs_leader=True)
    _setup(db, g, count=2, auto=True)

    first_sid = take_student()
    first = _enroll(client, act, g, first_sid)
    assert _is_leader(db, first) is True
    notes = _auto_notes(db, first_sid)
    assert len(notes) == 1, notes
    assert "您报名时表示愿意担任组长" in notes[0].content
    assert "测试岗位" in notes[0].content and "带队进场" in notes[0].content

    plain_sid = take_student()
    plain = _enroll(client, act, g, plain_sid, willing=False)
    assert _is_leader(db, plain) is False, "没表示愿意的人不自动设"
    assert _auto_notes(db, plain_sid) == []

    second = _enroll(client, act, g, take_student())
    assert _is_leader(db, second) is True, "还差一位，愿意的人接着补上"

    extra_sid = take_student()
    extra = _enroll(client, act, g, extra_sid)
    assert _is_leader(db, extra) is False, "两位满了，之后报名的不再设"
    assert _auto_notes(db, extra_sid) == []

    summaries = [l.summary for l in db.query(AuditLog)
                 .filter(AuditLog.activity_id == act.id,
                         AuditLog.target_type == "enrollment").all()]
    auto = [s for s in summaries if s.startswith("按报名意愿自动设")]
    assert len(auto) == 2, summaries


def test_自动组长退选后按报名先后补位(client, admin, db, open_group, take_student):
    act, g = open_group(5, needs_leader=True)
    _setup(db, g, count=1, auto=True)
    leader = _enroll(client, act, g, take_student())
    assert _is_leader(db, leader) is True
    next_sid, last_sid = take_student(), take_student()
    nxt = _enroll(client, act, g, next_sid)
    last = _enroll(client, act, g, last_sid)
    assert [_is_leader(db, x) for x in (nxt, last)] == [False, False]

    _quit(client, db, leader)
    assert _is_leader(db, nxt) is True, "报名早的那个先补上"
    assert _is_leader(db, last) is False
    assert len(_auto_notes(db, next_sid)) == 1
    assert _auto_notes(db, last_sid) == []


def test_手动取消的人不被补回_手动取消也不补位(client, admin, db, open_group,
                                            take_student):
    act, g = open_group(5, needs_leader=True)
    _setup(db, g, count=2, auto=True)
    first = _enroll(client, act, g, take_student())
    second = _enroll(client, act, g, take_student())
    third = _enroll(client, act, g, take_student())
    assert [_is_leader(db, x) for x in (first, second, third)] == [True, True, False]

    assert _set_leader(client, admin, first, on=False).status_code == 200
    assert _is_leader(db, first) is False
    assert _row(db, first).leader_unset is True
    assert _is_leader(db, third) is False, "手动取消不触发补位"

    _quit(client, db, second)
    assert _is_leader(db, third) is True, "组长退选才补位，补的是没被撤过的人"
    assert _is_leader(db, first) is False, "管理者撤过他，自动补位跳过他"


def test_不开自动设组长时愿意也只是参考(client, admin, db, open_group, take_student):
    act, g = open_group(5, needs_leader=True)
    _setup(db, g, count=2, auto=False)
    sid = take_student()
    enr = _enroll(client, act, g, sid)
    assert _is_leader(db, enr) is False, "没开自动设组长，愿意只是给管理者的参考"
    assert _auto_notes(db, sid) == []
    assert _set_leader(client, admin, enr).status_code == 200
    assert _is_leader(db, enr) is True
