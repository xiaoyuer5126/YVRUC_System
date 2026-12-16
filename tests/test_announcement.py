"""平台公告：管理员编辑与开关，登录用户读到当前生效的那一条。"""
from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlencode

import pytest

from backend import oplog
from backend.models import Announcement, Attachment, StoredFile, now
from conftest import ADMIN, INITIATOR, LIAISON_MEMBER, QINGXIE, dl_url, login


@pytest.fixture(autouse=True)
def no_announcement(db):
    """每个用例从「没有公告」开始。"""
    db.query(Announcement).delete()
    db.query(Attachment).filter(Attachment.owner_type == "announce").delete()
    db.commit()
    yield
    db.query(Announcement).delete()
    db.query(Attachment).filter(Attachment.owner_type == "announce").delete()
    db.commit()


def _put(client, headers, **body):
    return client.put("/api/staff/announcement", headers=headers,
                      json={"title": "", "body": "", "enabled": False, **body})


def test_没有公告时回空(client, take_student):
    me = login(client, take_student())
    assert client.get("/api/announcement", headers=me).json() == {"announcement": None}
    d = client.get("/api/staff/announcement", headers=login(client, ADMIN)).json()
    assert d["enabled"] is False and d["title"] == ""


def test_启用后所有人读得到_关闭后读不到(client, take_student):
    admin = login(client, ADMIN)
    r = _put(client, admin, title="试运行公告",
             body="欢迎试用。\n反馈入口：https://example.com/f", enabled=True)
    assert r.status_code == 200, r.text
    assert r.json()["updated_by_name"] and r.json()["updated_at"]

    me = login(client, take_student())
    got = client.get("/api/announcement", headers=me).json()["announcement"]
    assert got == {"title": "试运行公告",
                   "body": "欢迎试用。\n反馈入口：https://example.com/f", "files": []}

    assert _put(client, admin, title="试运行公告", body="x").status_code == 200
    assert client.get("/api/announcement", headers=me).json()["announcement"] is None


def test_启用时标题正文必填(client):
    admin = login(client, ADMIN)
    assert _put(client, admin, title="只有标题", enabled=True).status_code == 400
    assert _put(client, admin, body="只有正文", enabled=True).status_code == 400
    assert _put(client, admin, title="  ", body="  ", enabled=True).status_code == 400
    # 关着的时候可以先存草稿
    assert _put(client, admin, title="草稿").status_code == 200


def test_只有管理员能改(client):
    for sid in (INITIATOR, QINGXIE):      # 张远航是会长团，也不行
        h = login(client, sid)
        assert client.get("/api/staff/announcement", headers=h).status_code == 403
        assert _put(client, h, title="t", body="b", enabled=True).status_code == 403


def test_修改公告进操作日志(client):
    since = (now() - timedelta(seconds=1)).isoformat(timespec="seconds")
    admin = login(client, ADMIN)
    _put(client, admin, title="t", body="b", enabled=True)
    oplog.flush()
    q = urlencode({"start": since, "person": ADMIN, "kind": "update"})
    rows = client.get(f"/api/staff/oplogs?{q}", headers=admin).json()["items"]
    assert any(r["path"] == "/api/staff/announcement" for r in rows)


PDF = b"%PDF-1.4 announce guide"
PPTX = b"PK\x03\x04 slides"


def _upload(client, headers, *names_and_data):
    return client.post("/api/staff/announcement/files", headers=headers,
                       files=[("files", (n, d, "application/octet-stream"))
                              for n, d in names_and_data])


def test_公告附件_上传后登录用户都能下载_部门成员也能(client, take_student):
    admin = login(client, ADMIN)
    _put(client, admin, title="操作指南", body="见附件", enabled=True)
    r = _upload(client, admin, ("操作指南.pdf", PDF), ("培训.pptx", PPTX))
    assert r.status_code == 200, r.text
    files = r.json()["files"]
    assert [f["title"] for f in files] == ["操作指南.pdf", "培训.pptx"]

    got = client.get("/api/announcement",
                     headers=login(client, take_student())).json()["announcement"]
    assert [f["id"] for f in got["files"]] == [f["id"] for f in files]
    for sid in (None, LIAISON_MEMBER):
        h = login(client, take_student() if sid is None else sid)
        res = client.get(dl_url(client, h, f"/api/materials/{files[0]['id']}"))
        assert res.status_code == 200 and res.content == PDF
    # 没登录换不到下载票，直接拿地址也下不到
    client.cookies.clear()
    assert client.get(f"/api/materials/{files[0]['id']}").status_code in (401, 403)


def test_公告附件_数量类型大小有上限(client):
    admin = login(client, ADMIN)
    r = _upload(client, admin, *[(f"{i}.pdf", PDF + bytes([i])) for i in range(5)])
    assert r.status_code == 200, r.text
    r = _upload(client, admin, ("6.pdf", PDF + b"6"))
    assert r.status_code == 400 and "最多上传 5 个附件" in r.json()["detail"]

    first = client.get("/api/staff/announcement", headers=admin).json()["files"][0]
    assert client.delete(f"/api/staff/announcement/files/{first['id']}",
                         headers=admin).status_code == 200
    assert _upload(client, admin, ("x.exe", b"MZ")).status_code == 400
    assert _upload(client, admin, ("x.pptx", b"not a zip")).status_code == 400
    big = PDF + b"0" * (20 * 1024 * 1024)
    r = _upload(client, admin, ("big.pdf", big))
    assert r.status_code == 400 and "20MB" in r.json()["detail"]


def test_公告附件_只有管理员能传能删(client):
    admin = login(client, ADMIN)
    fid = _upload(client, admin, ("a.pdf", PDF)).json()["files"][0]["id"]
    for sid in (INITIATOR, QINGXIE):
        h = login(client, sid)
        assert _upload(client, h, ("b.pdf", PDF)).status_code == 403
        assert client.delete(f"/api/staff/announcement/files/{fid}",
                             headers=h).status_code == 403


def test_公告附件_删掉后文件进保留期_清理数得到引用(client, db):
    admin = login(client, ADMIN)
    fid = _upload(client, admin, ("a.pdf", PDF + b"keep")).json()["files"][0]["id"]
    stored = db.get(Attachment, fid).stored_name
    db.expire_all()
    assert db.get(StoredFile, stored).orphaned_at is None
    assert client.delete(f"/api/staff/announcement/files/{fid}",
                         headers=admin).status_code == 200
    db.expire_all()
    assert db.get(StoredFile, stored).orphaned_at is not None
