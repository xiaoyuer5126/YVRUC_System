"""活动资料库：谁能进、谁能看、志愿者上传的限制、去照片元信息、下载改名、打包、
文件夹、通知、岗位删掉后的可见范围。规则见 backend/library.py。

每个用例传的内容都带随机串：同内容只存一份，要验「文件删没删」就不能和别人撞。
"""
from __future__ import annotations

import io
import re
import zipfile
from datetime import timedelta
from urllib.parse import unquote

import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from backend import config, filestore
from backend import library as lib
from backend.models import (Activity, Attachment, Enrollment, LibraryFolder,
                            Position, now, uid)
from conftest import (POSITION_TEXT, add_position_material, dl_url, file_released,
                      inbox, login, mk_shift, student_row, upload_library)


def _content(tag: str = "") -> bytes:
    return f"%PDF {tag} {uid('t')}".encode()


def _second_post(db, act, take_student, status="enrolled"):
    """本活动再加一个岗位「检录」，报上一个人。返回 (岗位, 那个人)。"""
    g = mk_shift(id=uid("s"), activity_id=act.id, name="检录",
                 start_time=now() + timedelta(days=4),
                 end_time=now() + timedelta(days=4, hours=3), mode="pick", sort=1)
    db.add(g)
    db.flush()
    p = Position(id=uid("p"), shift_id=g.id, name="检录", quota=5, sort=0,
                 **POSITION_TEXT)
    db.add(p)
    db.flush()
    u = student_row(db, take_student())
    db.add(Enrollment(id=uid("enr"), activity_id=act.id, shift_id=g.id,
                      user_id=u.id, position_id=p.id, status=status,
                      joined_at=now()))
    db.commit()
    return p, u


def _vol_view(client, headers, act_id):
    return client.get(f"/api/activities/{act_id}/library", headers=headers)


def _staff_view(client, headers, act_id):
    r = client.get(f"/api/staff/activities/{act_id}/library", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _titles(view) -> set[str]:
    return {f["title"] for f in view["files"]}


def _open_upload(client, admin, act_id, range_="all", posts=()):
    r = client.put(f"/api/staff/activities/{act_id}/library/settings", headers=admin,
                   json={"on": True, "range": range_, "posts": list(posts)})
    assert r.status_code == 200, r.text


def _names(resp) -> str:
    cd = resp.headers["content-disposition"]
    return unquote(re.search(r"filename\*=UTF-8''([^;]+)", cd).group(1))


def _png(color=None, size=(8, 8), **save) -> bytes:
    buf = io.BytesIO()
    color = color or (hash(uid("t")) % 255, 9, 9)
    Image.new("RGB", size, color).save(buf, "PNG", **save)
    return buf.getvalue()


# ---------------------------------------------------------------- 谁能进、谁能看

def test_管理者传的资料按可见范围给正式志愿者看(client, admin, db, enrolled_activity,
                                    take_student):
    act, shift, a_user = enrolled_activity
    p1 = shift.positions[0]
    _p2, b_user = _second_post(db, act, take_student)
    _p3, waiting = _second_post(db, act, take_student, status="waitlisted")

    ids = {}
    for vis, posts in (("all", []), ("posts", [p1.id]), ("admin", [])):
        r = upload_library(client, admin, act.id, [(f"{vis}.pdf", _content(vis))],
                           visibility=vis, posts=posts)
        assert r.status_code == 200, r.text
        ids[vis] = r.json()["ids"][0]

    a = login(client, a_user.student_id)
    b = login(client, b_user.student_id)
    assert _titles(_vol_view(client, a, act.id).json()) == {"all.pdf", "posts.pdf"}
    assert _titles(_vol_view(client, b, act.id).json()) == {"all.pdf"}
    # 候补中的、没报名的进不来
    for who in (login(client, waiting.student_id), login(client, take_student())):
        r = _vol_view(client, who, act.id)
        assert r.status_code == 403 and r.json()["detail"] == lib.NOT_FORMAL
    # 管理者全看得到
    assert _titles(_staff_view(client, admin, act.id)) == {"all.pdf", "posts.pdf",
                                                           "admin.pdf"}

    # 下载同样按可见范围判，看不到的一律 404
    assert client.get(dl_url(client, a, f"/api/library/{ids['posts']}")).status_code == 200
    for att in (ids["posts"], ids["admin"]):
        assert client.get(dl_url(client, b, f"/api/library/{att}")).status_code == 404
    assert client.get(f"/api/library/{ids['all']}").status_code == 401


def test_非本活动管理者进不了管理端(client, initiator, enrolled_activity):
    act, _shift, _u = enrolled_activity
    r = client.get(f"/api/staff/activities/{act.id}/library", headers=initiator)
    assert r.status_code == 403
    assert upload_library(client, initiator, act.id,
                          [("x.pdf", _content())]).status_code == 403


def test_旧的附件下载接口不给资料库文件(client, admin, enrolled_activity):
    act, _shift, _u = enrolled_activity
    att = upload_library(client, admin, act.id, [("x.pdf", _content())]).json()["ids"][0]
    r = client.get(dl_url(client, admin, f"/api/materials/{att}"))
    assert r.status_code == 404


# ---------------------------------------------------------------- 志愿者上传

def test_志愿者上传_默认仅管理者和本人可见_管理者可公开(client, admin, db,
                                          enrolled_activity, take_student):
    act, _shift, a_user = enrolled_activity
    p2, b_user = _second_post(db, act, take_student)
    a = login(client, a_user.student_id)
    b = login(client, b_user.student_id)

    r = upload_library(client, a, act.id, [("现场.jpg", _content())], staff=False)
    assert r.status_code == 403 and r.json()["detail"] == lib.VOL_OFF
    assert _vol_view(client, a, act.id).json()["upload"]["reason"] == lib.VOL_OFF

    _open_upload(client, admin, act.id, "posts", [p2.id])
    r = upload_library(client, a, act.id, [("现场.jpg", _content())], staff=False)
    assert r.status_code == 403 and r.json()["detail"] == lib.VOL_NOT_POST

    _open_upload(client, admin, act.id)
    r = upload_library(client, a, act.id, [("现场.jpg", _content())], staff=False)
    assert r.status_code == 200, r.text
    att_id = r.json()["ids"][0]
    db.expire_all()
    att = db.get(Attachment, att_id)
    assert att.stored_name.startswith("lib/"), "资料库的文件存在自己的目录里"
    assert filestore.path_of(att.stored_name).parent == config.LIBRARY_DIR
    assert (att.visibility, att.by_volunteer) == ("admin", True)
    assert db.get(LibraryFolder, att.folder_id).system == lib.VOLUNTEER

    [f] = _vol_view(client, a, act.id).json()["files"]
    assert f["mine"] and f["uploader"] == {"name": a_user.name}
    assert _vol_view(client, b, act.id).json()["files"] == []
    staff = [x for x in _staff_view(client, admin, act.id)["files"] if x["id"] == att_id]
    assert staff[0]["uploader"] == {"name": a_user.name,
                                    "student_id": a_user.student_id}

    # 管理者公开给全体：别的志愿者看得到上传人姓名，看不到学号
    r = client.post(f"/api/staff/activities/{act.id}/library/visibility",
                    headers=admin, json={"ids": [att_id], "visibility": "all"})
    assert r.status_code == 200, r.text
    [seen] = _vol_view(client, b, act.id).json()["files"]
    assert seen["uploader"] == {"name": a_user.name} and not seen["mine"]

    # 只能删自己的
    r = client.post(f"/api/activities/{act.id}/library/delete", headers=b,
                    json={"ids": [att_id]})
    assert r.status_code == 403 and r.json()["detail"] == lib.NO_PERM_DELETE
    stored = att.stored_name
    r = client.post(f"/api/activities/{act.id}/library/delete", headers=a,
                    json={"ids": [att_id]})
    assert r.status_code == 200, r.text
    assert file_released(db, stored)


def test_志愿者每份大小和份数有上限(client, admin, monkeypatch, enrolled_activity):
    act, _shift, a_user = enrolled_activity
    monkeypatch.setattr(config, "LIBRARY_VOL_FILE_BYTES", 64)
    monkeypatch.setattr(config, "LIBRARY_VOL_MAX_FILES", 3)
    _open_upload(client, admin, act.id)
    a = login(client, a_user.student_id)
    files = [("大.pdf", b"x" * 65)] + [(f"{i}.pdf", _content(str(i))) for i in range(4)]
    r = upload_library(client, a, act.id, files, staff=False)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["uploaded"], body["too_big"], body["over"], body["left"]) == \
        (3, ["大.pdf"], 1, 0)
    r = upload_library(client, a, act.id, [("再来.pdf", _content())], staff=False)
    assert r.status_code == 400 and r.json()["detail"] == lib.VOL_FULL


def test_活动满1GB或服务器空间不足时不能传(client, admin, db, monkeypatch,
                                 enrolled_activity):
    act, _shift, _u = enrolled_activity
    monkeypatch.setattr(config, "LIBRARY_ACTIVITY_BYTES",
                        lib.used_bytes(db, act.id) + 10)
    r = upload_library(client, admin, act.id, [("a.pdf", b"x" * 11)])
    assert r.status_code == 400 and r.json()["detail"] == lib.ACTIVITY_FULL

    monkeypatch.setattr(lib, "disk_low", lambda: True)
    r = upload_library(client, admin, act.id, [("b.pdf", b"x")])
    assert r.status_code == 409 and r.json()["detail"] == lib.DISK_LOW
    assert _staff_view(client, admin, act.id)["disk_low"] is True


# ---------------------------------------------------------------- 照片元信息与缩略图

def _jpeg_with_exif() -> bytes:
    """一张带方向（竖拍）、设备和描述信息的 JPEG。"""
    im = Image.new("RGB", (40, 30), (200, 30, 30))
    im.putpixel((3, 4), (hash(uid("t")) % 255, 0, 0))
    exif = Image.Exif()
    exif[0x0112] = 6                       # 方向：顺时针转 90°
    exif[0x010F] = "SecretPhoneMaker"      # 设备
    exif[0x010E] = "SecretLocationNote"    # 描述
    buf = io.BytesIO()
    im.save(buf, "JPEG", exif=exif.tobytes(), quality=90)
    return buf.getvalue()


def test_照片去掉元信息_画面和方向不变(client, admin, db, enrolled_activity):
    act, _shift, a_user = enrolled_activity
    _open_upload(client, admin, act.id)
    data = _jpeg_with_exif()
    assert b"SecretPhoneMaker" in data
    a = login(client, a_user.student_id)
    r = upload_library(client, a, act.id, [("IMG_0001.JPG", data)], staff=False)
    assert r.status_code == 200, r.text
    db.expire_all()
    saved = filestore.path_of(db.get(Attachment, r.json()["ids"][0]).stored_name)
    out = saved.read_bytes()
    assert b"SecretPhoneMaker" not in out and b"SecretLocationNote" not in out
    with Image.open(saved) as im, Image.open(io.BytesIO(data)) as orig:
        assert im.getexif().get(0x0112) == 6, "竖拍的照片不能躺倒"
        assert im.tobytes() == orig.tobytes(), "画面一个像素都不动"
    # 图像数据原样照抄：扫描段以后的字节一模一样
    assert out[out.index(b"\xff\xda"):] == data[data.index(b"\xff\xda"):]


def test_PNG去掉文字块(client, admin, db, enrolled_activity):
    act, _shift, _u = enrolled_activity
    info = PngInfo()
    info.add_text("Location", "SecretGPS")
    data = _png(pnginfo=info)
    assert b"SecretGPS" in data
    r = upload_library(client, admin, act.id, [("图.png", data)])
    assert r.status_code == 200, r.text
    db.expire_all()
    saved = filestore.path_of(db.get(Attachment, r.json()["ids"][0]).stored_name)
    assert b"SecretGPS" not in saved.read_bytes()
    with Image.open(saved) as im, Image.open(io.BytesIO(data)) as orig:
        assert im.tobytes() == orig.tobytes()


def test_解析不了的照片和别的格式原样保存():
    broken = b"\xff\xd8\xff\xe1\x00\x02 broken"
    assert lib.strip_metadata(broken, "jpg") == broken
    assert lib.strip_metadata(b"heic data", "heic") == b"heic data"


def test_宫格缩略图(client, admin, enrolled_activity):
    act, _shift, _u = enrolled_activity
    ids = upload_library(client, admin, act.id,
                         [("大图.png", _png(size=(1200, 800))),
                          ("手册.pdf", _content())]).json()["ids"]
    view = {f["id"]: f for f in _staff_view(client, admin, act.id)["files"]}
    assert view[ids[0]]["thumb"] and not view[ids[1]]["thumb"]
    r = client.get(f"/api/library/{ids[0]}/thumb", headers=admin)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(r.content)) as im:
        assert max(im.size) <= lib.THUMB_SIZE
    assert client.get(f"/api/library/{ids[1]}/thumb", headers=admin).status_code == 404


def test_像素数过大的图不生成缩略图(client, admin, enrolled_activity):
    """PNG 能把几千万像素压成几 KB：先读宽高，超过上限就不解码，回 404 由前端显示图标。"""
    act, _shift, _u = enrolled_activity
    w, h = 8000, lib.THUMB_MAX_PIXELS // 8000 + 1
    buf = io.BytesIO()
    Image.new("1", (w, h), 0).save(buf, "PNG")       # 1 位黑白图，造起来不占内存
    assert len(buf.getvalue()) < 1024 * 1024
    ids = upload_library(client, admin, act.id,
                         [("巨图.png", buf.getvalue())]).json()["ids"]
    assert client.get(f"/api/library/{ids[0]}/thumb", headers=admin).status_code == 404
    # 正常大小的图照样有缩略图
    ok = upload_library(client, admin, act.id,
                        [("普通.png", _png(size=(1200, 800)))]).json()["ids"]
    assert client.get(f"/api/library/{ok[0]}/thumb", headers=admin).status_code == 200


def test_只有图片PDF视频能在线打开_网页一律下载(client, admin, enrolled_activity):
    act, _shift, _u = enrolled_activity
    ids = upload_library(client, admin, act.id,
                         [("页面.html", b"<script>alert(1)</script>" + _content()),
                          ("图.png", _png())]).json()["ids"]
    r = client.get(dl_url(client, admin, f"/api/library/{ids[0]}?inline=1"))
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["x-content-type-options"] == "nosniff"
    r = client.get(dl_url(client, admin, f"/api/library/{ids[1]}?inline=1"))
    assert r.headers["content-type"] == "image/png"
    assert r.headers["content-disposition"].startswith("inline")


# ---------------------------------------------------------------- 下载改名与打包

def test_管理者下载志愿者的文件带姓名学号_打包下载(client, admin, enrolled_activity):
    act, _shift, a_user = enrolled_activity
    _open_upload(client, admin, act.id)
    a = login(client, a_user.student_id)
    vol = upload_library(client, a, act.id,
                         [("IMG_1.jpg", _content("1")), ("IMG_1.jpg", _content("2"))],
                         staff=False).json()["ids"]
    mine = upload_library(client, admin, act.id,
                          [("手册.pdf", _content())]).json()["ids"]

    prefix = f"{a_user.name}-{a_user.student_id}-"
    r = client.get(dl_url(client, admin, f"/api/library/{vol[0]}"))
    assert r.status_code == 200 and _names(r) == prefix + "IMG_1.jpg"
    r = client.get(dl_url(client, a, f"/api/library/{vol[0]}"))
    assert _names(r) == "IMG_1.jpg", "本人下载自己的不加前缀"
    r = client.get(dl_url(client, admin, f"/api/library/{mine[0]}"))
    assert _names(r) == "手册.pdf", "管理者自己传的不加前缀"

    ids = ",".join(vol + mine)
    path = f"/api/staff/activities/{act.id}/library.zip?ids={ids}"
    r = client.get(dl_url(client, admin, path))
    assert r.status_code == 200, r.text
    name = _names(r)
    assert name.startswith(f"{act.title}-活动资料-") and name.endswith(".zip")
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert sorted(zf.namelist()) == sorted(
            [prefix + "IMG_1.jpg", prefix + "IMG_1（2）.jpg", "手册.pdf"])
    # 志愿者没有打包接口
    assert client.get(dl_url(client, a, path)).status_code == 403


# ---------------------------------------------------------------- 文件夹与链接

def test_文件夹_新建重名改名删除(client, admin, db, enrolled_activity):
    act, _shift, a_user = enrolled_activity
    base = f"/api/staff/activities/{act.id}/library/folders"
    r = client.post(base, headers=admin, json={"name": "培训资料"})
    assert r.status_code == 200, r.text
    folder = r.json()["id"]
    r = client.post(base, headers=admin, json={"name": " 培训资料 "})
    assert r.status_code == 409 and r.json()["detail"] == lib.FOLDER_DUP
    sub = client.post(base, headers=admin,
                      json={"name": "第二次培训", "parent_id": folder}).json()["id"]

    system = next(f for f in _staff_view(client, admin, act.id)["folders"]
                  if f["system"] == lib.VOLUNTEER)
    r = client.patch(f"/api/staff/library/folders/{system['id']}", headers=admin,
                     json={"name": "改个名"})
    assert r.status_code == 400 and r.json()["detail"] == lib.FOLDER_SYSTEM
    assert client.delete(f"/api/staff/library/folders/{system['id']}",
                         headers=admin).status_code == 400

    att = upload_library(client, admin, act.id, [("急救.pdf", _content())],
                         folder_id=sub).json()["ids"][0]
    # 志愿者只看到里面有他能看的文件的文件夹（连同上层）
    view = _vol_view(client, login(client, a_user.student_id), act.id).json()
    assert {f["name"] for f in view["folders"]} == {"培训资料", "第二次培训"}

    r = client.patch(f"/api/staff/library/folders/{folder}", headers=admin,
                     json={"name": "培训"})
    assert r.status_code == 200 and r.json()["name"] == "培训"
    stored = db.get(Attachment, att).stored_name
    r = client.delete(f"/api/staff/library/folders/{folder}", headers=admin)
    assert r.status_code == 200 and r.json()["deleted"] == 1
    db.expire_all()
    assert db.get(Attachment, att) is None
    assert db.get(LibraryFolder, sub) is None
    assert file_released(db, stored)


@pytest.mark.parametrize("bad", ["", "   "])
def test_文件夹名不能为空(client, admin, enrolled_activity, bad):
    act, _shift, _u = enrolled_activity
    r = client.post(f"/api/staff/activities/{act.id}/library/folders",
                    headers=admin, json={"name": bad})
    assert r.status_code == 400


def test_外部链接(client, admin, enrolled_activity):
    act, _shift, a_user = enrolled_activity
    url = f"/api/staff/activities/{act.id}/library/links"
    r = client.post(url, headers=admin, json={"title": "培训视频",
                                              "url": "javascript:alert(1)"})
    assert r.status_code == 400
    r = client.post(url, headers=admin, json={"title": "培训视频",
                                              "url": "https://pan.ruc.edu.cn/x"})
    assert r.status_code == 200, r.text
    [f] = _vol_view(client, login(client, a_user.student_id), act.id).json()["files"]
    assert (f["kind"], f["url"]) == ("link", "https://pan.ruc.edu.cn/x")


def test_上传设置只认本活动的岗位(client, admin, enrolled_activity):
    act, _shift, _u = enrolled_activity
    r = client.put(f"/api/staff/activities/{act.id}/library/settings", headers=admin,
                   json={"on": True, "range": "posts", "posts": ["p_other"]})
    assert r.status_code == 400 and r.json()["detail"] == lib.POSTS_EMPTY
    assert _staff_view(client, admin, act.id)["upload"]["on"] is False


def test_岗位选项带时段_同名岗位的称呼带上时段(client, admin, db, enrolled_activity,
                                    take_student):
    """勾岗位的地方要分得清同名的几班：每个选项都带时段；卡片、提示条用的称呼
    只有重名时才在后面跟上时段。"""
    from backend.models import span_text
    act, shift, a_user = enrolled_activity
    first = shift.positions[0]
    p1, _u1 = _second_post(db, act, take_student)
    p2, _u2 = _second_post(db, act, take_student)
    db.expire_all()
    g1, g2 = db.get(Position, p1.id).shift, db.get(Position, p2.id).shift
    assert g1.span_text() == span_text(g1.start_time, g1.end_time)

    view = _staff_view(client, admin, act.id)
    opts = {o["id"]: o for o in view["posts"]}
    assert opts[first.id]["time_text"] == shift.span_text()
    assert opts[first.id]["label"] == first.name
    for p, g in ((p1, g1), (p2, g2)):
        assert opts[p.id]["name"] == "检录"
        assert opts[p.id]["time_text"] == g.span_text()
        assert opts[p.id]["label"] == f"检录（{g.span_text()}）"
        assert view["post_names"][p.id] == opts[p.id]["label"]
    assert view["post_names"][first.id] == first.name

    vol = _vol_view(client, login(client, a_user.student_id), act.id).json()
    assert vol["post_names"][p1.id] == f"检录（{g1.span_text()}）"


# ---------------------------------------------------------------- 通知

def test_勾了通知只发给能看到的人(client, admin, db, enrolled_activity, take_student):
    act, _shift, a_user = enrolled_activity
    p2, b_user = _second_post(db, act, take_student)
    r = upload_library(client, admin, act.id, [("检录口令卡.docx", _content())],
                       visibility="posts", posts=[p2.id], notify="true")
    assert r.status_code == 200 and r.json()["notified"] == 1
    prefix = f"「{act.title}」新增活动资料："
    [note] = inbox(db, b_user.student_id, prefix)
    assert note.title == prefix + "检录口令卡.docx"
    assert inbox(db, a_user.student_id, prefix) == []
    # 不勾就不发
    upload_library(client, admin, act.id, [("另一份.pdf", _content())])
    assert len(inbox(db, b_user.student_id, prefix)) == 1


# ---------------------------------------------------------------- 岗位学习材料

def test_详情页岗位卡片照旧列出学习材料(client, admin, enrolled_activity):
    act, shift, a_user = enrolled_activity
    pid = shift.positions[0].id
    folder = next(f["id"] for f in _staff_view(client, admin, act.id)["folders"]
                  if f["system"] == lib.POSITION)
    att = upload_library(client, admin, act.id, [("岗前须知.pdf", _content())],
                         folder_id=folder, visibility="posts", posts=[pid]
                         ).json()["ids"][0]
    a = login(client, a_user.student_id)
    d = client.get(f"/api/activities/{act.id}", headers=a).json()
    p = d["shifts"][0]["positions"][0]
    assert p["material_count"] == 1
    assert [x["url"] for x in p["attachments"]] == [f"/api/library/{att}"]
    assert client.get(dl_url(client, a, f"/api/library/{att}")).status_code == 200


def test_详情页的资料入口只对正式报名的人开(client, db, enrolled_activity, take_student):
    act, _shift, a_user = enrolled_activity
    _p, waiting = _second_post(db, act, take_student, status="waitlisted")
    outsider = student_row(db, take_student())
    db.commit()
    for user, want in ((a_user, True), (waiting, False), (outsider, False)):
        h = login(client, user.student_id)
        d = client.get(f"/api/activities/{act.id}", headers=h).json()
        assert d["library_open"] is want, user.student_id


def test_岗位删掉后可见范围收口(db, enrolled_activity):
    """只给已删岗位看的学习材料跟着删；别处的资料没人能看了改成仅管理者，不删；
    开给已删岗位的上传范围拿掉，一个不剩就关掉上传。"""
    act, shift, _u = enrolled_activity
    p1 = shift.positions[0].id
    only_gone = add_position_material(db, act.id, ["p_gone"], title="只给已删的")
    both = add_position_material(db, act.id, [p1, "p_gone"], title="两个岗位")
    other = Attachment(id=uid("att"), owner_type="library", owner_id=act.id,
                       activity_id=act.id, kind="link", title="志愿者的",
                       url="https://x.y/z", visibility="posts",
                       visible_posts=["p_gone"], by_volunteer=True)
    db.add(other)
    a = db.get(Activity, act.id)
    a.lib_upload_on, a.lib_upload_posts = True, ["p_gone"]
    db.commit()
    ids = (only_gone.id, both.id, other.id)

    lib.prune_posts(db, act.id)
    db.commit()
    db.expire_all()
    assert db.get(Attachment, ids[0]) is None
    assert db.get(Attachment, ids[1]).visible_posts == [p1]
    kept = db.get(Attachment, ids[2])
    assert (kept.visibility, kept.visible_posts) == ("admin", [])
    a = db.get(Activity, act.id)
    assert (a.lib_upload_on, a.lib_upload_posts) == (False, [])


def test_复制活动带上岗位学习材料_不带别的资料(client, admin, db, enrolled_activity):
    from conftest import upload_qr
    act, shift, _u = enrolled_activity
    pid = shift.positions[0].id
    add_position_material(db, act.id, [pid], title="岗前须知")
    db.commit()
    upload_library(client, admin, act.id, [("现场图.pdf", _content())])
    r = client.post(f"/api/staff/activities/{act.id}/copy", headers=admin,
                    json={"title": f"复制 {uid('t')}",
                          "contact_group_qr": upload_qr(client, admin)})
    assert r.status_code == 200, r.text
    view = _staff_view(client, admin, r.json()["id"])
    assert [f["title"] for f in view["files"]] == ["岗前须知"]
    assert view["files"][0]["posts"] == [view["posts"][0]["id"]]


# ---------------------------------------------------------------- 清理

def test_每日清理不碰资料库文件(client, admin, db, enrolled_activity):
    """资料一直保留：附件清理、通知附件清理、文件保留期清理都不该动它。"""
    from backend.scheduled import (purge_orphan_attachments, purge_unsent_notify_files,
                                   purge_unused_files)
    act, _shift, a_user = enrolled_activity
    _open_upload(client, admin, act.id)
    a = login(client, a_user.student_id)
    att = upload_library(client, a, act.id, [("老照片.jpg", _content())],
                         staff=False).json()["ids"][0]
    row = db.get(Attachment, att)
    row.created_at = now() - timedelta(days=400)
    db.commit()
    stored = row.stored_name
    purge_orphan_attachments(db)
    purge_unsent_notify_files(db)
    purge_unused_files(db)
    db.expire_all()
    assert db.get(Attachment, att) is not None
    assert filestore.path_of(stored).is_file() and not file_released(db, stored)


# ---------------------------------------------------------------- 部门成员与操作日志

def test_部门成员能看能下载_不能写_下载照样带姓名学号(client, admin, db,
                                         enrolled_activity):
    """资料库对部门成员放开（2026-12-16 马霄宇定）：跟着归属骨干看得到的活动，
    资料能看能逐个下载，下载志愿者传的文件和管理者一样改名；写请求和打包下载照例被拦。"""
    from backend.models import ActivityManager
    from conftest import LIAISON_CORE, LIAISON_MEMBER
    act, _shift, a_user = enrolled_activity
    core = student_row(db, LIAISON_CORE)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id, user_id=core.id,
                           added_by=core.id))
    db.commit()
    _open_upload(client, admin, act.id)
    a = login(client, a_user.student_id)
    att = upload_library(client, a, act.id, [("合影.jpg", _content())],
                         staff=False).json()["ids"][0]

    member = login(client, LIAISON_MEMBER)
    view = _staff_view(client, member, act.id)
    assert view["can_write"] is False and att in {f["id"] for f in view["files"]}
    r = client.get(dl_url(client, member, f"/api/library/{att}"))
    assert r.status_code == 200
    assert _names(r) == f"{a_user.name}-{a_user.student_id}-合影.jpg"
    # 打包下载和别的导出一样不给部门成员（见 deps.TRAINEE_DENIED_READS）
    r = client.get(dl_url(client, member,
                          f"/api/staff/activities/{act.id}/library.zip?ids={att}"))
    assert r.status_code == 403
    r = upload_library(client, member, act.id, [("x.pdf", _content())])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "TRAINEE_READONLY"


def test_部门成员打开资料库_不往库里建默认文件夹(client, db, enrolled_activity):
    """部门成员只读：页签里照样列出两个默认文件夹，但库里不建。"""
    from backend.models import ActivityManager
    from conftest import LIAISON_CORE, LIAISON_MEMBER
    act, _shift, _u = enrolled_activity
    core = student_row(db, LIAISON_CORE)
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id, user_id=core.id,
                           added_by=core.id))
    db.commit()
    view = _staff_view(client, login(client, LIAISON_MEMBER), act.id)
    assert {f["system"] for f in view["folders"]} >= {lib.VOLUNTEER, lib.POSITION}
    db.expire_all()
    assert db.query(LibraryFolder).filter(
        LibraryFolder.activity_id == act.id).count() == 0


def test_下载和预览记操作日志_缩略图不记(client, admin, enrolled_activity):
    from urllib.parse import urlencode

    from backend import oplog
    act, _shift, _u = enrolled_activity
    since = now().isoformat(timespec="milliseconds")
    att = upload_library(client, admin, act.id,
                         [("图.png", _png(size=(20, 20)))]).json()["ids"][0]
    assert client.get(dl_url(client, admin, f"/api/library/{att}")).status_code == 200
    assert client.get(f"/api/library/{att}/thumb", headers=admin).status_code == 200
    oplog.flush()
    r = client.get("/api/staff/oplogs?" + urlencode({"start": since, "size": 100}),
                   headers=admin)
    assert r.status_code == 200, r.text
    downloads = [x for x in r.json()["items"] if x["kind"] == "download"]
    assert [x["path"] for x in downloads] == [f"/api/library/{att}"]
    assert downloads[0]["label"] == "活动资料：下载/预览"
