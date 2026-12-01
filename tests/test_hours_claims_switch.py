"""校外时长补登的受理开关（平台设置 CLAIM_ENABLED）。

关闭只挡「新的」：本人提交被拒、驳回后不能重提；已提交的照常审批、撤销、催办、
导出，本人照常看自己的记录、撤回待审批的。开关从设置页改，改了立即生效。
"""
from __future__ import annotations

from datetime import timedelta
from io import BytesIO

import pytest
from openpyxl import load_workbook

from backend import config, rules, scheduled
from backend.models import AuditLog, HoursClaim, PlatformSetting, now
from conftest import LIAISON_HEAD, dl_url, inbox, login
from test_hours_claims import _submit


@pytest.fixture(autouse=True)
def default_settings(db):
    """库是整个测试会话共用的：用例前后都把设置清回默认（开启）。"""
    db.query(PlatformSetting).delete()
    db.commit()
    rules.changed()
    yield
    db.query(PlatformSetting).delete()
    db.commit()
    rules.changed()


def _switch(client, admin, on: bool):
    r = client.put("/api/staff/settings", headers=admin,
                   json={"values": {"CLAIM_ENABLED": int(on)}})
    assert r.status_code == 200, r.text
    return r


def test_默认开启_设置页上是一个开关(client, admin, take_student):
    item = next(it for it in client.get("/api/staff/settings", headers=admin)
                .json()["items"] if it["key"] == "CLAIM_ENABLED")
    assert item["kind"] == "switch" and item["value"] == item["default"] == 1
    me = login(client, take_student())
    assert client.get("/api/me/hours-claims", headers=me).json()["enabled"] is True
    # 开关只认 0 和 1
    for bad in (2, -1):
        r = client.put("/api/staff/settings", headers=admin,
                       json={"values": {"CLAIM_ENABLED": bad}})
        assert r.status_code == 400, bad


def test_关闭后提交被拒_什么都不落库(client, db, admin, take_student):
    me = login(client, take_student())
    _switch(client, admin, False)
    r = _submit(client, me)
    assert r.status_code == 403 and "暂停受理" in r.json()["detail"]
    mine = client.get("/api/me/hours-claims", headers=me).json()
    assert mine["enabled"] is False and mine["items"] == []


def test_开关切换立即生效(client, admin, take_student):
    me = login(client, take_student())
    _switch(client, admin, False)
    assert _submit(client, me).status_code == 403
    _switch(client, admin, True)
    assert client.get("/api/me/hours-claims", headers=me).json()["enabled"] is True
    assert _submit(client, me).status_code == 200


def test_关闭前提交的照常审批_撤销_导出(client, db, admin, liaison, take_student):
    sid = take_student()
    me = login(client, sid)
    head = login(client, LIAISON_HEAD)
    # 要先交四条：放宽每小时条数上限
    assert client.put("/api/staff/settings", headers=admin,
                      json={"values": {"CLAIM_PER_HOUR": 10}}).status_code == 200
    ok = _submit(client, me, title="关闭前登记的第一场", hours="4").json()["id"]
    bad = _submit(client, me, title="关闭前登记的第二场", day="2026-03-06").json()["id"]
    gone = _submit(client, me, title="关闭前登记的第三场", day="2026-03-07").json()["id"]
    pending = _submit(client, me, title="关闭前登记的第四场",
                      day="2026-03-08").json()["id"]
    _switch(client, admin, False)

    # 审核方照常看得到、批得了
    queue = client.get("/api/staff/hours-claims?status=pending", headers=head).json()
    assert {ok, bad, gone, pending} <= {it["id"] for it in queue["items"]}
    assert client.post(f"/api/staff/hours-claims/{ok}/decide", headers=head,
                       json={"approve": True, "hours": 3}).status_code == 200
    assert client.post(f"/api/staff/hours-claims/{gone}/decide", headers=head,
                       json={"approve": True}).status_code == 200
    assert client.post(f"/api/staff/hours-claims/{gone}/revoke", headers=head,
                       json={"reason": "重复登记"}).status_code == 200
    # 驳回照常；通知里不再叫本人重新登记，本人也确实重提不了
    r = client.post(f"/api/staff/hours-claims/{bad}/decide", headers=head,
                    json={"approve": False, "reply": "证明材料看不清活动时间"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    note = inbox(db, sid, "时长补登未通过")[-1]
    assert "暂停受理" in note.content and "可以重新登记" not in note.content
    assert _submit(client, me, title="关闭前登记的第二场",
                   day="2026-03-06").status_code == 403

    # 本人照常看到全部记录，通过的照常计入，待审批的照常能撤回
    mine = client.get("/api/me/hours-claims", headers=me).json()
    assert mine["enabled"] is False
    assert {ok, bad, gone, pending} == {it["id"] for it in mine["items"]}
    assert mine["counted_total"] == 3
    assert client.post(f"/api/me/hours-claims/{pending}/withdraw",
                       headers=me).status_code == 200

    # 导出照常：通过的那条在表里
    x = client.get(dl_url(client, head, "/api/staff/hours-claims.xlsx"))
    assert x.status_code == 200
    rows = [row for row in list(load_workbook(BytesIO(x.content)).active.values)[1:]
            if row[1] == sid]
    assert [row[4] for row in rows] == ["关闭前登记的第一场"]


def test_关闭后超时未审的照常催办(client, db, admin, liaison, take_student):
    me = login(client, take_student())
    cid = _submit(client, me).json()["id"]
    _switch(client, admin, False)
    claim = db.get(HoursClaim, cid)
    claim.submitted_at = now() - timedelta(hours=config.APPROVAL_REMIND_HOURS + 1)
    db.commit()
    before = len(inbox(db, LIAISON_HEAD, "时长补登已等待"))
    assert scheduled.remind_stale_claims(db) >= 1
    assert len(inbox(db, LIAISON_HEAD, "时长补登已等待")) >= before + 1


def test_开关改动留痕_写开启关闭(client, db, admin):
    _switch(client, admin, False)
    db.expire_all()
    row = (db.query(AuditLog).filter(AuditLog.target_type == "platform_settings")
           .order_by(AuditLog.created_at.desc()).first())
    assert "受理校外时长补登 开启→关闭" in row.summary
