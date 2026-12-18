"""志愿服装：一场活动两个码（领取/归还），台账一人一条。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from backend.models import (Activity, ActivityManager, Enrollment, Position,
                            Shift, User, now, uid)
from conftest import mk_shift
from conftest import ADMIN, POSITION_TEXT, login, student_row


@pytest.fixture
def attire_activity(db, take_student):
    """一个活动：服装统一发放的岗位一个、自备的一个，各报一人。"""
    admin = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"服装测试 {uid('t')}",
                   intro="x", location="世纪馆", organizer="校青协",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   status="published", reg_start=now() - timedelta(days=1),
                   reg_end=now() + timedelta(days=2), created_by=admin.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin.id, added_by=admin.id))
    g = mk_shift(id=uid("g"), activity_id=act.id, name="当日",
              start_time=now() + timedelta(days=3),
              end_time=now() + timedelta(days=3, hours=4), mode="pick", sort=0)
    db.add(g)
    db.flush()
    need = Position(id=uid("p"), shift_id=g.id, name="引导", quota=5,
                    attire="issued", attire_note="北门物资桌领取", sort=0, **POSITION_TEXT)
    plain = Position(id=uid("p"), shift_id=g.id, name="内勤", quota=5,
                     attire="own", attire_note="白色上衣", sort=1, **POSITION_TEXT)
    db.add_all([need, plain])
    db.flush()

    a = student_row(db, take_student())
    b = student_row(db, take_student())
    for u, pos in ((a, need), (b, plain)):
        db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                          user_id=u.id, position_id=pos.id, status="enrolled",
                          joined_at=now()))
    db.commit()
    return act, a, b


def _tokens(client, admin, act):
    r = client.post(f"/api/staff/activities/{act.id}/attire-tasks", headers=admin,
                    json={})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["take"]["token"], d["return"]["token"]


def test_一场活动两个码且幂等(client, admin, attire_activity):
    act, _a, _b = attire_activity
    take1, ret1 = _tokens(client, admin, act)
    take2, ret2 = _tokens(client, admin, act)
    assert take1 != ret1              # 领取与归还是两个不同的码
    assert (take1, ret1) == (take2, ret2)   # 再点一次不会换码


def _ledger_row(client, admin, act, student_id):
    d = client.get(f"/api/staff/activities/{act.id}/attire", headers=admin).json()
    return next(x for x in d["items"] if x["student_id"] == student_id)


def test_扫码领取与归还(client, admin, attire_activity):
    act, a, _b = attire_activity
    take, ret = _tokens(client, admin, act)
    h = login(client, a.student_id)

    info = client.get(f"/api/attire/task/{take}", headers=h).json()
    assert info["action"] == "take" and info["need_attire"] is True

    assert client.post(f"/api/attire/scan/{take}", headers=h).status_code == 200
    row = _ledger_row(client, admin, act, a.student_id)
    assert row["taken"] is True and row["taken_at"] and row["returned_at"] is None

    # 重复领取被拦
    r = client.post(f"/api/attire/scan/{take}", headers=h)
    assert r.status_code == 409 and "已经领过" in r.json()["detail"]

    assert client.post(f"/api/attire/scan/{ret}", headers=h, json={}).status_code == 200
    row = _ledger_row(client, admin, act, a.student_id)
    assert row["returned"] is True and row["returned_at"]


def test_没领过不能归还(client, admin, attire_activity):
    act, a, _b = attire_activity
    _take, ret = _tokens(client, admin, act)
    h = login(client, a.student_id)
    r = client.post(f"/api/attire/scan/{ret}", headers=h, json={})
    assert r.status_code == 409 and "未查询到您的领取记录" in r.json()["detail"]


def test_岗位服装自备的人扫不了(client, admin, attire_activity):
    act, _a, b = attire_activity
    take, _ret = _tokens(client, admin, act)
    h = login(client, b.student_id)
    assert client.get(f"/api/attire/task/{take}",
                      headers=h).json()["need_attire"] is False
    r = client.post(f"/api/attire/scan/{take}", headers=h, json={})
    assert r.status_code == 403 and "不由平台统一发放" in r.json()["detail"]


def test_台账与手动登记(client, admin, db, attire_activity):
    act, a, _b = attire_activity
    _tokens(client, admin, act)
    url = f"/api/staff/activities/{act.id}/attire"

    d = client.get(url, headers=admin).json()
    assert d["expected"] == 1 and d["taken"] == 0     # 只有统一发放的岗位算应领
    assert [x["name"] for x in d["items"]] == [a.name]

    r = client.post(f"{url}/batch", headers=admin,
                    json={"action": "take", "student_ids": [a.student_id]})
    assert r.status_code == 200 and r.json()["done"] == 1
    d = client.get(url, headers=admin).json()
    assert d["taken"] == 1 and d["outstanding"] == 1
    assert d["items"][0]["taken"] is True

    # 未归还可以一键提醒；领了的人就不该再被催领取
    assert client.post(f"{url}/remind", headers=admin,
                       json={"action": "return"}).json()["count"] == 1
    assert client.post(f"{url}/remind", headers=admin,
                       json={"action": "take"}).status_code == 400

    client.post(f"{url}/batch", headers=admin,
                json={"action": "return", "student_ids": [a.student_id]})
    d = client.get(url, headers=admin).json()
    assert d["returned"] == 1 and d["outstanding"] == 0
    assert client.post(f"{url}/remind", headers=admin,
                       json={"action": "return"}).status_code == 400   # 没人可催了


def test_催领取服装与签收(client, admin, db, attire_activity):
    """活动当天没穿统一服装，现场认不出是志愿者，所以也要能催领取。"""
    from backend.models import Notification

    act, a, _b = attire_activity
    _tokens(client, admin, act)
    url = f"/api/staff/activities/{act.id}/attire"

    assert client.get(url, headers=admin).json()["not_taken"] == 1

    r = client.post(f"{url}/remind", headers=admin,
                    json={"action": "take", "need_ack": True,
                          "note": "还到学生活动中心 102"})
    assert r.status_code == 200 and r.json()["count"] == 1
    batch = r.json()["batch_id"]
    assert batch

    n = (db.query(Notification)
         .filter(Notification.user_id == a.id,
                 Notification.title.like("请领取志愿服装%")).one())
    assert n.need_ack and n.batch_id == batch
    # 发送时填的备注跟着提醒一起发出去
    assert n.content.endswith("备注：还到学生活动中心 102")

    # 领了之后就不在催领取的名单里了
    client.post(f"{url}/batch", headers=admin,
                json={"action": "take", "student_ids": [a.student_id]})
    assert client.get(url, headers=admin).json()["not_taken"] == 0


def test_领过又还了的人不再被催领取(client, admin, db, attire_activity):
    """归还只说明这一轮结束了，这个人已经领过，再催他领只会让他跑两趟。"""
    act, a, _b = attire_activity
    _tokens(client, admin, act)
    url = f"/api/staff/activities/{act.id}/attire"
    client.post(f"{url}/batch", headers=admin,
                json={"action": "take", "student_ids": [a.student_id]})
    client.post(f"{url}/batch", headers=admin,
                json={"action": "return", "student_ids": [a.student_id]})
    assert client.get(url, headers=admin).json()["returned"] == 1
    r = client.post(f"{url}/remind", headers=admin, json={"action": "take"})
    assert r.status_code == 400 and "已经领了" in r.json()["detail"]


def test_台账卡片口径_应领等于已领加未领_退出的人仍算未归还(
        client, admin, db, attire_activity, take_student):
    """2026-12-12 四六级考务：应领 109、已领 109、未归还 109，筛「未领取」却有 1 人。

    原因是「已领」把领了衣服又退出的人也算进去了。现在「已领」「未领」只算应领的人，
    「已归还」「未归还」算所有领过衣服的人，未归还里单独数出已退出的。
    """
    act, a, b = attire_activity
    need = db.query(Position).filter(Position.name == "引导",
                                     Position.attire == "issued").join(
        Shift, Position.shift_id == Shift.id).filter(
        Shift.activity_id == act.id).one()
    plain = db.query(Position).filter(Position.shift_id == need.shift_id,
                                      Position.attire == "own").one()
    # 再报三人到统一发放的岗位：c 领了后退出，d 领了后被调到自备岗位，e 还没领
    c, d, e = (student_row(db, take_student()) for _ in range(3))
    enr = {}
    for u in (c, d, e):
        enr[u.id] = Enrollment(id=uid("enr"), activity_id=act.id,
                               shift_id=need.shift_id, user_id=u.id,
                               position_id=need.id, status="enrolled",
                               joined_at=now())
        db.add(enr[u.id])
    db.commit()
    _tokens(client, admin, act)
    url = f"/api/staff/activities/{act.id}/attire"

    d0 = client.get(url, headers=admin).json()
    assert (d0["expected"], d0["received"], d0["not_taken"],
            d0["returned"], d0["outstanding"], d0["outstanding_withdrawn"]) \
        == (4, 0, 4, 0, 0, 0)

    r = client.post(f"{url}/batch", headers=admin,
                    json={"action": "take",
                          "student_ids": [a.student_id, c.student_id, d.student_id]})
    assert r.json()["done"] == 3
    client.post(f"{url}/batch", headers=admin,
                json={"action": "return", "student_ids": [a.student_id]})

    enr[c.id].status = "cancelled"          # c 退出了活动，衣服还在手上
    enr[d.id].position_id = plain.id        # d 的岗位改成自备，衣服也还在手上
    db.commit()

    got = client.get(url, headers=admin).json()
    # 应领只剩 a、e；a 领过（已还）、e 没领
    assert got["expected"] == 2
    assert got["received"] == 1 and got["not_taken"] == 1
    assert got["expected"] == got["received"] + got["not_taken"]
    # 未归还算 c、d 两人，其中已退出的只有 c
    assert got["returned"] == 1 and got["outstanding"] == 2
    assert got["outstanding_withdrawn"] == 1

    rows = {x["student_id"]: x for x in got["items"]}
    assert rows[c.student_id]["withdrawn"] is True
    assert rows[c.student_id]["position"] == ""
    assert rows[d.student_id]["withdrawn"] is False
    assert rows[d.student_id]["position"] == "内勤"
    assert rows[e.student_id]["withdrawn"] is False
    assert b.student_id not in rows             # 自备岗位、没领过的人不进台账


def test_非本活动管理者看不到台账(client, initiator, attire_activity):
    act, _a, _b = attire_activity
    assert client.get(f"/api/staff/activities/{act.id}/attire",
                      headers=initiator).status_code == 403


def test_统一发放或自备都必须写服装备注(client, admin, db, open_group):
    """志愿者报名时看到的就是这行备注：去哪领、穿什么。没有它勾选等于没说。"""
    from conftest import editing

    act, g = open_group(2)
    pos_id = g.test_position_id
    with editing(client, admin, act.id):
        r = client.patch(f"/api/staff/posts/{pos_id}", headers=admin,
                         json={"attire": "issued"})
        assert r.status_code == 400 and "服装备注" in r.json()["detail"]
        r = client.patch(f"/api/staff/posts/{pos_id}", headers=admin,
                         json={"attire": "own", "attire_note": "白色上衣"})
        assert r.status_code == 200, r.text
    d = client.get(f"/api/activities/{act.id}", headers=admin).json()
    pos = next(p for s in d["shifts"] for p in s["positions"] if p["id"] == pos_id)
    assert pos["attire_text"] == "志愿者自备，白色上衣"
    # 自备的不进领取台账；改成统一发放后才出现在「应领」里
    assert not d["attire_issued"]


# ======================= 提醒的范围：场次 + 校区 =======================
#
# 现场往往是「东门那几个人还没还」或者「通州校区那批」，整场群发等于给已经
# 还了的人白推一条。

@pytest.fixture
def two_campus(db, attire_activity, take_student):
    """在那个活动里再加两个人：一个别的场次、一个别的校区。"""
    act, a, _b = attire_activity
    g = db.query(Shift).filter(Shift.activity_id == act.id).one()
    g2 = mk_shift(id=uid("g"), activity_id=act.id, name="次日",
               start_time=now() + timedelta(days=4),
               end_time=now() + timedelta(days=4, hours=4), mode="pick", sort=1)
    db.add(g2)
    db.flush()
    pos = Position(id=uid("p"), shift_id=g2.id, name="引导", quota=5,
                   attire="issued", attire_note="北门物资桌", sort=0, **POSITION_TEXT)
    db.add(pos)
    db.flush()
    a.campus = "中关村校区"
    other_shift = student_row(db, take_student())
    other_campus = student_row(db, take_student())
    other_campus.campus = "通州校区"
    g_need = (db.query(Position)
              .filter(Position.shift_id == g.id, Position.attire == "issued").one())
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g2.id,
                      user_id=other_shift.id, position_id=pos.id,
                      status="enrolled", joined_at=now()))
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                      user_id=other_campus.id, position_id=g_need.id,
                      status="enrolled", joined_at=now()))
    db.commit()
    return act, g, g2, a, other_shift, other_campus


def _add_issued(db, take_student, shift, *, campus="中关村校区"):
    """往某个场次的统一发放岗位上再报一个人。"""
    pos = (db.query(Position)
           .filter(Position.shift_id == shift.id, Position.attire == "issued").one())
    u = student_row(db, take_student())
    u.campus = campus
    db.add(Enrollment(id=uid("enr"), activity_id=shift.activity_id,
                      shift_id=shift.id, user_id=u.id, position_id=pos.id,
                      status="enrolled", joined_at=now()))
    db.commit()
    return u


def test_催取可以只发某个场次(client, admin, db, two_campus):
    act, g, g2, a, other_shift, other_campus = two_campus
    _tokens(client, admin, act)
    url = f"/api/staff/activities/{act.id}/attire"

    r = client.post(f"{url}/remind", headers=admin,
                    json={"action": "take", "shift_ids": [g.id]})
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 2                    # g 场次的两个人
    assert "当日" in r.json()["scope"]

    # 另一场次的那个人没被惊动
    from backend.models import Notification
    assert not (db.query(Notification)
                .filter(Notification.user_id == other_shift.id,
                        Notification.title.like("请领取志愿服装%")).first())


def test_催取可以只发某个校区(client, admin, db, two_campus):
    act, g, g2, a, other_shift, other_campus = two_campus
    _tokens(client, admin, act)
    url = f"/api/staff/activities/{act.id}/attire"

    r = client.post(f"{url}/remind", headers=admin,
                    json={"action": "take", "campuses": ["通州校区"]})
    assert r.status_code == 200 and r.json()["count"] == 1
    assert "通州校区" in r.json()["scope"]

    from backend.models import Notification
    assert (db.query(Notification)
            .filter(Notification.user_id == other_campus.id,
                    Notification.title.like("请领取志愿服装%")).first())
    assert not (db.query(Notification)
                .filter(Notification.user_id == a.id,
                        Notification.title.like("请领取志愿服装%")).first())


def test_范围里没人时说清楚是哪个范围(client, admin, two_campus):
    """「没人可提醒」和「这个范围里没人」是两回事：不说清范围，人会以为
    全活动都催过了。"""
    act, g, g2, a, other_shift, other_campus = two_campus
    _tokens(client, admin, act)
    url = f"/api/staff/activities/{act.id}/attire"

    r = client.post(f"{url}/remind", headers=admin,
                    json={"action": "take", "campuses": ["苏州校区"]})
    assert r.status_code == 400 and "苏州校区" in r.json()["detail"]


def test_催归还同样认范围和动作(client, admin, db, two_campus):
    """还了的不能再催；没劝过的不能催还。两件事都按范围算。"""
    act, g, g2, a, other_shift, other_campus = two_campus
    _tokens(client, admin, act)
    url = f"/api/staff/activities/{act.id}/attire"

    client.post(f"{url}/batch", headers=admin,
                json={"action": "take", "student_ids": [a.student_id]})
    r = client.post(f"{url}/remind", headers=admin,
                    json={"action": "return", "campuses": ["中关村校区"]})
    assert r.status_code == 200 and r.json()["count"] == 1

    client.post(f"{url}/batch", headers=admin,
                json={"action": "return", "student_ids": [a.student_id]})
    r = client.post(f"{url}/remind", headers=admin,
                    json={"action": "return", "campuses": ["中关村校区"]})
    assert r.status_code == 400 and "没有未归还" in r.json()["detail"]


def test_勾多个场次是或不是且(client, admin, db, two_campus, take_student):
    """勾了「当日」和「次日」= 这两场的人都要，不是要求两场都报了名。"""
    act, g, g2, a, other_shift, other_campus = two_campus
    # 再加一场没勾的，才看得出筛选真的生效了，而不是整场全发
    g3 = mk_shift(id=uid("g"), activity_id=act.id, name="第三日",
               start_time=now() + timedelta(days=5),
               end_time=now() + timedelta(days=5, hours=4), mode="pick", sort=2)
    db.add(g3)
    db.flush()
    db.add(Position(id=uid("p"), shift_id=g3.id, name="引导", quota=5,
                    attire="issued", attire_note="北门物资桌", sort=0, **POSITION_TEXT))
    db.commit()
    _add_issued(db, take_student, g3)
    _tokens(client, admin, act)
    url = f"/api/staff/activities/{act.id}/attire"

    r = client.post(f"{url}/remind", headers=admin,
                    json={"action": "take", "shift_ids": [g.id, g2.id]})
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 3               # 两场的人都在，第三日的不在
    assert "当日" in r.json()["scope"] and "次日" in r.json()["scope"]
    assert "第三日" not in r.json()["scope"]


def test_场次和校区是叠加的(client, admin, db, two_campus, take_student):
    """同时勾了场次和校区：两个条件都要满足（落在选中的场次里，且校区也在选中）。"""
    act, g, g2, a, other_shift, other_campus = two_campus
    # 次日场也放一个通州的：只按校区是 2 人，只按场次也是 2 人，叠加才是 1 人
    _add_issued(db, take_student, g2, campus="通州校区")
    _tokens(client, admin, act)
    url = f"/api/staff/activities/{act.id}/attire"

    r = client.post(f"{url}/remind", headers=admin,
                    json={"action": "take", "shift_ids": [g.id],
                          "campuses": ["通州校区"]})
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 1               # 只有通州校区那一个


# ======================= 替同学登记 =======================

@pytest.fixture
def proxy_activity(db, take_student):
    """代登记用的活动：东门组两个统一发放的岗位（组长在「引导」上）、一个不分组的
    统一发放岗位、一个自备岗位。返回 (活动, 场次, 各人)。"""
    from backend.models import AttireTask

    admin = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"代登测试 {uid('t')}",
                   intro="x", location="世纪馆", organizer="校青协",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   status="published", reg_start=now() - timedelta(days=1),
                   reg_end=now() + timedelta(days=2), created_by=admin.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin.id, added_by=admin.id))
    g = mk_shift(id=uid("g"), activity_id=act.id, name="当日",
                 start_time=now() + timedelta(days=3),
                 end_time=now() + timedelta(days=3, hours=4), mode="pick", sort=0)
    db.add(g)
    db.flush()

    def pos(name, attire, group="", sort=0):
        p = Position(id=uid("p"), shift_id=g.id, name=name, quota=9, attire=attire,
                     attire_note="北门物资桌", group_name=group, sort=sort,
                     **POSITION_TEXT)
        db.add(p)
        return p

    guide = pos("引导", "issued", "东门", 0)
    check = pos("检录", "issued", "东门", 1)
    medic = pos("医疗", "issued", "", 2)
    inner = pos("内勤", "own", "", 3)
    db.flush()
    people = {}
    for key, p, leader in (("leader", guide, True), ("mate", guide, False),
                           ("member", check, False), ("other", medic, False),
                           ("own", inner, False)):
        u = student_row(db, take_student())
        db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                          user_id=u.id, position_id=p.id, status="enrolled",
                          is_leader=leader, joined_at=now()))
        people[key] = u
    for action in ("take", "return"):
        db.add(AttireTask(id=uid("atk"), activity_id=act.id, action=action,
                          token=f"{action[0].upper()}{uid('')[-5:].upper()}",
                          created_by=admin.id))
    db.commit()
    tokens = {t.action: t.token for t in
              db.query(AttireTask).filter(AttireTask.activity_id == act.id).all()}
    return act, tokens, people


def _options(client, h, token):
    r = client.get(f"/api/attire/task/{token}", headers=h)
    assert r.status_code == 200, r.text
    return {o["user_id"]: o for o in r.json()["proxy_options"]}


def _proxy(client, h, token, users):
    return client.post(f"/api/attire/scan/{token}/proxy", headers=h,
                       json={"user_ids": [u.id for u in users]})


def test_代登候选只列需要领服装的人且组长的组员带标记(client, proxy_activity):
    act, tokens, p = proxy_activity
    opts = _options(client, login(client, p["leader"].student_id), tokens["take"])
    # 自备岗位的人、自己都不在里面
    assert set(opts) == {p["mate"].id, p["member"].id, p["other"].id}
    # 同组（组名相同、岗位不同也算）的排在「我的组员」
    assert opts[p["mate"].id]["mine"] and opts[p["member"].id]["mine"]
    assert not opts[p["other"].id]["mine"]
    assert opts[p["member"].id]["name"] == p["member"].name
    assert opts[p["member"].id]["position"] == "当日·检录"

    # 不是组长的人看到的全是「其他同学」
    opts = _options(client, login(client, p["mate"].student_id), tokens["take"])
    assert p["leader"].id in opts and not any(o["mine"] for o in opts.values())

    # 自备的人、没参加这个活动的人扫码也能替别人登记，候选里不含自己
    own = _options(client, login(client, p["own"].student_id), tokens["take"])
    assert set(own) == {p["leader"].id, p["mate"].id, p["member"].id, p["other"].id}


def test_代登领取多选_记代登人并通知本人(client, admin, db, proxy_activity):
    from backend.models import Notification

    act, tokens, p = proxy_activity
    h = login(client, p["leader"].student_id)
    r = _proxy(client, h, tokens["take"], [p["mate"], p["other"]])
    assert r.status_code == 200, r.text
    assert r.json()["done"] == 2 and r.json()["skipped"] == []

    for key in ("mate", "other"):
        row = _ledger_row(client, admin, act, p[key].student_id)
        assert row["taken"] is True and row["taken_proxy"] == p["leader"].name
        assert row["returned_proxy"] == ""
        n = (db.query(Notification)
             .filter(Notification.user_id == p[key].id,
                     Notification.title == f"志愿服装已代登记｜{act.title}").one())
        assert n.content == (f"{p['leader'].name}已替你登记领取志愿服装。"
                             f"如有误，请联系活动负责人。")
    # 代登人自己的状态不受影响
    assert _ledger_row(client, admin, act, p["leader"].student_id)["taken"] is False

    # 领过的人不再出现在领取码的候选里，改出现在归还码的候选里
    take_opts = _options(client, h, tokens["take"])
    assert set(take_opts) == {p["member"].id}
    assert set(_options(client, h, tokens["return"])) == {p["mate"].id, p["other"].id}


def test_代登归还只能选领了没还的人(client, admin, db, proxy_activity):
    act, tokens, p = proxy_activity
    h_leader = login(client, p["leader"].student_id)
    _proxy(client, h_leader, tokens["take"], [p["mate"]])

    # 没领的人替不了归还
    h_other = login(client, p["other"].student_id)
    r = _proxy(client, h_other, tokens["return"], [p["member"]])
    assert r.status_code == 409 and r.json()["detail"] == f"{p['member'].name}未登记：已归还"

    r = _proxy(client, h_other, tokens["return"], [p["mate"]])
    assert r.status_code == 200 and r.json()["done"] == 1
    row = _ledger_row(client, admin, act, p["mate"].student_id)
    assert row["returned"] is True and row["returned_proxy"] == p["other"].name
    assert row["taken_proxy"] == p["leader"].name      # 领取那次的代登人还在
    assert _options(client, h_other, tokens["return"]) == {}

    # 本人再扫领取码重新领：领取的代登人清掉
    h_mate = login(client, p["mate"].student_id)
    assert client.post(f"/api/attire/scan/{tokens['take']}", headers=h_mate).status_code == 200
    row = _ledger_row(client, admin, act, p["mate"].student_id)
    assert row["taken"] is True and row["taken_proxy"] == ""


def test_代登时已被别人登记的跳过并说明(client, admin, proxy_activity):
    act, tokens, p = proxy_activity
    h_mate = login(client, p["mate"].student_id)
    assert client.post(f"/api/attire/scan/{tokens['take']}", headers=h_mate).status_code == 200

    # 组长页面上还留着 mate：提交时 mate 已经领了，其余照登
    r = _proxy(client, login(client, p["leader"].student_id), tokens["take"],
               [p["mate"], p["member"]])
    assert r.status_code == 200
    d = r.json()
    assert d["done"] == 1 and d["skipped"] == [p["mate"].name]
    assert d["skipped_text"] == f"{p['mate'].name}未登记：已有领取记录"
    assert _ledger_row(client, admin, act, p["mate"].student_id)["taken_proxy"] == ""


def test_代登资格与名单校验(client, admin, db, proxy_activity):
    from backend.models import AttireTask

    act, tokens, p = proxy_activity
    # 自己服装不由平台发的人也能替别人登记
    r = _proxy(client, login(client, p["own"].student_id), tokens["take"], [p["mate"]])
    assert r.status_code == 200 and r.json()["done"] == 1, r.text

    h = login(client, p["leader"].student_id)
    # 不在服装名单的人（自备岗位）登记不上
    r = _proxy(client, h, tokens["take"], [p["own"]])
    assert r.status_code == 409
    assert _ledger_row_or_none(client, admin, act, p["own"].student_id) is None
    # 只选了自己、什么都没选
    assert _proxy(client, h, tokens["take"], [p["leader"]]).status_code == 400
    assert _proxy(client, h, tokens["take"], []).status_code == 400
    # 别的活动的人
    r = client.post(f"/api/attire/scan/{tokens['take']}/proxy", headers=h,
                    json={"user_ids": ["u_not_exist"]})
    assert r.status_code == 400

    # 码关了不能代登，候选也不给
    task = db.query(AttireTask).filter(AttireTask.token == tokens["take"]).one()
    task.active = False
    db.commit()
    assert _proxy(client, h, tokens["take"], [p["mate"]]).status_code == 409
    assert _options(client, h, tokens["take"]) == {}


def test_代登留操作日志(client, db, proxy_activity):
    from backend.models import AuditLog

    act, tokens, p = proxy_activity
    _proxy(client, login(client, p["leader"].student_id), tokens["take"],
           [p["mate"], p["member"]])
    log = (db.query(AuditLog)
           .filter(AuditLog.activity_id == act.id,
                   AuditLog.action == "manual_checkin").one())
    assert log.actor_id == p["leader"].id
    assert log.summary.startswith("替 2 位同学登记领取服装：")
    assert p["mate"].name in log.summary and p["member"].name in log.summary


def _ledger_row_or_none(client, admin, act, student_id):
    d = client.get(f"/api/staff/activities/{act.id}/attire", headers=admin).json()
    return next((x for x in d["items"] if x["student_id"] == student_id), None)


def test_没参加活动的同学也能代登(client, db, proxy_activity, take_student):
    """帮忙发放的同学不一定报了这个活动：扫得到码就能替人登记，本人收到通知。"""
    act, tokens, p = proxy_activity
    helper = take_student()
    h = login(client, helper)
    opts = _options(client, h, tokens["take"])
    assert p["mate"].id in opts and p["own"].id not in opts
    r = _proxy(client, h, tokens["take"], [p["mate"], p["member"]])
    assert r.status_code == 200 and r.json()["done"] == 2, r.text
    # 他自己扫码领取仍然不行：他不在服装名单里
    r = client.post(f"/api/attire/scan/{tokens['take']}", headers=h)
    assert r.status_code == 403


def test_服装名单给手机号(client, admin, db, attire_activity):
    """服装名单显示手机号：现场发衣服时找人要打电话。没填的给空串，页面写「—」。"""
    act, a, _b = attire_activity
    a.phone = "13811112222"
    db.commit()
    row = _ledger_row(client, admin, act, a.student_id)
    assert row["phone"] == "13811112222"


def _roster_sheet(client, admin, act) -> dict[str, list]:
    """排班表总表：学号 → 这一行（含表头那一行，键为「学号」）。"""
    from io import BytesIO

    from openpyxl import load_workbook

    from conftest import dl_url

    r = client.get(dl_url(client, admin, f"/api/staff/activities/{act.id}/export.xlsx"))
    assert r.status_code == 200, r.text
    ws = load_workbook(BytesIO(r.content))["排班表"]
    return {str(row[1]): list(row) for row in ws.iter_rows(values_only=True) if row[1]}


def test_排班表在发服装的活动里带服装领取归还两列(client, admin, db, attire_activity):
    act, a, b = attire_activity
    _tokens(client, admin, act)
    rows = _roster_sheet(client, admin, act)
    assert rows["学号"][-2:] == ["服装领取", "服装归还"]
    assert rows[a.student_id][-2:] == ["未领取", "—"]
    assert rows[b.student_id][-2:] == ["—", "—"]           # 自备的岗位不发服装

    url = f"/api/staff/activities/{act.id}/attire/batch"
    assert client.post(url, headers=admin, json={
        "action": "take", "student_ids": [a.student_id]}).status_code == 200
    taken, back = _roster_sheet(client, admin, act)[a.student_id][-2:]
    assert taken.startswith("已领取 20") and back == "未归还"

    assert client.post(url, headers=admin, json={
        "action": "return", "student_ids": [a.student_id]}).status_code == 200
    taken, back = _roster_sheet(client, admin, act)[a.student_id][-2:]
    assert taken.startswith("已领取 20") and back.startswith("已归还 20")


def test_不发服装的活动排班表没有服装两列(client, admin, db, attire_activity):
    act, _a, _b = attire_activity
    for p in db.query(Position).join(Shift).filter(Shift.activity_id == act.id):
        p.attire, p.attire_note = "none", ""
    db.commit()
    assert "服装领取" not in _roster_sheet(client, admin, act)["学号"]
