"""学号变更后的账号转接：把旧学号账号的数据并到新学号账号。

本校升学后学号会变，学校 SSO 只认新学号，平台按新学号另建一个空账号，
旧账号从此没人登得进去。转接由本人在新账号上发起（核对微信号、身份证号，
再输发到旧手机号的短信验证码，见 routers/me.py），或由管理员手动发起；
两条路走的都是这里的 merge()。

并法：
  · 志愿者自己的记录（报名、签到、时长、申诉、补登、违规、通知、反馈、
    报名问卷附件、订阅）全部改挂到新账号；
  · 两个账号在同一处各有一条、而那张表只许一条的，按固定规则留一条
    （见各 _merge_* 函数），不拦转接——旧账号登不进来，没法让他先处理完；
  · 跟身份挂钩的不转：身份、青协层级、值班、带的部门成员、归口审批人、
    活动管理者。新账号要有这些，由管理员在角色管理里重新给。旧账号上的
    这些一并清掉，否则冻结的账号还会被当成部长、值班人收通知；
  · 「当时谁操作的」那些列（审批人、补签人、登记人……）不改，改了留痕就失真；
  · 旧账号行不删：留痕里写着它的 id，旧学号还要当别名，老名单里按旧学号
    能找到新账号（见 resolve_student_id）。

改了哪些行记进审计日志的隐藏字段（_merge_rows），转错了照着它拆回来。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime

from sqlalchemy import update
from sqlalchemy.orm import Session as OrmSession

from . import enroll_logic as logic
from . import locks
from .audit import log as audit_log
from .liaison import dept_heads
from .models import (Activity, ActivityManager, ActivitySubscription,
                     ActivityWatch, Application, Attachment, AttireRecord,
                     BvBinding, CheckinRecord, CreditImport, CreditManager,
                     CreditRecord, Department, DutyHandover, Enrollment,
                     Feedback, HoursAppeal, HoursClaim, HoursRecord,
                     HoursSegment, Notification, Session, Shift, User,
                     ViolationRecord, now, uid)

# 合并链最长跟几跳：本科 → 硕士 → 博士也才两跳，多出来的只可能是成环
_MAX_HOPS = 10

# 只换 user_id、没有一人一条约束的表
_PLAIN = (HoursSegment, HoursAppeal, HoursClaim, CheckinRecord,
          ViolationRecord, Notification, Feedback)

# 同一场次两条有效报名时谁留下：进度越靠后越优先
_LIVE_RANK = {"enrolled": 4, "pending_confirm": 3, "applied": 2, "waitlisted": 1}
_LIVE = tuple(_LIVE_RANK)


# ======================= 按学号找人 =======================

def final_account(db: OrmSession, user: User | None) -> User | None:
    """顺着 merged_into_id 走到最后那个账号；没转接过的就是它自己。"""
    hops = 0
    while user is not None and user.merged_into_id and hops < _MAX_HOPS:
        user = db.get(User, user.merged_into_id)
        hops += 1
    return user


def resolve_student_id(db: OrmSession, student_id: str) -> User | None:
    """按学号找人，旧学号找到它转接去的新账号。

    报名导入、服装批量、部长指定这些按学号找人的地方都走这里：表格是按
    老名单整理的、写的是旧学号，也要落到这个人现在用的账号上。
    """
    sid = (student_id or "").strip()
    if not sid:
        return None
    return final_account(db, db.query(User).filter(User.student_id == sid).first())


def resolve_student_ids(db: OrmSession, student_ids) -> dict[str, User]:
    """一批学号 → {学号: 现在用的账号}，查不到的不在结果里。"""
    sids = [s.strip() for s in student_ids if s and s.strip()]
    out: dict[str, User] = {}
    for u in db.query(User).filter(User.student_id.in_(sids or [""])).all():
        final = final_account(db, u)
        if final is not None:
            out[u.student_id] = final
    return out


# ======================= 自助转接的核对与验证码 =======================

CODE_TTL_SECONDS = 600       # 验证码 10 分钟有效
CODE_MAX_TRIES = 5           # 输错 5 次作废
SENDS_PER_DAY = 3            # 每人每天最多发 3 次码
CHECKS_PER_DAY = 5           # 资料核对每人每天最多 5 次
CHECKS_PER_IP_PER_DAY = 30   # 同一出口 IP 每天最多核对 30 次：一栋楼共用出口，别卡太死
DAY = 86400


def _code_key(new_user_id: str) -> str:
    return f"yvruc:merge-code:{new_user_id}"


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def store_code(new_user_id: str, old_user_id: str) -> str:
    """生成验证码，存摘要（不存原文），返回原文去发短信。Redis 不可用就抛。"""
    code = f"{secrets.randbelow(10 ** 6):06d}"
    locks.redis_set(_code_key(new_user_id), CODE_TTL_SECONDS,
                    json.dumps({"old": old_user_id, "digest": _digest(code), "tries": 0}))
    return code


def check_code(new_user_id: str, code: str) -> tuple[str | None, str]:
    """核对验证码：返回 (旧账号 id, 出错说明)。对了就作废这条码。"""
    key = _code_key(new_user_id)
    raw = locks.redis_get(key)
    if not raw:
        return None, "验证码已过期，请重新获取"
    saved = json.loads(raw)
    if not hmac.compare_digest(saved["digest"], _digest((code or "").strip())):
        saved["tries"] += 1
        if saved["tries"] >= CODE_MAX_TRIES:
            locks.redis_delete(key)
            return None, "验证码错误次数已达上限，请重新获取"
        locks.redis_keep_ttl_set(key, json.dumps(saved))
        return None, f"验证码不正确，还可重试 {CODE_MAX_TRIES - saved['tries']} 次"
    locks.redis_delete(key)
    return saved["old"], ""


class SmsUnavailable(RuntimeError):
    """消息中心没接通（演示环境）：发不了验证码，只能找管理员转接。"""


def send_code(phone: str, old_student_id: str, code: str) -> bool:
    """把验证码发到旧账号的手机号，返回是否送达。"""
    from .integrations import msgcenter
    if not msgcenter.real_mode():
        raise SmsUnavailable("短信通道未接通")
    return msgcenter.send_sms(
        phone,
        f"您正在中国人民大学志愿服务管理平台办理账号转接（旧学号 {old_student_id}），"
        f"验证码 {code}，{CODE_TTL_SECONDS // 60} 分钟内有效。"
        "请不要将验证码泄露给他人。如非本人操作，请忽略本短信。")


def same_text(a: str, b: str) -> bool:
    """微信号比对：去掉首尾空白、不分大小写。"""
    return (a or "").strip().lower() == (b or "").strip().lower()


def same_id_card(a: str, b: str) -> bool:
    return (a or "").strip().upper() == (b or "").strip().upper()


# ======================= 合并 =======================

def check_pair(old: User | None, new: User) -> str:
    """这两个账号能不能转接；能转回空串，不能回原因（给管理员看的说法）。"""
    if old is None:
        return "未找到该旧学号"
    if old.id == new.id:
        return "新旧学号为同一账号"
    if old.merged_into_id:
        return "该旧学号已完成转接"
    if new.merged_into_id:
        return "该新学号已转接至其他账号"
    return ""


def _gate_position(shift: Shift, position_id: str | None) -> str | None:
    """名额闸门挂在哪个岗位上，同 routers/activities._seat_gate_id。"""
    holder = shift.placeholder() if shift.needs_assign() else None
    return holder.id if holder else position_id


def _checked(db: OrmSession, user_id: str, shift_id: str) -> bool:
    return db.query(CheckinRecord.id).filter(
        CheckinRecord.user_id == user_id,
        CheckinRecord.shift_id == shift_id).first() is not None


def _enroll_rank(db: OrmSession, e: Enrollment) -> tuple:
    return (_LIVE_RANK[e.status], _checked(db, e.user_id, e.shift_id),
            # 同样进度的，先报的那条留下：候补排位按它
            -e.joined_at.timestamp())


def conflict_shift_ids(db: OrmSession, old: User, new: User) -> list[str]:
    """两个账号各有一条有效报名的场次。"""
    mine = {s for (s,) in db.query(Enrollment.shift_id).filter(
        Enrollment.user_id == new.id, Enrollment.status.in_(_LIVE)).all()}
    if not mine:
        return []
    return sorted({s for (s,) in db.query(Enrollment.shift_id).filter(
        Enrollment.user_id == old.id, Enrollment.status.in_(_LIVE),
        Enrollment.shift_id.in_(mine)).all()})


def _drop_enrollment(e: Enrollment, t: datetime) -> None:
    e.status = "cancelled"
    e.cancel_type = "merged"
    e.cancelled_at = t
    e.confirm_deadline = None
    e.is_leader = False


def _merge_enrollments(db: OrmSession, old: User, new: User, shift_ids: list[str],
                       moved: dict, freed: list[tuple[str, str | None]]) -> None:
    """同一场次两条有效报名：留进度靠后的那条，另一条作废（不算退出、不扣分）。

    作废的那条要是占着名额，空出来的位子照常让候补递补。
    """
    t = now()
    for sid in shift_ids:
        rows = (db.query(Enrollment)
                .filter(Enrollment.shift_id == sid,
                        Enrollment.user_id.in_([old.id, new.id]),
                        Enrollment.status.in_(_LIVE)).all())
        if len(rows) < 2:
            continue
        keep, drop = sorted(rows, key=lambda e: _enroll_rank(db, e), reverse=True)[:2]
        if drop.is_leader and keep.position_id == drop.position_id:
            keep.is_leader = True
        occupied = drop.status in ("enrolled", "pending_confirm")
        _drop_enrollment(drop, t)
        moved.setdefault("enrollments_dropped", []).append(drop.id)
        db.flush()
        if occupied:
            shift = db.get(Shift, sid)
            logic.promote_all(db, shift)
            freed.append((sid, _gate_position(shift, drop.position_id)))


def _merge_applications(db: OrmSession, old: User, new: User, moved: dict) -> None:
    """同一活动两边都申请过：留已录取的，都没录取留较新的。

    丢掉的那份申请还在等筛选的意向场次一并作废，免得新账号名下挂着没有申请的意向。
    """
    t = now()
    mine = {a.activity_id: a for a in db.query(Application)
            .filter(Application.user_id == new.id).all()}
    for theirs in db.query(Application).filter(Application.user_id == old.id).all():
        ours = mine.get(theirs.activity_id)
        if ours is None:
            continue
        keep = max((ours, theirs),
                   key=lambda a: (a.status == "accepted", a.created_at))
        drop = theirs if keep is ours else ours
        for e in (db.query(Enrollment)
                  .filter(Enrollment.activity_id == drop.activity_id,
                          Enrollment.user_id == drop.user_id,
                          Enrollment.status == "applied").all()):
            _drop_enrollment(e, t)
            moved.setdefault("enrollments_dropped", []).append(e.id)
        moved.setdefault("applications_dropped", []).append(drop.id)
        db.delete(drop)
    db.flush()


def _merge_hours(db: OrmSession, old: User, new: User, moved: dict) -> None:
    """同一活动两边都有时长：旧的各段搬进新的那一笔，备注里请管理者核对。"""
    mine = {r.activity_id: r for r in db.query(HoursRecord)
            .filter(HoursRecord.user_id == new.id).all()}
    for theirs in db.query(HoursRecord).filter(HoursRecord.user_id == old.id).all():
        ours = mine.get(theirs.activity_id)
        if ours is None:
            continue
        for seg in theirs.live_segments():
            ours.add_segment(kind=seg.kind, date=seg.date, hours=seg.hours,
                             reward=seg.reward, label=seg.label,
                             position_name=seg.position_name,
                             time_text=seg.time_text, shift_id=seg.shift_id,
                             period_id=seg.period_id, position_id=seg.position_id)
        ours.note = (f"{ours.note}；" if ours.note else "") + "账号转接时合并了两笔时长，请核对"
        ours.note = ours.note[:256]
        ours.confirmed_at = None
        moved.setdefault("hours_records_merged", []).append(
            {"kept": ours.id, "dropped": theirs.id})
        db.delete(theirs)
    db.flush()


def _merge_attire(db: OrmSession, old: User, new: User, moved: dict) -> None:
    """同一活动两边都领过服装：留还没归还的那条，都还了留新账号的。"""
    mine = {r.activity_id: r for r in db.query(AttireRecord)
            .filter(AttireRecord.user_id == new.id).all()}
    for theirs in db.query(AttireRecord).filter(AttireRecord.user_id == old.id).all():
        ours = mine.get(theirs.activity_id)
        if ours is None:
            continue
        drop = ours if (ours.returned_at and not theirs.returned_at) else theirs
        moved.setdefault("attire_dropped", []).append(drop.id)
        db.delete(drop)
    db.flush()


def _merge_subscriptions(db: OrmSession, old: User, new: User) -> None:
    mine = {a for (a,) in db.query(ActivitySubscription.activity_id)
            .filter(ActivitySubscription.user_id == new.id).all()}
    if mine:
        (db.query(ActivitySubscription)
         .filter(ActivitySubscription.user_id == old.id,
                 ActivitySubscription.activity_id.in_(mine))
         .delete(synchronize_session=False))
    ours = db.get(ActivityWatch, new.id)
    theirs = db.get(ActivityWatch, old.id)
    if theirs is None:
        return
    if ours is None:
        db.add(ActivityWatch(user_id=new.id, slots=theirs.slots,
                             organizers=theirs.organizers,
                             keywords=theirs.keywords, updated_at=now()))
    elif not (ours.slots or ours.organizers or ours.keywords):
        ours.slots, ours.organizers = theirs.slots, theirs.organizers
        ours.keywords, ours.updated_at = theirs.keywords, now()
    db.delete(theirs)
    db.flush()


def _merge_credit(db: OrmSession, old: User, new: User, moved: dict) -> None:
    """学分认定：志愿北京绑定和各批次的导入跟人走。

    新账号已有绑定的留新账号的；同一批次两边都导入过的留新账号那份（他是用
    新账号登录、当着现在的身份导的）。学分认定管理人是管理员给的身份，不转。
    """
    theirs = db.get(BvBinding, old.id)
    if theirs is not None:
        keep = db.get(BvBinding, new.id) is None
        snapshot = (theirs.bv_uid, theirs.bound_at, theirs.bound_by)
        # 先删后建：bv_uid 唯一，同一个 uid 两行不能同时在
        db.delete(theirs)
        db.flush()
        if keep:
            db.add(BvBinding(user_id=new.id, bv_uid=snapshot[0],
                             bound_at=snapshot[1], bound_by=snapshot[2]))
            moved.setdefault("bv_bindings", []).append(snapshot[0])
    mine = {b for (b,) in db.query(CreditImport.batch_id)
            .filter(CreditImport.user_id == new.id).all()}
    for imp in db.query(CreditImport).filter(CreditImport.user_id == old.id).all():
        recs = db.query(CreditRecord).filter(CreditRecord.batch_id == imp.batch_id,
                                             CreditRecord.user_id == old.id)
        if imp.batch_id in mine:
            recs.delete(synchronize_session=False)
            db.delete(imp)
            continue
        ids = [r.id for r in recs.all()]
        recs.update({CreditRecord.user_id: new.id}, synchronize_session=False)
        imp.user_id = new.id
        moved.setdefault("credit_imports", []).append(imp.id)
        moved.setdefault("credit_records", []).extend(ids)
    mgr = db.get(CreditManager, old.id)
    if mgr is not None:
        db.delete(mgr)
    db.flush()


def _move(db: OrmSession, model, old: User, new: User, moved: dict,
          *where) -> None:
    ids = [i for (i,) in db.query(model.id).filter(model.user_id == old.id, *where).all()]
    if not ids:
        return
    db.execute(update(model).where(model.id.in_(ids)).values(user_id=new.id)
               .execution_options(synchronize_session=False))
    moved.setdefault(model.__tablename__, []).extend(ids)


def _strip_roles(db: OrmSession, old: User, actor: User) -> list[str]:
    """跟身份挂钩的不转，从旧账号上清掉；返回说明，写进审计。"""
    notes: list[str] = []
    tell: dict[str, list[str]] = {}       # 部门 id → 要告诉部长的事

    for d in db.query(Department).filter(Department.duty_user_id == old.id).all():
        db.add(DutyHandover(id=uid("dty"), dept_id=d.id, from_user_id=old.id,
                            to_user_id=None, actor_id=actor.id,
                            note="账号转接，值班人清空"))
        d.duty_user_id = None
        notes.append(f"{d.name}值班清空")
        tell.setdefault(d.id, []).append(
            f"{old.name}（{old.student_id}）因学号变更完成账号转接，本部门现在无人值班，"
            "请重新指定值班人。")

    members = db.query(User).filter(User.supervisor_id == old.id).all()
    for m in members:
        m.supervisor_id = None
        if m.department_id:
            tell.setdefault(m.department_id, [])
    if members:
        notes.append(f"{len(members)} 名部门成员的归属骨干清空")
        for dept_id in {m.department_id for m in members if m.department_id}:
            tell[dept_id].append(
                f"{old.name}（{old.student_id}）因学号变更完成账号转接，原来跟着他学的"
                "部门成员已没有归属骨干，请重新指定。")

    acts = db.query(Activity).filter(Activity.approval_assignee_id == old.id).all()
    for act in acts:
        act.approval_assignee_id = None
    if acts:
        notes.append(f"{len(acts)} 个活动的指定审批人清空")

    managed = db.query(ActivityManager).filter(ActivityManager.user_id == old.id).all()
    orphaned: list[Activity] = []
    for row in managed:
        others = (db.query(ActivityManager.id)
                  .filter(ActivityManager.activity_id == row.activity_id,
                          ActivityManager.user_id != old.id).first())
        if others is None:
            act = db.get(Activity, row.activity_id)
            if act is not None:
                orphaned.append(act)
        db.delete(row)
    if managed:
        notes.append(f"退出 {len(managed)} 个活动的管理者")

    from .notify import notify
    for dept_id, lines in tell.items():
        for head in dept_heads(db, dept_id):
            if head.id != old.id:
                notify(db, head, "账号转接提醒", "\n".join(lines),
                       data={"route": "roles"})
    if orphaned:
        titles = "、".join(f"「{a.title}」" for a in orphaned[:5])
        more = f"等 {len(orphaned)} 个活动" if len(orphaned) > 5 else ""
        for admin in db.query(User).filter(User.roles.contains(["admin"]),
                                           User.merged_into_id.is_(None)).all():
            if admin.id != old.id:
                notify(db, admin, "账号转接提醒",
                       f"{old.name}（{old.student_id}）因学号变更完成账号转接，"
                       f"{titles}{more}现在没有活动管理者，请重新指定。")

    old.roles = []
    old.department_id = None
    old.qingxie_post = "member"
    old.supervisor_id = None
    old.is_president = False
    old.remind_dept_ids = []
    return notes


def _fill_profile(old: User, new: User) -> list[str]:
    """新账号没填的资料用旧账号的补上，返回补了哪几项。"""
    filled = []
    for field, label in (("phone", "手机号"), ("wechat", "微信号"),
                         ("campus", "校区"), ("email", "邮箱")):
        if not (getattr(new, field) or "").strip() and (getattr(old, field) or "").strip():
            setattr(new, field, getattr(old, field))
            filled.append(label)
    if not (new.id_card or "").strip() and not new.no_mainland_id:
        if (old.id_card or "").strip():
            new.id_card = old.id_card
            filled.append("身份证号")
        elif old.no_mainland_id:
            new.no_mainland_id = True
    return filled


def merge(db: OrmSession, old: User, new: User, *, actor: User, how: str) -> dict:
    """把 old 的数据并到 new，并提交。how：self 本人自助 / admin 管理员手动。

    同一场次两边都有报名时要动名额，先拿这些场次的锁再改；新账号的用户锁
    挡住他本人这时候在别处报名（时段冲突要看得见并进来的报名）。
    """
    db.commit()                # 还连接再抢锁，理由同报名
    freed: list[tuple[str, str | None]] = []
    # 两个账号的用户锁都拿，按 id 先小后大：只锁新账号的话，转接这一瞬旧账号
    # 还能在新账号已报的场次再报一条，搬过来就成了同场次两条有效报名
    first, second = sorted((old.id, new.id))
    with locks.shift_lock(db, *conflict_shift_ids(db, old, new), user_id=first):
        locks.user_lock(db, second)
        db.refresh(old)
        db.refresh(new)
        reason = check_pair(old, new)
        if reason:
            raise ValueError(reason)
        moved: dict = {}
        _merge_enrollments(db, old, new, conflict_shift_ids(db, old, new), moved, freed)
        _merge_applications(db, old, new, moved)
        _merge_hours(db, old, new, moved)
        _merge_attire(db, old, new, moved)
        _merge_subscriptions(db, old, new)
        _merge_credit(db, old, new, moved)
        for model in (Enrollment, Application, HoursRecord, AttireRecord,
                      ActivitySubscription, *_PLAIN):
            _move(db, model, old, new, moved)
        # 报名问卷附件：owner_id 存的是答题人；本人能不能看也按 uploaded_by 判
        att = [i for (i,) in db.query(Attachment.id).filter(
            Attachment.owner_type == "application", Attachment.owner_id == old.id).all()]
        if att:
            db.execute(update(Attachment).where(Attachment.id.in_(att))
                       .values(owner_id=new.id, uploaded_by=new.id)
                       .execution_options(synchronize_session=False))
            moved["attachments"] = att

        role_notes = _strip_roles(db, old, actor)
        filled = _fill_profile(old, new)
        # 先前并进旧账号的更早的账号，直接指向新账号，别让链越来越长
        (db.query(User).filter(User.merged_into_id == old.id)
         .update({User.merged_into_id: new.id}, synchronize_session=False))
        old.merged_into_id = new.id
        if new.score_since is None:
            new.score_since = new.created_at
        db.query(Session).filter(Session.user_id == old.id).delete(
            synchronize_session=False)

        counts = {k: len(v) for k, v in moved.items()}
        summary = (f"{old.name}（{old.student_id}）转接到新学号 {new.student_id}"
                   f"（{'本人短信验证' if how == 'self' else '管理员手动'}）")
        if role_notes:
            summary += "；" + "；".join(role_notes)
        audit_log(db, actor=actor, action="update", target_type="user",
                  target_id=new.id, target_label=f"{new.name}（{new.student_id}）",
                  summary=summary,
                  changes=[{"field": "_merge_rows", "label": "转接改动的行",
                            "old": old.id, "new": moved}])
        from .notify import notify
        notify(db, new, "账号转接完成",
               f"旧学号 {old.student_id} 的报名、签到、时长等记录已转入当前账号。"
               + (f"以下资料已从旧账号补入：{'、'.join(filled)}，请到个人资料核对。"
                  if filled else ""))
        db.commit()
    for shift_id, gate_position in freed:
        locks.invalidate_gates(shift_id, gate_position)
    return {"counts": counts, "filled": filled, "roles": role_notes}


def preview(db: OrmSession, old: User, new: User) -> dict:
    """管理员确认前看的：两边是谁、旧账号上有多少条记录要转。"""
    def n(model, *where):
        return db.query(model.id).filter(model.user_id == old.id, *where).count()

    return {
        "old": old.full(), "new": new.full(),
        "counts": {
            "报名": n(Enrollment), "签到": n(CheckinRecord), "时长": n(HoursRecord),
            "违规": n(ViolationRecord), "申诉": n(HoursAppeal),
            "补登": n(HoursClaim), "意见反馈": n(Feedback),
        },
        "conflict_shifts": len(conflict_shift_ids(db, old, new)),
        "roles": old.active_role_label() if old.roles else "",
    }


def active_accounts(query):
    """名册类查询排除已转接走的旧账号。"""
    return query.filter(User.merged_into_id.is_(None))

