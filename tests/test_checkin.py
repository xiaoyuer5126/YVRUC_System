"""签到闭环：建码、扫码签到、再扫签退、非本场次拒绝。"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

import pytest

from backend import config
from backend.locks import CHECKIN_CODE_LEN
from backend.models import (Activity, ActivityManager, CheckinRecord, CheckinTask,
                            Enrollment, Position, Shift, User,
                            new_checkin_token, now, uid)
from conftest import mk_shift, upload_qr
from conftest import ADMIN, login, student_row


@pytest.fixture
def live_group(client, db, admin, take_student):
    """一个正在进行的场次 + 一名已确认的志愿者。"""
    admin_user = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"签到测试 {uid('t')}",
                   intro="x", location="集合点",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   contact_group_qr="x", status="published",
                   reg_start=now() - timedelta(days=1),
                   reg_end=now() + timedelta(days=1),
                   created_by=admin_user.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin_user.id, added_by=admin_user.id))
    g = mk_shift(id=uid("g"), activity_id=act.id, name="进行中场次",
              start_time=now() - timedelta(minutes=30),
              end_time=now() + timedelta(hours=3),
              mode="pick", sort=0)
    db.add(g)
    db.flush()
    pos = Position(id=uid("p"), shift_id=g.id, name="签到测试岗位",
                   location="集合点", quota=5, sort=0)
    db.add(pos)
    db.flush()

    # 直接落库而不是走报名接口：场次已经开场了，接口会（正确地）拒绝。
    # 现实里这个人是昨天报的名，今天来签到。
    sid = take_student()
    h = login(client, sid)
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                      user_id=student_row(db, sid).id, position_id=pos.id,
                      status="enrolled", joined_at=now() - timedelta(days=1)))
    db.commit()
    token = client.post(f"/api/staff/shifts/{g.id}/checkin-tasks",
                        json={}, headers=admin).json()["token"]
    return act, g, h, token


def _past_checkout_gap(db, g):
    """把签到时间往回拨过保护窗：现实里这段时间是干活干掉的。

    不拨的话第二扫会被当成手滑挡回来（见 test_签完马上再扫一遍不会被签退）。
    """
    rec = db.query(CheckinRecord).filter(CheckinRecord.shift_id == g.id).one()
    rec.checkin_at = now() - timedelta(minutes=config.CHECKOUT_MIN_GAP_MINUTES + 1)
    db.commit()


def test_scan_twice_is_checkin_then_checkout(client, db, live_group):
    """固定码扫一次签到、隔够时间再扫一次签退。

    固定码没被动态码取代：现场还有打印张贴的用法（码旁边写着是哪一场、
    哪个岗位）。它比动态码短一位，两类码在形状上分得开。
    """
    _act, g, h, token = live_group
    assert len(token) == 6 != CHECKIN_CODE_LEN

    info = client.get(f"/api/checkin/task/{token}", headers=h).json()
    assert info["state"] == "active" and info["enrolled"] is True

    first = client.post(f"/api/checkin/task/{token}", headers=h).json()
    assert first["action"] == "checkin"

    _past_checkout_gap(db, g)
    second = client.post(f"/api/checkin/task/{token}", headers=h).json()
    assert second["action"] == "checkout"

    third = client.post(f"/api/checkin/task/{token}", headers=h)
    assert third.status_code == 409          # 签完退再扫不该重复记

    info = client.get(f"/api/checkin/task/{token}", headers=h).json()
    assert info["checked_in"] and info["checked_out"]


def test_签完马上再扫一遍不会被签退(client, db, live_group):
    """手滑扫两遍 = 当场签退、时长归零，而当事人看不出发生了什么。挡回去。"""
    _act, _g, h, token = live_group
    assert client.post(f"/api/checkin/task/{token}",
                       headers=h).json()["action"] == "checkin"

    again = client.post(f"/api/checkin/task/{token}", headers=h)
    assert again.status_code == 409 and "刚签到" in again.json()["detail"]

    db.expire_all()                        # 另开一个会话读，别信本会话的缓存
    rec = (db.query(CheckinRecord)
           .filter(CheckinRecord.shift_id == _g.id).one())
    assert rec.checkout_at is None          # 关键：没被当成签退落下记录


def test_outsider_cannot_check_in(client, live_group, take_student):
    _act, _g, _h, token = live_group
    outsider = login(client, take_student())
    r = client.post(f"/api/checkin/task/{token}", headers=outsider)
    assert r.status_code == 403


def test_checkin_needs_login(client, live_group):
    _act, _g, _h, token = live_group
    assert client.post(f"/api/checkin/task/{token}").status_code == 401


def test_封账的活动扫签到码被挡(client, db, admin, live_group):
    """账封了再冒出一条签到记录，部长看的和被封的就不是同一份了。"""
    act, _g, h, token = live_group
    act = db.get(Activity, act.id)
    act.hours_locked_at = now()
    db.commit()

    r = client.post(f"/api/checkin/task/{token}", headers=h)
    assert r.status_code == 409 and "封账" in r.json()["detail"]

    db.expire_all()
    assert (db.query(CheckinRecord)
            .filter(CheckinRecord.shift_id == _g.id).count() == 0)


# ======================= 多场次：码属于哪一场要看得出来 =======================

@pytest.fixture
def two_shift_act(client, db, admin):
    """一个活动 + 上午场（带岗位）+ 挂在它下面的赛前培训。"""
    admin_user = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"多场次签到 {uid('t')}",
                   intro="x", location="世纪馆", organizer="校青协",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   status="published", reg_start=now() - timedelta(days=1),
                   reg_end=now() + timedelta(days=1), created_by=admin_user.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin_user.id, added_by=admin_user.id))
    am = mk_shift(id=uid("g"), activity_id=act.id, name="上午场",
               start_time=now() + timedelta(days=2),
               end_time=now() + timedelta(days=2, hours=4), mode="pick", sort=0)
    db.add(am)
    db.flush()
    db.add(Position(id=uid("p"), shift_id=am.id, name="引导", quota=5, sort=0))
    train = mk_shift(id=uid("g"), activity_id=act.id, name="赛前培训",
                  kind="training",
                  start_time=now() + timedelta(days=1),
                  end_time=now() + timedelta(days=1, hours=2),
                  mode="pick", hours_mode="checkin", sort=1)
    db.add(train)
    db.commit()
    return act, am, train


def test_默认可签时段比场次起止各放宽半小时(client, admin, db, two_shift_act):
    """卡着场次时间开闸的话，提前到岗的人签不了、拖堂散场的人也签不了。"""
    _act, am, _train = two_shift_act
    tid = client.post(f"/api/staff/shifts/{am.id}/checkin-tasks",
                      json={}, headers=admin).json()["id"]
    task = db.get(CheckinTask, tid)
    pad = timedelta(minutes=config.CHECKIN_WINDOW_PAD_MINUTES)
    assert task.valid_from == am.start_time - pad
    assert task.valid_to == am.end_time + pad


def test_自己传的时段不会被覆盖(client, admin, db, two_shift_act):
    _act, am, _train = two_shift_act
    f = (am.start_time - timedelta(hours=3)).isoformat()
    t = (am.end_time + timedelta(hours=3)).isoformat()
    tid = client.post(f"/api/staff/shifts/{am.id}/checkin-tasks", headers=admin,
                      json={"valid_from": f,
                            "valid_to": t}).json()["id"]
    task = db.get(CheckinTask, tid)
    assert task.valid_from == am.start_time - timedelta(hours=3)
    assert task.valid_to == am.end_time + timedelta(hours=3)


def test_码表带上场次让前端分得出是哪一场(client, admin, two_shift_act):
    """列表按活动查，两场的码混在一起；没有 shift_id 就没法分辨，也没法把
    手动补签锁到当前大屏那一场上。"""
    act, am, train = two_shift_act
    client.post(f"/api/staff/shifts/{am.id}/checkin-tasks",
                json={}, headers=admin)
    client.post(f"/api/staff/shifts/{train.id}/checkin-tasks",
                json={}, headers=admin)

    rows = client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                      headers=admin).json()
    by_shift = {r["shift_id"]: r for r in rows}
    assert set(by_shift) == {am.id, train.id}
    assert by_shift[am.id]["shift_name"] == "上午场"
    assert by_shift[am.id]["shift_kind"] == "service"
    # 培训场次也能建码：hours_mode 按签到计时，签不了到就没时长
    assert by_shift[train.id]["shift_name"] == "赛前培训"
    assert by_shift[train.id]["shift_kind"] == "training"
    assert by_shift[train.id]["shift_kind_label"] == "培训"


def test_分岗位签到只认本活动服务场次的岗位(client, admin, two_shift_act,
                                 live_group):
    """前端只列本活动的岗位；后端也得拦住别的活动的岗位 id——
    不然一张码会把两个活动的名单搅在一起。"""
    act, am, _train = two_shift_act
    other_act, other_g, _h, _token = live_group
    mine = client.get(f"/api/staff/shifts/{am.id}/roster",
                      headers=admin).json()["positions"][0]["id"]
    outside = client.get(f"/api/staff/shifts/{other_g.id}/roster",
                         headers=admin).json()["positions"][0]["id"]
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                    headers=admin, json={"position_ids": [mine, outside]})
    assert r.status_code == 400 and "本活动的服务岗位" in r.json()["detail"]
    assert other_act.id != act.id


def test_分岗位的签到码只认本岗位的人(client, admin, db, live_group, take_student):
    """码是这个摊位专有的凭据：别的岗位的人扫了，记录就落到这个摊位名下。"""
    act, g, h, _token = live_group
    mine = db.query(Position).filter(Position.shift_id == g.id).first()
    other = Position(id=uid("p"), shift_id=g.id, name="另一个岗位",
                     location="东门", quota=3, sort=1)
    db.add(other)
    db.flush()          # 岗位先落库：下面的报名要引用它（两表之间没有 ORM 关系）
    # 志愿者 b 报的是另一个岗位
    sid = take_student()
    hb = login(client, sid)
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                      user_id=student_row(db, sid).id, position_id=other.id,
                      status="enrolled", joined_at=now() - timedelta(days=1)))
    db.commit()

    # 先关掉统一码，才能给这个岗位单独开一张
    tid = task_id_of(client, admin, act)
    client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                 json={"active": False})
    pos_token = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                            headers=admin,
                            json={"position_ids": [mine.id]}).json()["token"]

    # b 的岗位不在这张码里，扫不了；本人扫得了
    r = client.post(f"/api/checkin/task/{pos_token}", headers=hb)
    assert r.status_code == 403 and "不包含您报名的岗位" in r.json()["detail"]
    assert client.post(f"/api/checkin/task/{pos_token}",
                       headers=h).json()["action"] == "checkin"


# ======================= 动态签到码 =======================
#
# 固定码贴在墙上能从头用到尾，拍张照发进群里，人不到场也能签。动态码把这条
# 路堵上：管理端那块屏每 30 秒换一张，每张在 Redis 里只活 60 秒。

@pytest.fixture
def short_codes(monkeypatch):
    """把动态码的寿命调到秒级，用例真等它过期，而不是去删 Redis 里的键——
    键名是实现细节，「一分钟到了」该由过期本身来发生。"""
    def _set(ttl: int, refresh: int):
        monkeypatch.setattr(config, "CHECKIN_CODE_TTL_SECONDS", ttl)
        monkeypatch.setattr(config, "CHECKIN_CODE_REFRESH_SECONDS", refresh)
    return _set


def task_id_of(client, admin, act):
    """照前端的路径拿任务 id：先列码表，再去取码。"""
    rows = client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                      headers=admin).json()
    return rows[0]["id"]


def test_动态码能签到也能签退(client, admin, db, live_group):
    """管理端取的码和学生扫的码必须是同一张——两条路径唯一的约定就在这里。"""
    act, _g, h, _token = live_group
    tid = task_id_of(client, admin, act)
    url = f"/api/staff/checkin-tasks/{tid}/code"
    d = client.get(url, headers=admin).json()
    assert len(d["code"]) == CHECKIN_CODE_LEN
    assert 0 < d["expires_in"] <= config.CHECKIN_CODE_REFRESH_SECONDS

    # 几十个人扫的是同一块屏：有效期内反复取必须拿到同一张，不能一人一码
    assert client.get(url, headers=admin).json()["code"] == d["code"]

    code = d["code"]
    # 画的是签到落地页的网址，不是那串码本身——手机扫完得能直接点开
    svg = client.get(f"/api/checkin/qr.svg?code={code}")
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg")

    assert client.get(f"/api/checkin/task/{code}", headers=h).json()["enrolled"] is True
    assert client.post(f"/api/checkin/task/{code}", headers=h).json()["action"] == "checkin"
    # 同一个码要能签退，得先把签到时间拨过保护窗（10 分钟的理由见 config）
    _past_checkout_gap(db, live_group[1])
    assert client.post(f"/api/checkin/task/{code}", headers=h).json()["action"] == "checkout"


def test_动态码一过期就作废(client, admin, live_group, short_codes):
    act, _g, h, _token = live_group
    short_codes(ttl=1, refresh=1)
    tid = task_id_of(client, admin, act)
    code = client.get(f"/api/staff/checkin-tasks/{tid}/code",
                      headers=admin).json()["code"]
    assert client.get(f"/api/checkin/task/{code}", headers=h).status_code == 200

    time.sleep(1.2)                           # 码的寿命过去了
    assert client.get(f"/api/checkin/task/{code}", headers=h).status_code == 404
    assert client.post(f"/api/checkin/task/{code}", headers=h).status_code == 404
    # 画码也得拒：这个口子不用登录，收下任意一串字符就等于让人拿平台的
    # 域名生成一张指向任意路径的码，扫的人无从分辨
    assert client.get(f"/api/checkin/qr.svg?code={code}").status_code == 404


def test_换码不会把正在扫的人挡在外面(client, admin, live_group, short_codes):
    """换码换的是「下次取哪张」，不撤上一张：正在排队扫码的人不该因为
    管理员那一刻恰好取了新码就失败。"""
    act, _g, h, _token = live_group
    short_codes(ttl=10, refresh=1)            # 1 秒换一张，每张活 10 秒
    tid = task_id_of(client, admin, act)
    first = client.get(f"/api/staff/checkin-tasks/{tid}/code",
                       headers=admin).json()["code"]

    time.sleep(1.2)                           # 到了换码的点
    second = client.get(f"/api/staff/checkin-tasks/{tid}/code",
                        headers=admin).json()["code"]
    assert second != first
    assert client.get(f"/api/checkin/task/{first}", headers=h).status_code == 200
    assert client.get(f"/api/checkin/task/{second}", headers=h).status_code == 200


def test_不是管理者取不到动态码(client, admin, live_group, take_student,
                          initiator):
    """取码接口等于把「谁能签这一场」发出去，只有本活动的管理者能拿。"""
    act, _g, _h, _token = live_group
    url = f"/api/staff/checkin-tasks/{task_id_of(client, admin, act)}/code"
    assert client.get(url, headers=login(client, take_student())).status_code == 403
    assert client.get(url, headers=initiator).status_code == 403


# ======================= 「我的报名」上的签到按钮 =======================

def row_of(client, h, g):
    rows = client.get("/api/me/enrollments", headers=h).json()
    return next(r for r in rows if r["shift"]["id"] == g.id)


def test_我的报名只给签到状态不给签到码(client, admin, db, live_group):
    """按钮亮不亮要看这个字段，但它绝不能把码带出去。

    码是本人到现场扫出来的凭据。接口把码发给每个报名的人，「我的报名」里点
    一下就能签，动态码防代签那套就白做了——所以这里只回状态，真正的凭据
    仍留在扫码那一步。
    """
    act, g, h, token = live_group
    tid = task_id_of(client, admin, act)
    code = client.get(f"/api/staff/checkin-tasks/{tid}/code",
                      headers=admin).json()["code"]

    c = row_of(client, h, g)["checkin"]
    assert c["state"] == "active" and c["open"] is True
    assert c["method"] == "scan"

    # 固定码、动态码都不许出现在这一行任何地方——不光是没写进 checkin
    body = json.dumps(row_of(client, h, g))
    assert token not in body and code not in body


def test_过了时段按钮就不亮(client, admin, db, live_group):
    """早到、散场之后都还能点，人只会以为签到坏了。前端靠 open 决定亮不亮。"""
    act, g, h, _token = live_group
    task = db.get(CheckinTask, task_id_of(client, admin, act))

    task.valid_to = now() - timedelta(minutes=5)
    db.commit()
    assert row_of(client, h, g)["checkin"]["open"] is False

    task.valid_to = now() + timedelta(hours=1)
    task.valid_from = now() + timedelta(minutes=5)
    db.commit()
    assert row_of(client, h, g)["checkin"]["open"] is False


def test_签完到按钮就该翻成签退(client, db, live_group):
    """学生点签到 → 扫到码 → 按钮变「签退」，这一跳靠的就是这几个字段。

    还得当场说得出「还要等几分钟」才能签退：不给这个时间，前端只能放人
    去扫一遍码、被服务端挡回来才知道——而那时候他已经举着手机对着二维码
    转了半天，还以为是自己没扫上。
    """
    _act, g, h, token = live_group
    assert row_of(client, h, g)["checked_in"] is False

    client.post(f"/api/checkin/task/{token}", headers=h)

    row = row_of(client, h, g)
    assert row["checked_in"] is True and row["checkout_at"] is None
    gap = (datetime.fromisoformat(row["checkin"]["checkout_from"])
           - datetime.fromisoformat(row["checkin_at"]))
    assert gap == timedelta(minutes=config.CHECKOUT_MIN_GAP_MINUTES)

    _past_checkout_gap(db, g)
    client.post(f"/api/checkin/task/{token}", headers=h)

    row = row_of(client, h, g)
    assert row["checkout_at"] is not None        # 签退完按钮就该消失
    # 签退之后这个时间就没意义了，不该再挂着
    assert "checkout_from" not in row["checkin"]


# ======================= 定位签到 =======================
#
# 现场根本没人能出示二维码的岗位（散在校门口、看台、停车场），管理者站在
# 岗位上量一个坐标，志愿者到场点一下，平台比距离。比扫码弱——手机定位能
# 伪造——所以只该用在那类岗位上，规则见 routers/checkin.py。

LAT, LNG = 39.9603, 116.3130          # 人大东门一带，随便取的


def mark_geo(client, admin, act, lat=LAT, lng=LNG, radius=200, accuracy=8):
    """照前端的路径量坐标：先列码表拿 task_id，再 PUT 锚点。"""
    tid = task_id_of(client, admin, act)
    r = client.put(f"/api/staff/checkin-tasks/{tid}/geo", headers=admin,
                   json={"lat": lat, "lng": lng, "accuracy": accuracy,
                         "radius_m": radius})
    assert r.status_code == 200, r.text
    return tid


def geo_post(client, h, enr_id, lat=LAT, lng=LNG, accuracy=10):
    return client.post(f"/api/checkin/enrollments/{enr_id}", headers=h,
                       json={"lat": lat, "lng": lng, "accuracy": accuracy})


def test_没量坐标的场次不能走定位(client, admin, live_group):
    """这条入口不带任何凭据，要是能随便用，扫码那道防线就从侧门没了。"""
    _act, g, h, _token = live_group
    enr = row_of(client, h, g)
    r = geo_post(client, h, enr["id"])
    assert r.status_code == 409 and "扫码签到" in r.json()["detail"]


def test_量了坐标就能定位签到(client, admin, live_group):
    act, g, h, _token = live_group
    tid = mark_geo(client, admin, act)

    assert row_of(client, h, g)["checkin"]["method"] == "geo"
    d = geo_post(client, h, row_of(client, h, g)["id"]).json()
    assert d["action"] == "checkin" and d["distance_m"] < 50

    # 看板上的「方式」要认出这是定位签到的，不能一律写成扫码
    rec = client.get(f"/api/staff/checkin-tasks/{tid}/board",
                     headers=admin).json()["records"][0]
    assert rec["method"] == "geo" and rec["checked_in"]


def test_离签到点远了签不了(client, admin, live_group):
    """纬度差 0.01 度 ≈ 1.1 公里，远超 200 米。"""
    act, g, h, _token = live_group
    mark_geo(client, admin, act)
    r = geo_post(client, h, row_of(client, h, g)["id"], lat=LAT + 0.01)
    assert r.status_code == 409 and "超出签到范围" in r.json()["detail"]


def test_手机定位误差比半径还大就签不了(client, admin, live_group):
    """误差 ±500 米、范围才 200 米：这样的定位证明不了他在现场，
    放过去等于把「到场」变成「报一个大概位置」。"""
    act, g, h, _token = live_group
    mark_geo(client, admin, act)
    r = geo_post(client, h, row_of(client, h, g)["id"], accuracy=500)
    assert r.status_code == 409 and "误差" in r.json()["detail"]


def test_半径之内的误差照签(client, admin, live_group):
    """误差 150 米、范围 200 米，站得也准——一栋楼的定位就是这么晃。"""
    act, g, h, _token = live_group
    mark_geo(client, admin, act)
    d = geo_post(client, h, row_of(client, h, g)["id"], accuracy=150).json()
    assert d["action"] == "checkin"


def test_改成定位之后老码就作废(client, admin, live_group):
    """二维码可能早就打印出去了。码要是还能签，定位那道判定就是摆设——
    谁都会挑松的那条路走。"""
    act, g, h, token = live_group
    assert client.get(f"/api/checkin/qr.svg?token={token}").status_code == 200
    mark_geo(client, admin, act)

    assert client.get(f"/api/checkin/qr.svg?token={token}").status_code == 404
    r = client.post(f"/api/checkin/task/{token}", headers=h)
    assert r.status_code == 409 and "定位签到" in r.json()["detail"]
    # 扫开旧码进来的落地页也要说清楚，而不是等他点按钮再报错
    info = client.get(f"/api/checkin/task/{token}", headers=h).json()
    assert info["method"] == "geo"


def test_定位签到也守十分钟那道窗(client, admin, live_group):
    """签到规则只写一份（_apply_checkin）就是为了这个：两条入口各写一遍，
    早晚有一侧漏掉保护窗，那侧就成了「当场签退」的后门。"""
    act, g, h, _token = live_group
    mark_geo(client, admin, act)
    enr_id = row_of(client, h, g)["id"]
    assert geo_post(client, h, enr_id).json()["action"] == "checkin"

    again = geo_post(client, h, enr_id)
    assert again.status_code == 409 and "刚签到" in again.json()["detail"]


def test_改回扫码就得扫码(client, admin, live_group):
    act, g, h, token = live_group
    tid = mark_geo(client, admin, act)
    assert client.delete(f"/api/staff/checkin-tasks/{tid}/geo",
                         headers=admin).status_code == 200

    assert row_of(client, h, g)["checkin"]["method"] == "scan"
    assert geo_post(client, h, row_of(client, h, g)["id"]).status_code == 409
    assert client.post(f"/api/checkin/task/{token}",
                       headers=h).json()["action"] == "checkin"


def test_坐标取不到时浏览器给的零点会被拒(client, admin, live_group):
    """navigator.geolocation 取不到定位时给的是 (0,0)（几内亚湾）。
    照单全收就成了一个谁都不在范围内的签到点，现场还查不出原因。"""
    act, _g, _h, _token = live_group
    tid = task_id_of(client, admin, act)
    r = client.put(f"/api/staff/checkin-tasks/{tid}/geo", headers=admin,
                   json={"lat": 0, "lng": 0, "radius_m": 200})
    assert r.status_code == 400 and "定位" in r.json()["detail"]


def test_半径要填在合理区间(client, admin, live_group):
    act, _g, _h, _token = live_group
    tid = task_id_of(client, admin, act)
    url = f"/api/staff/checkin-tasks/{tid}/geo"
    for bad in (5, 99999):
        r = client.put(url, headers=admin,
                       json={"lat": LAT, "lng": LNG, "radius_m": bad})
        assert r.status_code == 400 and "范围" in r.json()["detail"]


def test_不是管理者量不了坐标(client, admin, live_group, take_student):
    """能量坐标就等于能决定「人在哪儿算到场」，只能本活动的管理者来。"""
    act, g, h, _token = live_group
    tid = task_id_of(client, admin, act)
    r = client.put(f"/api/staff/checkin-tasks/{tid}/geo",
                   headers=login(client, take_student()),
                   json={"lat": LAT, "lng": LNG, "radius_m": 200})
    assert r.status_code == 403


def test_只能给自己的报名记录定位签到(client, admin, live_group, take_student):
    """这条入口认的是报名 id。不认人，就等于谁都能替别人签到。"""
    act, g, h, _token = live_group
    mark_geo(client, admin, act)
    enr_id = row_of(client, h, g)["id"]
    other = login(client, take_student())        # 没报这场名的人
    assert geo_post(client, other, enr_id).status_code == 404
    assert row_of(client, h, g)["checked_in"] is False   # 本人没被代签上


# ======================= 地图配置 =======================

def test_地图配置只给管理者(client, admin, live_group, take_student):
    """管理端画签到点用的配置，只给管理者——学生端根本没有要看地图的地方。
    瓦片由本站转发，这里不下发任何 tk（见 test_geo_tiles.py）。"""
    d = client.get("/api/staff/map-config", headers=admin)
    assert d.status_code == 200 and "tiles" in d.json() and "tk" not in d.json()
    assert client.get("/api/staff/map-config",
                      headers=login(client, take_student())).status_code == 403


def test_坐标的来源会写进审计(client, admin, db, live_group):
    """现场量的 vs 图上点的，在记录里必须分得出来：前者是「人到过现场」的证据，
    后者不是。将来复盘或追责，这一句话就是全部区别。"""
    from backend.models import AuditLog

    act, _g, _h, _token = live_group
    tid = task_id_of(client, admin, act)
    r = client.put(f"/api/staff/checkin-tasks/{tid}/geo", headers=admin,
                   json={"lat": LAT, "lng": LNG, "radius_m": 200, "source": "map"})
    assert r.status_code == 200, r.text

    row = (db.query(AuditLog).filter(AuditLog.target_id == tid)
           .order_by(AuditLog.created_at.desc()).first())
    assert "地图上点" in row.summary

    # 不传 source = 现场量的（老前端、以及「使用我的当前位置」那条路）
    client.put(f"/api/staff/checkin-tasks/{tid}/geo", headers=admin,
               json={"lat": LAT, "lng": LNG, "radius_m": 200})
    row = (db.query(AuditLog).filter(AuditLog.target_id == tid)
           .order_by(AuditLog.created_at.desc()).first())
    assert "现场测量" in row.summary


def test_校区预设点也留痕(client, admin, db, live_group):
    """按校区快捷选点比地图点选更粗——那只是校区中心，多半不是岗位位置。
    审计里要写明白，别让它看起来像现场量的。"""
    from backend.models import AuditLog

    act, _g, _h, _token = live_group
    tid = task_id_of(client, admin, act)
    client.put(f"/api/staff/checkin-tasks/{tid}/geo", headers=admin,
               json={"lat": LAT, "lng": LNG, "radius_m": 200, "source": "campus"})
    row = (db.query(AuditLog).filter(AuditLog.target_id == tid)
           .order_by(AuditLog.created_at.desc()).first())
    assert "校区预设点" in row.summary and "未经现场核对" in row.summary


def test_地图配置带上校区预设点(client, admin):
    """坐标放后端：改一个校区的位置不该要重新构建前端。"""
    d = client.get("/api/staff/map-config", headers=admin).json()
    names = [c["name"] for c in d["campuses"]]
    assert names == ["中关村校区", "通州校区", "苏州校区"]
    assert all(isinstance(c["lat"], float) and isinstance(c["lng"], float)
               for c in d["campuses"])
    sz = d["campuses"][2]
    assert (sz["lat"], sz["lng"]) == (31.27872, 120.72849)     # 天地图坐标


# ======================= 地名搜索 =======================

def test_地名搜索要登录且要是管理者(client, live_group, take_student):
    """搜索走的是服务端 tk（配额算我们的），不能谁都能调。"""
    assert client.get("/api/staff/geo/search?q=明德楼").status_code == 401
    assert client.get("/api/staff/geo/search?q=明德楼",
                      headers=login(client, take_student())).status_code == 403


def test_地名搜索至少两个字(client, admin, live_group):
    """一个字能搜出一堆无关的，白费配额也白让人挑。"""
    r = client.get("/api/staff/geo/search?q=楼", headers=admin)
    assert r.status_code == 400 and "两个字" in r.json()["detail"]


def test_没配服务端tk时说清楚是没配(client, admin, live_group, monkeypatch):
    """「没配」和「没搜到」是两回事：不说清楚，人会一直换关键词试。

    测试环境故意不注入这类密钥（见 docker-compose.yml 的注释），所以这里
    本来就是没配的状态——正好拿它当断言。
    """
    from backend import config
    monkeypatch.setattr(config, "TIANDITU_TK_SERVER", "")
    d = client.get("/api/staff/geo/search?q=明德楼", headers=admin).json()
    assert d == {"configured": False, "items": []}


def test_分岗位的应到岗是分到的人数不是名额(client, admin, db, live_group):
    """名额 5、只排了 1 个人时，卡片不该写「0/5 到岗」——那是名额没招满，
    不是缺勤。分母要按真分到这个岗位的人数算，名额另说。"""
    act, g, h, token = live_group

    d = client.get(f"/api/staff/shifts/{g.id}/board", headers=admin).json()
    card = d["positions"][0]
    assert card["quota"] == 5          # 名额还是 5，但那是招募的事
    assert card["expected"] == 1       # 分到这个岗位的就 1 个人
    assert card["checked"] == 0

    client.post(f"/api/checkin/task/{token}", headers=h)
    card = client.get(f"/api/staff/shifts/{g.id}/board",
                      headers=admin).json()["positions"][0]
    assert card["checked"] == 1 and card["expected"] == 1


def test_到场名单带手机号和微信号(client, admin, db, live_group, take_student):
    """现场联系不上人时靠这两列，只有能进这场签到管理的人拿得到。"""
    act, g, _h, _token = live_group
    enr = db.query(Enrollment).filter(Enrollment.shift_id == g.id).one()
    u = db.get(User, enr.user_id)

    item = client.get(f"/api/staff/shifts/{g.id}/board",
                      headers=admin).json()["records"][0]
    assert item["phone"] == u.phone and item["wechat"] == u.wechat

    other = login(client, take_student())
    assert client.get(f"/api/staff/shifts/{g.id}/board",
                      headers=other).status_code == 403


def test_请假的人不算进岗位的应到岗(client, admin, db, live_group):
    """场次总数一直是这么算的（请假的人不进分母），岗位卡片跟着一致。"""
    act, g, h, token = live_group
    enr = db.query(Enrollment).filter(Enrollment.shift_id == g.id).one()
    enr.excused = True
    db.commit()

    d = client.get(f"/api/staff/shifts/{g.id}/board", headers=admin).json()
    assert d["expected"] == 0 and d["excused"] == 1
    assert d["positions"][0]["expected"] == 0


def test_同一场次同时只能有一张开着的码(client, admin, db, live_group):
    """两个都开着，学生扫哪张、签到记录落到哪张任务下都说不清，
    看板上的「已签」还会各算各的。

    **整场的码算「所有岗位」**：整场开着时不给某个岗位再开一张，反过来也一样。
    """
    act, g, _h, _token = live_group        # live_group 已经建了一个统一码
    pos = db.query(Position).filter(Position.shift_id == g.id).first()

    # 整场开着 → 整场的、分岗位的都建不了
    r = client.post(f"/api/staff/shifts/{g.id}/checkin-tasks",
                    headers=admin, json={})
    assert r.status_code == 409 and "已经有开启的签到码" in r.json()["detail"]
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                    headers=admin, json={"position_ids": [pos.id]})
    assert r.status_code == 409 and "已经有开启的签到码" in r.json()["detail"]

    # 关掉它，就能建分岗位的
    tid = task_id_of(client, admin, act)
    assert client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                        json={"active": False}).status_code == 200
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                    headers=admin, json={"position_ids": [pos.id]})
    assert r.status_code == 200, r.text

    # 分岗位的开着时，整场的也建不了（整场 = 所有岗位）
    r = client.post(f"/api/staff/shifts/{g.id}/checkin-tasks",
                    headers=admin, json={})
    assert r.status_code == 409, r.text


def test_重新开启也要查冲突(client, admin, db, live_group):
    """关掉一张、再打开另一张，很容易凑出两张同时开着的——这条路上原来没有
    任何检查（把已生成的码再点开启，就出现两张）。"""
    act, g, _h, _token = live_group
    live_id = task_id_of(client, admin, act)          # 开着的那张
    # 再建一张同场次同岗位的（先关掉才建得了）
    client.patch(f"/api/staff/checkin-tasks/{live_id}", headers=admin,
                 json={"active": False})
    other = client.post(f"/api/staff/shifts/{g.id}/checkin-tasks",
                        headers=admin, json={}).json()["id"]

    # 现在 other 开着，把先前那张重新打开 → 必须挡住
    r = client.patch(f"/api/staff/checkin-tasks/{live_id}", headers=admin,
                     json={"active": True})
    assert r.status_code == 409 and "已经有开启的签到码" in r.json()["detail"]
    still = [t for t in client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                                   headers=admin).json() if t["active"]]
    assert len(still) == 1, "不能出现两张同时开着的"


def test_多选岗位共用一张码(client, admin, db, live_group):
    """选了三个岗位就建三行，共用一个 code_group 和一张对外的码。"""
    act, g, _h, _token = live_group
    tid = task_id_of(client, admin, act)
    client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                 json={"active": False})
    db.add_all([Position(id=uid("p"), shift_id=g.id, name=f"岗位{i}",
                         location="x", quota=3, sort=i) for i in (1, 2)])
    db.commit()
    ids = [p.id for p in db.query(Position).filter(Position.shift_id == g.id).all()]
    d = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                    headers=admin, json={"position_ids": ids}).json()
    assert len(d["tasks"]) == len(ids)
    rows = [db.get(CheckinTask, t["id"]) for t in d["tasks"]]
    assert {r.code_group for r in rows} == {d["code_group"]}
    assert d["token"] == rows[0].token

    # 其中任何一个岗位再建一张，还是被挡（同一岗位已经有开着的码）
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                    headers=admin, json={"position_ids": [ids[0]]})
    assert r.status_code == 409


def test_改可签时段(client, admin, db, live_group):
    """场次提前或拖堂时改时段用——不必关掉重建（重建会让已扫过的码作废）。"""
    act, g, _h, _token = live_group
    tid = task_id_of(client, admin, act)
    f = (g.start_time - timedelta(hours=2)).isoformat()
    t = (g.end_time + timedelta(hours=2)).isoformat()

    r = client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                     json={"valid_from": f, "valid_to": t})
    assert r.status_code == 200, r.text
    assert client.get(f"/api/checkin/task/{_token}", headers=_h).json()["state"] == "active"

    bad = client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                       json={"valid_to": f})
    assert bad.status_code == 400 and "晚于" in bad.json()["detail"]


def test_非本场次的人不该被查出姓名(client, admin, db, live_group, take_student):
    """批量补签的提示里回过姓名 = 输个学号就能查出他叫什么。
    学号是他自己填进来的，还给他；名字不该给。"""
    act, _g, _h, _token = live_group
    sid = take_student()
    u = student_row(db, sid)
    d = client.post(f"/api/staff/checkin-tasks/{task_id_of(client, admin, act)}/batch",
                    headers=admin,
                    json={"action": "checkin", "student_ids": [sid]}).json()
    assert d["done"] == 0 and len(d["skipped"]) == 1
    assert sid in d["skipped"][0]
    assert u.name not in d["skipped"][0]


def test_批量补签留痕写清姓名与学号(client, admin, db, live_group):
    """只写「手动签到 1 人」，事后翻留痕认不出动的是谁。姓名与学号都要进去。"""
    from backend.models import AuditLog

    act, g, _h, _token = live_group
    vol = _vol(db, g)
    tid = task_id_of(client, admin, act)
    d = client.post(f"/api/staff/checkin-tasks/{tid}/batch", headers=admin,
                    json={"action": "checkin",
                          "student_ids": [vol.student_id]}).json()
    assert d["done"] == 1
    row = (db.query(AuditLog).filter(AuditLog.target_id == tid)
           .order_by(AuditLog.created_at.desc()).first())
    assert vol.name in row.summary and vol.student_id in row.summary


def test_批量补签人多时只列前几个(client, admin, db, live_group, take_student):
    """几十个人的名单会把一条留痕撑爆。列前 5 个，后面报总数。"""
    from backend.models import AuditLog

    act, g, _h, _token = live_group
    pos = db.query(Position).filter(Position.shift_id == g.id).first()
    sids = [_vol(db, g).student_id]
    for _ in range(6):
        sid = take_student()
        db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                          user_id=student_row(db, sid).id, position_id=pos.id,
                          status="enrolled", joined_at=now() - timedelta(days=1)))
        sids.append(sid)
    db.commit()
    tid = task_id_of(client, admin, act)
    d = client.post(f"/api/staff/checkin-tasks/{tid}/batch", headers=admin,
                    json={"action": "checkin", "student_ids": sids}).json()
    assert d["done"] == 7
    row = (db.query(AuditLog).filter(AuditLog.target_id == tid)
           .order_by(AuditLog.created_at.desc()).first())
    assert "等 7 人" in row.summary
    # 前 5 个列全，第 6、7 个只计入总数
    assert sids[4] in row.summary
    assert sids[5] not in row.summary and sids[6] not in row.summary


def test_开关签到码会留痕(client, admin, db, live_group):
    """开着才有人能签，开/关是现场的分水岭，改的这一次同样要留痕。"""
    from backend.models import AuditLog

    _act, _g, _h, _token = live_group
    tid = task_id_of(client, admin, _act)

    def summaries():
        return [r.summary for r in db.query(AuditLog)
                .filter(AuditLog.target_id == tid).all()]

    client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                 json={"active": False})
    assert any("关闭签到码" in s for s in summaries())
    client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                 json={"active": True})
    assert any("开启签到码" in s for s in summaries())


def test_多选岗位里重复的只开一行(client, admin, two_shift_act):
    act, am, _train = two_shift_act
    pos_id = client.get(f"/api/staff/shifts/{am.id}/roster",
                        headers=admin).json()["positions"][0]["id"]
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                    headers=admin, json={"position_ids": [pos_id, pos_id]})
    assert r.status_code == 200 and len(r.json()["tasks"]) == 1


def test_改时段不能留空(client, admin, two_shift_act):
    """截止同时是签退截止：过了它没签退的人按场次结束兜底，「不限」就判不出来。
    开始也一并必填，和生成时总会填上起止一致。留空回 400。"""
    _act, am, _train = two_shift_act
    tid = client.post(f"/api/staff/shifts/{am.id}/checkin-tasks", headers=admin,
                      json={}).json()["id"]
    for body in ({"valid_to": None}, {"valid_to": ""}, {"valid_from": None},
                 {"valid_from": "  "}):
        r = client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                         json=body)
        assert r.status_code == 400, body
    row = client.get(f"/api/staff/activities/{_act.id}/checkin-tasks",
                     headers=admin).json()[0]
    assert row["valid_from"] and row["valid_to"]          # 没被改掉
    r = client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                     json={"valid_to": "明天"})
    assert r.status_code == 400


# ---------- 签退只在码的可签时段内；过了/关了按场次结束兜底 ----------

def _vol(db, g) -> User:
    """live_group 里那名志愿者。"""
    enr = db.query(Enrollment).filter(Enrollment.shift_id == g.id).one()
    return db.get(User, enr.user_id)


def _hours_row(client, admin, act, user_id):
    items = client.get(f"/api/staff/activities/{act.id}/hours",
                       headers=admin).json()["items"]
    return next(i for i in items if i["user"]["id"] == user_id)


def _expire(client, admin, tid):
    """用改时段的接口把码的截止拨到刚刚过去。"""
    r = client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                     json={"valid_from": (now() - timedelta(hours=2)).isoformat(),
                           "valid_to": (now() - timedelta(minutes=1)).isoformat()})
    assert r.status_code == 200, r.text


def test_码还开着时没签退时长待定(client, admin, db, live_group):
    act, g, h, token = live_group
    assert client.post(f"/api/checkin/task/{token}",
                       headers=h).json()["action"] == "checkin"
    me = _vol(db, g).id
    row = _hours_row(client, admin, act, me)
    assert row["pending"] is True and row["auto_checkout"] is False


def test_码过期后没签退按场次结束记并待核(client, admin, db, live_group):
    """截止早于场次结束也是这样：码一过期，人就签不了退了，按场次结束记。"""
    act, g, h, token = live_group
    client.post(f"/api/checkin/task/{token}", headers=h)
    me = _vol(db, g).id
    _expire(client, admin, task_id_of(client, admin, act))

    row = _hours_row(client, admin, act, me)
    assert row["auto_checkout"] is True and row["pending"] is False
    # 明细的时段终点就是场次结束
    assert row["parts"][0]["time"].endswith(f"{g.end_time:%H:%M}")

    # 待核的不进「确认全部」
    r = client.post(f"/api/staff/activities/{act.id}/hours/confirm",
                    json={}, headers=admin)
    assert r.status_code == 400 and "待核" in r.json()["detail"]


def test_我的报名的签退状态和算时长同一条规则(client, admin, db, live_group):
    """「我的报名」一行签到、一行签退（2026-12-18 负责人定）：码还开着是 open
    （未签退）；码过期签不了了是 auto，按场次结束兜底，和时长那边的
    auto_checkout 说的是同一件事；补签退之后是 done。"""
    act, g, h, token = live_group
    assert row_of(client, h, g)["checkout_state"] == ""      # 还没签到
    client.post(f"/api/checkin/task/{token}", headers=h)
    r = row_of(client, h, g)
    assert r["checkout_state"] == "open" and r["auto_checkout_at"] is None
    assert r["checkin_at"]

    tid = task_id_of(client, admin, act)
    _expire(client, admin, tid)
    vol = _vol(db, g)
    r = row_of(client, h, g)
    assert _hours_row(client, admin, act, vol.id)["auto_checkout"] is True
    assert r["checkout_state"] == "auto"
    assert r["auto_checkout_at"][11:16] == f"{g.end_time:%H:%M}"

    client.post(f"/api/staff/checkin-tasks/{tid}/batch", headers=admin,
                json={"action": "checkout", "student_ids": [vol.student_id]})
    r = row_of(client, h, g)
    assert r["checkout_state"] == "done" and r["checkout_at"]


def test_码过期后不能自己签退(client, admin, db, live_group):
    act, g, h, token = live_group
    client.post(f"/api/checkin/task/{token}", headers=h)
    _past_checkout_gap(db, g)
    tid = task_id_of(client, admin, act)
    _expire(client, admin, tid)

    r = client.post(f"/api/checkin/task/{token}", headers=h)
    assert r.status_code == 409 and "已截止" in r.json()["detail"]
    info = client.get(f"/api/checkin/task/{token}", headers=h).json()
    assert info["state"] == "expired" and info["checked_out"] is False
    # 页面上的签退截止就是码的截止，没有「场次结束 + 宽限」
    row = client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                     headers=admin).json()[0]
    assert info["checkout_deadline"] == row["valid_to"]

    # 管理者手动签退不受码的时段限制
    vol = _vol(db, g)
    d = client.post(f"/api/staff/checkin-tasks/{tid}/batch", headers=admin,
                    json={"action": "checkout",
                          "student_ids": [vol.student_id]}).json()
    assert d["done"] == 1
    row = _hours_row(client, admin, act, vol.id)
    assert row["pending"] is False and row["auto_checkout"] is False


def test_码没过期时的签退截止就是码的截止(client, admin, live_group):
    act, g, h, token = live_group
    info = client.get(f"/api/checkin/task/{token}", headers=h).json()
    pad = timedelta(minutes=config.CHECKIN_WINDOW_PAD_MINUTES)
    assert info["checkout_deadline"] == (g.end_time + pad).isoformat(
        timespec="minutes")


def test_场次中途关码也按场次结束兜底_重开又回到待定(client, admin, db, live_group):
    act, g, h, token = live_group
    client.post(f"/api/checkin/task/{token}", headers=h)
    _past_checkout_gap(db, g)
    me = _vol(db, g).id
    tid = task_id_of(client, admin, act)

    r = client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                     json={"active": False})
    assert r.status_code == 200
    row = _hours_row(client, admin, act, me)
    assert row["auto_checkout"] is True and row["pending"] is False
    assert client.post(f"/api/checkin/task/{token}",
                       headers=h).status_code == 409

    # 关了还能再开（没过截止）：人又能自己签退了，时长回到待定
    r = client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                     json={"active": True})
    assert r.status_code == 200
    row = _hours_row(client, admin, act, me)
    assert row["pending"] is True and row["auto_checkout"] is False
    assert client.post(f"/api/checkin/task/{token}",
                       headers=h).json()["action"] == "checkout"


def test_签到那张码关了但同场另开了新码仍算待定(client, admin, db, live_group):
    """签退按「人 + 场次」找记录，扫新码照样能签退——这时不该先兜底。"""
    act, g, h, token = live_group
    client.post(f"/api/checkin/task/{token}", headers=h)
    me = _vol(db, g).id
    tid = task_id_of(client, admin, act)
    client.patch(f"/api/staff/checkin-tasks/{tid}", headers=admin,
                 json={"active": False})
    new = client.post(f"/api/staff/shifts/{g.id}/checkin-tasks", headers=admin,
                      json={"mode": "shift"})
    assert new.status_code == 200, new.text
    row = _hours_row(client, admin, act, me)
    assert row["pending"] is True and row["auto_checkout"] is False

    _past_checkout_gap(db, g)
    assert client.post(f"/api/checkin/task/{new.json()['token']}",
                       headers=h).json()["action"] == "checkout"


# ---------- 时间灵活的场次：一张码一轮，可以签好几轮 ----------

@pytest.fixture
def flex_group(db, live_group):
    act, g, h, token = live_group
    g.flexible_time = True
    db.commit()
    return act, g, h, token


def _rec_of(db, g, task_id) -> CheckinRecord:
    db.expire_all()
    return (db.query(CheckinRecord)
            .filter(CheckinRecord.shift_id == g.id,
                    CheckinRecord.task_id == task_id).one())


def _new_task(client, admin, g) -> dict:
    r = client.post(f"/api/staff/shifts/{g.id}/checkin-tasks", headers=admin,
                    json={"mode": "shift"})
    assert r.status_code == 200, r.text
    return r.json()


def test_时间灵活场次两张码各签一轮_时长累加(client, admin, db, flex_group):
    act, g, h, token = flex_group
    tid_a = task_id_of(client, admin, act)
    t0 = now().replace(second=0, microsecond=0)

    # 第一轮：A 码签到、签退
    assert client.post(f"/api/checkin/task/{token}", headers=h).json()["action"] == "checkin"
    rec = _rec_of(db, g, tid_a)
    rec.checkin_at = t0 - timedelta(hours=2, minutes=30)
    db.commit()
    assert client.post(f"/api/checkin/task/{token}", headers=h).json()["action"] == "checkout"
    rec = _rec_of(db, g, tid_a)
    rec.checkout_at = t0 - timedelta(hours=1, minutes=30)
    db.commit()
    # 同一张码签退后再扫：挡回去，叫他扫新码
    r = client.post(f"/api/checkin/task/{token}", headers=h)
    assert r.status_code == 409 and "新开的签到码" in r.json()["detail"]

    # 第二轮：关掉 A、开 B，扫 B 是新的一轮签到
    client.patch(f"/api/staff/checkin-tasks/{tid_a}", headers=admin, json={"active": False})
    b = _new_task(client, admin, g)
    d = client.post(f"/api/checkin/task/{b['token']}", headers=h).json()
    assert d["action"] == "checkin" and "第 2 次" in d["message"]
    rec = _rec_of(db, g, b["id"])
    rec.checkin_at = t0 - timedelta(hours=1)
    db.commit()
    assert client.post(f"/api/checkin/task/{b['token']}",
                       headers=h).json()["action"] == "checkout"
    rec = _rec_of(db, g, b["id"])
    rec.checkout_at = t0
    db.commit()

    info = client.get(f"/api/checkin/task/{b['token']}", headers=h).json()
    assert info["flexible_time"] and info["checkin_count"] == 2
    assert info["checked_in"] and info["checked_out"]

    # 时长两段各按那一轮的实际起止，合计 2 小时
    row = _hours_row(client, admin, act, _vol(db, g).id)
    assert row["pending"] is False and row["auto_checkout"] is False
    assert sorted(p["hours"] for p in row["parts"]) == [1.0, 1.0]
    from backend.models import span_text
    assert {p["time"] for p in row["parts"]} == {
        span_text(t0 - timedelta(hours=2, minutes=30), t0 - timedelta(hours=1, minutes=30)),
        span_text(t0 - timedelta(hours=1), t0)}
    assert row["hours"] == 2.0

    # 我的报名：显示签过 2 次；没有开着的码，就没有「这一轮」
    mine = row_of(client, h, g)
    assert mine["checkin_count"] == 2 and mine["shift"]["flexible_time"] is True


def test_时间灵活场次没签退按那张码的截止兜底并待核(client, admin, db, flex_group):
    act, g, h, token = flex_group
    tid_a = task_id_of(client, admin, act)
    client.post(f"/api/checkin/task/{token}", headers=h)
    rec = _rec_of(db, g, tid_a)
    rec.checkin_at = now() - timedelta(hours=1, minutes=30)
    db.commit()
    _expire(client, admin, tid_a)
    deadline = db.get(CheckinTask, tid_a)
    db.refresh(deadline)
    # 过了截止的码还算开着，同场再开新码要先关掉它
    client.patch(f"/api/staff/checkin-tasks/{tid_a}", headers=admin, json={"active": False})

    # 另开了新码也不影响这一轮：它只能在 A 码上签退，A 已截止
    b = _new_task(client, admin, g)
    row = _hours_row(client, admin, act, _vol(db, g).id)
    assert row["auto_checkout"] is True and row["pending"] is False
    assert row["parts"][0]["time"].endswith(f"{deadline.valid_to:%H:%M}")
    assert not row["parts"][0]["time"].endswith(f"{g.end_time:%H:%M}")

    # 扫新码是新的一轮签到，不是给 A 那轮签退
    assert client.post(f"/api/checkin/task/{b['token']}",
                       headers=h).json()["action"] == "checkin"
    db.expire_all()
    assert db.query(CheckinRecord).filter(CheckinRecord.shift_id == g.id).count() == 2
    row = _hours_row(client, admin, act, _vol(db, g).id)
    assert row["auto_checkout"] is True and row["pending"] is True


def test_时间灵活场次补签落在开着的那张码上(client, admin, db, flex_group):
    act, g, h, token = flex_group
    vol = _vol(db, g)
    tid_a = task_id_of(client, admin, act)
    batch = lambda tid, action: client.post(  # noqa: E731
        f"/api/staff/checkin-tasks/{tid}/batch", headers=admin,
        json={"action": action, "student_ids": [vol.student_id]})

    d = batch(tid_a, "checkin").json()
    assert d["done"] == 1
    assert batch(tid_a, "checkin").json()["skipped"]          # 这张码上已签到
    assert batch(tid_a, "checkout").json()["done"] == 1
    # 码关了就不能往它上面补：要补先开码
    client.patch(f"/api/staff/checkin-tasks/{tid_a}", headers=admin, json={"active": False})
    r = batch(tid_a, "checkin")
    assert r.status_code == 409 and "开启签到码" in r.json()["detail"]
    b = _new_task(client, admin, g)
    assert batch(b["id"], "checkin").json()["done"] == 1
    db.expire_all()
    assert {r.task_id for r in db.query(CheckinRecord)
            .filter(CheckinRecord.shift_id == g.id)} == {tid_a, b["id"]}
    # 到岗大屏按开着的码这一轮显示，另给共签到几次
    board = client.get(f"/api/staff/shifts/{g.id}/board", headers=admin).json()
    assert board["flexible_time"] is True
    (item,) = board["records"]
    assert item["checked_in"] and not item["checkout_at"] and item["checkin_count"] == 2


def test_时间灵活场次时长不能按场次时长固定计(client, admin, db):
    r = client.post("/api/staff/activities", headers=admin,
                    json={"title": f"灵活场次 {uid('t')}", "organizer": "校青协",
                          "intro": "x", "location": "东门", "contact_group_qr": upload_qr(client, admin),
                          "contacts": [{"name": "王", "phone": "13900000000"}],
                          "reg_start": now().isoformat(),
                          "reg_end": (now() + timedelta(days=1)).isoformat()})
    assert r.status_code == 200, r.text
    act_id = r.json()["id"]
    start = now() + timedelta(days=3)
    body = {"name": "长期", "mode": "assign", "capacity": 5, "flexible_time": True,
            "periods": [{"start_time": start.isoformat(),
            "end_time": (start + timedelta(days=30)).isoformat()}]}
    r = client.post(f"/api/staff/activities/{act_id}/shifts", headers=admin,
                    json={**body, "hours_mode": "fixed"})
    assert r.status_code == 400 and "固定" in r.json()["detail"]
    r = client.post(f"/api/staff/activities/{act_id}/shifts", headers=admin, json=body)
    assert r.status_code == 200, r.text
    gid = r.json()["id"]
    r = client.patch(f"/api/staff/shifts/{gid}", headers=admin, json={"hours_mode": "fixed"})
    assert r.status_code == 400
    assert client.patch(f"/api/staff/shifts/{gid}", headers=admin,
                        json={"hours_mode": "none"}).status_code == 200
    # 先改成不灵活，才能固定计
    assert client.patch(f"/api/staff/shifts/{gid}", headers=admin,
                        json={"flexible_time": False,
                              "hours_mode": "fixed"}).status_code == 200
    r = client.patch(f"/api/staff/shifts/{gid}", headers=admin, json={"flexible_time": True})
    assert r.status_code == 400


# ======================= 一张码管好几个岗位 =======================
#
# 岗位自带时段（一岗一场），所以多选岗位的码必然跨场次：对外一张码，库里
# 仍是一行一格（场次, 时段, 岗位），共用一个 code_group。扫码的人报的是
# 自己的岗位，就落到他那一格——时段、可签时间、名单、时长全按那一格算。


def _enroll(db, act, g, pos, sid):
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                      user_id=student_row(db, sid).id, position_id=pos.id,
                      status="enrolled", joined_at=now() - timedelta(days=1)))


@pytest.fixture
def two_pos_act(client, db, admin, take_student):
    """一个活动 + 两个正在进行的场次，各一个岗位、各一名已确认志愿者。"""
    admin_user = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"组码测试 {uid('t')}",
                   intro="x", location="世纪馆", organizer="校青协",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   contact_group_qr="x", status="published",
                   reg_start=now() - timedelta(days=1),
                   reg_end=now() + timedelta(days=1), created_by=admin_user.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin_user.id, added_by=admin_user.id))
    shifts, positions, people = [], [], []
    for i, name in enumerate(("甲场次", "乙场次")):
        g = mk_shift(id=uid("g"), activity_id=act.id, name=name,
                     start_time=now() - timedelta(minutes=20),
                     end_time=now() + timedelta(hours=2), mode="pick", sort=i)
        db.add(g)
        db.flush()
        p = Position(id=uid("p"), shift_id=g.id, name=f"{name[0]}岗位",
                     location="集合点", quota=5, sort=0)
        db.add(p)
        db.flush()
        sid = take_student()
        people.append((login(client, sid), student_row(db, sid)))
        _enroll(db, act, g, p, sid)
        shifts.append(g)
        positions.append(p)
    db.commit()
    return act, shifts, positions, people


def iso_min(t: datetime) -> str:
    """接口里的时间串（到分钟），和 models.iso 一个口径。"""
    return t.isoformat(timespec="minutes")


def make_group(client, admin, act, ids, **body):
    """照前端的路径建一张多岗位共用的码。"""
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                    headers=admin, json={"position_ids": ids, **body})
    assert r.status_code == 200, r.text
    return r.json()


def test_一张码管两个场次的岗位_各记到自己那一格(client, admin, db, two_pos_act):
    """甲岗位的人扫出来的记录在甲的场次和时段上，乙的在乙的——两个人扫的是
    同一串字符，但记的不是同一格。"""
    act, (a, b), (pa, pb), ((ha, ua), (hb, ub)) = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    token = d["token"]
    assert len(d["tasks"]) == 2

    for h in (ha, hb):
        assert client.post(f"/api/checkin/task/{token}",
                           headers=h).json()["action"] == "checkin"
    db.expire_all()
    recs = {r.user_id: r for r in db.query(CheckinRecord)
            .filter(CheckinRecord.activity_id == act.id).all()}
    assert recs[ua.id].shift_id == a.id
    assert recs[ua.id].period_id == a.periods[0].id
    assert recs[ua.id].position_id == pa.id
    assert recs[ub.id].shift_id == b.id
    assert recs[ub.id].period_id == b.periods[0].id
    assert recs[ub.id].position_id == pb.id
    # 两条记录挂在组里各自那一行上，不是都挂在对外那一张上
    assert recs[ua.id].task_id != recs[ub.id].task_id


def test_签到页也按人给出他自己那一格(client, admin, two_pos_act):
    """页面上写的时段、可签时间必须和点下去真正算的那一格是同一个。"""
    act, (a, b), (pa, pb), ((ha, _ua), (hb, _ub)) = two_pos_act
    token = make_group(client, admin, act, [pa.id, pb.id])["token"]
    info_a = client.get(f"/api/checkin/task/{token}", headers=ha).json()
    info_b = client.get(f"/api/checkin/task/{token}", headers=hb).json()
    assert info_a["shift_name"] == a.name and info_a["position"]["name"] == pa.name
    assert info_b["shift_name"] == b.name and info_b["position"]["name"] == pb.name
    assert info_a["period_id"] == a.periods[0].id
    assert info_b["period_id"] == b.periods[0].id


def test_不在这张码里的岗位扫了挡回去(client, admin, db, two_pos_act,
                                 take_student):
    """这张码只管选中的那几个岗位：别的岗位的人扫了，记录就落到不属于他的
    那一格上。完全没报名的人同样挡回去。"""
    act, (a, _b), (pa, pb), _who = two_pos_act
    other = Position(id=uid("p"), shift_id=a.id, name="丙岗位", quota=3, sort=1)
    db.add(other)
    db.flush()
    sid = take_student()
    hc = login(client, sid)
    _enroll(db, act, a, other, sid)
    db.commit()
    token = make_group(client, admin, act, [pa.id, pb.id])["token"]

    r = client.post(f"/api/checkin/task/{token}", headers=hc)
    assert r.status_code == 403 and "不包含您报名的岗位" in r.json()["detail"]
    outsider = login(client, take_student())
    assert client.post(f"/api/checkin/task/{token}",
                       headers=outsider).status_code == 403


@pytest.fixture
def pad45(db):
    """平台设置里把可签时段放宽改成 45 分钟，用完清回去（库是整场测试共用的）。"""
    from backend import rules
    from backend.models import PlatformSetting
    db.merge(PlatformSetting(key="CHECKIN_WINDOW_PAD_MINUTES", value=45))
    db.commit()
    rules.changed()
    yield
    db.query(PlatformSetting).filter(
        PlatformSetting.key == "CHECKIN_WINDOW_PAD_MINUTES").delete()
    db.commit()
    rules.changed()


def test_没手动设时段时整张码一个时段_按最早开始和最晚结束放宽(
        client, admin, db, two_pos_act, pad45):
    """2026-12-31 马霄宇定：可签时段整张码一个，不分项各算各的。默认从所选
    各项最早开始往前、最晚结束往后各放宽平台设置里的分钟数（不写死 30）。"""
    act, (a, b), (pa, pb), ((ha, _ua), (hb, _ub)) = two_pos_act
    b.periods[0].start_time = now() + timedelta(hours=1)
    b.periods[0].end_time = now() + timedelta(hours=5)
    db.commit()
    d = make_group(client, admin, act, [pa.id, pb.id])
    pad = timedelta(minutes=45)
    db.expire_all()
    rows = [db.get(CheckinTask, x["id"]) for x in d["tasks"]]
    assert {(r.valid_from, r.valid_to) for r in rows} == {
        (a.periods[0].start_time - pad, b.periods[0].end_time + pad)}
    # 乙那一段还没开始，但整张码已经开放：乙岗位的人也签得上
    for h in (ha, hb):
        assert client.post(f"/api/checkin/task/{d['token']}",
                           headers=h).json()["action"] == "checkin"
    row = client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                     headers=admin).json()[0]
    assert row["window_varies"] is False
    assert row["valid_from"] == iso_min(a.periods[0].start_time - pad)
    assert row["valid_to"] == iso_min(b.periods[0].end_time + pad)


def test_手动设了时段整张码统一按它算(client, admin, db, two_pos_act):
    """管理者填的那一段就是这张码的那一段：组里每一行都按它，
    明天那一摊今天也签得上（现场把两摊挪到一起了）。"""
    act, (a, b), (pa, pb), ((_ha, _ua), (hb, _ub)) = two_pos_act
    b.periods[0].start_time = now() + timedelta(days=1)
    b.periods[0].end_time = now() + timedelta(days=1, hours=2)
    db.commit()
    f = (now() - timedelta(hours=1)).replace(second=0, microsecond=0)
    t = (now() + timedelta(hours=1)).replace(second=0, microsecond=0)
    d = make_group(client, admin, act, [pa.id, pb.id],
                   valid_from=f.isoformat(), valid_to=t.isoformat())
    db.expire_all()
    rows = [db.get(CheckinTask, x["id"]) for x in d["tasks"]]
    assert {(r.valid_from, r.valid_to) for r in rows} == {(f, t)}
    assert client.post(f"/api/checkin/task/{d['token']}",
                       headers=hb).json()["action"] == "checkin"
    row = client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                     headers=admin).json()[0]
    assert row["window_varies"] is False


def test_改可签时段也是整张码一起改(client, admin, db, two_pos_act):
    act, (_a, _b), (pa, pb), _who = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    f = (now() - timedelta(hours=2)).replace(second=0, microsecond=0)
    t = (now() + timedelta(hours=5)).replace(second=0, microsecond=0)
    r = client.patch(f"/api/staff/checkin-tasks/{d['id']}", headers=admin,
                     json={"valid_from": f.isoformat(), "valid_to": t.isoformat()})
    assert r.status_code == 200, r.text
    db.expire_all()
    rows = [db.get(CheckinTask, x["id"]) for x in d["tasks"]]
    assert {(x.valid_from, x.valid_to) for x in rows} == {(f, t)}


def test_关掉一行等于关掉整张码(client, admin, db, two_pos_act):
    """对外是一张码，开一半关一半的话，现场没人说得清它还能不能扫。"""
    act, (_a, _b), (pa, pb), ((ha, _ua), (hb, _ub)) = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    # 对组里第二行发起关闭，整组都关
    second = d["tasks"][1]["id"]
    assert client.patch(f"/api/staff/checkin-tasks/{second}", headers=admin,
                        json={"active": False}).status_code == 200
    db.expire_all()
    assert not any(db.get(CheckinTask, x["id"]).active for x in d["tasks"])
    for h in (ha, hb):
        r = client.post(f"/api/checkin/task/{d['token']}", headers=h)
        assert r.status_code == 409 and "已关闭" in r.json()["detail"]

    assert client.patch(f"/api/staff/checkin-tasks/{d['id']}", headers=admin,
                        json={"active": True}).status_code == 200
    db.expire_all()
    assert all(db.get(CheckinTask, x["id"]).active for x in d["tasks"])
    assert client.post(f"/api/checkin/task/{d['token']}",
                       headers=hb).json()["action"] == "checkin"


def test_补签落到他在组里那一行(client, admin, db, two_pos_act):
    """补签要和他自己扫出来的记录落在同一格上，否则时长按别人的时段算。"""
    act, (_a, b), (pa, pb), ((_ha, _ua), (_hb, ub)) = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    r = client.post(f"/api/staff/checkin-tasks/{d['id']}/batch", headers=admin,
                    json={"action": "checkin", "student_ids": [ub.student_id]})
    assert r.status_code == 200 and r.json()["done"] == 1
    db.expire_all()
    rec = db.query(CheckinRecord).filter(CheckinRecord.user_id == ub.id).one()
    assert rec.shift_id == b.id and rec.period_id == b.periods[0].id
    assert rec.position_id == pb.id
    assert rec.task_id == next(x["id"] for x in d["tasks"]
                               if x["position_id"] == pb.id)


def test_动态码按组里第一行出(client, admin, db, two_pos_act):
    """那块屏上只有一张码：对组里任一行取码，取到的都是同一张；
    扫它的人照样各记到自己那一格。"""
    act, (_a, b), (pa, pb), ((_ha, _ua), (hb, ub)) = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    codes = {client.get(f"/api/staff/checkin-tasks/{x['id']}/code",
                        headers=admin).json()["code"] for x in d["tasks"]}
    assert len(codes) == 1
    assert client.post(f"/api/checkin/task/{codes.pop()}",
                       headers=hb).json()["action"] == "checkin"
    db.expire_all()
    rec = db.query(CheckinRecord).filter(CheckinRecord.user_id == ub.id).one()
    assert rec.shift_id == b.id


def test_码表把一张码合成一行(client, admin, db, two_pos_act):
    """一组几行对外是一张码：岗位名连起来、人数相加，组内各行放在 members 里。"""
    act, (a, b), (pa, pb), ((ha, _ua), (_hb, _ub)) = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    client.post(f"/api/checkin/task/{d['token']}", headers=ha)

    rows = client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                      headers=admin).json()
    assert len(rows) == 1
    (row,) = rows
    assert row["id"] == d["id"] and row["token"] == d["token"]
    assert row["code_group"] == d["code_group"]
    assert row["position_name"] == f"{pa.name}、{pb.name}"
    assert row["shift_name"] == f"{a.name}、{b.name}"
    assert row["count"] == 1
    assert {m["shift_id"] for m in row["members"]} == {a.id, b.id}


def test_大屏把组里各行的名单合在一起(client, admin, db, two_pos_act):
    """现场盯的是这张码前面排的队，不是某一个岗位。"""
    act, (_a, _b), (pa, pb), ((ha, ua), (_hb, ub)) = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    client.post(f"/api/checkin/task/{d['token']}", headers=ha)

    board = client.get(f"/api/staff/checkin-tasks/{d['id']}/board",
                       headers=admin).json()
    assert board["expected"] == 2 and board["checked"] == 1
    assert {r["name"] for r in board["records"]} == {ua.name, ub.name}
    assert {c["name"] for c in board["positions"]} == {pa.name, pb.name}


def test_定位锚点也是整张码一起设(client, admin, db, two_pos_act):
    """组里一半扫码一半定位的话，志愿者看到的「该怎么签」就各不相同了。"""
    from backend.models import CheckinGeo

    act, (_a, _b), (pa, pb), _who = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    r = client.put(f"/api/staff/checkin-tasks/{d['id']}/geo", headers=admin,
                   json={"lat": LAT, "lng": LNG, "radius_m": 200})
    assert r.status_code == 200, r.text
    ids = [x["id"] for x in d["tasks"]]
    assert db.query(CheckinGeo).filter(CheckinGeo.task_id.in_(ids)).count() == 2
    assert client.delete(f"/api/staff/checkin-tasks/{ids[1]}/geo",
                         headers=admin).status_code == 200
    db.expire_all()
    assert db.query(CheckinGeo).filter(CheckinGeo.task_id.in_(ids)).count() == 0


def test_占位岗位不能进分岗位的码(client, admin, db, two_pos_act):
    """「待分配」不是岗位，是「这一场还没分岗」：那些人扫的是整场统一码。"""
    act, (a, _b), (pa, _pb), _who = two_pos_act
    holder = Position(id=uid("p"), shift_id=a.id, name=Position.PLACEHOLDER_NAME,
                      is_placeholder=True, quota=5, sort=-1)
    db.add(holder)
    db.commit()
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                    headers=admin, json={"position_ids": [pa.id, holder.id]})
    assert r.status_code == 400 and "不是具体岗位" in r.json()["detail"]


# ---------- 多时段的场次：这张码管哪一天那一段 ----------

@pytest.fixture
def multi_period_act(db, admin):
    """一个活动 + 一个两段的场次（今天、后天）+ 一个岗位。"""
    admin_user = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"多段组码 {uid('t')}",
                   intro="x", location="世纪馆", organizer="校青协",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   contact_group_qr="x", status="published",
                   reg_start=now() - timedelta(days=1),
                   reg_end=now() + timedelta(days=1), created_by=admin_user.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin_user.id, added_by=admin_user.id))
    base = now().replace(second=0, microsecond=0)
    g = mk_shift(id=uid("g"), activity_id=act.id, name="两段场次", mode="pick",
                 sort=0, periods=[
                     {"start_time": base + timedelta(hours=1),
                      "end_time": base + timedelta(hours=3)},
                     {"start_time": base + timedelta(days=2),
                      "end_time": base + timedelta(days=2, hours=3)}])
    db.add(g)
    db.flush()
    p = Position(id=uid("p"), shift_id=g.id, name="引导", quota=5, sort=0)
    db.add(p)
    db.commit()
    return act, g, p


def test_多时段的场次按日期取那一段(client, admin, db, multi_period_act):
    act, g, p = multi_period_act
    want = g.periods[1]
    d = make_group(client, admin, act, [p.id],
                   date=f"{want.start_time:%Y-%m-%d}")
    (row,) = d["tasks"]
    task = db.get(CheckinTask, row["id"])
    pad = timedelta(minutes=config.CHECKIN_WINDOW_PAD_MINUTES)
    assert task.period_id == want.id
    assert task.valid_from == want.start_time - pad
    assert task.valid_to == want.end_time + pad


def test_定不出时段就说清是哪个岗位(client, admin, multi_period_act):
    """猜一段出来，现场扫的是哪天的码就没人说得清了。"""
    act, g, p = multi_period_act
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                    headers=admin, json={"position_ids": [p.id]})
    assert r.status_code == 400, r.text
    assert p.name in r.json()["detail"] and "日期" in r.json()["detail"]

    away = (g.periods[1].start_time + timedelta(days=5)).strftime("%Y-%m-%d")
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks",
                    headers=admin, json={"position_ids": [p.id], "date": away})
    assert r.status_code == 400 and "没有服务时段" in r.json()["detail"]


def test_没给日期时按手填的可签时段套那一段(client, admin, db,
                                      multi_period_act):
    """填了后天 9:00~12:00，就是后天那一段——日期已经写在时间里了。"""
    act, g, p = multi_period_act
    want = g.periods[1]
    d = make_group(client, admin, act, [p.id],
                   valid_from=(want.start_time - timedelta(minutes=30)).isoformat(),
                   valid_to=(want.end_time + timedelta(minutes=30)).isoformat())
    (row,) = d["tasks"]
    assert db.get(CheckinTask, row["id"]).period_id == want.id


# ---------- 一张码混着管岗位、统一分配的一批、培训/彩排 ----------

@pytest.fixture
def mixed_targets_act(client, db, admin, take_student):
    """一个活动：即选岗位（一人）、统一分配的一批（一人已分岗、一人还在待分配）、
    培训（一人），都正在进行。"""
    admin_user = db.query(User).filter(User.student_id == ADMIN).one()
    act = Activity(id=uid("act"), title=f"混合签到对象 {uid('t')}",
                   intro="x", location="世纪馆", organizer="校青协",
                   contacts=[{"name": "测试", "phone": "13900000000"}],
                   contact_group_qr="x", status="published",
                   reg_start=now() - timedelta(days=1),
                   reg_end=now() + timedelta(days=1), created_by=admin_user.id)
    db.add(act)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=admin_user.id, added_by=admin_user.id))
    span = {"start_time": now() - timedelta(minutes=20),
            "end_time": now() + timedelta(hours=2)}
    pick = mk_shift(id=uid("g"), activity_id=act.id, name="引导", mode="pick",
                    sort=0, **span)
    batch = mk_shift(id=uid("g"), activity_id=act.id, name="上午场志愿者",
                     mode="assign", sort=1, **span)
    train = mk_shift(id=uid("g"), activity_id=act.id, name="岗前培训",
                     kind="training", mode="pick", hours_mode="checkin",
                     sort=2, **span)
    db.add_all([pick, batch, train])
    db.flush()
    p_pick = Position(id=uid("p"), shift_id=pick.id, name="引导", quota=5, sort=0)
    p_real = Position(id=uid("p"), shift_id=batch.id, name="检票", quota=5, sort=0)
    holder = Position(id=uid("p"), shift_id=batch.id,
                      name=Position.PLACEHOLDER_NAME, is_placeholder=True,
                      quota=5, sort=-1)
    db.add_all([p_pick, p_real, holder])
    db.flush()
    people = {}
    for key, g, pos in (("pick", pick, p_pick), ("placed", batch, p_real),
                        ("waiting", batch, holder), ("train", train, None)):
        sid = take_student()
        db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                          user_id=student_row(db, sid).id,
                          position_id=pos.id if pos else None,
                          status="enrolled", joined_at=now() - timedelta(days=1)))
        people[key] = (login(client, sid), student_row(db, sid))
    db.commit()
    return act, (pick, batch, train), (p_pick, p_real), people


def test_一张码同时管岗位_统一分配的一批和培训(client, admin, db, mixed_targets_act):
    """签到对象可以混着选：统一分配里还没分到岗位的人也能扫这张码，
    每人的记录落在自己那一组上。"""
    act, (pick, batch, train), (p_pick, _p_real), people = mixed_targets_act
    d = make_group(client, admin, act, [p_pick.id],
                   shift_ids=[batch.id, train.id])
    assert len(d["tasks"]) == 3
    whole = [x for x in d["tasks"] if x["position_id"] is None]
    assert {x["shift_id"] for x in whole} == {batch.id, train.id}

    for key in ("pick", "placed", "waiting", "train"):
        h, _u = people[key]
        r = client.post(f"/api/checkin/task/{d['token']}", headers=h)
        assert r.status_code == 200, (key, r.text)
        assert r.json()["action"] == "checkin"
    db.expire_all()
    recs = {r.user_id: r for r in db.query(CheckinRecord)
            .filter(CheckinRecord.activity_id == act.id).all()}
    assert recs[people["pick"][1].id].shift_id == pick.id
    assert recs[people["placed"][1].id].shift_id == batch.id
    assert recs[people["waiting"][1].id].shift_id == batch.id
    assert recs[people["train"][1].id].shift_id == train.id

    rows = client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                      headers=admin).json()
    (row,) = rows
    assert set(row["target_name"].split("、")) == {"上午场志愿者", "岗前培训", "引导"}
    assert row["count"] == 4


def test_整批选了就不用再单选其中的岗位(client, admin, mixed_targets_act):
    """整批和它里面的岗位同时挂上，同一个人在码里有两行，记到哪行说不清。"""
    act, (_pick, batch, _train), (_p_pick, p_real), _people = mixed_targets_act
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks", headers=admin,
                    json={"position_ids": [p_real.id], "shift_ids": [batch.id]})
    assert r.status_code == 400 and "已包含在" in r.json()["detail"]


def test_整组的签到对象只认本活动(client, admin, mixed_targets_act, live_group):
    act, _shifts, (p_pick, _p_real), _people = mixed_targets_act
    _other_act, other_g, _h, _token = live_group
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks", headers=admin,
                    json={"position_ids": [p_pick.id], "shift_ids": [other_g.id]})
    assert r.status_code == 400 and "不属于本活动" in r.json()["detail"]


def test_整组的码和已开的统一码冲突(client, admin, mixed_targets_act):
    """同一段已经有开着的码，再开一张管同一批人的，现场不知道扫哪张。"""
    act, (_pick, batch, _train), _pos, _people = mixed_targets_act
    assert client.post(f"/api/staff/shifts/{batch.id}/checkin-tasks", headers=admin,
                       json={}).status_code == 200
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks", headers=admin,
                    json={"shift_ids": [batch.id]})
    assert r.status_code == 409 and "已经有开启的签到码" in r.json()["detail"]


def test_旧的整场统一码照常列出和扫码(client, admin, db, mixed_targets_act):
    """改版前建的统一码：码表里按那一组的名字称呼，扫码照旧。"""
    act, (_pick, batch, _train), _pos, people = mixed_targets_act
    d = client.post(f"/api/staff/shifts/{batch.id}/checkin-tasks", headers=admin,
                    json={}).json()
    (row,) = client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                        headers=admin).json()
    assert row["mode"] == "shift" and row["target_name"] == batch.name
    h, _u = people["waiting"]
    assert client.post(f"/api/checkin/task/{d['token']}",
                       headers=h).json()["action"] == "checkin"


def test_到场名单按状态再按签到时间排(client, admin, db, live_group, take_student):
    """未签到 → 已到岗 → 已签退 → 已请假；同一状态里先签到的在前。
    请了假又来签到的人按签到状态算。"""
    act, g, _h, _token = live_group
    pos = db.query(Position).filter(Position.shift_id == g.id).one()
    task = db.query(CheckinTask).filter(CheckinTask.shift_id == g.id).first()
    t0 = now() - timedelta(minutes=20)
    people = {}
    # 名字 → (请假, 签到时间相对 t0 的分钟数, 已签退)
    plan = {"未到": (False, None, False), "早到": (False, 0, False),
            "晚到": (False, 5, False), "早退甲": (False, 1, True),
            "早退乙": (False, -3, True), "请假": (True, None, False),
            "请假又来": (True, 2, False)}
    for name, (excused, minute, out) in plan.items():
        u = student_row(db, take_student())
        people[name] = u.student_id
        db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                          user_id=u.id, position_id=pos.id, status="enrolled",
                          excused=excused, joined_at=now() - timedelta(days=1)))
        if minute is not None:
            at = t0 + timedelta(minutes=minute)
            db.add(CheckinRecord(id=uid("rec"), task_id=task.id, activity_id=act.id,
                                 shift_id=g.id, user_id=u.id, period_id=task.period_id,
                                 position_id=pos.id, method="manual", checkin_at=at,
                                 checkout_at=at + timedelta(minutes=10) if out else None))
    db.commit()

    recs = client.get(f"/api/staff/shifts/{g.id}/board", headers=admin).json()["records"]
    order = [r["student_id"] for r in recs]
    status = {r["student_id"]: r["status"] for r in recs}
    ranks = ["absent", "in", "out", "excused"]
    assert [ranks.index(status[s]) for s in order] == sorted(ranks.index(status[s]) for s in order)
    assert status[people["请假又来"]] == "in"
    assert status[people["请假"]] == "excused" and order[-1] == people["请假"]
    pos_of = order.index
    assert pos_of(people["早到"]) < pos_of(people["请假又来"]) < pos_of(people["晚到"])
    assert pos_of(people["早退乙"]) < pos_of(people["早退甲"])


# ======================= 此刻能签什么 =======================
#
# 首页「今天要参加的」卡片、活动详情的签到按钮、「我的报名」置顶的那一行都看
# /api/me/checkin-now 与 checkin.action。它们说「能签」，点下去就得签得成；
# 说「签不了」，签到接口也得挡回来。下面每条都拿真实的签到请求对一遍。

def sign_now(client, h):
    return client.get("/api/me/checkin-now", headers=h).json()


def mine(client, h, g):
    d = sign_now(client, h)
    rows = [x for x in d["items"] if x["enrollment_id"] == row_of(client, h, g)["id"]]
    return rows[0] if rows else None


def test_此刻可签_码开着没签到就是签到(client, live_group):
    _act, g, h, _token = live_group
    it = mine(client, h, g)
    assert it["action"] == "checkin" and it["method"] == "scan"
    assert it["name"] == g.name and it["deadline"]
    assert row_of(client, h, g)["checkin"]["action"] == "checkin"
    # 今天有班：首页卡片里有这一行，码已经开了就不再写「几点开始签到」
    today = [x for x in sign_now(client, h)["today"]
             if x["enrollment_id"] == it["enrollment_id"]]
    assert today and today[0]["action"] == "checkin" and today[0]["sign_from"] is None


def test_此刻可签_签到后十分钟内是等待_之后才是签退(client, db, live_group):
    """签到后球先隐藏（wait），保护窗过了才以签退出现；签退完就没了。"""
    _act, g, h, token = live_group
    assert client.post(f"/api/checkin/task/{token}", headers=h).json()["action"] == "checkin"

    it = mine(client, h, g)
    assert it["action"] == "wait" and it["checkout_from"]
    assert row_of(client, h, g)["checkin"]["action"] == "wait"
    # 和签到接口说的是同一件事：这时扫码会被挡回来
    assert client.post(f"/api/checkin/task/{token}", headers=h).status_code == 409

    _past_checkout_gap(db, g)
    assert mine(client, h, g)["action"] == "checkout"
    assert client.post(f"/api/checkin/task/{token}", headers=h).json()["action"] == "checkout"

    assert mine(client, h, g) is None
    assert row_of(client, h, g)["checkin"]["action"] is None
    today = [x for x in sign_now(client, h)["today"] if x["checkout_at"]]
    assert today, "签退之后首页卡片要写已签退"


def test_此刻可签_过了时段或码关了就不出现(client, admin, db, live_group):
    act, g, h, token = live_group
    task = db.get(CheckinTask, task_id_of(client, admin, act))
    task.valid_to = now() - timedelta(minutes=1)
    db.commit()
    assert mine(client, h, g) is None
    assert client.post(f"/api/checkin/task/{token}", headers=h).status_code == 409

    task.valid_to = now() + timedelta(hours=1)
    task.valid_from = now() + timedelta(minutes=20)
    db.commit()
    assert mine(client, h, g) is None
    today = [x for x in sign_now(client, h)["today"]
             if x["enrollment_id"] == row_of(client, h, g)["id"]]
    assert today[0]["sign_from"], "码还没开时首页卡片写几点开始签到"

    task.valid_from = now() - timedelta(minutes=5)
    task.active = False
    db.commit()
    assert mine(client, h, g) is None


def test_此刻可签_封账的活动不出现(client, db, live_group):
    act, g, h, token = live_group
    assert mine(client, h, g) is not None
    a = db.get(Activity, act.id)
    a.hours_locked_at = now()
    db.commit()
    assert mine(client, h, g) is None
    assert client.post(f"/api/checkin/task/{token}", headers=h).status_code == 409


def test_此刻可签_定位岗位给定位且点了就能签(client, admin, live_group):
    act, g, h, _token = live_group
    mark_geo(client, admin, act)
    it = mine(client, h, g)
    assert it["method"] == "geo" and it["action"] == "checkin"
    d = geo_post(client, h, it["enrollment_id"]).json()
    assert d["action"] == "checkin"
    assert mine(client, h, g)["action"] == "wait"


def test_此刻可签_只看自己的报名(client, live_group, take_student):
    _act, g, _h, _token = live_group
    other = login(client, take_student())
    d = sign_now(client, other)
    assert all(x["activity_id"] != g.activity_id for x in d["items"] + d["today"])


def test_此刻可签_别的岗位的码不算(client, admin, db, live_group):
    """这一场只有别的岗位开了码：resolve_slot 会退到那张，但扫了只会被挡回来。"""
    act, g, h, _token = live_group
    for x in db.query(CheckinTask).filter(CheckinTask.shift_id == g.id):
        x.active = False
    other = Position(id=uid("p"), shift_id=g.id, name="别的岗位",
                     location="集合点", quota=5, sort=1)
    db.add(other)
    db.flush()
    db.add(CheckinTask(id=uid("ck"), activity_id=act.id, shift_id=g.id,
                       period_id=g.sorted_periods()[0].id, position_id=other.id,
                       mode="position", token=new_checkin_token(), active=True,
                       created_by=admin_user_id(db)))
    db.commit()
    assert mine(client, h, g) is None


def admin_user_id(db):
    return db.query(User).filter(User.student_id == ADMIN).one().id


def test_失败提示不再各自叫人找负责人(client, admin, live_group):
    """补签那句由前端弹窗统一加在末尾，接口原话里不再重复。"""
    act, g, h, _token = live_group
    mark_geo(client, admin, act)
    enr = row_of(client, h, g)["id"]
    far = geo_post(client, h, enr, lat=LAT + 0.01).json()["detail"]
    assert far.endswith("请到岗位上再签。") and "负责人" not in far
    blur = geo_post(client, h, enr, accuracy=900).json()["detail"]
    assert blur.endswith("请到空旷处或窗边重试。") and "负责人" not in blur


def test_到场名单在后端筛选_超过上限的人也搜得到(client, admin, db, live_group,
                                       take_student, monkeypatch):
    """名单只回前几行时，排在后面的人照样能按姓名、学号、状态找到；
    统计和各状态人数按整份名单算，不随筛选变。"""
    from backend.routers import staff_ops
    act, g, _h, _token = live_group
    pos = db.query(Position).filter(Position.shift_id == g.id).one()
    sids = []
    for i in range(4):
        u = student_row(db, take_student())
        sids.append(u.student_id)
        db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                          user_id=u.id, position_id=pos.id, status="enrolled",
                          excused=(i == 3), joined_at=now() - timedelta(days=1)))
    db.commit()
    url = f"/api/staff/shifts/{g.id}/board"
    full = client.get(url, headers=admin).json()
    total = full["total"]
    assert total >= 4 and full["matched"] == total

    r = client.get(url, params={"limit": 1}, headers=admin).json()
    assert len(r["records"]) == 1 and r["matched"] == total
    assert r["status_counts"] == full["status_counts"]
    last = full["records"][-1]["student_id"]
    r = client.get(url, params={"limit": 1, "q": last}, headers=admin).json()
    assert [x["student_id"] for x in r["records"]] == [last] and r["matched"] == 1
    r = client.get(url, params={"status": "excused"}, headers=admin).json()
    assert sids[3] in {x["student_id"] for x in r["records"]}
    assert all(x["status"] == "excused" for x in r["records"])
    assert r["total"] == total and r["expected"] == full["expected"]
    r = client.get(url, params={"position": "不存在的岗位"}, headers=admin).json()
    assert r["records"] == [] and r["matched"] == 0
    assert client.get(url, params={"limit": staff_ops.BOARD_ROWS_MAX + 1},
                      headers=admin).status_code == 422


# ======================= 调整签到对象 =======================
# 2026-12-31 马霄宇定：一张码生成后可以加项、移除项，二维码不变；加项守
# 「一个岗位只能有一张开着的码」；移除项里有人没签退要先确认；至少留一项。

def set_members(client, admin, tid, position_ids=(), shift_ids=(), **extra):
    return client.put(f"/api/staff/checkin-tasks/{tid}/members", headers=admin,
                      json={"position_ids": list(position_ids),
                            "shift_ids": list(shift_ids), **extra})


def _signed_long_ago(db, user_id):
    """把签到时间往回拨过保护窗，第二扫才算签退。"""
    rec = db.query(CheckinRecord).filter(CheckinRecord.user_id == user_id).one()
    rec.checkin_at = now() - timedelta(minutes=config.CHECKOUT_MIN_GAP_MINUTES + 1)
    db.commit()


def test_多选生成_岗位和培训一起选(client, admin, db, two_shift_act):
    act, am, train = two_shift_act
    pos = db.query(Position).filter(Position.shift_id == am.id).one()
    r = client.post(f"/api/staff/activities/{act.id}/checkin-tasks", headers=admin,
                    json={"position_ids": [pos.id], "shift_ids": [train.id]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert len(d["tasks"]) == 2
    rows = client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                      headers=admin).json()
    assert len(rows) == 1 and len(rows[0]["members"]) == 2
    assert rows[0]["token"] == d["token"]


def test_移除一项后二维码不变_被移除的人不能再用这张码签(client, admin, db, two_pos_act):
    act, (_a, _b), (pa, pb), ((ha, _ua), (hb, _ub)) = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    # 移除的恰好是组里第一行（决定二维码的那一行）
    r = set_members(client, admin, d["id"], [pb.id])
    assert r.status_code == 200 and r.json()["ok"], r.text
    r = client.post(f"/api/checkin/task/{d['token']}", headers=ha)
    assert r.status_code == 403 and "不包含您报名的岗位" in r.json()["detail"]
    # 留下的那一项照样扫同一张码
    assert client.post(f"/api/checkin/task/{d['token']}",
                       headers=hb).json()["action"] == "checkin"
    rows = client.get(f"/api/staff/activities/{act.id}/checkin-tasks",
                      headers=admin).json()
    assert len(rows) == 1 and rows[0]["token"] == d["token"]
    assert [m["position_name"] for m in rows[0]["members"]] == [pb.name]
    # 对留下的那一行取动态码，跟原来是同一张
    code = client.get(f"/api/staff/checkin-tasks/{rows[0]['id']}/code",
                      headers=admin).json()["code"]
    code2 = client.get(f"/api/staff/checkin-tasks/{d['id']}/code",
                       headers=admin).json()["code"]
    assert code == code2


def test_移除后该项能另开一张码(client, admin, db, two_pos_act):
    """abc 一张码，移除 a，再单独给 a 开一张。"""
    act, (_a, _b), (pa, pb), _who = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    assert client.post(f"/api/staff/activities/{act.id}/checkin-tasks", headers=admin,
                       json={"position_ids": [pa.id]}).status_code == 409
    assert set_members(client, admin, d["id"], [pb.id]).json()["ok"]
    assert client.post(f"/api/staff/activities/{act.id}/checkin-tasks", headers=admin,
                       json={"position_ids": [pa.id]}).status_code == 200


def test_加项受一岗一码限制(client, admin, db, two_pos_act):
    act, (_a, _b), (pa, pb), ((ha, _ua), _whob) = two_pos_act
    d = make_group(client, admin, act, [pb.id])
    other = make_group(client, admin, act, [pa.id])
    assert set_members(client, admin, d["id"], [pa.id, pb.id]).status_code == 409
    # 关掉另一张就能加；加上的项沿用这张码的可签时段，扫同一张码能签
    client.patch(f"/api/staff/checkin-tasks/{other['id']}", headers=admin,
                 json={"active": False})
    r = set_members(client, admin, d["id"], [pa.id, pb.id])
    assert r.status_code == 200 and r.json()["ok"], r.text
    db.expire_all()
    rows = (db.query(CheckinTask)
            .filter(CheckinTask.code_group == d["code_group"]).all())
    assert len(rows) == 2 and len({(x.valid_from, x.valid_to) for x in rows}) == 1
    assert all(x.active for x in rows)
    assert client.post(f"/api/checkin/task/{d['token']}",
                       headers=ha).json()["action"] == "checkin"


def test_加项沿用定位签到(client, admin, db, two_pos_act):
    from backend.models import CheckinGeo
    act, (_a, _b), (pa, pb), _who = two_pos_act
    d = make_group(client, admin, act, [pb.id])
    r = client.put(f"/api/staff/checkin-tasks/{d['id']}/geo", headers=admin,
                   json={"lat": LAT, "lng": LNG, "accuracy": 8, "radius_m": 200})
    assert r.status_code == 200, r.text
    assert set_members(client, admin, d["id"], [pa.id, pb.id]).json()["ok"]
    db.expire_all()
    rows = (db.query(CheckinTask)
            .filter(CheckinTask.code_group == d["code_group"]).all())
    assert len(rows) == 2
    assert all(db.query(CheckinGeo).filter(CheckinGeo.task_id == x.id).count() == 1
               for x in rows)


def test_至少留一项(client, admin, two_pos_act):
    act, (_a, _b), (pa, pb), _who = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    r = set_members(client, admin, d["id"], [])
    assert r.status_code == 400 and "至少保留一个签到对象" in r.json()["detail"]


def test_移除的项有人未签退_先回人数_确认后移除_新码上能签退(
        client, admin, db, two_pos_act):
    act, (_a, _b), (pa, pb), ((ha, ua), _whob) = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    assert client.post(f"/api/checkin/task/{d['token']}",
                       headers=ha).json()["action"] == "checkin"

    r = set_members(client, admin, d["id"], [pb.id]).json()
    assert r["ok"] is False and r["need_confirm"]
    assert r["open"] == [{"label": pa.name, "count": 1}]
    db.expire_all()
    assert all(x.removed_at is None for x in db.query(CheckinTask)
               .filter(CheckinTask.code_group == d["code_group"]))

    assert set_members(client, admin, d["id"], [pb.id], confirm=True).json()["ok"]
    _signed_long_ago(db, ua.id)
    new = make_group(client, admin, act, [pa.id])
    r = client.post(f"/api/checkin/task/{new['token']}", headers=ha).json()
    assert r["action"] == "checkout", r
    db.expire_all()
    recs = db.query(CheckinRecord).filter(CheckinRecord.user_id == ua.id).all()
    assert len(recs) == 1 and recs[0].checkout_at is not None


def test_时间灵活的岗位移除后在新码上签退接上原来那一轮(
        client, admin, db, two_pos_act):
    """时间灵活的场次一张码一轮；但移除时说好了到新码上签退，不能另起一轮。"""
    act, (a, _b), (pa, pb), ((ha, ua), _whob) = two_pos_act
    a.flexible_time = True
    db.commit()
    d = make_group(client, admin, act, [pa.id, pb.id])
    assert client.post(f"/api/checkin/task/{d['token']}",
                       headers=ha).json()["action"] == "checkin"
    assert set_members(client, admin, d["id"], [pb.id], confirm=True).json()["ok"]
    _signed_long_ago(db, ua.id)
    new = make_group(client, admin, act, [pa.id])
    assert client.post(f"/api/checkin/task/{new['token']}",
                       headers=ha).json()["action"] == "checkout"
    db.expire_all()
    assert db.query(CheckinRecord).filter(CheckinRecord.user_id == ua.id).count() == 1


def test_移除后再加回来_接着用原来那一行(client, admin, db, two_pos_act):
    act, (_a, _b), (pa, pb), _who = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    assert set_members(client, admin, d["id"], [pb.id]).json()["ok"]
    assert set_members(client, admin, d["id"], [pa.id, pb.id]).json()["ok"]
    db.expire_all()
    rows = (db.query(CheckinTask)
            .filter(CheckinTask.code_group == d["code_group"]).all())
    assert len(rows) == 2 and all(x.removed_at is None and x.active for x in rows)


def test_重新开启整张码不会把移除的项也打开(client, admin, db, two_pos_act):
    act, (_a, _b), (pa, pb), _who = two_pos_act
    d = make_group(client, admin, act, [pa.id, pb.id])
    assert set_members(client, admin, d["id"], [pb.id]).json()["ok"]
    keep = d["tasks"][1]["id"]
    for want in (False, True):
        assert client.patch(f"/api/staff/checkin-tasks/{keep}", headers=admin,
                            json={"active": want}).status_code == 200
    db.expire_all()
    removed = db.get(CheckinTask, d["id"])
    assert removed.removed_at is not None and not removed.active
