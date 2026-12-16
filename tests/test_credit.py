"""学分认定：批次与名单、扫码导入与身份比对、判定规则、特殊情况处理、权限、导出。

志愿北京一律打桩（monkeypatch backend.bv2008 的函数），不出网。
"""
from __future__ import annotations

import io
import itertools
import secrets
from datetime import date, timedelta

import pytest
from openpyxl import load_workbook

from backend import bv2008, credit
from backend.bv2008 import Profile, Record
from backend.models import (AuditLog, BvBinding, CreditBatch, CreditRecord, User,
                            now)
from conftest import ADMIN, INITIATOR, dl_url, inbox, login, student_row

_seq = itertools.count(1)


def _rec(rid, *, day="2025-10-19", hours=4.0, state="3", name="活动"):
    return Record(record_id=rid, activity_id="a" + rid, activity_name=name,
                  org_name="校青协", service_date=date.fromisoformat(day),
                  activity_end=None, hours=hours, notes="", record_type="2",
                  state=state, publicity="1", updated_at=None)


def _profile_of(u: User, **kw) -> Profile:
    card = u.id_card
    base = dict(uid=str(900000000 + secrets.randbelow(10 ** 8)), masked_name="*" + u.name[1:],
                masked_cert=card[0] + "*" * 16 + card[-1], cert_type="111",
                birthdate=card[6:14], gender=u.gender, verified=True)
    base.update(kw)
    return Profile(**base)


class FakeBV:
    """一个学生扫码要走的志愿北京调用，按用例需要装好资料和明细。"""

    def __init__(self, monkeypatch):
        self.profile: Profile | None = None
        self.records: list[Record] = []
        self.proof_name = ""
        self.proof_calls = 0
        self.code = f"code{next(_seq)}"
        monkeypatch.setattr(bv2008, "create_login_qr",
                            lambda: bv2008.LoginQR(self.code, "https://example.test/qr"))
        monkeypatch.setattr(bv2008, "check_login", lambda code: ("confirmed", "TOKEN"))
        monkeypatch.setattr(bv2008, "fetch_profile", lambda token: self.profile)
        monkeypatch.setattr(bv2008, "fetch_records", lambda token: list(self.records))

        def proof(token):
            self.proof_calls += 1
            return self.proof_name
        monkeypatch.setattr(bv2008, "fetch_proof_name", proof)

    def scan(self, client, headers):
        """出码再确认，返回确认那一次的响应。每次扫码换一个码。"""
        self.code = f"code{next(_seq)}"
        r = client.post("/api/credit/qr", headers=headers)
        assert r.status_code == 200, r.text
        assert "<svg" in r.json()["svg"]
        return client.post("/api/credit/qr/check", headers=headers)


@pytest.fixture
def bv(monkeypatch):
    return FakeBV(monkeypatch)


def _batch(client, admin, **rules):
    body = {"name": f"2026届学分认定{next(_seq)}", "range_start": "2023-09-01",
            "range_end": "2027-07-01", "deadline": "",
            "rules": {"count_on": True, "count": 2, "hours_on": True, "hours": 10,
                      "single_on": False, "single_hours": 0, "single_times": 0}}
    body["rules"].update(rules)
    r = client.post("/api/credit/admin/batches", headers=admin, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _open(client, admin, batch, *student_ids):
    if student_ids:
        r = client.post(f"/api/credit/admin/batches/{batch['id']}/students",
                        headers=admin, json={"student_ids": list(student_ids)})
        assert r.status_code == 200, r.text
    r = client.post(f"/api/credit/admin/batches/{batch['id']}/open", headers=admin)
    assert r.status_code == 200, r.text
    return r.json()


def test_扫码导入_比对通过即绑定_按规则判定(client, db, bv, take_student, admin):
    sid = take_student()
    batch = _batch(client, admin)
    _open(client, admin, batch, sid)
    me = login(client, sid)
    assert client.get("/api/credit/me", headers=me).json()["state"] == "open"
    # 开放时发了通知
    assert inbox(db, sid, "学分认定已开放")

    u = student_row(db, sid)
    bv.profile = _profile_of(u)
    bv.records = [_rec("1", hours=6), _rec("2", hours=3),
                  # 入学前：显示、不计入
                  _rec("3", day="2022-10-09", hours=2),
                  # 状态不是 3：不计入
                  _rec("4", hours=5, state="2")]
    r = bv.scan(client, me)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "done" and out["total"] == 4 and out["in_range"] == 3
    reasons = {x["hours"]: x["not_counted"] for x in out["records"]}
    assert reasons == {6: "", 3: "", 2: "不在认定范围", 5: "待核实"}
    assert out["verdict"] == {"counted": 2, "hours": 9, "single": 0, "passed": False,
                              "short": "1 小时", "gaps": [["hours", 1, None]]}
    db.expire_all()
    assert db.get(BvBinding, u.id).bv_uid == bv.profile.uid
    listed = client.get(f"/api/credit/admin/batches/{batch['id']}/students",
                        headers=admin, params={"q": sid}).json()["items"]
    assert listed[0]["reason"] == "还差 1 小时"
    # 有内地身份证的不调证明接口
    assert bv.proof_calls == 0


def test_重导覆盖_保留管理员的排除_手动条目不动(client, db, bv, take_student, admin):
    sid = take_student()
    batch = _batch(client, admin)
    _open(client, admin, batch, sid)
    me = login(client, sid)
    bv.profile = _profile_of(student_row(db, sid))
    bv.records = [_rec("11", hours=6), _rec("12", hours=6)]
    assert bv.scan(client, me).status_code == 200

    person = client.get(f"/api/credit/admin/batches/{batch['id']}/people/{sid}",
                        headers=admin).json()
    rid = next(x["id"] for x in person["records"] if x["bv_record_id"] == "12")
    r = client.post(f"/api/credit/admin/records/{rid}/exclude", headers=admin,
                    json={"reason": "主办方重复录入"})
    assert r.status_code == 200 and r.json()["verdict"]["counted"] == 1
    r = client.post(f"/api/credit/admin/batches/{batch['id']}/people/{sid}/records",
                    headers=admin, json={"activity_name": "平台内活动", "service_date":
                                         "2026-11-28", "hours": 3, "reason": "外联未录入"})
    assert r.status_code == 200 and r.json()["verdict"]["counted"] == 2

    bv.records = [_rec("12", hours=6), _rec("13", hours=2)]
    out = bv.scan(client, me).json()
    assert out["import_count"] == 2
    got = {(x["source"], x["hours"], x["counted"]) for x in out["records"]}
    assert got == {("bv", 6, False), ("bv", 2, True), ("manual", 3, True)}


def test_比对不通过不绑定_留痕(client, db, bv, take_student, admin):
    sid = take_student()
    batch = _batch(client, admin)
    _open(client, admin, batch, sid)
    me = login(client, sid)
    u = student_row(db, sid)
    bv.profile = _profile_of(u, birthdate="19990101")
    r = bv.scan(client, me)
    assert r.status_code == 400
    assert "不一致" in r.json()["detail"]
    db.expire_all()
    assert db.get(BvBinding, u.id) is None
    log = db.query(AuditLog).filter_by(action="credit_bind_fail", target_id=u.id).one()
    assert "出生日期" in log.summary


def test_未实名不能绑定(client, db, bv, take_student, admin):
    sid = take_student()
    _open(client, admin, _batch(client, admin), sid)
    bv.profile = _profile_of(student_row(db, sid), verified=False)
    r = bv.scan(client, login(client, sid))
    assert r.status_code == 400 and "实名" in r.json()["detail"]


def test_志愿北京账号只能绑一个人_换账号要找管理员(client, db, bv, take_student, admin):
    a, b = take_student(), take_student()
    batch = _batch(client, admin)
    _open(client, admin, batch, a, b)
    pa = _profile_of(student_row(db, a))
    bv.profile = pa
    assert bv.scan(client, login(client, a)).status_code == 200
    # b 拿 a 的志愿北京账号来扫
    r = bv.scan(client, login(client, b))
    assert r.status_code == 400 and "已被其他同学绑定" in r.json()["detail"]
    # a 换了另一个志愿北京账号
    bv.profile = _profile_of(student_row(db, a))
    r = bv.scan(client, login(client, a))
    assert r.status_code == 400 and "暂不支持绑定新账号" in r.json()["detail"]


def test_无内地身份证_比性别和证明里的姓名(client, db, bv, take_student, admin):
    sid = take_student()
    u = student_row(db, sid)
    u.no_mainland_id, u.id_card, u.name = True, "", "Anna Smith"
    db.commit()
    _open(client, admin, _batch(client, admin), sid)
    me = login(client, sid)
    bv.profile = Profile(uid=str(800000000 + secrets.randbelow(10 ** 8)), masked_name="*nna Smith",
                         masked_cert="E*******1", cert_type="414", birthdate="",
                         gender=u.gender, verified=True)
    bv.proof_name = "Anna Lee"
    assert bv.scan(client, me).status_code == 400
    bv.proof_name = "Anna Smith"
    assert bv.scan(client, me).status_code == 200
    assert bv.proof_calls == 2


def test_不在名单内与已结束(client, db, bv, take_student, admin):
    sid, other = take_student(), take_student()
    batch = _batch(client, admin)
    _open(client, admin, batch, other)
    me = login(client, sid)
    assert client.get("/api/credit/me", headers=me).json()["state"] == "not_listed"
    assert client.post("/api/credit/qr", headers=me).status_code == 403

    r = client.post(f"/api/credit/admin/batches/{batch['id']}/close", headers=admin)
    assert r.status_code == 200
    you = login(client, other)
    assert client.get("/api/credit/me", headers=you).json()["state"] == "ended"
    assert client.post("/api/credit/qr", headers=you).status_code == 409


def test_过了截止时间按已结束算_定时任务关闭(client, db, take_student, admin):
    sid = take_student()
    batch = _batch(client, admin)
    _open(client, admin, batch, sid)
    row = db.get(CreditBatch, batch["id"])
    row.deadline = now() - timedelta(minutes=1)
    db.commit()
    assert client.get("/api/credit/me", headers=login(client, sid)).json()["state"] == "ended"
    assert credit.close_due_batches(db) >= 1
    db.expire_all()
    assert db.get(CreditBatch, batch["id"]).status == "closed"


def test_截止前提醒只发给没导入的_只发一次(client, db, bv, take_student, admin):
    a, b = take_student(), take_student()
    batch = _batch(client, admin)
    _open(client, admin, batch, a, b)
    bv.profile = _profile_of(student_row(db, a))
    assert bv.scan(client, login(client, a)).status_code == 200
    row = db.get(CreditBatch, batch["id"])
    row.deadline = now() + timedelta(days=1)
    db.commit()
    credit.remind_before_deadline(db)
    credit.remind_before_deadline(db)
    assert len(inbox(db, b, "学分认定即将截止")) == 1
    assert inbox(db, a, "学分认定即将截止") == []


def test_通配写法_预览与按位匹配(client, db, take_student, admin):
    sids = [take_student() for _ in range(3)]
    batch = _batch(client, admin)
    pattern = sids[0][:-1] + "*"
    want = sorted(s for s in sids if s[:-1] == sids[0][:-1])
    r = client.post(f"/api/credit/admin/batches/{batch['id']}/students/preview",
                    headers=admin, json={"pattern": pattern})
    assert r.status_code == 200
    assert set(want) <= set(r.json()["sample"]) or r.json()["count"] > 20
    r = client.post(f"/api/credit/admin/batches/{batch['id']}/students/pattern",
                    headers=admin, json={"pattern": pattern})
    assert r.json()["changed"] >= len(want)
    listed = client.get(f"/api/credit/admin/batches/{batch['id']}/students",
                        headers=admin, params={"q": sids[0]}).json()
    assert [x["student_id"] for x in listed["items"]] == [sids[0]]
    # 位数不同的不命中：* 只代表一位
    r = client.post(f"/api/credit/admin/batches/{batch['id']}/students/preview",
                    headers=admin, json={"pattern": sids[0] + "*"})
    assert sids[0] not in r.json()["sample"]
    # 移除按名单算
    r = client.post(f"/api/credit/admin/batches/{batch['id']}/students/pattern",
                    headers=admin, json={"pattern": pattern, "mode": "remove"})
    assert r.json()["changed"] >= len(want)
    for bad in ("2024.*", "***", "20 24"):
        r = client.post(f"/api/credit/admin/batches/{batch['id']}/students/preview",
                        headers=admin, json={"pattern": bad})
        assert r.status_code == 400


def test_改规则后重算(client, db, bv, take_student, admin):
    sid = take_student()
    batch = _batch(client, admin)
    _open(client, admin, batch, sid)
    bv.profile = _profile_of(student_row(db, sid))
    bv.records = [_rec("31", hours=6), _rec("32", hours=3)]
    assert bv.scan(client, login(client, sid)).json()["verdict"]["passed"] is False
    body = {"name": batch["name"], "range_start": "2023-09-01", "range_end": "2027-07-01",
            "deadline": "", "rules": {"count_on": True, "count": 2, "hours_on": False,
                                      "hours": 10, "single_on": True, "single_hours": 5,
                                      "single_times": 1}}
    r = client.put(f"/api/credit/admin/batches/{batch['id']}", headers=admin, json=body)
    assert r.status_code == 200 and r.json()["passed"] == 1


def test_judge_三条规则都关时有导入即达标():
    b = CreditBatch(range_start=date(2023, 9, 1), range_end=date(2027, 7, 1),
                    rule_count_on=False, rule_count=0, rule_hours_on=False, rule_hours=0,
                    rule_single_on=False, rule_single_hours=0, rule_single_times=0)
    assert credit.judge(b, []).passed is True


def test_单次时长规则_差几次(client):
    b = CreditBatch(range_start=date(2023, 9, 1), range_end=date(2027, 7, 1),
                    rule_count_on=False, rule_count=0, rule_hours_on=False, rule_hours=0,
                    rule_single_on=True, rule_single_hours=4, rule_single_times=3)
    rows = [CreditRecord(source="bv", bv_state="3", service_date=date(2024, 1, 1),
                         hours=h, excluded=False) for h in (4, 3.5, 8)]
    v = credit.judge(b, rows)
    assert (v.single, v.passed, v.short_text()) == (2, False, "1 次单次不少于 4 小时的活动")


def test_手动绑定后本人扫码不再比对(client, db, bv, take_student, admin):
    sid = take_student()
    _open(client, admin, _batch(client, admin), sid)
    u = student_row(db, sid)
    bv.profile = _profile_of(u, birthdate="19990101")
    r = client.put(f"/api/credit/admin/bindings/{sid}", headers=admin,
                   json={"bv_uid": bv.profile.uid, "reason": "核对过学生证"})
    assert r.status_code == 200, r.text
    assert bv.scan(client, login(client, sid)).status_code == 200
    r = client.delete(f"/api/credit/admin/bindings/{sid}", headers=admin)
    assert r.status_code == 200
    assert bv.scan(client, login(client, sid)).status_code == 400


def test_权限_管理人可管_学生与发起方不行_只有管理员能指定管理人(client, take_student, admin):
    sid = take_student()
    me = login(client, sid)
    other = login(client, INITIATOR)
    assert client.get("/api/credit/admin/batches", headers=me).status_code == 403
    assert client.get("/api/credit/admin/batches", headers=other).status_code == 403
    assert client.get("/api/credit/access", headers=me).json()["manage"] is False

    r = client.post("/api/credit/admin/managers", headers=admin, json={"student_id": sid})
    assert r.status_code == 200
    me = login(client, sid)
    assert client.get("/api/credit/access", headers=me).json() == {
        "manage": True, "assign_managers": False}
    assert client.get("/api/credit/admin/batches", headers=me).status_code == 200
    assert client.post("/api/credit/admin/managers", headers=me,
                       json={"student_id": ADMIN}).status_code == 403
    uid_ = next(m["user_id"] for m in client.get("/api/credit/admin/managers",
                                                 headers=admin).json()
                if m["student_id"] == sid)
    assert client.delete(f"/api/credit/admin/managers/{uid_}",
                         headers=admin).status_code == 200


def test_导出不含身份证号(client, db, bv, take_student, admin):
    a, b = take_student(), take_student()
    batch = _batch(client, admin, count=1, hours_on=False)
    _open(client, admin, batch, a, b)
    bv.profile = _profile_of(student_row(db, a))
    bv.records = [_rec("41", hours=6)]
    assert bv.scan(client, login(client, a)).status_code == 200
    r = client.get(dl_url(client, admin, f"/api/credit/admin/batches/{batch['id']}/export"))
    assert r.status_code == 200
    ws = load_workbook(io.BytesIO(r.content)).active
    rows = list(ws.iter_rows(values_only=True))
    assert rows[0][0].startswith("认定规则：活动数目不少于 1 个。认定时间范围：2023-09-01")
    assert rows[1] == ("学号", "姓名", "活动数", "总时长", "是否达标", "未达标原因",
                       "认定人", "认定时间")
    by_sid = {row[0]: row for row in rows[2:]}
    assert by_sid[a][2:5] == (1, 6, "达标")
    assert by_sid[b][4] == "未导入"
    card = student_row(db, a).id_card
    assert all(card not in str(c) for row in rows for c in row)


def test_只能删未开放的批次_复制不带名单(client, take_student, admin):
    sid = take_student()
    batch = _batch(client, admin)
    _open(client, admin, batch, sid)
    assert client.delete(f"/api/credit/admin/batches/{batch['id']}",
                         headers=admin).status_code == 409
    r = client.post(f"/api/credit/admin/batches/{batch['id']}/copy", headers=admin)
    assert r.status_code == 200
    copy = r.json()
    assert copy["status"] == "draft" and copy["listed"] == 0
    assert copy["rules"] == batch["rules"]
    assert client.delete(f"/api/credit/admin/batches/{copy['id']}",
                         headers=admin).status_code == 200


def test_学号变更转接_绑定和导入跟到新账号(client, db, bv, take_student, admin):
    old_sid, new_sid = take_student(), take_student()
    batch = _batch(client, admin)
    _open(client, admin, batch, old_sid)
    old = student_row(db, old_sid)
    bv.profile = _profile_of(old)
    bv.records = [_rec("51", hours=6)]
    assert bv.scan(client, login(client, old_sid)).status_code == 200
    new = student_row(db, new_sid)
    new.id_card = ""
    db.commit()
    r = client.post("/api/staff/transfer", headers=admin,
                    json={"old_student_id": old_sid, "new_student_id": new_sid})
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.get(BvBinding, old.id) is None
    assert db.get(BvBinding, new.id).bv_uid == bv.profile.uid
    assert db.query(CreditRecord).filter_by(user_id=new.id).count() == 1
    assert db.query(CreditRecord).filter_by(user_id=old.id).count() == 0


def test_同一活动连续日期合并成一条(client, db, bv, take_student, admin):
    sid = take_student()
    batch = _batch(client, admin, count=3, hours_on=False, single_on=True,
                   single_hours=8, single_times=1)
    _open(client, admin, batch, sid)
    bv.profile = _profile_of(student_row(db, sid))

    def rec(rid, aid, day, hours):
        r = _rec(rid, day=day, hours=hours, name="运动会")
        r.activity_id = aid
        return r
    bv.records = [rec("61", "A", "2025-10-20", 3), rec("62", "A", "2025-10-21", 3),
                  rec("63", "A", "2025-10-22", 3),          # 连续三天：一条，9 小时
                  rec("64", "A", "2025-10-25", 2),          # 隔了几天：另算一条
                  rec("65", "B", "2025-10-21", 1),          # 别的活动
                  rec("66", "A", "2022-10-23", 1)]          # 范围外：不和范围内的合
    out = bv.scan(client, login(client, sid)).json()
    rows = {(r["service_date"], r["service_end"], r["hours"], r["merged"])
            for r in out["records"]}
    assert ("2025-10-20", "2025-10-22", 9, 3) in rows
    assert ("2025-10-25", None, 2, 1) in rows
    assert len(out["records"]) == 4
    assert out["verdict"]["counted"] == 3 and out["verdict"]["single"] == 1
    assert out["verdict"]["passed"] is True

    person = client.get(f"/api/credit/admin/batches/{batch['id']}/people/{sid}",
                        headers=admin).json()
    groups = {r["bv_record_id"]: r["merge_group"] for r in person["records"]}
    assert groups["61"] == groups["62"] == groups["63"] is not None
    assert groups["64"] is None and groups["65"] is None


def test_开放范围_保存时加入已有学号_之后登录的自动加入(client, db, take_student, admin):
    sid = take_student()
    pattern = sid[:-2] + "**"
    batch = _batch(client, admin)
    body = {"name": batch["name"], "range_start": "2023-09-01", "range_end": "2027-07-01",
            "deadline": "", "auto_patterns": [pattern], "rules": {"count_on": True, "count": 2}}
    r = client.put(f"/api/credit/admin/batches/{batch['id']}", headers=admin, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["auto_patterns"] == [pattern]
    assert credit.in_batch(db, db.get(CreditBatch, batch["id"]), sid)

    later = take_student()       # 保存之后才有的账号
    if later[:-2] == sid[:-2]:
        assert not credit.in_batch(db, db.get(CreditBatch, batch["id"]), later)
        _open(client, admin, batch)
        me = login(client, later)
        client.get("/api/auth/me", headers=me)
        db.expire_all()
        assert credit.in_batch(db, db.get(CreditBatch, batch["id"]), later)
        assert client.get("/api/credit/me", headers=me).json()["state"] == "open"

    body["auto_patterns"] = ["20 24"]
    assert client.put(f"/api/credit/admin/batches/{batch['id']}", headers=admin,
                      json=body).status_code == 400
