"""用户协议与隐私政策的同意记录：/me 下发同意过的版本，同意接口记版本和时刻。"""
from __future__ import annotations

from conftest import login, student_row


def test_没同意过时版本为空_同意后记下版本和时刻(client, db, take_student):
    sid = take_student()
    h = login(client, sid)
    assert client.get("/api/auth/me", headers=h).json()["user"]["legal_version"] == ""

    r = client.post("/api/me/legal-consent", headers=h, json={"version": "2026-12-01"})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["legal_version"] == "2026-12-01"
    assert client.get("/api/auth/me", headers=h).json()["user"]["legal_version"] == "2026-12-01"

    row = student_row(db, sid)
    db.refresh(row)
    assert row.legal_version == "2026-12-01"
    assert row.legal_agreed_at is not None


def test_同一版重复同意不改时刻_新版另记(client, db, take_student):
    sid = take_student()
    h = login(client, sid)
    client.post("/api/me/legal-consent", headers=h, json={"version": "v1"})
    row = student_row(db, sid)
    db.refresh(row)
    first = row.legal_agreed_at

    client.post("/api/me/legal-consent", headers=h, json={"version": "v1"})
    db.refresh(row)
    assert row.legal_agreed_at == first

    client.post("/api/me/legal-consent", headers=h, json={"version": "v2"})
    db.refresh(row)
    assert row.legal_version == "v2"
    assert row.legal_agreed_at >= first


def test_版本号不合规拒收(client, take_student):
    h = login(client, take_student())
    for bad in ["", "x" * 33, "<b>"]:
        r = client.post("/api/me/legal-consent", headers=h, json={"version": bad})
        assert r.status_code == 422, (bad, r.text)


def test_未登录不能同意(client):
    r = client.post("/api/me/legal-consent", json={"version": "v1"},
                    headers={"X-YVRUC": "1"})
    assert r.status_code == 401, r.text


def test_部门成员也能同意(client, db):
    # 种子里 2025006 是青协的部门成员（学习权限），写请求一律被拦，同意这一下不能拦
    h = login(client, "2025006")
    h = {**h, "X-Identity": "qingxie"}
    r = client.post("/api/me/legal-consent", headers=h, json={"version": "v1"})
    assert r.status_code == 200, r.text
