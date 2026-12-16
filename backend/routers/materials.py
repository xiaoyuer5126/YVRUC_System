"""上传件的下载，和发通知时附带的文件。

这里管的是不归别的接口管的那几类附件：问卷附件、立项书/结项书与模板、平台公告
附件、通知附件。活动资料库（培训材料、岗位学习材料、志愿者传的照片）在
routers/library.py，有自己的下载和判权。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy.orm import Session as OrmSession

from .. import config, downloads, filestore
from ..database import db_session
from ..deps import current_user_download, require_manager
from ..liaison import SLOTS as PROJECT_SLOTS
from ..models import Activity, Attachment, Notification, User, uid
from ..perm import ensure_activity_manager, is_activity_manager
from .activities import is_public

router = APIRouter(prefix="/api", tags=["materials"])

MATERIAL_DIR = config.MATERIAL_DIR

EXT_TYPES = {
    "pdf": "application/pdf",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "txt": "text/plain; charset=utf-8",
}
# 报名问卷的文件题另外收手机拍的短视频：安卓多为 mp4，苹果为 mov。学习材料不收
# （见模块说明：视频走链接），所以不并进 EXT_TYPES，只在问卷上传和下载时用
VIDEO_TYPES = {"mp4": "video/mp4", "mov": "video/quicktime"}
ANSWER_FILE_TYPES = {**EXT_TYPES, **VIDEO_TYPES}
# 提示里列格式的顺序：文档、表格、幻灯片、图片、视频。sorted() 按字母排会把 txt
# 甩到最后、jpeg 夹在文档中间，找要传的那一类得多看一遍。
ANSWER_FILE_ORDER = ("txt", "doc", "docx", "ppt", "pptx", "xls", "xlsx",
                     "pdf", "jpeg", "jpg", "png", "mov", "mp4")


def is_video(data: bytes) -> bool:
    """mp4 与 mov 都是 ISO 媒体容器：第 5～8 字节是第一个盒子的类型。手机录的
    以 ftyp 开头；老 QuickTime 文件可能直接是 moov/mdat/wide/free。"""
    return data[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free")


async def _store(db: OrmSession, file: UploadFile,
                 hint: str = "") -> tuple[str, bytes]:
    """校验类型和大小后存进 config.MATERIAL_DIR（同内容只存一份），返回 (存盘文件名, 内容)。"""
    ext = Path(file.filename or "").suffix.lower().lstrip(".")
    if ext not in EXT_TYPES:
        raise HTTPException(400, f"不支持的文件类型（可上传 "
                                 f"{'/'.join(sorted(EXT_TYPES))}）{hint}")
    data = await file.read()
    if len(data) > config.MAX_MATERIAL_BYTES:
        limit = config.MAX_MATERIAL_BYTES // (1024 * 1024)
        raise HTTPException(400, f"文件不能超过 {limit}MB{hint}")
    return filestore.store(db, data, ext), data


@router.post("/staff/activities/{activity_id}/notify-files")
async def upload_notify_file(activity_id: str, file: UploadFile = File(...),
                             db: OrmSession = Depends(db_session),
                             user: User = Depends(require_manager)):
    """发通知的附件：先传上来拿到 id，发通知时随 file_ids 带上。

    传了没发的文件不挂在任何通知上，谁也下载不到，过一阵由定时任务删掉；
    留痕记在发通知那一下。
    """
    ensure_activity_manager(db, user, activity_id)
    if db.get(Activity, activity_id) is None:
        raise HTTPException(404, "活动不存在")
    stored, data = await _store(db, file)
    row = Attachment(id=uid("att"), owner_type="notify", owner_id=activity_id,
                     activity_id=activity_id, kind="file",
                     title=(file.filename or stored)[:160],
                     stored_name=stored, size=len(data), uploaded_by=user.id)
    db.add(row)
    db.commit()
    return {"id": row.id, "title": row.title, "size": row.size}


def _received(db: OrmSession, user: User, row: Attachment) -> bool:
    """这份通知附件有没有随某条通知发到这个人手上。"""
    notes = (db.query(Notification.data)
             .filter(Notification.user_id == user.id,
                     Notification.template_key == "custom",
                     Notification.created_at >= row.created_at).all())
    return any(row.id in {f.get("id") for f in (d or {}).get("files", [])}
               for (d,) in notes)


@router.get("/materials/{material_id}")
def download_material(material_id: str, db: OrmSession = Depends(db_session),
                      user: User = Depends(current_user_download)):
    """下载问卷附件、立项书与模板、公告附件、通知附件。

    走 current_user_download：这是 <a href> 直链，凭下载票据认人。
    筹备中的活动整体不对外，它的附件也不能漏出去。
    """
    row = db.get(Attachment, material_id)
    # 活动资料按可见范围判权，只走 /api/library/{id}，这里不给
    if row is None or row.kind != "file" or row.owner_type == "library":
        raise HTTPException(404, "材料不存在")
    # 活动公开之前（草稿、审批中、待发布）它的材料也不对外：
    # 只按 draft 判断的话，交上去等审批的那一段时间材料就漏出去了
    act = db.get(Activity, row.activity_id) if row.activity_id else None
    if not row.activity_id:
        # 不挂活动的：立项书/结项书模板（发给发起方照着填）和平台公告附件（操作
        # 指南之类，给全体看），登录即可下载，部门成员也能下；意见反馈的截图有
        # 自己的接口（只给管理员和提交人），这里一律不给
        if row.owner_type not in ("template", "announce"):
            raise HTTPException(404, "材料不存在")
    elif row.owner_type in PROJECT_SLOTS:
        # 立项书是内部材料：不管活动公没公开，只给管理者与审批线上的人
        # （值班人审的正是还没公开的活动，下面那条公开判断会把他挡掉）
        from ..liaison import can_see_project_files
        if act is None or not can_see_project_files(db, user, act):
            raise HTTPException(404, "材料不存在")
    elif row.owner_type == "notify":
        # 通知附件只给这场活动的管理者和收到这条通知的人
        if not (is_activity_manager(db, user, row.activity_id)
                or _received(db, user, row)):
            raise HTTPException(404, "材料不存在")
    elif act is None or (not is_public(act)
                         and not is_activity_manager(db, user, act.id)):
        raise HTTPException(404, "材料不存在")
    # 报名问卷里志愿者交的文件是个人材料：只有本人和这场活动的管理者能看
    if row.owner_type == "application" and row.uploaded_by != user.id \
            and not is_activity_manager(db, user, row.activity_id):
        raise HTTPException(404, "材料不存在")
    path = filestore.path_of(row.stored_name)
    if not path.is_file():
        raise HTTPException(404, "文件已丢失，请联系负责人重新上传")
    ext = row.stored_name.rsplit(".", 1)[-1]
    return downloads.file_response(
        path, row.title,
        media_type=ANSWER_FILE_TYPES.get(ext, "application/octet-stream"))
