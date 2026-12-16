"""平台设置「存储与备份」：服务器磁盘与各卷占用、备份记录，以及磁盘不足、备份失败、
备份没按时进行时通知管理员。

备份记录来自备份程序每次备完写的状态文件（config.BACKUP_STATUS_FILE，见
backup/job.py 的 write_status）。后端看不到备份目录本身：备份里有全库数据，
不该让对外的那个进程碰得到。
"""
from __future__ import annotations

import json
import logging
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session as OrmSession

from . import config
from .models import User, now

logger = logging.getLogger(__name__)

# 通知点开进「存储与备份」页签（见 msgcenter.ROUTE_QUERY_PAGES）
NOTIFY_DATA = {"route": "storage"}


def dir_bytes(path: Path) -> int:
    """目录里所有文件加起来多大；目录不在算 0。"""
    if not path.is_dir():
        return 0
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
        except OSError:  # 数着数着被删掉的文件
            continue
    return total


def disk() -> dict | None:
    try:
        u = shutil.disk_usage(config.DATA_DIR)
    except OSError:
        return None
    return {"total": u.total, "used": u.total - u.free, "free": u.free,
            "low": u.free < config.DISK_MIN_FREE_BYTES}


def read_status() -> dict | None:
    """备份程序写的状态；还没写过、或读不出来时回 None。"""
    try:
        return json.loads(config.BACKUP_STATUS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _parse(text: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def latest_daily_at(status: dict) -> datetime | None:
    """最新一份每日备份的时间（备份目录里现有的那些里最新的）。"""
    times = [_parse(b.get("created_at")) for b in status.get("backups") or []
             if b.get("kind") == "daily"]
    times = [t for t in times if t]
    return max(times) if times else None


def is_stale(status: dict, t: datetime) -> bool:
    """太久没有新的每日备份。一份都没有时从状态更新的时刻算起：备份程序刚装上
    还没到备份时刻，不算误点。"""
    last = latest_daily_at(status) or _parse(status.get("updated_at"))
    return last is not None and t - last > timedelta(hours=config.BACKUP_STALE_HOURS)


def overview() -> dict:
    status = read_status()
    backup = None
    if status is not None:
        backup = {
            "updated_at": status.get("updated_at"),
            "schedule": status.get("schedule") or "",
            "last_daily": status.get("last_daily"),
            "stale": is_stale(status, now()),
            "disk_free": (status.get("disk") or {}).get("free"),
            "items": [{"name": b.get("name"), "created_at": b.get("created_at"),
                       "kind": b.get("kind"), "bytes": b.get("bytes") or 0,
                       "database": bool(b.get("database"))}
                      for b in status.get("backups") or []],
            "library": (status.get("mirrors") or {}).get("library-latest"),
        }
    return {
        "disk": disk(),
        "min_free": config.DISK_MIN_FREE_BYTES,
        "parts": [{"key": "files", "label": "上传文件", "bytes": dir_bytes(config.MATERIAL_DIR)},
                  {"key": "library", "label": "活动资料库", "bytes": dir_bytes(config.LIBRARY_DIR)},
                  {"key": "oplog", "label": "操作日志", "bytes": dir_bytes(config.OPLOG_DIR)}],
        "backup": backup,
    }


# ======================= 通知管理员 =======================

def _notify_admins(db: OrmSession, title: str, content: str) -> None:
    from .notify import notify

    admins = db.query(User).filter(User.roles.contains(["admin"])).all()
    for u in admins:
        if u.has_role("admin", real=True):
            notify(db, u, title, content, data=NOTIFY_DATA)


def _once(kind: str, day: date) -> bool:
    """几个进程里每类每天只发一次。"""
    from . import locks
    return locks.claim_once(f"storage:{kind}:{day.isoformat()}", 2 * 86400)


def alert_disk_low(db: OrmSession, free: int) -> bool:
    """磁盘不足，每天通知一次管理员。操作日志停写时、定时检查时都走这里，同一天只发一条。"""
    if not _once("disk-alert", date.today()):
        return False
    _notify_admins(db, "服务器磁盘空间不足",
                   f"服务器磁盘只剩 {free / 1024 ** 3:.2f} GB。操作日志已暂停记录，"
                   "活动资料库已暂停上传。请尽快清理磁盘，空间恢复后自动继续。")
    return True


def _fmt(t: datetime) -> str:
    return f"{t.month:02d}-{t.day:02d} {t:%H:%M}"


def check(db: OrmSession) -> int:
    """定时检查：磁盘不足、每日备份失败、每日备份没按时进行，各自每天最多通知一次。
    返回发了几类。"""
    sent = 0
    d = disk()
    if d and d["low"] and alert_disk_low(db, d["free"]):
        sent += 1
    status = read_status()
    if status is None:
        db.commit()
        return sent
    last = status.get("last_daily") or {}
    at = _parse(last.get("at"))
    if at and last.get("ok") is False and _once("backup-fail", at.date()):
        _notify_admins(db, "每日备份失败",
                       f"{_fmt(at)} 的每日备份没有完成：{last.get('error') or '原因未知'}。"
                       "备份程序每 10 分钟重试一次，请到平台设置的「存储与备份」查看。")
        sent += 1
    if is_stale(status, now()) and _once("backup-stale", date.today()):
        _notify_admins(db, "每日备份没有按时进行",
                       "已超过一天没有新的每日备份，请检查服务器上的备份程序是否在运行。")
        sent += 1
    db.commit()
    return sent
