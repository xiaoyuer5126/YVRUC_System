"""平台设置「存储与备份」：磁盘与各卷占用、备份记录（读备份程序写的状态文件），
以及备份失败、备份没按时进行、磁盘不足时通知管理员。"""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from backend import config, locks, storage
from backend.integrations import msgcenter
from backend.models import now
from conftest import ADMIN, INITIATOR, inbox, login


def _iso(t):
    return t.replace(microsecond=0).isoformat()


@pytest.fixture
def status_file(tmp_path, monkeypatch):
    """备份程序的状态文件换到临时目录；每类告警的「今天发过」占位清掉。"""
    path = tmp_path / "backup-status" / "status.json"
    monkeypatch.setattr(config, "BACKUP_STATUS_FILE", path)
    today = date.today()
    for kind in ("disk-alert", "backup-fail", "backup-stale"):
        for d in (today, today - timedelta(days=1)):
            locks._client.delete(f"yvruc:once:storage:{kind}:{d.isoformat()}")

    def write(**status):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(status, ensure_ascii=False))
    return write


def test_只有管理员能看(client, admin, status_file):
    r = client.get("/api/staff/storage", headers=admin)
    assert r.status_code == 200
    d = r.json()
    assert d["disk"]["total"] > 0
    assert [p["label"] for p in d["parts"]] == ["上传文件", "活动资料库", "操作日志"]
    assert d["backup"] is None            # 还没有状态文件
    other = login(client, INITIATOR)
    assert client.get("/api/staff/storage", headers=other).status_code == 403


def test_显示备份记录(client, admin, status_file):
    t = now()
    status_file(updated_at=_iso(t), schedule="03:00",
                backups=[{"name": "2026-12-16_0300_daily", "kind": "daily",
                          "created_at": _iso(t - timedelta(hours=2)),
                          "database": True, "bytes": 2048}],
                mirrors={"library-latest": {"bytes": 100, "synced_at": _iso(t)}},
                disk={"total": 10, "free": 5},
                last_daily={"at": _iso(t - timedelta(hours=2)), "ok": True, "seconds": 90})
    b = client.get("/api/staff/storage", headers=admin).json()["backup"]
    assert b["items"][0]["database"] is True and b["items"][0]["bytes"] == 2048
    assert b["last_daily"]["ok"] is True and b["stale"] is False
    assert b["library"]["bytes"] == 100 and b["disk_free"] == 5


def test_备份失败通知管理员一天一次(db, status_file):
    t = now()
    status_file(updated_at=_iso(t), backups=[],
                last_daily={"at": _iso(t), "ok": False, "error": "pg_dump 失败：连不上"})
    before = len(inbox(db, ADMIN, "每日备份失败"))
    storage.check(db)
    storage.check(db)
    got = inbox(db, ADMIN, "每日备份失败")
    assert len(got) == before + 1
    assert "pg_dump 失败：连不上" in got[-1].content
    assert msgcenter.page_for("custom", got[-1].data) == "/settings?tab=storage"


def test_超过一天没有新的每日备份就提醒(db, status_file):
    t = now()
    old = t - timedelta(hours=config.BACKUP_STALE_HOURS + 1)
    status_file(updated_at=_iso(t),
                backups=[{"name": "x_daily", "kind": "daily", "created_at": _iso(old)}],
                last_daily={"at": _iso(old), "ok": True, "seconds": 10})
    before = len(inbox(db, ADMIN, "每日备份没有按时进行"))
    storage.check(db)
    assert len(inbox(db, ADMIN, "每日备份没有按时进行")) == before + 1

    # 有新备份就不算
    assert not storage.is_stale(
        {"backups": [{"kind": "daily", "created_at": _iso(t - timedelta(hours=1))}]}, t)


def test_磁盘不足定时检查也通知(db, status_file, monkeypatch):
    monkeypatch.setattr(config, "DISK_MIN_FREE_BYTES", 1 << 62)
    before = len(inbox(db, ADMIN, "服务器磁盘空间不足"))
    storage.check(db)
    storage.check(db)
    got = inbox(db, ADMIN, "服务器磁盘空间不足")
    assert len(got) == before + 1
    assert "活动资料库已暂停上传" in got[-1].content
