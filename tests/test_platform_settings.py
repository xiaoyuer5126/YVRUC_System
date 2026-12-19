"""平台设置：管理员改业务规则，改了立即生效；越界被拒；非管理员 403；改动进操作日志。"""
from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlencode

import pytest

from backend import config, oplog, rules
from backend.models import PlatformSetting, now
from conftest import ADMIN, INITIATOR, QINGXIE, login


@pytest.fixture(autouse=True)
def default_settings(db):
    """每个用例从「全部默认值」开始，结束后也清回去：库是整个测试会话共用的。"""
    db.query(PlatformSetting).delete()
    db.commit()
    rules.changed()
    yield
    db.query(PlatformSetting).delete()
    db.commit()
    rules.changed()


def _put(client, headers, **values):
    return client.put("/api/staff/settings", headers=headers, json={"values": values})


def _items(client, headers) -> dict:
    d = client.get("/api/staff/settings", headers=headers).json()
    return {it["key"]: it for it in d["items"]}


def test_没改过的项按默认值(client, admin):
    items = _items(client, admin)
    assert set(items) == set(rules.BY_KEY)
    assert items["PROMOTE_CONFIRM_HOURS"]["value"] == config.PROMOTE_CONFIRM_HOURS
    assert items["VIOLATION_LATE"]["value"] == config.VIOLATION_WEIGHTS["late"]
    assert all(it["value"] == it["default"] and it["updated_at"] is None
               for it in items.values())


def test_只有管理员能看能改(client, admin):
    for sid in (INITIATOR, QINGXIE):      # 张远航是会长团，也不行
        h = login(client, sid)
        assert client.get("/api/staff/settings", headers=h).status_code == 403
        assert _put(client, h, URGENT_LIMIT=8).status_code == 403
    # 管理员切到别的身份视角也不行：权限跟着当前身份走
    assert _put(client, {**admin, "X-Identity": "initiator"},
                URGENT_LIMIT=8).status_code == 403
    assert rules.URGENT_LIMIT == config.URGENT_LIMIT


def test_越界和不认识的项被拒_什么都不落库(client, admin, db):
    hi = rules.BY_KEY["PROMOTE_CONFIRM_HOURS"].hi
    for body in ({"PROMOTE_CONFIRM_HOURS": hi + 1},
                 {"PROMOTE_CONFIRM_HOURS": 0},
                 {"VIOLATION_LATE": -1},
                 {"NO_SUCH_RULE": 1},
                 # 一批里有一项越界，整批都不改
                 {"URGENT_LIMIT": 8, "SCORE_BASE": 5}):
        r = _put(client, admin, **body)
        assert r.status_code == 400, (body, r.text)
    # 不是整数
    for bad in (1.5, "3", True, None):
        assert _put(client, admin, URGENT_LIMIT=bad).status_code == 422, bad
    assert db.query(PlatformSetting).count() == 0
    assert rules.URGENT_LIMIT == config.URGENT_LIMIT


def test_几项之间的约束(client, admin):
    assert _put(client, admin, LOCK_HOURS_DEFAULT=30, LOCK_HOURS_MAX=24).status_code == 400
    assert _put(client, admin, GEO_RADIUS_DEFAULT_M=5000,
                GEO_RADIUS_MAX_M=3000).status_code == 400
    assert _put(client, admin, PROMOTE_QUIET_START=20,
                PROMOTE_QUIET_END=20).status_code == 400
    assert _put(client, admin, SCORE_ALERT_BELOW=90, SCORE_BASE=80).status_code == 400
    # 只改上限、把已有的默认值挤出去，也算违反
    assert _put(client, admin, LOCK_HOURS_MAX=6).status_code == 400
    # 两项一起改到合法的组合就行
    assert _put(client, admin, LOCK_HOURS_DEFAULT=6, LOCK_HOURS_MAX=6).status_code == 200


def test_改了立即生效_前端常量跟着变(client, admin, take_student):
    r = _put(client, admin, PROMOTE_CONFIRM_HOURS=4, LOCK_HOURS_MAX=96,
             GEO_RADIUS_MAX_M=5000, PROMOTE_QUIET_START=22, PROMOTE_QUIET_END=7)
    assert r.status_code == 200, r.text
    items = {it["key"]: it for it in r.json()["items"]}
    assert items["PROMOTE_CONFIRM_HOURS"]["value"] == 4
    assert items["PROMOTE_CONFIRM_HOURS"]["updated_by_name"]
    me = login(client, take_student())
    got = client.get("/api/auth/constants", headers=me).json()["rules"]
    assert got["confirm_hours"] == 4
    # 活动详情页的报名规则提示按这两项显示确认时长和夜间不计时起止
    assert got["confirm_quiet"] == [22, 7]
    assert got["lock_hours_max"] == 96
    assert got["geo_radius"][2] == 5000


def test_改回默认值就删掉那一行(client, admin, db):
    assert _put(client, admin, URGENT_LIMIT=8).status_code == 200
    assert db.query(PlatformSetting).count() == 1
    assert _put(client, admin, URGENT_LIMIT=config.URGENT_LIMIT).status_code == 200
    db.expire_all()
    assert db.query(PlatformSetting).count() == 0
    assert _items(client, admin)["URGENT_LIMIT"]["updated_at"] is None


def test_反馈频率跟着设置走(client, admin, take_student):
    assert _put(client, admin, FEEDBACK_PER_HOUR=1).status_code == 200
    me = login(client, take_student())
    send = lambda text: client.post("/api/feedback", headers=me,  # noqa: E731
                                    data={"content": text}, files=[])
    assert send("页面按钮点了没反应").status_code == 200
    assert send("又一处按钮没反应").status_code == 429


def test_改违规分值_历史分按新分值重算(client, admin, enrolled_activity):
    """提示分是现算的：先登记违规、后改分值，档案上的分数按新分值算。"""
    act, _shift, u = enrolled_activity
    r = client.post("/api/staff/violations", headers=admin,
                    json={"user_id": u.id, "activity_id": act.id, "kind": "late",
                          "detail": "演示", "confirm_duplicate": True})
    assert r.status_code == 200, r.text

    def score():
        d = client.get(f"/api/staff/users/{u.id}/archive", headers=admin).json()
        return d["score"]

    assert score()["score"] == config.SCORE_BASE - config.VIOLATION_WEIGHTS["late"]
    assert _put(client, admin, VIOLATION_LATE=3).status_code == 200
    assert score()["score"] == config.SCORE_BASE - 3
    # 分数线也跟着变：提到 98 分以下挂感叹号，97 分就挂上
    assert score()["score_alert"] is False
    assert _put(client, admin, SCORE_ALERT_BELOW=98).status_code == 200
    assert score()["score_alert"] is True


def test_别的进程看版本号换新值(db, monkeypatch):
    """模拟另一个进程：它的缓存里还是旧值，库和 Redis 版本号已经被别人改了。"""
    assert rules.CLAIM_PER_HOUR == config.CLAIM_PER_HOUR      # 缓存住默认值
    db.add(PlatformSetting(key="CLAIM_PER_HOUR", value=9))
    db.commit()
    # 只换 Redis 上的版本号、不动本进程缓存，就是别的进程保存后的样子
    rules._redis.set(rules.VERSION_KEY, "another-process")
    # 没到下次检查的时间，还用着缓存
    monkeypatch.setattr(rules, "_checked_at", rules.time.monotonic())
    assert rules.CLAIM_PER_HOUR == config.CLAIM_PER_HOUR
    # 到了检查的时间，发现版本号变了，重读库
    monkeypatch.setattr(rules, "_checked_at", 0.0)
    assert rules.CLAIM_PER_HOUR == 9


def test_修改进操作日志_写明改了什么(client, admin):
    since = (now() - timedelta(seconds=1)).isoformat(timespec="seconds")
    assert _put(client, admin, URGENT_LIMIT=8).status_code == 200
    oplog.flush()
    q = urlencode({"start": since, "person": ADMIN, "kind": "update"})
    rows = client.get(f"/api/staff/oplogs?{q}", headers=admin).json()["items"]
    hit = [r for r in rows if r["path"] == "/api/staff/settings"]
    assert hit, rows
    assert f"{config.URGENT_LIMIT}→8" in str(hit[0])


def test_前端用到的签到放宽等设置随接口下发(client, admin, take_student):
    """生成签到码弹窗的预填和说明按 checkin_window_pad_minutes 算；以前前端写死 30，
    改了设置也不生效。报名提醒提前量、补登单条上限同样从这里取。"""
    me = login(client, take_student())
    got = client.get("/api/auth/constants", headers=me).json()["rules"]
    assert got["checkin_window_pad_minutes"] == config.CHECKIN_WINDOW_PAD_MINUTES
    assert got["reg_reminder_minutes"] == config.REG_REMINDER_MINUTES
    assert got["claim_hours_max"] == config.CLAIM_HOURS_MAX
    assert _put(client, admin, CHECKIN_WINDOW_PAD_MINUTES=15, REG_REMINDER_MINUTES=10,
                CLAIM_HOURS_MAX=12).status_code == 200
    got = client.get("/api/auth/constants", headers=me).json()["rules"]
    assert got["checkin_window_pad_minutes"] == 15
    assert got["reg_reminder_minutes"] == 10
    assert got["claim_hours_max"] == 12
    assert _put(client, admin, CHECKIN_WINDOW_PAD_MINUTES=0).status_code == 200
    got = client.get("/api/auth/constants", headers=me).json()["rules"]
    assert got["checkin_window_pad_minutes"] == 0
