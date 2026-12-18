"""报名闸门：名额、候补、时段冲突提示、并发抢报。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from fastapi.testclient import TestClient

from backend.database import SessionLocal
from backend.main import app
from backend.models import Enrollment, Position, Shift, now, uid
from conftest import set_shift_time
from conftest import mk_shift
from conftest import POSITION_TEXT, editing, inbox, login, mk_post, student_row


def enroll(client, headers, act, g, **body):
    """pick 模式必须带岗位；用例没指定就用场次自带的那个测试岗位。"""
    if "position_id" not in body and not g.needs_assign():
        body["position_id"] = g.test_position_id
    return client.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll",
                       json=body, headers=headers)


def overlapping_shift(db, act, g, *, name="同日第二场", hours_later=1):
    """在同一活动里再加一个与 g 时段重叠的服务场次，带一个测试岗位。"""
    g2 = mk_shift(id=uid("g"), activity_id=act.id, name=name,
                  start_time=g.start_time + timedelta(hours=hours_later),
                  end_time=g.end_time + timedelta(hours=hours_later),
                  mode="pick", sort=1)
    db.add(g2)
    db.flush()
    p = Position(id=uid("p"), shift_id=g2.id, name="岗位", quota=5,
                 **POSITION_TEXT)
    db.add(p)
    db.commit()
    g2.test_position_id = p.id
    return g2


def test_duplicate_enroll_rejected(client, open_group, take_student):
    act, g = open_group(5)
    h = login(client, take_student())
    assert enroll(client, h, act, g).status_code == 200
    assert enroll(client, h, act, g).status_code == 409


def test_时段冲突先提示_确认后照报(client, db, open_group, take_student):
    """两个场次时间重叠：不带确认回 409 和冲突列表，带上 confirm_conflict 就报上。"""
    act1, g1 = open_group(5, day_offset=200, start_in_hours=4)
    act2, g2 = open_group(5, day_offset=200, start_in_hours=6)   # 与 g1 重叠
    sid = take_student()
    h = login(client, sid)

    first = enroll(client, h, act1, g1).json()["enrollment_id"]
    r = enroll(client, h, act2, g2)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "time_conflict" and "冲突" in detail["message"]
    assert [c["enrollment_id"] for c in detail["conflicts"]] == [first]
    assert detail["conflicts"][0]["activity_id"] == act1.id
    assert db.query(Enrollment).filter(Enrollment.shift_id == g2.id).count() == 0

    r = enroll(client, h, act2, g2, confirm_conflict=True)
    assert r.status_code == 200 and r.json()["status"] == "enrolled", r.text


def test_确认冲突也绕不过名额(client, open_group, take_student):
    """确认的只是时段：名额照样按锁里数到的判，满了进候补、候补满了拒。"""
    act1, g1 = open_group(5, day_offset=201, start_in_hours=4)
    act2, g2 = open_group(1, day_offset=201, start_in_hours=5, waitlist_quota=0)
    assert enroll(client, login(client, take_student()), act2, g2).status_code == 200
    h = login(client, take_student())
    assert enroll(client, h, act1, g1).status_code == 200
    r = enroll(client, h, act2, g2, confirm_conflict=True)
    assert r.status_code == 409 and "候补名额已满" in r.json()["detail"], r.text


def test_本活动两场重叠硬拦_确认也不放行(client, db, open_group, take_student):
    """同一活动里两个服务场次压在一起：直接拦住。同一时间只能站一个岗位，
    两个都报上必然空一个。"""
    act, g1 = open_group(5, day_offset=202, start_in_hours=4)
    g2 = overlapping_shift(db, act, g1)
    h = login(client, take_student())
    first = enroll(client, h, act, g1).json()["enrollment_id"]

    r = enroll(client, h, act, g2)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "same_activity_clash"
    assert g1.name in detail["message"]
    assert "同一时间只能报一个岗位" in detail["message"]
    assert [c["enrollment_id"] for c in detail["conflicts"]] == [first]

    r = enroll(client, h, act, g2, confirm_conflict=True)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "same_activity_clash"
    assert db.query(Enrollment).filter(Enrollment.shift_id == g2.id).count() == 0


def test_本活动的培训彩排撞上仍可确认(client, db, open_group, take_student):
    """硬拦只管两个服务场次。培训/彩排附属于服务场次，跟别的服务场次压上是
    排期的事，照旧提示一句、由人决定。"""
    act, g1 = open_group(5, day_offset=204, start_in_hours=4)
    # 彩排挂在 g1 上（报 g1 连带报上），时段压在本活动第二场上
    g2 = overlapping_shift(db, act, g1, name="第二场", hours_later=30)
    db.add(mk_shift(id=uid("g"), activity_id=act.id, name="赛前彩排",
                    kind="rehearsal",
                    start_time=g2.start_time + timedelta(minutes=30),
                    end_time=g2.end_time, sort=2))
    db.commit()
    h = login(client, take_student())
    assert enroll(client, h, act, g1).status_code == 200

    r = enroll(client, h, act, g2)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "time_conflict"
    assert "赛前彩排" in r.json()["detail"]["message"]
    assert enroll(client, h, act, g2, confirm_conflict=True).status_code == 200


def test_候补自动转正不看时段冲突(client, db, open_group, take_student):
    """候补转正没人可问：排队期间本人确认报了同一时段的别的活动，名额空出来
    照样转正，冲突由他自己处理。"""
    act1, g1 = open_group(1, day_offset=203, start_in_hours=4)
    act2, g2 = open_group(5, day_offset=203, start_in_hours=5)
    h1 = login(client, take_student())
    h2 = login(client, take_student())
    held = enroll(client, h1, act1, g1).json()["enrollment_id"]
    wl_id = enroll(client, h2, act1, g1).json()["enrollment_id"]
    assert enroll(client, h2, act2, g2).status_code == 409
    assert enroll(client, h2, act2, g2, confirm_conflict=True).status_code == 200

    assert client.delete(f"/api/activities/enrollments/{held}",
                         headers=h1).json()["effect"] == "released"
    db.expunge_all()
    assert db.get(Enrollment, wl_id).status == "pending_confirm"


def test_详情页冲突提示只列别的活动且一条报名只一行(client, db, open_group,
                                              take_student):
    """「您有时间冲突的活动」只列别的活动：本活动里时段重叠的报名在报名时就拦住，
    本人报上的岗位表格里已标「已报名」，再列一遍像是报错了。同一条报名只出一行：
    别的活动里的一段报名压上本活动好几场时，也只是那一段，不按场次数重复列。
    """
    # 本活动两场压在一起，本人在其中一场：不提示
    act, g1 = open_group(5, day_offset=340, start_in_hours=4)
    h = login(client, take_student())
    assert enroll(client, h, act, g1).status_code == 200
    db.add(mk_shift(id=uid("g"), activity_id=act.id, name="同日第二场",
                 start_time=g1.start_time + timedelta(hours=1),
                 end_time=g1.end_time + timedelta(hours=1),
                 mode="pick", sort=1))
    db.commit()
    conf = client.get(f"/api/activities/{act.id}", headers=h).json()["my_time_conflicts"]
    assert conf == []

    # 别的活动的一段报名，跟本活动这两场都压上：只列这一条
    other, g2 = open_group(5, day_offset=340, start_in_hours=5)
    h2 = login(client, take_student())
    assert enroll(client, h2, other, g2).status_code == 200
    conf = client.get(f"/api/activities/{act.id}",
                      headers=h2).json()["my_time_conflicts"]
    assert [c["activity_id"] for c in conf] == [other.id]

    # 同一个人在本活动和别的活动都有报名：只列别的活动那一条
    assert enroll(client, h, other, g2).status_code == 409
    assert enroll(client, h, other, g2, confirm_conflict=True).status_code == 200
    conf = client.get(f"/api/activities/{act.id}", headers=h).json()["my_time_conflicts"]
    assert [c["activity_id"] for c in conf] == [other.id]


def test_waitlisted_group_also_locks_the_slot(client, open_group, take_student):
    """排了队就等于预留了这段时间，同时段的别的活动报不了。"""
    act1, g1 = open_group(1, day_offset=210)
    act2, g2 = open_group(5, day_offset=210)
    holder, queued = take_student(), take_student()

    enroll(client, login(client, holder), act1, g1)              # 占满 g1
    h = login(client, queued)
    assert enroll(client, h, act1, g1).json()["status"] == "waitlisted"
    assert enroll(client, h, act2, g2).status_code == 409


def test_normal_cancel_promotes_waitlist_head(client, db, open_group,
                                              take_student):
    act, g = open_group(1)
    h1 = login(client, take_student())
    h2 = login(client, take_student())

    enr_id = enroll(client, h1, act, g).json()["enrollment_id"]
    wl_id = enroll(client, h2, act, g).json()["enrollment_id"]

    assert client.delete(f"/api/activities/enrollments/{enr_id}",
                         headers=h1).json()["effect"] == "released"
    db.expunge_all()
    assert db.get(Enrollment, wl_id).status == "pending_confirm"
    assert client.post(f"/api/activities/enrollments/{wl_id}/confirm-promotion",
                       headers=h2).status_code == 200


def test_确认转正后发候补转正成功_不发岗位分配(client, db, open_group, take_student):
    """确认转正发「候补转正成功」，正文像报名成功；不再发「岗位分配通知」——
    岗位候补时就定了，那个标题让人以为是负责人排的（2026-12-18 负责人定）。"""
    act, g = open_group(1)
    h1 = login(client, take_student())
    sid2 = take_student()
    h2 = login(client, sid2)
    enr_id = enroll(client, h1, act, g).json()["enrollment_id"]
    wl_id = enroll(client, h2, act, g).json()["enrollment_id"]
    client.delete(f"/api/activities/enrollments/{enr_id}", headers=h1)
    assert client.post(f"/api/activities/enrollments/{wl_id}/confirm-promotion",
                       headers=h2).status_code == 200

    assert inbox(db, sid2, "岗位分配通知") == []
    [note] = inbox(db, sid2, "候补转正成功")
    assert note.template_key == "waitlist_confirmed"
    assert note.title == f"候补转正成功｜{act.title}"
    assert f"您已确认候补转正，成功报名「{act.title}」" in note.content
    assert "时间：" in note.content and "名单确认后退出将被记录" in note.content
    assert "{" not in note.content


def test_候补也按本人勾的调剂意愿(client, db, open_group, take_student):
    """候补不再强制接受调剂：那个勾选框是本人的意愿（默认接受），不接受也存得下——
    排班时它只用来提示与留痕，不拦分配（见 assign.apply_plan）。"""
    act, g = open_group(1)
    assert enroll(client, login(client, take_student()), act, g).status_code == 200

    sid = take_student()
    r = enroll(client, login(client, sid), act, g, allow_reassign=False)
    assert r.status_code == 200 and r.json()["status"] == "waitlisted", r.text
    db.expire_all()
    enr = (db.query(Enrollment)
           .filter(Enrollment.shift_id == g.id,
                   Enrollment.user_id == student_row(db, sid).id).one())
    assert enr.allow_reassign is False

    # 不传就是默认接受
    sid2 = take_student()
    assert enroll(client, login(client, sid2), act, g).status_code == 200
    db.expire_all()
    enr2 = (db.query(Enrollment)
            .filter(Enrollment.shift_id == g.id,
                    Enrollment.user_id == student_row(db, sid2).id).one())
    assert enr2.allow_reassign is True


def test_concurrent_enroll_does_not_oversell(open_group, take_student):
    """20 人同时抢 5 个名额：确认的必须正好 5 个，其余的都是明确的「满了」。

    输家只看状态码的话，500 或锁等超时的 503 也会被当成「没抢到」混过去。
    """
    act, g = open_group(5, waitlist_quota=0)
    pid = g.test_position_id
    students = [take_student() for _ in range(20)]

    def grab(sid):
        with TestClient(app) as c:
            r = c.post(f"/api/activities/{act.id}/shifts/{g.id}/enroll",
                       json={"position_id": pid}, headers=login(c, sid))
            return r.status_code, r.json()

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(grab, students))

    won = [body for code, body in results if code == 200]
    lost = [(code, body) for code, body in results if code != 200]
    assert [b["status"] for b in won] == ["enrolled"] * 5
    assert len(lost) == 15
    for code, body in lost:
        assert code == 409 and "名额已满" in body["detail"], (code, body)
    check = SessionLocal()
    try:
        assert check.query(Enrollment).filter(
            Enrollment.shift_id == g.id,
            Enrollment.status == "enrolled").count() == 5
    finally:
        check.close()


def test_allow_reassign_recorded(client, open_group, take_student):
    """报名时的调剂意愿要能回读，也要能改。"""
    act, g = open_group(5)
    h = login(client, take_student())
    enr_id = enroll(client, h, act, g,
                    allow_reassign=False).json()["enrollment_id"]

    mine = client.get("/api/me/enrollments", headers=h).json()
    row = next(r for r in mine if r["id"] == enr_id)
    assert row["allow_reassign"] is False

    client.patch(f"/api/activities/enrollments/{enr_id}/reassign-pref",
                 json={"allow_reassign": True}, headers=h)
    group = client.get(f"/api/activities/{act.id}", headers=h).json()["shifts"][0]
    assert group["my_enrollment"]["allow_reassign"] is True


def test_quota_zero_is_rejected(client, admin, open_group):
    """0 人的岗位没有意义，也不能被当成「不限人数」。"""
    act, _g = open_group(5)
    with editing(client, admin, act.id):
        r = mk_post(client, admin, act.id, name="零名额", quota=0, days=402)
        assert r.status_code == 422
        assert [e["loc"][-1] for e in r.json()["detail"]] == ["quota"]
        # 对照：同一个请求只把名额改成 1 就能建，拦下的确实是 0 这个数
        r = mk_post(client, admin, act.id, name="一个名额", quota=1, days=402)
        assert r.status_code == 200, r.text


def test_assign_shift_requires_capacity(client, admin, open_group):
    """截止后统一分配的场次，名额只能记在场次上，必须填。"""
    act, _g = open_group(5)
    with editing(client, admin, act.id):
        r = client.post(f"/api/staff/activities/{act.id}/shifts", headers=admin,
                        json={"name": "待分配场次", "mode": "assign", "capacity": 0,
                              "periods": [{"start_time": (now() + timedelta(days=401)).isoformat(),
                              "end_time": (now() + timedelta(days=401, hours=2)).isoformat()}]})
        assert r.status_code == 400 and "人数上限" in r.json()["detail"]


def test_候补名次按岗位算(client, db, open_group, take_student):
    """排在自己岗位第一位的人，不该因为别的岗位排了人就被说成第三位。"""
    act, g = open_group(1)
    p1_id = g.test_position_id
    # 第二个岗位自带时段（一岗一场），时间排在第一个岗位之后
    g2 = mk_shift(id=uid("g"), activity_id=act.id, name="第二岗位",
                  start_time=g.end_time + timedelta(hours=1),
                  end_time=g.end_time + timedelta(hours=4),
                  mode="pick", sort=1)
    db.add(g2)
    db.flush()
    p2 = Position(id=uid("p"), shift_id=g2.id, name="第二岗位",
                  quota=1, waitlist_quota=3, sort=0, **POSITION_TEXT)
    db.add(p2)
    db.commit()
    p2_id, g2_id = p2.id, g2.id

    def go(shift_id, position_id):
        t = login(client, take_student())
        r = client.post(f"/api/activities/{act.id}/shifts/{shift_id}/enroll",
                        headers=t, json={"position_id": position_id})
        assert r.status_code == 200, r.text
        return r.json()

    assert go(g.id, p1_id)["status"] == "enrolled"      # 占满 p1
    assert go(g2_id, p2_id)["status"] == "enrolled"     # 占满 p2
    go(g.id, p1_id); go(g.id, p1_id)                    # p1 排两个候补

    third = go(g2_id, p2_id)                            # p2 的第一个候补
    assert third["status"] == "waitlisted"
    assert third["waitlist_position"] == 1


def test_连点两下退选只退一次(client, admin, db, open_group, take_student):
    """连点两下退选：两个请求都在锁外读到「已报名」，第二个拿到锁时手里的
    记录已经旧了。锁里不重读的话，它会照着旧状态再退一遍——多记一条退选
    流水、再跑一轮递补，两下都回「退选成功」。

    两个请求真的并发打过去，而不是手工造一个旧会话去调路由函数：锁外那段
    只有一次查库，锁里要落库、递补、发通知，第二下几乎总是在第一下持锁期间
    读完旧状态、排到锁后面，正好落进这个窗口。
    """
    import threading

    act, g = open_group(1)
    h = login(client, take_student())
    enr_id = enroll(client, h, act, g).json()["enrollment_id"]
    queued = enroll(client, login(client, take_student()), act, g).json()
    assert queued["status"] == "waitlisted"

    both_ready = threading.Barrier(2)

    def cancel(_):
        with TestClient(app) as c:
            both_ready.wait()
            return c.delete(f"/api/activities/enrollments/{enr_id}",
                            headers=h).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted(pool.map(cancel, range(2)))

    assert codes == [200, 400]
    roster = client.get(f"/api/staff/shifts/{g.id}/roster", headers=admin).json()
    assert [c["action"] for c in roster["roster_changes"]].count("cancel") == 1
    db.expire_all()
    assert db.get(Enrollment, queued["enrollment_id"]).status == "pending_confirm"


def test_时间灵活场次照常提示冲突(client, db, open_group, take_student):
    """时间灵活管的是签到（可以签好几轮），时段冲突照常提示。"""
    sid = take_student()
    headers = login(client, sid)
    act1, g1 = open_group(2, waitlist_quota=0)
    act2, g2 = open_group(2, waitlist_quota=0)
    g1.flexible_time = True
    set_shift_time(db, g2, start=g1.start_time, end=g1.end_time)
    db.commit()

    assert enroll(client, headers, act1, g1).status_code == 200
    r = enroll(client, headers, act2, g2)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "time_conflict"
    assert enroll(client, headers, act2, g2, confirm_conflict=True).status_code == 200



def test_我的报名回候补位次(client, open_group, take_student):
    """「我的报名」里候补的人要知道排第几：接口给候补算出候补位次，
    已报名的人没有名次（给 0）。"""
    act, g = open_group(1)
    holder = login(client, take_student())
    assert enroll(client, holder, act, g).status_code == 200
    assert enroll(client, login(client, take_student()), act, g).json()[
        "status"] == "waitlisted"

    h = login(client, take_student())
    assert enroll(client, h, act, g).json()["status"] == "waitlisted"
    row = next(r for r in client.get("/api/me/enrollments", headers=h).json()
               if r["status"] == "waitlisted")
    assert row["waitlist_position"] == 2

    enrolled = client.get("/api/me/enrollments", headers=holder).json()
    assert enrolled[0]["waitlist_position"] == 0
