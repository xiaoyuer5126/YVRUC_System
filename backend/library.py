"""活动资料库：每个活动一个，管理者放培训材料、现场图，志愿者传活动照片。

一份资料是一条 Attachment（owner_type=library，owner_id = 活动 id），文件照旧按
内容去重、按 stored_name 数引用（见 filestore），新传的存在 config.LIBRARY_DIR。
文件夹是 LibraryFolder，两个默认文件夹「志愿者上传」「岗位学习材料」用到时才建。

谁能进：这场活动的管理者（含只读的部门成员），和正式报上名的志愿者（候补、
待确认转正、申请中的都不算）。都要登录，没有匿名链接。

谁能看哪份（Attachment.visibility）：
  all    全体正式志愿者
  posts  正式报在 visible_posts 里某个岗位上的志愿者
  admin  只有管理者；志愿者传的，上传人自己也看得到
管理者什么都看得到。志愿者传的默认 admin，管理者可以改。

志愿者上传：管理者打开（Activity.lib_upload_on），可只开给几个岗位
（lib_upload_posts，空 = 全体正式志愿者）。每份不超过 10MB，每人每个活动最多
10 份，类型不限、不压缩；照片去掉拍摄位置等元信息，画面不动（strip_metadata）。
每个活动总共 1GB；服务器剩余空间低于 1GB 时谁都不能传。
"""
from __future__ import annotations

import io
import logging
import re
import secrets
import shutil
from collections import Counter
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session as OrmSession

from . import config, filestore
from .models import (Activity, Attachment, Enrollment, LibraryFolder, Position,
                     Shift, User, uid)

logger = logging.getLogger(__name__)

OWNER = "library"
VOLUNTEER, POSITION = "volunteer", "position"
SYSTEM_NAMES = {VOLUNTEER: "志愿者上传", POSITION: "岗位学习材料"}
# 默认文件夹排在自建文件夹后面，「志愿者上传」在前
SYSTEM_ORDER = {VOLUNTEER: 1, POSITION: 2}
VISIBILITY = ("all", "posts", "admin")
FOLDER_NAME_MAX = 64

# 页面上的提示语（文案清单第 8 版定稿），接口报错和前端用同一句
VOL_OFF = "本活动暂未开放志愿者上传。"
VOL_NOT_POST = "本活动仅对部分岗位开放上传，您所在的岗位暂不能上传。"
DISK_LOW = "服务器存储空间不足，已暂停上传，请联系管理员。"
VOL_FULL = "您在本活动已上传 10 份，请删除部分文件后重新上传"
NO_PERM_DELETE = "所选文件中含他人上传的文件，您仅可删除自己上传的文件"
FOLDER_DUP = "已有同名文件夹"
FOLDER_SYSTEM = "默认文件夹，不可删除或重命名"
POSTS_EMPTY = "请至少选择一个岗位"
ACTIVITY_FULL = "本活动的资料已满 1GB，无法继续上传"
NOT_FORMAL = "报名成功后可查看"

# 能在浏览器里直接打开的类型。别的一律当附件下载：网页、SVG 这类在本站域名下
# 打开会执行里面的脚本
INLINE_TYPES = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
    "gif": "image/gif", "webp": "image/webp", "pdf": "application/pdf",
    "mp4": "video/mp4",
}
THUMB_EXTS = {"jpg", "jpeg", "png", "gif", "webp"}
THUMB_SIZE = 400
# 缩略图只给像素数不超过这个的图生成。PNG 能把几亿像素压成几 KB，解出来按
# 每像素 3～4 字节占内存，一张特制的小文件就能把后端撑爆；先读文件头里的
# 宽高，超了就不解码，前端显示类型图标。5000 万像素够手机原图和常见扫描件。
THUMB_MAX_PIXELS = 50_000_000


# ======================= 谁 =======================

def formal_posts(db: OrmSession, activity_id: str, user_id: str) -> set[str] | None:
    """这个人在本活动正式报上的岗位 id；没有正式报名返回 None。

    统一分配还没分到人的，报名挂在「待分配」占位岗位上，照样算正式志愿者。
    """
    rows = (db.query(Enrollment.position_id)
            .filter(Enrollment.activity_id == activity_id,
                    Enrollment.user_id == user_id,
                    Enrollment.status == "enrolled").all())
    if not rows:
        return None
    return {pid for (pid,) in rows if pid}


def can_see(att: Attachment, user_id: str, posts: set[str]) -> bool:
    """正式志愿者看不看得到这份（posts 是他正式报上的岗位）。"""
    if att.by_volunteer and att.uploaded_by == user_id:
        return True
    if att.visibility == "all":
        return True
    if att.visibility == "posts":
        return bool(posts & set(att.visible_posts or []))
    return False


def upload_block_reason(act: Activity, posts: set[str]) -> str:
    """正式志愿者此刻不能传的原因；能传返回空串。"""
    if not act.lib_upload_on:
        return VOL_OFF
    allowed = set(act.lib_upload_posts or [])
    if allowed and not posts & allowed:
        return VOL_NOT_POST
    return ""


def audience(db: OrmSession, activity_id: str, visibility: str,
             posts: list[str]) -> list[str]:
    """能看到这样一份资料的正式志愿者（管理者上传时勾了通知就发给他们）。"""
    if visibility not in ("all", "posts"):
        return []
    q = (db.query(Enrollment.user_id)
         .filter(Enrollment.activity_id == activity_id,
                 Enrollment.status == "enrolled"))
    if visibility == "posts":
        if not posts:
            return []
        q = q.filter(Enrollment.position_id.in_(posts))
    return sorted({u for (u,) in q.distinct().all()})


# ======================= 岗位 =======================

def post_options(db: OrmSession, activity_id: str) -> list[dict]:
    """可见范围、上传范围里能选的岗位：服务岗位，统一分配的写「批名·岗位」。
    「待分配」占位岗位不列：那上面的人还没有岗位，选它没有意义。

    每项带上时段 time_text；label 是卡片、提示条里怎么称呼它：岗位名在本活动里
    有重名的，后面跟上时段，不然几个「物品组逸夫楼前」分不清是哪一班。"""
    rows = (db.query(Position, Shift)
            .join(Shift, Shift.id == Position.shift_id)
            .filter(Shift.activity_id == activity_id, Shift.kind == "service",
                    Position.is_placeholder.is_(False))
            .order_by(Shift.sort, Shift.id, Position.sort, Position.id).all())
    out = [{"id": p.id,
            "name": f"{g.name}·{p.name}" if g.needs_assign() else p.name,
            "time_text": g.span_text()}
           for p, g in rows]
    count = Counter(o["name"] for o in out)
    for o in out:
        o["label"] = (f"{o['name']}（{o['time_text']}）" if count[o["name"]] > 1
                      else o["name"])
    return out


def clean_posts(db: OrmSession, activity_id: str, posts) -> list[str]:
    """只留本活动的服务岗位，保持选的顺序、去重。"""
    valid = {o["id"] for o in post_options(db, activity_id)}
    out: list[str] = []
    for pid in posts or []:
        if pid in valid and pid not in out:
            out.append(pid)
    return out


def prune_posts(db: OrmSession, activity_id: str) -> int:
    """岗位删掉之后，把它从可见范围和上传范围里拿掉。

    「岗位学习材料」里只给已删岗位看的材料跟着删（文件交给保留期，见 filestore）；
    别处的资料没人能看了就改成仅管理者，不删：那可能是志愿者传的照片。
    编辑态里删了岗位还能放弃改动、按原编号还原，所以等编辑态结束（或活动不在
    编辑态时）再调。不提交。返回删了几份。
    """
    db.flush()
    alive = {pid for (pid,) in db.query(Position.id)
             .join(Shift, Shift.id == Position.shift_id)
             .filter(Shift.activity_id == activity_id).all()}
    act = db.get(Activity, activity_id)
    if act is not None and act.lib_upload_posts:
        kept = [p for p in act.lib_upload_posts if p in alive]
        if kept != list(act.lib_upload_posts):
            act.lib_upload_posts = kept
            if not kept:
                # 开给的岗位都没了：关掉，不让它悄悄变成「全体都能传」
                act.lib_upload_on = False
    position_folders = {f.id for f in db.query(LibraryFolder)
                        .filter(LibraryFolder.activity_id == activity_id,
                                LibraryFolder.system == POSITION).all()}
    dropped = 0
    for att in (db.query(Attachment)
                .filter(Attachment.activity_id == activity_id,
                        Attachment.owner_type == OWNER,
                        Attachment.visibility == "posts").all()):
        posts = [p for p in att.visible_posts or [] if p in alive]
        if posts == list(att.visible_posts or []):
            continue
        if posts:
            att.visible_posts = posts
        elif att.folder_id in position_folders and not att.by_volunteer:
            dropped += filestore.drop_attachments(db, [att])
        else:
            att.visibility, att.visible_posts = "admin", []
    return dropped


def share_posts(db: OrmSession, activity_id: str, src_id: str, dst_id: str) -> int:
    """复制岗位时：原岗位能看的「岗位学习材料」，新岗位也能看。不提交。"""
    folders = {f.id for f in db.query(LibraryFolder)
               .filter(LibraryFolder.activity_id == activity_id,
                       LibraryFolder.system == POSITION).all()}
    if not folders:
        return 0
    n = 0
    for att in (db.query(Attachment)
                .filter(Attachment.activity_id == activity_id,
                        Attachment.owner_type == OWNER,
                        Attachment.folder_id.in_(folders),
                        Attachment.visibility == "posts").all()):
        posts = list(att.visible_posts or [])
        if src_id in posts and dst_id not in posts:
            att.visible_posts = posts + [dst_id]
            n += 1
    return n


def copy_position_materials(db: OrmSession, src_activity_id: str,
                            dst_activity_id: str, position_map: dict[str, str],
                            operator_id: str) -> int:
    """复制活动时带上「岗位学习材料」：可见岗位换成新活动里对应的岗位，
    一个也对不上的不带。新记录和原记录共用物理文件（见 filestore）。不提交。"""
    src_folder = (db.query(LibraryFolder)
                  .filter(LibraryFolder.activity_id == src_activity_id,
                          LibraryFolder.system == POSITION).first())
    if src_folder is None:
        return 0
    rows = (db.query(Attachment)
            .filter(Attachment.activity_id == src_activity_id,
                    Attachment.owner_type == OWNER,
                    Attachment.folder_id == src_folder.id,
                    Attachment.by_volunteer.is_(False))
            .order_by(Attachment.created_at, Attachment.id).all())
    picked = []
    for a in rows:
        posts = [position_map[p] for p in a.visible_posts or [] if p in position_map]
        if a.visibility == "posts" and not posts:
            continue
        picked.append((a, posts))
    if not picked:
        return 0
    # 先按文件名顺序把锁拿齐，两个请求同时复制同一批材料时不会互相等成死锁
    for name in sorted({a.stored_name for a, _ in picked if a.kind == "file"}):
        filestore.share(db, name)
    folder = system_folder(db, dst_activity_id, POSITION)
    n = 0
    for a, posts in picked:
        # share 拿着文件锁直到本事务提交：这期间原记录被删，也删不掉这个文件
        if a.kind == "file" and not filestore.share(db, a.stored_name):
            continue          # 原件已丢，跳过而不是复制出一条死记录
        db.add(Attachment(id=uid("att"), owner_type=OWNER, owner_id=dst_activity_id,
                          activity_id=dst_activity_id, kind=a.kind, title=a.title,
                          stored_name=a.stored_name, size=a.size, url=a.url,
                          uploaded_by=operator_id, folder_id=folder.id,
                          visibility=a.visibility, visible_posts=posts))
        n += 1
    return n


def position_material_count(db: OrmSession, position_id: str, activity_id: str) -> int:
    return len(position_materials(db, activity_id, [position_id])[position_id])


def position_materials(db: OrmSession, activity_id: str,
                       position_ids: list[str]) -> dict[str, list[dict]]:
    """各岗位的学习材料（「岗位学习材料」里对这个岗位可见的），一条 SQL 查完。
    活动详情页的岗位卡片上照旧列出来，点开下载。"""
    ids = list(dict.fromkeys(position_ids))
    out: dict[str, list[dict]] = {p: [] for p in ids}
    if not ids:
        return out
    rows = (db.query(Attachment)
            .join(LibraryFolder, LibraryFolder.id == Attachment.folder_id)
            .filter(Attachment.activity_id == activity_id,
                    Attachment.owner_type == OWNER,
                    Attachment.visibility == "posts",
                    LibraryFolder.system == POSITION)
            .order_by(Attachment.created_at, Attachment.id).all())
    for a in rows:
        item = {"id": a.id, "kind": a.kind, "title": a.title, "size": a.size,
                "url": a.url if a.kind == "link" else f"/api/library/{a.id}"}
        for pid in a.visible_posts or []:
            if pid in out:
                out[pid].append(item)
    return out


# ======================= 文件夹 =======================

def system_folder(db: OrmSession, activity_id: str, kind: str) -> LibraryFolder:
    """取默认文件夹，没有就建。不提交。"""
    row = (db.query(LibraryFolder)
           .filter(LibraryFolder.activity_id == activity_id,
                   LibraryFolder.system == kind).first())
    if row is None:
        row = LibraryFolder(id=uid("lf"), activity_id=activity_id, parent_id=None,
                            name=SYSTEM_NAMES[kind], system=kind,
                            sort=SYSTEM_ORDER[kind])
        db.add(row)
        db.flush()
    return row


def folders_of(db: OrmSession, activity_id: str) -> list[LibraryFolder]:
    rows = (db.query(LibraryFolder)
            .filter(LibraryFolder.activity_id == activity_id).all())
    return sorted(rows, key=lambda f: (SYSTEM_ORDER.get(f.system, 0),
                                       f.created_at, f.id))


def subtree(folders: list[LibraryFolder], root_id: str) -> set[str]:
    """root_id 和它下面各层文件夹的 id。"""
    kids: dict[str | None, list[str]] = {}
    for f in folders:
        kids.setdefault(f.parent_id, []).append(f.id)
    out: set[str] = set()
    todo = [root_id]
    while todo:
        fid = todo.pop()
        if fid in out:
            continue
        out.add(fid)
        todo.extend(kids.get(fid, []))
    return out


def clean_folder_name(name: str) -> str:
    name = re.sub(r"\s+", " ", (name or "")).strip()
    if not name:
        raise HTTPException(400, "请填写文件夹名称")
    if len(name) > FOLDER_NAME_MAX:
        raise HTTPException(400, f"文件夹名称不能超过 {FOLDER_NAME_MAX} 个字")
    return name


# ======================= 文件 =======================

def files_of(db: OrmSession, activity_id: str) -> list[Attachment]:
    return (db.query(Attachment)
            .filter(Attachment.activity_id == activity_id,
                    Attachment.owner_type == OWNER)
            .order_by(Attachment.created_at, Attachment.id).all())


def used_bytes(db: OrmSession, activity_id: str) -> int:
    return int(db.query(func.coalesce(func.sum(Attachment.size), 0))
               .filter(Attachment.activity_id == activity_id,
                       Attachment.owner_type == OWNER,
                       Attachment.kind == "file").scalar() or 0)


def volunteer_count(db: OrmSession, activity_id: str, user_id: str) -> int:
    return (db.query(Attachment)
            .filter(Attachment.activity_id == activity_id,
                    Attachment.owner_type == OWNER,
                    Attachment.by_volunteer.is_(True),
                    Attachment.uploaded_by == user_id).count())


def disk_low() -> bool:
    """服务器剩余空间低于 config.LIBRARY_MIN_FREE_BYTES。查不到当作够用。"""
    target = config.LIBRARY_DIR if config.LIBRARY_DIR.exists() else config.DATA_DIR
    try:
        return shutil.disk_usage(target).free < config.LIBRARY_MIN_FREE_BYTES
    except OSError:
        return False


def file_ext(filename: str) -> str:
    """存盘用的扩展名：只留字母数字，最长 10 位；没有就是 bin。"""
    ext = Path(filename or "").suffix.lower().lstrip(".")
    return ext if re.fullmatch(r"[a-z0-9]{1,10}", ext) else "bin"


def clean_title(filename: str) -> str:
    """显示用的文件名：去掉路径和控制字符，超长时截前面、保住扩展名。"""
    name = re.split(r"[\\/]", filename or "")[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip() or "未命名文件"
    if len(name) <= 160:
        return name
    stem, dot, ext = name.rpartition(".")
    if dot and len(ext) <= 10:
        return stem[:160 - len(ext) - 1] + "." + ext
    return name[:160]


def download_name(att: Attachment, uploader: User | None, manager: bool) -> str:
    """管理者下载志愿者传的文件：「姓名-学号-原文件名」，自己传的不加前缀。"""
    if manager and att.by_volunteer and uploader is not None:
        return f"{uploader.name}-{uploader.student_id}-{att.title}"
    return att.title


# ======================= 照片去元信息 =======================

def strip_metadata(data: bytes, ext: str) -> bytes:
    """去掉照片里的拍摄位置、设备、时间这类元信息，图像数据一个字节不动。

    JPEG 去掉 APP1（Exif、XMP）、APP13（IPTC）和注释段，原图标着旋转方向的，
    补一段只含方向的 Exif，免得手机竖拍的照片躺倒；PNG 去掉 eXIf 和文字块；
    WebP 去掉 EXIF、XMP 块。别的格式（含 HEIC）原样存。解析不了就原样存：
    宁可多留信息，也不把文件弄坏。
    """
    try:
        if ext in ("jpg", "jpeg"):
            return _strip_jpeg(data)
        if ext == "png":
            return _strip_png(data)
        if ext == "webp":
            return _strip_webp(data)
    except Exception:  # noqa: BLE001  去不掉就原样存，不能因此传不上
        logger.warning("去照片元信息失败，原样保存", exc_info=True)
    return data


def _jpeg_orientation(data: bytes) -> int:
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            value = int(im.getexif().get(0x0112) or 1)
        return value if 1 <= value <= 8 else 1
    except Exception:  # noqa: BLE001
        return 1


def _orientation_app1(orientation: int) -> bytes:
    from PIL import Image
    exif = Image.Exif()
    exif[0x0112] = orientation
    body = exif.tobytes()
    if not body.startswith(b"Exif\x00\x00"):
        body = b"Exif\x00\x00" + body
    return b"\xff\xe1" + (len(body) + 2).to_bytes(2, "big") + body


# JPEG 里要去掉的段：APP1 Exif/XMP、APP13 IPTC、COM 注释
_JPEG_DROP = {0xE1, 0xED, 0xFE}


def _strip_jpeg(data: bytes) -> bytes:
    if data[:2] != b"\xff\xd8":
        return data
    out = [b"\xff\xd8"]
    i, n, dropped = 2, len(data), False
    while i + 4 <= n:
        if data[i] != 0xFF:
            return data
        marker = data[i + 1]
        if marker == 0xFF:            # 段前的填充字节
            i += 1
            continue
        if marker in (0xDA, 0xD9):    # 图像数据开始：后面原样照抄
            break
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            out.append(data[i:i + 2])
            i += 2
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        end = i + 2 + seg_len
        if seg_len < 2 or end > n:
            return data
        if marker in _JPEG_DROP:
            dropped = True
        else:
            out.append(data[i:end])
        i = end
    if not dropped:
        return data
    orientation = _jpeg_orientation(data)
    if orientation != 1:
        # 方向段放在 JFIF（APP0）后面，没有 APP0 就放在最前
        at = 2 if len(out) > 1 and out[1][:2] == b"\xff\xe0" else 1
        out.insert(at, _orientation_app1(orientation))
    out.append(data[i:])
    return b"".join(out)


_PNG_DROP = {b"eXIf", b"tEXt", b"zTXt", b"iTXt", b"tIME"}


def _strip_png(data: bytes) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(sig):
        return data
    out, i, n, dropped = [sig], len(sig), len(data), False
    while i + 12 <= n:
        length = int.from_bytes(data[i:i + 4], "big")
        kind = data[i + 4:i + 8]
        end = i + 12 + length
        if end > n:
            return data
        if kind in _PNG_DROP:
            dropped = True
        else:
            out.append(data[i:end])
        i = end
        if kind == b"IEND":
            break
    if not dropped:
        return data
    out.append(data[i:])
    return b"".join(out)


def _strip_webp(data: bytes) -> bytes:
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return data
    out, i, n, dropped = [], 12, len(data), False
    while i + 8 <= n:
        kind = data[i:i + 4]
        size = int.from_bytes(data[i + 4:i + 8], "little")
        end = i + 8 + size + (size & 1)
        if end > n:
            return data
        if kind in (b"EXIF", b"XMP "):
            dropped = True
        elif kind == b"VP8X" and size >= 1:
            chunk = bytearray(data[i:end])
            chunk[8] &= 0xF3          # 去掉「有 Exif」「有 XMP」两个标志位
            out.append(bytes(chunk))
        else:
            out.append(data[i:end])
        i = end
    if not dropped:
        return data
    body = b"WEBP" + b"".join(out)
    return b"RIFF" + len(body).to_bytes(4, "little") + body


# ======================= 缩略图 =======================

def thumbnail(att: Attachment) -> Path | None:
    """宫格里显示的小图，第一次用到时生成（不进备份，见 config.LIBRARY_THUMB_DIR）。生成不了（不是图片、HEIC、文件坏了）
    返回 None，前端显示类型图标；像素数超过 THUMB_MAX_PIXELS 的同样不生成。"""
    if att.kind != "file" or file_ext(att.stored_name) not in THUMB_EXTS:
        return None
    dest = filestore.thumb_path(att.stored_name)
    if dest.is_file():
        return dest
    src = filestore.path_of(att.stored_name)
    if not src.is_file():
        return None
    try:
        from PIL import Image, ImageOps
        with Image.open(src) as im:
            # 只读了文件头，还没解码：先看宽高，太大的不碰
            w, h = im.size
            if w * h > THUMB_MAX_PIXELS:
                logger.info("图太大不生成缩略图：%s %dx%d", att.stored_name, w, h)
                return None
            im.draft("RGB", (THUMB_SIZE * 2, THUMB_SIZE * 2))
            im = ImageOps.exif_transpose(im)
            im.thumbnail((THUMB_SIZE, THUMB_SIZE))
            if im.mode not in ("RGB", "L"):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                im = bg
            dest.parent.mkdir(parents=True, exist_ok=True)
            # 临时文件名带随机后缀：同一张图两个请求同时生成时各写各的，
            # 不会交错写出一张坏图再被 replace 成缓存
            tmp = dest.with_name(f"{dest.name}.{secrets.token_hex(6)}.tmp")
            try:
                im.save(tmp, "JPEG", quality=80)
                tmp.replace(dest)
            finally:
                tmp.unlink(missing_ok=True)
        return dest
    except Exception:  # noqa: BLE001  缩略图生成不了只是显示图标
        logger.info("生成缩略图失败：%s", att.stored_name, exc_info=True)
        return None
