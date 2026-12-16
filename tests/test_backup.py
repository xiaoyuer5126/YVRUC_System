"""备份容器（backup/job.py）：保留策略、定时判断、文件卷的备份与恢复。

数据库那一步替换掉 pg_dump / pg_restore，只测调用顺序和失败时不留半截。
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from backup import job


def _days(start: datetime, n: int) -> list[datetime]:
    return [start + timedelta(days=i) for i in range(n)]


def test_每天备一份时留7天_4周_6月():
    # 2026-01-01 起每天 03:00 一份，备到 2026-10-11（周日）
    stamps = _days(datetime(2026, 1, 1, 3, 0), 284)
    assert stamps[-1].date() == date(2026, 10, 11)
    keep = job.keep_set(stamps)
    kept = sorted(t.date() for t in keep)
    daily = [date(2026, 10, d) for d in range(5, 12)]
    weekly = [date(2026, 9, 20), date(2026, 9, 27), date(2026, 10, 4), date(2026, 10, 11)]
    monthly = [date(2026, 5, 31), date(2026, 6, 30), date(2026, 7, 31),
               date(2026, 8, 31), date(2026, 9, 30), date(2026, 10, 11)]
    assert kept == sorted(set(daily + weekly + monthly))


def test_关机漏掉的日子不占名额():
    # 只有隔天才有备份：每日一档仍留够 7 份，往回多覆盖几天
    stamps = _days(datetime(2026, 9, 1, 3, 0), 41)[::2]
    keep = job.keep_set(stamps, weekly=0, monthly=0)
    assert sorted(keep) == sorted(stamps)[-7:]


def test_漏了周日那一份这周仍留一份():
    # 2026-10-11 是周日，这天没备；这周留周六那份
    stamps = [t for t in _days(datetime(2026, 9, 1, 3, 0), 42) if t.date() != date(2026, 10, 11)]
    keep = job.keep_set(stamps, daily=0, monthly=0)
    assert datetime(2026, 10, 10, 3, 0) in keep
    assert len(keep) == 4


def test_同一天多份只算一天():
    stamps = [datetime(2026, 10, 11, 3, 0), datetime(2026, 10, 11, 9, 30), datetime(2026, 10, 10, 3, 0)]
    assert job.keep_set(stamps, daily=1, weekly=0, monthly=0) == {datetime(2026, 10, 11, 9, 30)}


def test_到点且今天还没备才备():
    at = time(3, 0)
    today = date(2026, 10, 12)
    assert not job.is_due(datetime(2026, 10, 12, 2, 59), set(), at)
    assert job.is_due(datetime(2026, 10, 12, 3, 0), set(), at)
    # 开机晚了，当天补一份
    assert job.is_due(datetime(2026, 10, 12, 9, 0), {date(2026, 10, 11)}, at)
    assert not job.is_due(datetime(2026, 10, 12, 9, 0), {today}, at)


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    data = tmp_path / "data"
    for vol in (*job.VOLUMES, *job.MIRRORS):
        (data / vol).mkdir(parents=True)
    root = tmp_path / "backups"
    root.mkdir()
    monkeypatch.setattr(job, "DATA_ROOT", data)
    return root, data


def test_文件卷备份后恢复成备份时的样子(dirs):
    root, data = dirs
    (data / "files" / "a").mkdir()
    (data / "files" / "a" / "qr.png").write_bytes(b"\x89PNG-1")
    (data / "files" / "立项书.pdf").write_bytes(b"pdf")
    (data / "oplog" / "2026-10-12-7.jsonl").write_text('{"x":1}\n')

    made = job.make_backup("manual", root=root, now=datetime(2026, 10, 12, 10, 0), with_db=False)
    assert made.name == "2026-10-12_1000_manual"
    assert not any(p.name.startswith(job.TMP_PREFIX) for p in root.iterdir())

    # 备份之后有改动、有新增
    (data / "files" / "a" / "qr.png").write_bytes(b"changed")
    (data / "files" / "new.png").write_bytes(b"new")
    (data / "oplog" / "2026-10-12-7.jsonl").write_text('{"x":1}\n{"x":2}\n')

    job.restore(made.name, "files", root=root)
    assert (data / "files" / "a" / "qr.png").read_bytes() == b"\x89PNG-1"
    assert not (data / "files" / "new.png").exists()
    assert (data / "files" / "立项书.pdf").read_bytes() == b"pdf"
    assert (data / "oplog" / "2026-10-12-7.jsonl").read_text() == '{"x":1}\n'


def test_备份时按策略删掉旧的(dirs):
    root, _ = dirs
    for t in _days(datetime(2026, 9, 1, 3, 0), 41):
        job.make_backup("daily", root=root, now=t, with_db=False)
    for i in range(12):
        job.make_backup("manual", root=root, now=datetime(2026, 10, 1, 12, i), with_db=False)
    names = [n for n, _, _ in job.list_backups(root)]
    daily = [n for n in names if n.endswith("_daily")]
    manual = [n for n in names if n.endswith("_manual")]
    # 9/1 起每天一份到 10/11：最近 7 天 10/5～10/11，每周 9/20、9/27、10/4、10/11，
    # 每月 9/30、10/11（只有两个月）
    assert daily == [
        "2026-09-20_0300_daily", "2026-09-27_0300_daily", "2026-09-30_0300_daily",
        *[f"2026-10-{d:02d}_0300_daily" for d in range(4, 12)],
    ]
    assert manual == [f"2026-10-01_12{i:02d}_manual" for i in range(2, 12)]


def test_备份中途失败不留半截(dirs, monkeypatch):
    root, data = dirs
    (data / "oplog").rmdir()
    with pytest.raises(RuntimeError):
        job.make_backup("manual", root=root, now=datetime(2026, 10, 12, 10, 0), with_db=False)
    assert list(root.iterdir()) == []


def test_导出数据库后校验可读_读不出就不留这份(dirs, monkeypatch):
    root, _ = dirs
    monkeypatch.setenv("YVRUC_DATABASE_URL", "postgresql+psycopg://u:p@db/yvruc")
    calls = []

    def fake_run(cmd):
        calls.append(cmd[0])
        if cmd[0] == "pg_dump":
            # 写出一个半截文件
            Path(cmd[cmd.index("--file") + 1]).write_bytes(b"PGDMP")
        elif cmd[0] == "pg_restore":
            raise RuntimeError("pg_restore 失败：could not read input file")

    monkeypatch.setattr(job, "_run", fake_run)
    with pytest.raises(RuntimeError):
        job.make_backup("manual", root=root, now=datetime(2026, 10, 12, 10, 0), with_db=True)
    assert calls == ["pg_dump", "pg_restore"]
    assert list(root.iterdir()) == []


def test_导出数据库并校验通过后备份带上_db_dump(dirs, monkeypatch):
    root, _ = dirs
    monkeypatch.setenv("YVRUC_DATABASE_URL", "postgresql+psycopg://u:p@db/yvruc")
    calls = []

    def fake_run(cmd):
        calls.append(cmd)
        if cmd[0] == "pg_dump":
            Path(cmd[cmd.index("--file") + 1]).write_bytes(b"PGDMP-full")

    monkeypatch.setattr(job, "_run", fake_run)
    made = job.make_backup("manual", root=root, now=datetime(2026, 10, 12, 10, 0), with_db=True)
    assert [c[0] for c in calls] == ["pg_dump", "pg_restore"]
    assert calls[1][1] == "--list"
    assert (made / "db.dump").read_bytes() == b"PGDMP-full"


def test_不认识的文件夹不动(dirs):
    root, _ = dirs
    (root / "我的拷贝").mkdir()
    (root / "2026-01-01_0300_daily").mkdir()
    job.prune(root)
    assert (root / "我的拷贝").is_dir()


def test_连接串转成_pg_dump_认的写法(monkeypatch):
    monkeypatch.setenv("YVRUC_DATABASE_URL", "postgresql+psycopg://u:p@db.ruc.edu.cn:5432/yvruc?sslmode=require")
    assert job.libpq_url() == "postgresql://u:p@db.ruc.edu.cn:5432/yvruc?sslmode=require"


def test_资料库卷只同步最近一份_不进每份备份(dirs):
    """资料库卷不打包进每份备份，只同步到 library-latest：新增的拷过去，卷里删掉的
    这里也删掉，缩略图这类点开头的不同步。恢复时照它拷回去。"""
    root, data = dirs
    lib = data / "library"
    (lib / "a.jpg").write_bytes(b"photo-a")
    (lib / "b.pdf").write_bytes(b"pdf-b")
    (lib / ".thumbs").mkdir()
    (lib / ".thumbs" / "a.jpg").write_bytes(b"thumb")

    first = job.make_backup("manual", root=root, now=datetime(2026, 12, 16, 10, 0),
                            with_db=False)
    mirror = root / "library-latest"
    assert sorted(p.name for p in mirror.iterdir()) == ["a.jpg", "b.pdf"]
    assert not (first / "library.tar.gz").exists()
    manifest = json.loads((first / "manifest.json").read_text())
    assert manifest["mirrors"]["library-latest"]["copied"] == 2

    # 第二天：删了一份、新传一份。只拷新的那一份，删掉的从镜像里也删掉
    (lib / "b.pdf").unlink()
    (lib / "c.png").write_bytes(b"png-c")
    second = job.make_backup("manual", root=root, now=datetime(2026, 12, 17, 10, 0),
                             with_db=False)
    manifest = json.loads((second / "manifest.json").read_text())
    assert manifest["mirrors"]["library-latest"] == {
        "copied": 1, "removed": 1, "bytes": len(b"photo-a") + len(b"png-c")}
    assert sorted(p.name for p in mirror.iterdir()) == ["a.jpg", "c.png"]
    # list 不把镜像当成一份备份
    assert [n for n, _, _ in job.list_backups(root)] == [first.name, second.name]

    # 卷丢了一份、多了一份没同步的：恢复成镜像的样子，缩略图不动
    (lib / "a.jpg").unlink()
    (lib / "d.txt").write_bytes(b"later")
    job.restore(second.name, "files", root=root)
    assert sorted(p.name for p in lib.iterdir() if p.is_file()) == ["a.jpg", "c.png"]
    assert (lib / "a.jpg").read_bytes() == b"photo-a"
    assert (lib / ".thumbs" / "a.jpg").is_file()


def test_备完写状态给后端读(dirs, tmp_path):
    """status.json 列出现有备份（新的在前）、资料库那一份、磁盘，并沿用上次的每日备份结果。"""
    root, data = dirs
    status_dir = tmp_path / "status"
    (data / "library" / "abc.jpg").write_bytes(b"x" * 10)
    job.make_backup("daily", root=root, now=datetime(2026, 12, 15, 3, 0), with_db=False)
    job.make_backup("manual", root=root, now=datetime(2026, 12, 16, 10, 0), with_db=False)
    job.write_status(root, status_dir, daily={"at": "2026-12-15T03:00:00", "ok": True,
                                               "seconds": 5})
    s = json.loads((status_dir / job.STATUS_FILE).read_text())
    assert [b["name"] for b in s["backups"]] == ["2026-12-16_1000_manual", "2026-12-15_0300_daily"]
    assert s["backups"][0]["kind"] == "manual" and s["backups"][0]["database"] is False
    assert s["backups"][0]["bytes"] > 0
    assert s["mirrors"]["library-latest"]["bytes"] == 10
    assert s["disk"]["free"] > 0
    assert s["last_daily"]["ok"] is True

    # 手动备份后再写一次：每日备份的结果不给就沿用上次的
    job.write_status(root, status_dir)
    assert json.loads((status_dir / job.STATUS_FILE).read_text())["last_daily"]["seconds"] == 5
