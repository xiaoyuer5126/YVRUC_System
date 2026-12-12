"""志愿服装的领取与归还。

一场活动两个二维码：领取码、归还码。领取和归还是两个物理动作，发生在活动
的两头、常常是两张桌子，各贴各的码谁也不会扫错——所以这里不做签到那种
「同一个码扫两次」。

台账一人一条（activity_id + user_id 唯一）：领了记时间，还了再记一次。
"""
from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session as OrmSession

from ..account_merge import resolve_student_id
from ..audit import log as audit_log
from ..codes import insert_with_unique_code
from ..database import db_session
from ..deps import current_user, require_manager
from ..locks import user_lock
from ..models import (Activity, Enrollment, Position, Shift, User, AttireRecord,
                      AttireTask, iso, now, uid, where_text)
from ..perm import ensure_activity_manager
from ..qrcodes import page_qr

router = APIRouter(prefix="/api/attire", tags=["attire"])

ACTIONS = ("take", "return")


_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _token() -> str:
    """六位好念的码，去掉容易看错的 0/O、1/I。

    用 secrets 而不是 random：random 的序列能从输出里推算出来，码就能被猜中。
    """
    return "".join(secrets.choice(_ALPHABET) for _ in range(6))


def _need_attire_user_ids(db: OrmSession, activity_id: str) -> set[str]:
    """本活动里岗位服装为「统一发放」的正式志愿者；自备的不进台账。"""
    rows = (db.query(Enrollment.user_id)
            .join(Position, Enrollment.position_id == Position.id)
            .filter(Enrollment.activity_id == activity_id,
                    Enrollment.status == "enrolled",
                    Position.attire == "issued").distinct().all())
    return {r[0] for r in rows}


def _attire_task(db: OrmSession, token: str) -> AttireTask:
    task = db.query(AttireTask).filter(AttireTask.token == token.upper()).first()
    if task is None:
        raise HTTPException(404, "服装码无效")
    return task


def _positions_text(db: OrmSession, activity_id: str,
                    user_ids: set[str]) -> dict[str, str]:
    """每个人在本活动里领服装的岗位，「场次·岗位」，同名的只写一次。

    下拉里同名同学靠它区分；一人报了两个统一发放的岗位就都写上。
    """
    rows = (db.query(Enrollment.user_id, Shift, Position)
            .join(Position, Enrollment.position_id == Position.id)
            .join(Shift, Enrollment.shift_id == Shift.id)
            .filter(Enrollment.activity_id == activity_id,
                    Enrollment.user_id.in_(user_ids),
                    Enrollment.status == "enrolled",
                    Position.attire == "issued")
            .order_by(Shift.sort, Position.sort).all())
    out: dict[str, list[str]] = {}
    for user_id, shift, pos in rows:
        label = where_text(shift, pos)
        if label not in out.setdefault(user_id, []):
            out[user_id].append(label)
    return {k: "、".join(v) for k, v in out.items()}


def _my_group_user_ids(db: OrmSession, activity_id: str, user: User) -> set[str]:
    """user 作为组长管着的组员（同一岗位组里正式报上的人，不含自己）。不是组长为空。"""
    from .. import enroll_logic as logic

    ids: set[str] = set()
    for enr in (db.query(Enrollment)
                .filter(Enrollment.activity_id == activity_id,
                        Enrollment.user_id == user.id,
                        Enrollment.status == "enrolled",
                        Enrollment.is_leader.is_(True),
                        Enrollment.position_id.isnot(None)).all()):
        position = db.get(Position, enr.position_id)
        if position is None:
            continue
        pids = [p.id for p in logic.group_positions(db, position)]
        ids |= {r[0] for r in db.query(Enrollment.user_id)
                .filter(Enrollment.position_id.in_(pids),
                        Enrollment.status == "enrolled").all()}
    ids.discard(user.id)
    return ids


def _proxy_candidates(db: OrmSession, task: AttireTask, user: User) -> set[str]:
    """这张码此刻能替谁登记：本活动需要领服装的人里，除了自己——
    领取码：手上没有服装的（没领过，或领过又还了，与本人扫码可再领一致）；
    归还码：领了还没还的。"""
    need = _need_attire_user_ids(db, task.activity_id) - {user.id}
    holding = {r.user_id for r in db.query(AttireRecord)
               .filter(AttireRecord.activity_id == task.activity_id,
                       AttireRecord.returned_at.is_(None)).all()}
    return need - holding if task.action == "take" else need & holding


def _proxy_options(db: OrmSession, task: AttireTask, user: User) -> list[dict]:
    ids = _proxy_candidates(db, task, user)
    if not ids:
        return []
    mine = _my_group_user_ids(db, task.activity_id, user)
    where = _positions_text(db, task.activity_id, ids)
    users = db.query(User).filter(User.id.in_(ids)).all()
    # 姓名的拼音顺序由前端排（浏览器有中文排序规则，库里没有）
    return [{"user_id": u.id, "name": u.name, "position": where.get(u.id, ""),
             "mine": u.id in mine} for u in users]


# ======================= 学生扫码 =======================

@router.get("/task/{token}")
def task_info(token: str, db: OrmSession = Depends(db_session),
              user: User = Depends(current_user)):
    task = _attire_task(db, token)
    act = db.get(Activity, task.activity_id)
    rec = (db.query(AttireRecord)
           .filter(AttireRecord.activity_id == task.activity_id,
                   AttireRecord.user_id == user.id).first())
    need_attire = user.id in _need_attire_user_ids(db, task.activity_id)
    return {
        "activity_title": act.title if act else "",
        "action": task.action, "action_label": task.action_label(),
        "active": task.active,
        "need_attire": need_attire,
        "taken_at": iso(rec.taken_at) if rec else None,
        "returned_at": iso(rec.returned_at) if rec and rec.returned_at else None,
        # 替同学登记的候选：自己能扫这张码（需要领服装、码开着）才给
        "proxy_options": (_proxy_options(db, task, user)
                          if need_attire and task.active else []),
    }


@router.post("/scan/{token}")
def scan(token: str, db: OrmSession = Depends(db_session),
         user: User = Depends(current_user)):
    """扫码领取／归还。码本身已经指明了动作，不需要再传任何东西。"""
    task = _attire_task(db, token)
    if not task.active:
        raise HTTPException(409, "该服装码已关闭")
    if user.id not in _need_attire_user_ids(db, task.activity_id):
        raise HTTPException(403, "您在本活动的服装不由平台统一发放")
    # 和别人替他代登的请求排队：两边同时看到「没有记录」会各插一条撞唯一索引
    user_lock(db, user.id)

    rec = (db.query(AttireRecord)
           .filter(AttireRecord.activity_id == task.activity_id,
                   AttireRecord.user_id == user.id).first())
    if task.action == "take":
        if rec is not None and rec.returned_at is None:
            raise HTTPException(409, "您已经领过服装了")
        if rec is not None:       # 还过又来领：同一场活动允许再领一次
            rec.taken_at = now()
            rec.taken_by = None
            rec.taken_method = "scan"
            rec.returned_at = None
            rec.returned_by = None
            rec.returned_method = ""
        else:
            rec = AttireRecord(id=uid("atr"), activity_id=task.activity_id,
                             user_id=user.id, taken_method="scan")
            db.add(rec)
        db.commit()
        return {"ok": True, "action": "take", "message": "服装已领取，请按要求归还"}

    if rec is None:
        raise HTTPException(409, "未查询到您的领取记录，无法归还")
    if rec.returned_at is not None:
        raise HTTPException(409, "您已经归还过了")
    rec.returned_at = now()
    rec.returned_by = None
    rec.returned_method = "scan"
    db.commit()
    return {"ok": True, "action": "return", "message": "服装已归还，感谢参与"}


class ProxyBody(BaseModel):
    user_ids: list[str]


@router.post("/scan/{token}/proxy")
def scan_proxy(token: str, body: ProxyBody, db: OrmSession = Depends(db_session),
               user: User = Depends(current_user)):
    """替同学登记：扫码的人替同一活动里需要领服装的同学登记领取或归还，可多选。

    代登的人自己得能扫这张码（需要领服装、码开着），被代登的人按码的动作
    限在 _proxy_candidates 那批里。台账记下是谁代登的，被代登的人收到通知，
    登记错了本人能马上发现。
    """
    from ..integrations import msgcenter

    task = _attire_task(db, token)
    if not task.active:
        raise HTTPException(409, "该服装码已关闭")
    if user.id not in _need_attire_user_ids(db, task.activity_id):
        raise HTTPException(403, "您在本活动的服装不由平台统一发放")
    ids = list(dict.fromkeys(i for i in body.user_ids if i and i != user.id))
    if not ids:
        raise HTTPException(400, "未选择志愿者")

    # 按 id 顺序逐个上锁，和本人扫码、别人同时代登排成队；锁到之后再算候选，
    # 前一个请求刚登记过的人这时已经不在里面了
    for i in sorted(ids):
        user_lock(db, i)
    allowed = _proxy_candidates(db, task, user)
    users = {u.id: u for u in db.query(User).filter(User.id.in_(ids)).all()}
    recs = {r.user_id: r for r in db.query(AttireRecord)
            .filter(AttireRecord.activity_id == task.activity_id,
                    AttireRecord.user_id.in_(ids)).all()}
    taking = task.action == "take"
    done: list[User] = []
    skipped: list[str] = []
    for i in ids:
        u = users.get(i)
        if u is None:
            continue
        if i not in allowed:
            skipped.append(u.name)
            continue
        rec = recs.get(i)
        if taking:
            if rec is None:
                rec = AttireRecord(id=uid("atr"), activity_id=task.activity_id,
                                   user_id=i)
                db.add(rec)
            rec.taken_at = now()
            rec.taken_by = user.id
            rec.taken_method = "proxy"
            rec.returned_at = None
            rec.returned_by = None
            rec.returned_method = ""
        else:
            rec.returned_at = now()
            rec.returned_by = user.id
            rec.returned_method = "proxy"
        done.append(u)

    label = task.action_label()
    if not done and not skipped:        # 选的人都不是平台上的用户
        raise HTTPException(400, "未选择志愿者")
    if not done:
        raise HTTPException(409, PROXY_SKIP_MSG.format(
            names="、".join(skipped), reason=PROXY_SKIP_REASON[task.action]))
    act = db.get(Activity, task.activity_id)
    title = act.title if act else ""
    for u in done:
        msgcenter.send_user(db, u, "custom", data={"activity_id": task.activity_id},
                            title=f"志愿服装已代登记｜{title}",
                            content=f"{user.name}已替你登记{label}志愿服装。"
                                    f"如有误，请联系活动负责人。")
    names = "、".join(u.name for u in done)
    audit_log(db, actor=user, action="manual_checkin", target_type="attire",
              target_id=task.activity_id, target_label=title,
              activity_id=task.activity_id,
              summary=f"替 {len(done)} 位同学登记{label}服装：{names}")
    db.commit()
    return {"ok": True, "action": task.action, "done": len(done),
            "skipped": skipped,
            "skipped_text": (PROXY_SKIP_MSG.format(
                names="、".join(skipped), reason=PROXY_SKIP_REASON[task.action])
                if skipped else "")}


# 选的人在提交前被别人登记了（两人同时代登、本人刚扫过）：其余照登，这几位说一声
PROXY_SKIP_MSG = "{names}未登记：{reason}"
PROXY_SKIP_REASON = {"take": "已有领取记录", "return": "已归还"}


@router.get("/qr.svg", response_class=Response)
def qr(request: Request, token: str, base: str = ""):
    """领取／归还码。内容是落地页的完整网址，手机扫码直达。"""
    return page_qr(request, f"/attire/{token}", base)


# ======================= 管理端 =======================

staff = APIRouter(prefix="/api/staff", tags=["attire-staff"])


@staff.post("/activities/{activity_id}/attire-tasks")
def ensure_tasks(activity_id: str, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """生成本活动的领取码与归还码（幂等：已有就直接返回）。"""
    ensure_activity_manager(db, user, activity_id)
    act = db.get(Activity, activity_id)
    if act is None:
        raise HTTPException(404, "活动不存在")
    out = {}
    for action in ACTIONS:
        task = (db.query(AttireTask)
                .filter(AttireTask.activity_id == activity_id,
                        AttireTask.action == action).first())
        if task is None:
            task = insert_with_unique_code(
                db, AttireTask.token, _token,
                lambda code, action=action: AttireTask(
                    id=uid("atk"), activity_id=activity_id, action=action,
                    token=code, created_by=user.id))
            audit_log(db, actor=user, action="checkin_task", target_type="attire",
                      target_id=task.id, target_label=act.title,
                      activity_id=activity_id,
                      summary=f"生成服装{task.action_label()}码：{task.token}")
        out[action] = {"token": task.token, "active": task.active}
    db.commit()
    return out


@staff.get("/activities/{activity_id}/attire")
def attire_board(activity_id: str, db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    """服装台账：应领 / 已领 / 已还 / 未还，以及每个人的状态。"""
    ensure_activity_manager(db, user, activity_id)
    need = _need_attire_user_ids(db, activity_id)
    recs = {r.user_id: r for r in db.query(AttireRecord)
            .filter(AttireRecord.activity_id == activity_id).all()}
    tasks = {t.action: {"token": t.token, "active": t.active}
             for t in db.query(AttireTask)
             .filter(AttireTask.activity_id == activity_id).all()}

    # 代登人姓名：台账「领取 / 归还」列写「由某某代登」，出了错能找到人
    proxy_ids = {x for r in recs.values() for x, m in
                 ((r.taken_by, r.taken_method), (r.returned_by, r.returned_method))
                 if x and m == "proxy"}
    proxy_names = {u.id: u.name for u in
                   db.query(User).filter(User.id.in_(proxy_ids)).all()} if proxy_ids else {}

    def proxy_of(by: str | None, method: str) -> str:
        return proxy_names.get(by, "") if method == "proxy" else ""

    items = []
    for uid_ in need | set(recs):
        u = db.get(User, uid_)
        if u is None:
            continue
        r = recs.get(uid_)
        enr = (db.query(Enrollment, Position)
               .join(Position, Enrollment.position_id == Position.id)
               .filter(Enrollment.activity_id == activity_id,
                       Enrollment.user_id == uid_,
                       Enrollment.status == "enrolled").first())
        items.append({
            "name": u.name, "student_id": u.student_id, "college": u.college,
            "position": enr[1].name if enr else "",
            # 领了衣服后退出了本活动的人：岗位一栏写「已退出」，未归还里单独数出来
            "withdrawn": enr is None,
            "expected": uid_ in need,
            "taken": r is not None and r.returned_at is None,
            "returned": bool(r and r.returned_at),
            "taken_at": iso(r.taken_at) if r else None,
            "returned_at": iso(r.returned_at) if r and r.returned_at else None,
            "taken_proxy": proxy_of(r.taken_by, r.taken_method) if r else "",
            "returned_proxy": (proxy_of(r.returned_by, r.returned_method)
                               if r and r.returned_at else ""),
        })
    items.sort(key=lambda x: (x["returned"], not x["taken"], x["name"]))
    taken = sum(1 for x in items if x["taken"])
    returned = sum(1 for x in items if x["returned"])
    # 卡片口径：「已领」「未领」只算应领的人，保证 应领 = 已领 + 未领；
    # 「已归还」「未归还」算所有领过衣服的人，含领了之后退出、或岗位改成自备的人，
    # 这些人的衣服同样要追回来
    # 未领取：岗位统一发放服装、但既没在领也没还过的人
    not_taken = sum(1 for x in items
                    if x["expected"] and not x["taken"] and not x["returned"])
    outstanding_withdrawn = sum(1 for x in items if x["taken"] and x["withdrawn"])
    return {"tasks": tasks, "expected": len(need), "taken": taken,
            "received": len(need) - not_taken,
            "returned": returned, "outstanding": taken,
            "outstanding_withdrawn": outstanding_withdrawn,
            "not_taken": not_taken, "items": items}


class AttireOpBody(BaseModel):
    action: str                     # take / return / cancel_take / cancel_return
    student_ids: list[str]


@staff.post("/activities/{activity_id}/attire/batch")
def attire_batch(activity_id: str, body: AttireOpBody,
               db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    """手动勾选领取／归还／撤销。现场没网、码贴反了都得有人工兜底。"""
    ensure_activity_manager(db, user, activity_id)
    act = db.get(Activity, activity_id)
    if body.action not in ("take", "return", "cancel_take", "cancel_return"):
        raise HTTPException(400, "未知操作")
    # 去重：同一个学号勾了两次，两次都查不到记录（还没 flush），会插两条撞唯一索引
    sids = list(dict.fromkeys(s.strip() for s in body.student_ids if s.strip()))
    if not sids:
        raise HTTPException(400, "未选择志愿者")

    done, skipped = [], []
    for sid in sids:
        u = resolve_student_id(db, sid)
        if u is None:
            skipped.append(f"{sid}（学号不存在）")
            continue
        rec = (db.query(AttireRecord)
               .filter(AttireRecord.activity_id == activity_id,
                       AttireRecord.user_id == u.id).first())
        if body.action == "take":
            if rec is not None and rec.returned_at is None:
                skipped.append(f"{u.name}（已领取）")
                continue
            if rec is None:
                rec = AttireRecord(id=uid("atr"), activity_id=activity_id,
                                 user_id=u.id, taken_method="manual",
                                 taken_by=user.id)
                db.add(rec)
            else:
                rec.taken_at = now()
                rec.taken_by = user.id
                rec.taken_method = "manual"
                rec.returned_at = None
                rec.returned_by = None
                rec.returned_method = ""
        elif body.action == "return":
            if rec is None:
                skipped.append(f"{u.name}（没有领取记录）")
                continue
            if rec.returned_at is not None:
                skipped.append(f"{u.name}（已归还）")
                continue
            rec.returned_at = now()
            rec.returned_method = "manual"
            rec.returned_by = user.id
        elif body.action == "cancel_take":
            if rec is None:
                skipped.append(f"{u.name}（没有领取记录）")
                continue
            db.delete(rec)
        else:                       # cancel_return
            if rec is None or rec.returned_at is None:
                skipped.append(f"{u.name}（没有归还记录）")
                continue
            rec.returned_at = None
            rec.returned_by = None
            rec.returned_method = ""
        done.append(u.name)

    LABELS = {"take": "手动登记领取", "return": "手动登记归还",
              "cancel_take": "撤销领取", "cancel_return": "撤销归还"}
    audit_log(db, actor=user, action="manual_checkin", target_type="attire",
              target_id=activity_id, target_label=act.title if act else "",
              activity_id=activity_id,
              summary=f"服装{LABELS[body.action]} {len(done)} 人"
                      + (f"（跳过：{'、'.join(skipped[:5])}）" if skipped else ""))
    db.commit()
    return {"ok": True, "done": len(done), "skipped": skipped}


class AttireRemindBody(BaseModel):
    action: str = "return"          # take 催领取 / return 催归还
    shift_ids: list[str] = []       # 空 = 全部场次
    campuses: list[str] = []        # 空 = 全部校区
    need_ack: bool = False
    note: str = Field(default="", max_length=100)   # 随提醒带一句，如「还到学活 102」


@staff.post("/activities/{activity_id}/attire/remind")
def attire_remind(activity_id: str, body: AttireRemindBody | None = None,
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """催领取或催归还，可以只催某个场次、某个校区的人。

    催领取：岗位统一发放服装、但还没领的人——活动当天没穿统一服装，现场认不出是志愿者。
    催归还：领了还没还的人。

    为什么要能挑范围：现场往往是「东门那几个人还没还」或者「通州校区那批」，
    整场群发等于给几十个已经还了的人白推一条消息。
    """
    from ..integrations import msgcenter

    ensure_activity_manager(db, user, activity_id)
    act = db.get(Activity, activity_id)
    body = body or AttireRemindBody()
    if body.action not in ACTIONS:
        raise HTTPException(400, "未知操作")

    def in_scope(uid_: str) -> bool:
        """这个人是不是落在这回要提醒的范围里。多个场次/校区之间是「或」：
        勾了「当日」和「次日」就是这两场的人都要，不是要求两场都报了。"""
        if body.shift_ids:
            hit = (db.query(Enrollment.id)
                   .filter(Enrollment.activity_id == activity_id,
                           Enrollment.user_id == uid_,
                           Enrollment.shift_id.in_(body.shift_ids),
                           Enrollment.status == "enrolled").first())
            if hit is None:
                return False
        if body.campuses:
            u = db.get(User, uid_)
            if u is None or u.campus not in body.campuses:
                return False
        return True

    if body.action == "return":
        targets = [db.get(User, r.user_id) for r in
                   db.query(AttireRecord)
                   .filter(AttireRecord.activity_id == activity_id,
                           AttireRecord.returned_at.is_(None)).all()]
        empty_msg = "没有未归还的服装"
        title = f"请归还志愿服装｜{act.title}"
        text = (f"您在「{act.title}」领取的志愿服装尚未归还，"
                f"请尽快到指定地点归还并扫码登记。")
    else:
        # 领过就算数，不看还没还：还了的人已经领过这一次了，再催他去领
        # 「领取码」只会让他跑两趟
        taken = {r.user_id for r in db.query(AttireRecord)
                 .filter(AttireRecord.activity_id == activity_id).all()}
        targets = [db.get(User, uid_)
                   for uid_ in _need_attire_user_ids(db, activity_id)
                   if uid_ not in taken]
        empty_msg = "统一发放服装的人都已经领了"
        title = f"请领取志愿服装｜{act.title}"
        text = (f"您在「{act.title}」的岗位由平台统一发放志愿服装，尚无领取记录。\n"
                f"请到指定地点领取并扫码登记，之后按要求归还。")

    # 现场的事常在提醒里补一句（还到哪间屋、几点前），作为正文最后一行
    note = body.note.strip()
    if note:
        text += f"\n备注：{note}"

    targets = [u for u in targets if u is not None and in_scope(u.id)]
    scope = _scope_text(db, activity_id, body)
    if not targets:
        raise HTTPException(400, f"{empty_msg}（{scope}）")
    batch_id = uid("bat") if body.need_ack else None
    for u in targets:
        msgcenter.send_user(db, u, "custom", data={"activity_id": activity_id},
                        title=title, content=text,
                        need_ack=body.need_ack, batch_id=batch_id)
    label = "领取" if body.action == "take" else "归还"
    audit_log(db, actor=user, action="update", target_type="attire",
              target_id=activity_id, target_label=act.title,
              activity_id=activity_id,
              summary=f"提醒 {len(targets)} 位志愿者{label}服装（{scope}）"
                      + ("（要求签收）" if body.need_ack else ""))
    db.commit()
    return {"ok": True, "count": len(targets), "batch_id": batch_id,
            "scope": scope}


def _scope_text(db: OrmSession, activity_id: str, body: AttireRemindBody) -> str:
    """这次提醒的范围，写成一句人话——通知的回执和审计里都要看得懂。"""
    if body.shift_ids:
        names = [g.name for g in db.query(Shift)
                 .filter(Shift.id.in_(body.shift_ids)).all()]
        shifts = "、".join(names) if names else "未知场次"
    else:
        shifts = "全部场次"
    return f"{shifts} · {'、'.join(body.campuses) if body.campuses else '全部校区'}"
