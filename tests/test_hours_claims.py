"""校外时长补登：提交与校验、审批与撤销、通知、附件权限、导出。

这条账不并进 HoursRecord（校外活动没有场次/报名/签到），所以这里也顺带钉住
「不碰活动那套」：补登进出不影响任何活动的时长状态。
"""
from __future__ import annotations

from io import BytesIO

from openpyxl import load_workbook

from backend import config
from backend.models import Attachment, AuditLog, HoursClaim
from conftest import LIAISON_CORE, LIAISON_HEAD, dl_url, inbox, login, student_row

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PDF = b"%PDF-1.4\n" + b"\x00" * 64
DESC = "在社区服务中心做垃圾分类引导，上午两小时、下午两小时，负责两个投放点"


def _submit(client, headers, *, title="社区环保志愿服务", day="2026-03-05",
            hours="3", desc=DESC, note="", proofs=None, photos=None):
    files = [("proofs", p) for p in (proofs if proofs is not None
                                     else [("证明.pdf", PDF, "application/pdf")])]
    files += [("photos", p) for p in (photos if photos is not None
                                      else [("现场.png", PNG, "image/png")])]
    return client.post("/api/me/hours-claims", headers=headers,
                       data={"title": title, "service_date": day, "hours": hours, "service_desc": desc, "note": note},
                       files=files)


def test_提交成功并通知对外联络部(client, db, liaison, take_student):
    sid = take_student()
    me = login(client, sid)
    r = _submit(client, me)
    assert r.status_code == 200, r.text
    claim = r.json()
    assert claim["status"] == "pending" and claim["hours"] == 3
    assert len(claim["files"]["proofs"]) == 1 and len(claim["files"]["photos"]) == 1
    assert claim["can_withdraw"] is True

    # 证明材料与照片挂在 Attachment 上，且不属于任何活动
    rows = (db.query(Attachment)
            .filter(Attachment.owner_id == claim["id"]).all())
    assert {x.owner_type for x in rows} == {"claim_proof", "claim_photo"}
    assert all(x.activity_id == "" for x in rows)

    # 待审批通知发给对外联络部部长（值班人优先，见 liaison.vb_contacts）
    assert len(inbox(db, LIAISON_HEAD, f"志愿时长补登审批｜{claim['title']}")) == 1
    # 留痕
    assert db.query(AuditLog).filter(AuditLog.target_type == "hours_claim",
                                     AuditLog.target_id == claim["id"]).count() == 1


def test_字段校验(client, take_student):
    me = login(client, take_student())
    # 活动日期不能填将来，格式只认 YYYY-MM-DD
    assert _submit(client, me, day="2099-01-01").status_code == 400
    for bad in ("", "2026-03-05 09:00", "3月5日"):
        assert _submit(client, me, day=bad).status_code == 400, bad
    # 时长：0、负数、超过上限、不是 0.5 的倍数、NaN/inf（与 0 和上限的比较对它们恒为假，
    # 不先挡住就会一路混到 round() 上炸成 500）
    for bad in ("0", "-1", str(config.CLAIM_HOURS_MAX + 1), "1.2", "nan", "inf"):
        assert _submit(client, me, hours=bad).status_code == 400, bad
    # 名称与服务描述
    assert _submit(client, me, title="短").status_code == 400
    assert _submit(client, me, desc="太短").status_code == 400
    assert _submit(client, me, note="备注" * 200).status_code == 400
    # 证明材料与照片都必须有
    assert _submit(client, me, proofs=[]).status_code == 400
    assert _submit(client, me, photos=[]).status_code == 400
    # 材料的格式与张数
    assert _submit(client, me, proofs=[("x.png", b"<html>", "image/png")]).status_code == 400
    assert _submit(client, me, photos=[("x.pdf", PDF, "application/pdf")]).status_code == 400
    too_many = [(f"{i}.png", PNG, "image/png")
                for i in range(config.CLAIM_MAX_PHOTOS + 1)]
    assert _submit(client, me, photos=too_many).status_code == 400
    # 被拒的请求什么都没落库
    assert client.get("/api/me/hours-claims", headers=me).json()["items"] == []


def test_资料不完整不给提(client, db, take_student):
    """导出要身份证号与学院，缺了就录不进志愿北京，先让人补档案。"""
    from backend.models import User

    sid = take_student()
    u = db.query(User).filter(User.student_id == sid).one()
    u.id_card = ""
    u.no_mainland_id = False
    db.commit()
    r = _submit(client, login(client, sid))
    assert r.status_code == 400 and "档案" in r.json()["detail"]


def test_同名同天不能重复提交(client, take_student):
    me = login(client, take_student())
    assert _submit(client, me).status_code == 200
    r = _submit(client, me, hours="2")
    assert r.status_code == 400 and "已经登记过" in r.json()["detail"]
    # 隔一天、或换个名字，可以再提
    assert _submit(client, me, day="2026-03-06").status_code == 200


def test_只填日期_当天的活动也能登记(client, take_student):
    """只填哪一天：今天参加完的活动当天就能登记，不会被当成「将来」。"""
    from backend.models import now

    me = login(client, take_student())
    today = now().date().isoformat()
    r = _submit(client, me, day=today, hours="8")
    assert r.status_code == 200, r.text
    assert r.json()["service_date"] == today
    assert "start_at" not in r.json() and "time_text" not in r.json()


def test_两个标签页同时提交同一条_只进一条(client, db, take_student, monkeypatch):
    """去重和限频都是先查后写：锁外的检查两个请求都过得去，写之前在锁里按人
    重查一遍，后到的那个看得见先到的那条。把写附件拖慢，保证两个请求都已经
    过了锁外的检查。"""
    import threading
    import time

    from fastapi.testclient import TestClient

    from backend import uploads
    from backend.main import app
    from backend.models import User

    real = uploads.save_files

    def slow(*a, **kw):
        time.sleep(0.4)
        return real(*a, **kw)
    monkeypatch.setattr(uploads, "save_files", slow)

    sid = take_student()
    me = login(client, sid)
    gate = threading.Barrier(2)
    out = [None, None]

    def go(i):
        with TestClient(app) as c:
            gate.wait()
            out[i] = _submit(c, me, title="两个标签页同时提交")
    ths = [threading.Thread(target=go, args=(i,)) for i in range(2)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert sorted(r.status_code for r in out) == [200, 400], [r.text for r in out]
    uid_ = db.query(User.id).filter(User.student_id == sid).scalar()
    db.expire_all()
    assert db.query(HoursClaim).filter(HoursClaim.user_id == uid_).count() == 1


def test_累计时长不受列表条数限制(client, db, take_student):
    """列表只列最近 100 条，累计时长对全部补登求和。"""
    from datetime import date, timedelta

    from backend.models import User, now, uid

    sid = take_student()
    u = db.query(User).filter(User.student_id == sid).one()
    t = now()
    for i in range(105):
        db.add(HoursClaim(id=uid("hcl"), user_id=u.id, title=f"校外服务{i}",
                          service_date=date(2025, 1, 1) + timedelta(days=i),
                          hours=2, approved_hours=1 if i % 2 else None,
                          service_desc=DESC, status="approved",
                          submitted_at=t - timedelta(minutes=i)))
    db.add(HoursClaim(id=uid("hcl"), user_id=u.id, title="没通过的",
                      service_date=date(2025, 1, 1), hours=5, service_desc=DESC,
                      status="rejected", submitted_at=t - timedelta(days=30)))
    db.commit()
    d = client.get("/api/me/hours-claims", headers=login(client, sid)).json()
    assert len(d["items"]) == 100
    # 53 条按申报的 2 小时、52 条按核定的 1 小时；驳回的不算
    assert d["counted_total"] == 53 * 2 + 52 * 1


def test_证明材料文件名太长时截断保留扩展名(client, take_student):
    """文件名主体截掉，.pdf 留着：页面按后缀认 PDF，没了后缀就当图片显示成坏图。"""
    me = login(client, take_student())
    name = "证" * 200 + ".pdf"
    r = _submit(client, me, proofs=[(name, PDF, "application/pdf")],
                photos=[("照" * 200 + ".PNG", PNG, "image/png")])
    assert r.status_code == 200, r.text
    [proof] = r.json()["files"]["proofs"]
    [photo] = r.json()["files"]["photos"]
    assert len(proof["title"]) == 160 and proof["title"].endswith("证.pdf")
    assert len(photo["title"]) == 160 and photo["title"].endswith(".PNG")


def test_分页参数越界不会打成_500(client, liaison, take_student):
    """page=0 会拼出 OFFSET -20，Postgres 直接报错 500；照别的列表接口夹在 1 起。"""
    head = login(client, LIAISON_HEAD)
    for q in ("page=0", "page=-3", "size=0", "size=-1", "size=9999"):
        r = client.get(f"/api/staff/hours-claims?{q}", headers=head)
        assert r.status_code == 200, f"{q} → {r.status_code}"
    me = login(client, take_student())
    assert client.get("/api/me/hours-claims", headers=me).status_code == 200


def test_每小时条数上限(client, take_student):
    me = login(client, take_student())
    for i in range(config.CLAIM_PER_HOUR):
        r = _submit(client, me, title=f"社区环保志愿服务第{i}场")
        assert r.status_code == 200, r.text
    r = _submit(client, me, title="再来一场")
    assert r.status_code == 429


def test_非对外联络部的人审批不了(client, db, take_student):
    me = login(client, take_student())
    cid = _submit(client, me).json()["id"]
    head = login(client, LIAISON_HEAD)
    # 本人与无关的人看不到队列，也拍不了板
    assert client.get("/api/staff/hours-claims", headers=me).status_code == 403
    assert client.post(f"/api/staff/hours-claims/{cid}/decide", headers=me,
                       json={"approve": True}).status_code == 403
    # 部长能看
    assert client.get("/api/staff/hours-claims", headers=head).status_code == 200


def test_通过可核定不一样的时长(client, db, liaison, take_student):
    sid = take_student()
    me = login(client, sid)
    cid = _submit(client, me, hours="6").json()["id"]
    head = login(client, LIAISON_HEAD)
    r = client.post(f"/api/staff/hours-claims/{cid}/decide", headers=head,
                    json={"approve": True, "hours": 4, "reply": "按服务记录核减 2 小时"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "approved" and out["counted_hours"] == 4

    assert len(inbox(db, sid, "时长补登已通过")) == 1
    mine = client.get("/api/me/hours-claims", headers=me).json()
    assert mine["counted_total"] == 4
    # 核定超上限也不行
    cid2 = _submit(client, me, title="第二场社区环保志愿服务").json()["id"]
    assert client.post(f"/api/staff/hours-claims/{cid2}/decide", headers=head,
                       json={"approve": True,
                             "hours": config.CLAIM_HOURS_MAX + 1}).status_code == 400
    # 也不能高于本人申报的（文档写的是「核减」）：往上加等于给「给自己人加时长」留一条路
    r = client.post(f"/api/staff/hours-claims/{cid2}/decide", headers=head,
                    json={"approve": True, "hours": 4})
    assert r.status_code == 400 and "申报" in r.json()["detail"]
    assert client.post(f"/api/staff/hours-claims/{cid2}/decide", headers=head,
                       json={"approve": True, "hours": 3}).status_code == 200


def test_材料图片内联_PDF走下载(client, take_student):
    """PDF 不能内联：浏览器会把当前页面换成 PDF 阅读器，审批到一半找不回审批页。"""
    me = login(client, take_student())
    claim = _submit(client, me).json()
    pdf = client.get(claim["files"]["proofs"][0]["url"], headers=me)
    png = client.get(claim["files"]["photos"][0]["url"], headers=me)
    assert "attachment" in pdf.headers["content-disposition"]
    assert "inline" in png.headers["content-disposition"]


def test_驳回要写理由并通知本人(client, db, liaison, take_student):
    sid = take_student()
    me = login(client, sid)
    cid = _submit(client, me).json()["id"]
    head = login(client, LIAISON_HEAD)
    assert client.post(f"/api/staff/hours-claims/{cid}/decide", headers=head,
                       json={"approve": False, "reply": ""}).status_code == 400
    r = client.post(f"/api/staff/hours-claims/{cid}/decide", headers=head,
                    json={"approve": False, "reply": "证明材料看不清活动时间，请重传"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert len(inbox(db, sid, "时长补登未通过")) == 1
    assert client.get("/api/me/hours-claims", headers=me).json()["counted_total"] == 0
    # 驳回后可以补充材料重新登记
    assert _submit(client, me, day="2026-03-07").status_code == 200


def test_待审批可撤回_通过后只能由外联撤销(client, db, liaison, take_student):
    sid = take_student()
    me = login(client, sid)
    cid = _submit(client, me).json()["id"]
    assert client.post(f"/api/me/hours-claims/{cid}/withdraw",
                       headers=me).status_code == 200
    assert db.query(HoursClaim).filter(HoursClaim.id == cid).count() == 0
    assert db.query(Attachment).filter(Attachment.owner_id == cid).count() == 0

    cid2 = _submit(client, me, title="第二场社区环保志愿服务").json()["id"]
    head = login(client, LIAISON_HEAD)
    assert client.post(f"/api/staff/hours-claims/{cid2}/revoke", headers=head,
                       json={"reason": "还没通过"}).status_code == 409
    client.post(f"/api/staff/hours-claims/{cid2}/decide", headers=head,
                json={"approve": True})
    assert client.post(f"/api/me/hours-claims/{cid2}/withdraw",
                       headers=me).status_code == 409
    # 撤销：写理由、通知本人、时长不再计入
    assert client.post(f"/api/staff/hours-claims/{cid2}/revoke", headers=head,
                       json={"reason": ""}).status_code == 400
    r = client.post(f"/api/staff/hours-claims/{cid2}/revoke", headers=head,
                    json={"reason": "材料系伪造，已与主办方核实"})
    assert r.status_code == 200 and r.json()["status"] == "revoked"
    [note] = inbox(db, sid, "时长补登已撤销")
    assert "原计入的 3 小时不再计入" in note.content
    assert client.get("/api/me/hours-claims", headers=me).json()["counted_total"] == 0


def test_材料只有本人与审批线上的人能看(client, db, liaison, take_student):
    me_sid, other_sid = take_student(), take_student()
    me, other = login(client, me_sid), login(client, other_sid)
    claim = _submit(client, me).json()
    url = claim["files"]["proofs"][0]["url"]
    assert client.get(url, headers=me).status_code == 200
    assert client.get(url, headers=other).status_code == 404
    assert client.get(url, headers=login(client, LIAISON_HEAD)).status_code == 200
    # 通用的材料下载接口不给补登的附件：拿到 id 也绕不过上面这套权限
    assert client.get(f"/api/materials/{claim['files']['proofs'][0]['id']}",
                      headers=me).status_code == 404


def test_队列和材料只给审批补登的人(client, db, liaison, take_student):
    claim = _submit(client, login(client, take_student()),
                    title="只给审批人看的那条").json()
    # 不在班的骨干进得了「活动审批」页，但拍不了补登：队列是空的，材料看不了
    core = login(client, LIAISON_CORE)
    r = client.get("/api/staff/hours-claims", headers=core)
    assert r.status_code == 200, r.text
    assert r.json()["items"] == [] and r.json()["can_decide"] is False
    assert client.get(claim["files"]["proofs"][0]["url"], headers=core).status_code == 404
    head = login(client, LIAISON_HEAD)
    d = client.get("/api/staff/hours-claims?status=pending", headers=head).json()
    assert d["can_decide"] and claim["id"] in [x["id"] for x in d["items"]]


def test_审批人自己的补登要由别人批(client, db, liaison, extra_core):
    from backend import scheduled
    from backend.models import now

    liaison.duty_user_id = extra_core.id
    db.commit()
    sid = extra_core.student_id
    me = login(client, sid)
    claim = _submit(client, me, title="值班人自己的校外服务").json()
    # 轮到的值班人就是提交人：通知往上找部长，不发给他自己
    assert len(inbox(db, LIAISON_HEAD, "志愿时长补登审批｜值班人自己的校外服务")) == 1
    assert inbox(db, sid, "[时长补登]") == []

    mine = [x for x in client.get("/api/staff/hours-claims", headers=me).json()["items"]
            if x["id"] == claim["id"]]
    assert mine and mine[0]["mine"] is True
    url = f"/api/staff/hours-claims/{claim['id']}/decide"
    r = client.post(url, headers=me, json={"approve": True})
    assert r.status_code == 403 and "其他人" in r.json()["detail"]
    head = login(client, LIAISON_HEAD)
    assert client.post(url, headers=head, json={"approve": True}).status_code == 200
    # 撤销也一样：已通过的那条本人撤不了，要由别人撤
    revoke = f"/api/staff/hours-claims/{claim['id']}/revoke"
    r = client.post(revoke, headers=me, json={"reason": "我自己撤掉"})
    assert r.status_code == 403 and "其他人" in r.json()["detail"]
    db.expire_all()
    assert db.get(HoursClaim, claim["id"]).status == "approved"

    # 部长的值班日报里看得到这一条：谁提交、谁批的
    day = now().replace(hour=0, minute=0, second=0, microsecond=0)
    new, done, _ = scheduled._duty_digest_lines(db, liaison, day)
    assert any("值班人自己的校外服务" in x for x in new)
    assert any("值班人自己的校外服务" in x and "周砚" in x for x in done)


def test_部长自己提交的补登通知会长团(client, db, liaison):
    """往上找一层的最后一环：值班人和部长都是提交人时轮到会长团，
    不然这一条只通知了一个拍不了板的人（见 liaison.claim_contacts）。"""
    from backend import liaison as liaison_mod
    from backend.liaison import claim_contacts

    head = student_row(db, LIAISON_HEAD)
    assert [u.id for u in liaison_mod.vb_contacts(db)] == [head.id]   # 没人值班发部长
    contacts = claim_contacts(db, head)
    assert contacts and all(u.id != head.id for u in contacts)
    assert all(u.is_council(real=True) for u in contacts)


def test_导出把通过的补登写成一行(client, db, liaison, take_student):
    sid = take_student()
    me = login(client, sid)
    head = login(client, LIAISON_HEAD)
    cid = _submit(client, me, title="校外图书馆整理志愿服务", hours="4").json()["id"]
    client.post(f"/api/staff/hours-claims/{cid}/decide", headers=head,
                json={"approve": True, "hours": 3.5})
    # 撤销掉的那条不导出
    gone = _submit(client, me, title="撤销掉的那一场",
                   day="2026-03-08").json()["id"]
    client.post(f"/api/staff/hours-claims/{gone}/decide", headers=head,
                json={"approve": True})
    client.post(f"/api/staff/hours-claims/{gone}/revoke", headers=head,
                json={"reason": "重复登记"})

    r = client.get(dl_url(client, head, "/api/staff/hours-claims.xlsx"))
    assert r.status_code == 200
    ws = load_workbook(BytesIO(r.content)).active
    rows = list(ws.values)
    assert rows[0] == ("姓名", "学号", "学院", "身份证号", "活动名称",
                       "活动日期", "时长", "服务描述", "备注")
    # 表是全库通过的那些：只看这个学生自己的行（别的用例也提交过）
    mine = [row for row in rows[1:] if row[1] == sid]
    assert [row[4] for row in mine] == ["校外图书馆整理志愿服务"]
    assert mine[0][5] == "2026-03-05" and mine[0][6] == 3.5
    # 按活动日期筛：日期范围外的不导
    r = client.get(dl_url(client, head,
                          "/api/staff/hours-claims.xlsx?start=2026-03-06&end=2026-03-31"))
    assert r.status_code == 200
    assert [row for row in list(load_workbook(BytesIO(r.content)).active.values)[1:]
            if row[1] == sid] == []
    # 没有权限的拿不到这张表
    assert client.get(dl_url(client, me, "/api/staff/hours-claims.xlsx"),
                      follow_redirects=False).status_code == 403


def test_超时催办只催一次(client, db, liaison, take_student, monkeypatch):
    from datetime import timedelta

    from backend import config, scheduled
    from backend.models import now

    sid = take_student()
    me = login(client, sid)
    cid = _submit(client, me).json()["id"]
    claim = db.get(HoursClaim, cid)
    claim.submitted_at = now() - timedelta(hours=config.APPROVAL_REMIND_HOURS + 1)
    db.commit()

    assert scheduled.remind_stale_claims(db) == 1
    assert len(inbox(db, LIAISON_HEAD, "时长补登已等待")) == 1
    # 催过就不再催
    assert scheduled.remind_stale_claims(db) == 0
