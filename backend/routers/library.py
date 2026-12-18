"""活动资料库的接口。规则见 backend/library.py。

志愿者走 /api/activities/{id}/library…，只有正式报上名的人进得来；
管理者走 /api/staff/activities/{id}/library…，部门成员能看能下载、写请求照例被拦
（deps._guard_trainee）；下载、预览、缩略图走 /api/library/{资料 id}，两边共用，
按看的人是不是这场活动的管理者分别判权。都要登录，没有匿名链接。
"""
from __future__ import annotations

import json
import re
import tempfile
import zipfile

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session as OrmSession

from .. import config, downloads, filestore
from .. import library as lib
from ..audit import log as audit_log
from ..database import db_session
from ..deps import (current_user, current_user_download, require_manager,
                    require_manager_download)
from ..integrations import msgcenter
from ..models import Activity, Attachment, LibraryFolder, User, iso, now, uid
from ..notify import rows_by_id
from ..perm import ensure_activity_manager, is_activity_manager

router = APIRouter(prefix="/api", tags=["library"])


# ======================= 公共 =======================

def _activity(db: OrmSession, activity_id: str) -> Activity:
    act = db.get(Activity, activity_id)
    # 补记录活动没有报名、没有岗位，也就没有资料库
    if act is None or act.is_record():
        raise HTTPException(404, "活动不存在")
    return act


def _file_out(a: Attachment, users: dict, *, manager: bool, me: str,
              post_names: dict[str, str]) -> dict:
    ext = lib.file_ext(a.stored_name) if a.kind == "file" else ""
    up = users.get(a.uploaded_by) if a.by_volunteer else None
    uploader = None
    if up is not None:
        uploader = {"name": up.name}
        # 学号只给管理者：志愿者之间看得到谁传的，用不着彼此的学号
        # （2026-12-16 马霄宇定）
        if manager:
            uploader["student_id"] = up.student_id
    return {
        "id": a.id, "title": a.title, "kind": a.kind,
        "url": a.url if a.kind == "link" else "",
        "ext": ext, "size": a.size, "folder_id": a.folder_id,
        "visibility": a.visibility,
        "posts": [p for p in a.visible_posts or [] if p in post_names],
        "by_volunteer": a.by_volunteer, "uploader": uploader,
        "mine": a.by_volunteer and a.uploaded_by == me,
        "created_at": iso(a.created_at),
        "thumb": ext in lib.THUMB_EXTS,
        "inline": ext in lib.INLINE_TYPES,
    }


def _folder_out(f: LibraryFolder) -> dict:
    return {"id": f.id, "name": f.name, "parent_id": f.parent_id,
            "system": f.system}


def _missing_system_folders(folders: list[dict]) -> list[dict]:
    """还没建的默认文件夹，按建好之后的样子列出来，给只读的部门成员看：
    里面没有文件，只读的人也进不了写操作，所以不必真去库里建。"""
    have = {f["system"] for f in folders}
    return [{"id": f"sys-{k}", "name": lib.SYSTEM_NAMES[k], "parent_id": None,
             "system": k}
            for k in (lib.VOLUNTEER, lib.POSITION) if k not in have]


def _uploaders(db: OrmSession, rows: list[Attachment]) -> dict:
    return rows_by_id(db, User, (a.uploaded_by for a in rows if a.by_volunteer))


async def _read_all(files: list[UploadFile]) -> list[tuple[str, bytes]]:
    return [(lib.clean_title(f.filename or ""), await f.read()) for f in files]


def _store(db: OrmSession, act: Activity, user: User, items: list[tuple[str, bytes]],
           *, folder_id: str | None, visibility: str, posts: list[str],
           by_volunteer: bool) -> list[Attachment]:
    """存进资料库目录、建记录。照片先去掉位置等元信息。不提交。"""
    prepared = []
    for title, data in items:
        ext = lib.file_ext(title)
        prepared.append((title, lib.strip_metadata(data, ext), ext))
    names = filestore.store_many(db, [(d, e) for _t, d, e in prepared], library=True)
    rows = []
    for (title, data, _ext), stored in zip(prepared, names):
        row = Attachment(id=uid("att"), owner_type=lib.OWNER, owner_id=act.id,
                         activity_id=act.id, kind="file", title=title,
                         stored_name=stored, size=len(data), uploaded_by=user.id,
                         folder_id=folder_id, visibility=visibility,
                         visible_posts=posts if visibility == "posts" else [],
                         by_volunteer=by_volunteer)
        db.add(row)
        rows.append(row)
    return rows


def _check_space(db: OrmSession, act: Activity, adding: int) -> None:
    if lib.disk_low():
        raise HTTPException(409, lib.DISK_LOW)
    if lib.used_bytes(db, act.id) + adding > config.LIBRARY_ACTIVITY_BYTES:
        raise HTTPException(400, lib.ACTIVITY_FULL)


def _titles(titles: list[str]) -> str:
    return "、".join(titles[:5]) + ("等" if len(titles) > 5 else "")


def _audit(db: OrmSession, user: User, act: Activity, summary: str,
           target_id: str = "") -> None:
    # 不进志愿者看的变更记录：资料库本身就摆着，新传的要不要告诉大家由上传时
    # 勾不勾「通知能看到的人」决定
    audit_log(db, actor=user, action="library", target_type="library",
              target_id=target_id or act.id, target_label=act.title,
              activity_id=act.id, summary=summary)


class IdsBody(BaseModel):
    ids: list[str]


def _rows(db: OrmSession, act: Activity, ids: list[str]) -> list[Attachment]:
    wanted = list(dict.fromkeys(i for i in ids or [] if i))
    if not wanted:
        raise HTTPException(400, "请选择文件")
    rows = (db.query(Attachment)
            .filter(Attachment.id.in_(wanted), Attachment.activity_id == act.id,
                    Attachment.owner_type == lib.OWNER).all())
    if len(rows) != len(wanted):
        raise HTTPException(404, "文件不存在或已删除，请刷新")
    order = {i: n for n, i in enumerate(wanted)}
    return sorted(rows, key=lambda a: order[a.id])


# ======================= 志愿者 =======================

def _formal(db: OrmSession, act: Activity, user: User) -> set[str]:
    posts = lib.formal_posts(db, act.id, user.id)
    if posts is None:
        raise HTTPException(403, lib.NOT_FORMAL)
    return posts


@router.get("/activities/{activity_id}/library")
def volunteer_library(activity_id: str, db: OrmSession = Depends(db_session),
                      user: User = Depends(current_user)):
    act = _activity(db, activity_id)
    posts = _formal(db, act, user)
    names = {o["id"]: o["label"] for o in lib.post_options(db, act.id)}
    rows = [a for a in lib.files_of(db, act.id) if lib.can_see(a, user.id, posts)]
    folders = lib.folders_of(db, act.id)
    by_id = {f.id: f for f in folders}
    # 文件夹只显示里面（含下层）有他看得到的文件的
    shown: set[str] = set()
    for a in rows:
        fid = a.folder_id
        while fid and fid in by_id and fid not in shown:
            shown.add(fid)
            fid = by_id[fid].parent_id
    users = _uploaders(db, rows)
    return {
        "activity": {"id": act.id, "title": act.title},
        "manager": False,
        "can_write": True,
        "folders": [_folder_out(f) for f in folders if f.id in shown],
        "files": [_file_out(a, users, manager=False, me=user.id, post_names=names)
                  for a in rows],
        "post_names": names,
        "upload": {"reason": lib.upload_block_reason(act, posts),
                   "count": lib.volunteer_count(db, act.id, user.id),
                   "max": config.LIBRARY_VOL_MAX_FILES,
                   "file_max": config.LIBRARY_VOL_FILE_BYTES},
        "disk_low": lib.disk_low(),
    }


@router.post("/activities/{activity_id}/library/files")
async def volunteer_upload(activity_id: str, files: list[UploadFile] = File(...),
                           db: OrmSession = Depends(db_session),
                           user: User = Depends(current_user)):
    """志愿者上传：每份不超过 10MB，超的跳过；份数超过剩余额度的只传前几份。"""
    act = _activity(db, activity_id)
    posts = _formal(db, act, user)
    reason = lib.upload_block_reason(act, posts)
    if reason:
        raise HTTPException(403, reason)
    if lib.disk_low():
        raise HTTPException(409, lib.DISK_LOW)
    left = config.LIBRARY_VOL_MAX_FILES - lib.volunteer_count(db, act.id, user.id)
    if left <= 0:
        raise HTTPException(400, lib.VOL_FULL)
    items = await _read_all(files)
    too_big = [t for t, d in items if len(d) > config.LIBRARY_VOL_FILE_BYTES]
    fit = [(t, d) for t, d in items if len(d) <= config.LIBRARY_VOL_FILE_BYTES]
    take = fit[:left]
    if take:
        _check_space(db, act, sum(len(d) for _t, d in take))
        folder = lib.system_folder(db, act.id, lib.VOLUNTEER)
        rows = _store(db, act, user, take, folder_id=folder.id, visibility="admin",
                      posts=[], by_volunteer=True)
        _audit(db, user, act, f"志愿者上传活动资料 {len(take)} 份："
               + _titles([t for t, _d in take]))
        db.commit()
    return {"uploaded": len(take), "ids": [r.id for r in rows] if take else [],
            "too_big": too_big, "over": len(fit) - len(take),
            "left": left - len(take)}


@router.post("/activities/{activity_id}/library/delete")
def volunteer_delete(activity_id: str, body: IdsBody,
                     db: OrmSession = Depends(db_session),
                     user: User = Depends(current_user)):
    act = _activity(db, activity_id)
    posts = _formal(db, act, user)
    rows = _rows(db, act, body.ids)
    if any(not lib.can_see(a, user.id, posts) for a in rows):
        # 看不到的文件不透露它在不在
        raise HTTPException(404, "文件不存在或已删除，请刷新")
    if any(not (a.by_volunteer and a.uploaded_by == user.id) for a in rows):
        raise HTTPException(403, lib.NO_PERM_DELETE)
    titles = [a.title for a in rows]
    n = filestore.drop_attachments(db, rows)
    _audit(db, user, act, f"志愿者删除自己上传的活动资料 {n} 份：" + _titles(titles))
    db.commit()
    return {"deleted": n}


# ======================= 管理者 =======================

def _manage(db: OrmSession, user: User, activity_id: str) -> Activity:
    act = _activity(db, activity_id)
    ensure_activity_manager(db, user, act.id)
    return act


@router.get("/staff/activities/{activity_id}/library")
def staff_library(activity_id: str, db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    act = _manage(db, user, activity_id)
    # 两个默认文件夹管理者一进来就看得到（志愿者那边只显示有文件的）
    # system_folder 建了就 flush 过，db.new 里看不出来，直接提交（没新建时是空提交）。
    # 部门成员只读，不往库里建：还没建的默认文件夹只在返回里列出来，等能写的人
    # 上传或进来时再建（见 _missing_system_folders）
    if user.can_write():
        for k in (lib.VOLUNTEER, lib.POSITION):
            lib.system_folder(db, act.id, k)
        db.commit()
    folders = [_folder_out(f) for f in lib.folders_of(db, act.id)]
    folders = sorted(_missing_system_folders(folders) + folders,
                     key=lambda f: lib.SYSTEM_ORDER.get(f["system"], 0))
    options = lib.post_options(db, act.id)
    names = {o["id"]: o["label"] for o in options}
    rows = lib.files_of(db, act.id)
    users = _uploaders(db, rows)
    return {
        "activity": {"id": act.id, "title": act.title},
        "manager": True,
        "can_write": user.can_write(),
        "folders": folders,
        "files": [_file_out(a, users, manager=True, me=user.id, post_names=names)
                  for a in rows],
        "posts": options,
        "post_names": names,
        "upload": {"on": act.lib_upload_on,
                   "posts": [p for p in act.lib_upload_posts or [] if p in names],
                   "max": config.LIBRARY_VOL_MAX_FILES,
                   "file_max": config.LIBRARY_VOL_FILE_BYTES,
                   "staff_file_max": config.MAX_MATERIAL_BYTES},
        "used": lib.used_bytes(db, act.id),
        "quota": config.LIBRARY_ACTIVITY_BYTES,
        "disk_low": lib.disk_low(),
    }


def _folder_of(db: OrmSession, act: Activity, folder_id: str | None) -> str | None:
    if not folder_id:
        return None
    f = db.get(LibraryFolder, folder_id)
    if f is None or f.activity_id != act.id:
        raise HTTPException(404, "文件夹不存在，请刷新")
    return f.id


def _visibility(db: OrmSession, act: Activity, visibility: str,
                posts) -> tuple[str, list[str]]:
    if visibility not in lib.VISIBILITY:
        raise HTTPException(400, "可见范围不对")
    if visibility != "posts":
        return visibility, []
    cleaned = lib.clean_posts(db, act.id, posts)
    if not cleaned:
        raise HTTPException(400, lib.POSTS_EMPTY)
    return visibility, cleaned


def _notify_new(db: OrmSession, act: Activity, visibility: str, posts: list[str],
                titles: list[str]) -> int:
    """「「{活动}」新增活动资料：{文件名}」发给能看到的正式志愿者，一次上传一条。"""
    users = rows_by_id(db, User, lib.audience(db, act.id, visibility, posts))
    name = "、".join(titles[:3]) + (f" 等 {len(titles)} 个文件" if len(titles) > 3 else "")
    for u in users.values():
        msgcenter.send_user(db, u, "library_new", data={"activity_id": act.id},
                            activity=act.title, name=name)
    return len(users)


@router.post("/staff/activities/{activity_id}/library/files")
async def staff_upload(activity_id: str, files: list[UploadFile] = File(...),
                       folder_id: str = Form(""), visibility: str = Form("all"),
                       posts: str = Form("[]"), notify: bool = Form(False),
                       db: OrmSession = Depends(db_session),
                       user: User = Depends(require_manager)):
    act = _manage(db, user, activity_id)
    try:
        post_ids = json.loads(posts or "[]")
    except ValueError:
        raise HTTPException(400, "岗位格式不对") from None
    visibility, post_ids = _visibility(db, act, visibility, post_ids)
    folder = _folder_of(db, act, folder_id)
    items = await _read_all(files)
    limit = config.MAX_MATERIAL_BYTES
    too_big = [t for t, d in items if len(d) > limit]
    take = [(t, d) for t, d in items if len(d) <= limit]
    n_notified, rows = 0, []
    if take:
        _check_space(db, act, sum(len(d) for _t, d in take))
        rows = _store(db, act, user, take, folder_id=folder, visibility=visibility,
                      posts=post_ids, by_volunteer=False)
        if notify:
            n_notified = _notify_new(db, act, visibility, post_ids,
                                     [r.title for r in rows])
        _audit(db, user, act, f"上传活动资料 {len(rows)} 份："
               + _titles([r.title for r in rows])
               + (f"，通知 {n_notified} 人" if n_notified else ""))
        db.commit()
    return {"uploaded": len(rows), "ids": [r.id for r in rows], "too_big": too_big,
            "limit_mb": limit // (1024 * 1024), "notified": n_notified}


class LinkBody(BaseModel):
    title: str
    url: str
    folder_id: str = ""
    visibility: str = "all"
    posts: list[str] = []
    notify: bool = False


@router.post("/staff/activities/{activity_id}/library/links")
def staff_add_link(activity_id: str, body: LinkBody,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """视频这类大文件不收，贴网盘或学校平台的链接。"""
    act = _manage(db, user, activity_id)
    url = body.url.strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(400, "链接必须以 http:// 或 https:// 开头")
    title = body.title.strip()
    if not title:
        raise HTTPException(400, "请填写材料名称")
    visibility, posts = _visibility(db, act, body.visibility, body.posts)
    row = Attachment(id=uid("att"), owner_type=lib.OWNER, owner_id=act.id,
                     activity_id=act.id, kind="link", title=title[:160],
                     url=url[:512], uploaded_by=user.id,
                     folder_id=_folder_of(db, act, body.folder_id),
                     visibility=visibility, visible_posts=posts)
    db.add(row)
    n = _notify_new(db, act, visibility, posts, [row.title]) if body.notify else 0
    _audit(db, user, act, f"添加活动资料链接《{row.title}》"
           + (f"，通知 {n} 人" if n else ""), row.id)
    db.commit()
    return {"id": row.id, "notified": n}


class FolderBody(BaseModel):
    name: str
    parent_id: str = ""


def _dup(db: OrmSession, act: Activity, parent: str | None, name: str,
         skip: str = "") -> None:
    q = db.query(LibraryFolder).filter(LibraryFolder.activity_id == act.id,
                                       LibraryFolder.name == name)
    q = (q.filter(LibraryFolder.parent_id.is_(None)) if parent is None
         else q.filter(LibraryFolder.parent_id == parent))
    if any(f.id != skip for f in q.all()):
        raise HTTPException(409, lib.FOLDER_DUP)


@router.post("/staff/activities/{activity_id}/library/folders")
def staff_new_folder(activity_id: str, body: FolderBody,
                     db: OrmSession = Depends(db_session),
                     user: User = Depends(require_manager)):
    act = _manage(db, user, activity_id)
    name = lib.clean_folder_name(body.name)
    parent = _folder_of(db, act, body.parent_id)
    _dup(db, act, parent, name)
    row = LibraryFolder(id=uid("lf"), activity_id=act.id, parent_id=parent,
                        name=name, system="", sort=0)
    db.add(row)
    _audit(db, user, act, f"新建资料文件夹「{name}」", row.id)
    db.commit()
    return _folder_out(row)


def _own_folder(db: OrmSession, user: User,
                folder_id: str) -> tuple[LibraryFolder, Activity]:
    f = db.get(LibraryFolder, folder_id)
    if f is None:
        raise HTTPException(404, "文件夹不存在，请刷新")
    act = _manage(db, user, f.activity_id)
    if f.system:
        raise HTTPException(400, lib.FOLDER_SYSTEM)
    return f, act


class RenameBody(BaseModel):
    name: str


@router.patch("/staff/library/folders/{folder_id}")
def staff_rename_folder(folder_id: str, body: RenameBody,
                        db: OrmSession = Depends(db_session),
                        user: User = Depends(require_manager)):
    f, act = _own_folder(db, user, folder_id)
    name = lib.clean_folder_name(body.name)
    _dup(db, act, f.parent_id, name, skip=f.id)
    old, f.name = f.name, name
    _audit(db, user, act, f"资料文件夹「{old}」重命名为「{name}」", f.id)
    db.commit()
    return _folder_out(f)


@router.delete("/staff/library/folders/{folder_id}")
def staff_delete_folder(folder_id: str, db: OrmSession = Depends(db_session),
                        user: User = Depends(require_manager)):
    """连同下层文件夹和里面的文件一起删。"""
    f, act = _own_folder(db, user, folder_id)
    folders = lib.folders_of(db, act.id)
    ids = lib.subtree(folders, f.id)
    rows = (db.query(Attachment)
            .filter(Attachment.activity_id == act.id,
                    Attachment.owner_type == lib.OWNER,
                    Attachment.folder_id.in_(ids)).all())
    n = filestore.drop_attachments(db, rows)
    for x in folders:
        if x.id in ids:
            db.delete(x)
    _audit(db, user, act, f"删除资料文件夹「{f.name}」及其中 {n} 个文件", f.id)
    db.commit()
    return {"deleted": n}


class VisibilityBody(BaseModel):
    ids: list[str]
    visibility: str
    posts: list[str] = []


@router.post("/staff/activities/{activity_id}/library/visibility")
def staff_set_visibility(activity_id: str, body: VisibilityBody,
                         db: OrmSession = Depends(db_session),
                         user: User = Depends(require_manager)):
    """改可见范围。公开志愿者传的文件不通知上传人（2026-12-16 马霄宇定）。"""
    act = _manage(db, user, activity_id)
    visibility, posts = _visibility(db, act, body.visibility, body.posts)
    rows = _rows(db, act, body.ids)
    for a in rows:
        a.visibility, a.visible_posts = visibility, list(posts)
    label = {"all": "全体正式志愿者", "admin": "仅管理者"}.get(visibility, "指定岗位")
    _audit(db, user, act, f"修改 {len(rows)} 份活动资料的可见范围为{label}："
           + _titles([a.title for a in rows]))
    db.commit()
    return {"updated": len(rows)}


@router.post("/staff/activities/{activity_id}/library/delete")
def staff_delete(activity_id: str, body: IdsBody,
                 db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    act = _manage(db, user, activity_id)
    rows = _rows(db, act, body.ids)
    titles = [a.title for a in rows]
    n = filestore.drop_attachments(db, rows)
    _audit(db, user, act, f"删除活动资料 {n} 份：" + _titles(titles))
    db.commit()
    return {"deleted": n}


class SettingsBody(BaseModel):
    on: bool
    range: str = "all"          # all 全体正式志愿者 / posts 指定岗位
    posts: list[str] = []


@router.put("/staff/activities/{activity_id}/library/settings")
def staff_upload_settings(activity_id: str, body: SettingsBody,
                          db: OrmSession = Depends(db_session),
                          user: User = Depends(require_manager)):
    act = _manage(db, user, activity_id)
    posts: list[str] = []
    if body.range == "posts":
        posts = lib.clean_posts(db, act.id, body.posts)
        if not posts:
            raise HTTPException(400, lib.POSTS_EMPTY)
    act.lib_upload_on, act.lib_upload_posts = body.on, posts
    _audit(db, user, act, ("开启" if body.on else "关闭") + "志愿者上传活动资料"
           + ("（指定岗位）" if posts and body.on else ""))
    db.commit()
    return {"on": act.lib_upload_on, "posts": act.lib_upload_posts}


@router.get("/staff/activities/{activity_id}/library.zip")
def staff_zip(activity_id: str, ids: str = Query(...),
              db: OrmSession = Depends(db_session),
              user: User = Depends(require_manager_download)):
    """打包下载选中的文件（链接不打包）。志愿者传的文件名带「姓名-学号-」。"""
    act = _manage(db, user, activity_id)
    rows = [a for a in _rows(db, act, ids.split(",")) if a.kind == "file"]
    users = _uploaders(db, rows)
    tmp = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    seen: dict[str, int] = {}
    # 照片和文档多半已经压过，再压省不了多少，只打包不压缩，几百兆也很快
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:
        for a in rows:
            path = filestore.path_of(a.stored_name)
            if not path.is_file():
                continue
            name = lib.download_name(a, users.get(a.uploaded_by), True)
            k = seen.get(name, 0)
            seen[name] = k + 1
            if k:
                stem, dot, ext = name.rpartition(".")
                name = f"{stem}（{k + 1}）.{ext}" if dot else f"{name}（{k + 1}）"
            zf.write(path, arcname=name)
    tmp.seek(0)
    filename = f"{act.title}-活动资料-{now():%Y%m%d}.zip"
    return downloads.stream_response(tmp, filename, "application/zip")


# ======================= 下载与预览 =======================

def _readable(db: OrmSession, user: User, att_id: str) -> tuple[Attachment, bool]:
    """(资料, 看的人是不是管理者)。看不到的一律 404，不透露它存在。"""
    a = db.get(Attachment, att_id)
    if a is None or a.owner_type != lib.OWNER:
        raise HTTPException(404, "文件不存在或已删除")
    act = db.get(Activity, a.activity_id)
    if act is None or act.is_record():
        raise HTTPException(404, "文件不存在或已删除")
    if user.is_manager_identity() and is_activity_manager(db, user, act.id):
        return a, True
    posts = lib.formal_posts(db, act.id, user.id)
    if posts is None or not lib.can_see(a, user.id, posts):
        raise HTTPException(404, "文件不存在或已删除")
    return a, False


@router.get("/library/{att_id}")
def download_file(att_id: str, inline: bool = False,
                  db: OrmSession = Depends(db_session),
                  user: User = Depends(current_user_download)):
    """下载；inline=1 且是图片、PDF、mp4 时在浏览器里直接打开（预览）。"""
    a, manager = _readable(db, user, att_id)
    if a.kind != "file":
        raise HTTPException(404, "文件不存在或已删除")
    path = filestore.path_of(a.stored_name)
    if not path.is_file():
        raise HTTPException(404, "文件已丢失，请联系负责人重新上传")
    uploader = db.get(User, a.uploaded_by) if a.by_volunteer else None
    name = lib.download_name(a, uploader, manager)
    ext = lib.file_ext(a.stored_name)
    if inline and ext in lib.INLINE_TYPES:
        resp = downloads.file_response(path, name, media_type=lib.INLINE_TYPES[ext],
                                       kind="inline")
    else:
        resp = downloads.file_response(path, name,
                                       media_type="application/octet-stream")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@router.get("/library/{att_id}/thumb")
def thumb(att_id: str, db: OrmSession = Depends(db_session),
          user: User = Depends(current_user)):
    """宫格里的小图。前端带着请求头取（不走下载票据），不算一次下载、不记操作日志：
    翻一页宫格就是几十张。"""
    a, _manager = _readable(db, user, att_id)
    path = lib.thumbnail(a)
    if path is None:
        raise HTTPException(404, "没有缩略图")
    resp = FileResponse(path, media_type="image/jpeg")
    resp.headers["Cache-Control"] = "private, max-age=86400"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp
