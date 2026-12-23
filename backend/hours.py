"""志愿时长的结账：核准 → 本人确认或申诉 → 报校青协审批（一并填志愿北京活动
名称）→ 锁定 → 志愿北京对接部门在志愿北京上核对名称并确认 → 活动完成。

一场活动的账一起结，状态记在活动上（hours_approved_at / appeal_deadline /
hours_locked_at）；每个人的表态记在自己那条 HoursRecord 上（confirmed_at /
各段 HoursSegment 的 reward）。这里放接口与定时任务都要用的那几步，免得两边
各写一份。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session as OrmSession

from .audit import log as audit_log
from .integrations import msgcenter
from .models import (ADJUST_KINDS, Activity, Enrollment, HoursAppeal,
                     HoursRecord, HoursRequest, HoursSegment, Position, Shift,
                     User, now, uid)


# 以党校同学身份补招进来的报名（Enrollment.source）。党校同学的志愿时长另有
# 用途，不能同时拿去做学分认定：不进时长导出表（那张表是给志愿北京录时长的）、
# 不计入本人的累计时长；数据总览照算，那是平台自己的数。
PARTY_SCHOOL = "party_school"


def party_school_users(db: OrmSession, activity_id: str) -> set[str]:
    """这场活动里以党校同学身份补招进来的人。"""
    return {r[0] for r in db.query(Enrollment.user_id)
            .filter(Enrollment.activity_id == activity_id,
                    Enrollment.source == PARTY_SCHOOL).distinct()}


def party_school_activities(db: OrmSession, user_id: str) -> set[str]:
    """这个人以党校同学身份参加的那些活动。"""
    return {r[0] for r in db.query(Enrollment.activity_id)
            .filter(Enrollment.user_id == user_id,
                    Enrollment.source == PARTY_SCHOOL).distinct()}


def pending_lock(db: OrmSession, activity_id: str) -> HoursRequest | None:
    """这场活动是不是有一条锁定申请正等着部长处理。"""
    return (db.query(HoursRequest)
            .filter(HoursRequest.activity_id == activity_id,
                    HoursRequest.kind == "lock",
                    HoursRequest.status == "pending").first())


def submit_lock(db: OrmSession, act: Activity, actor: User | None,
                reason: str) -> HoursRequest | None:
    """提交锁定审批。已经挂着一条就不再提，返回 None。不提交事务。

    时长要由校青协过目才算数：申诉期满系统自动提交，管理者也可以手动提前提交。
    等的这段时间里时长冻结，改不了——否则部长看的和最终封的不是同一份账。
    """
    if pending_lock(db, act.id) is not None:
        return None
    req = HoursRequest(id=uid("hrq"), activity_id=act.id, kind="lock",
                       reason=reason,
                       requested_by=actor.id if actor else "system")
    db.add(req)
    audit_log(db, actor=actor, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"提交时长锁定审批（{reason}）")
    return req


def hours_change(u: User | None, old: float | None, new: float | None,
                 reason: str) -> dict:
    """一个人的时长结算值变了：记进审计 changes 的那一条。

    改时长的每条路径都按人记一条，不截断、不只写摘要：事后要回答「谁、什么时候、
    把哪位同学从几小时改成几小时、为什么」，靠的就是它。old / new 是结算合计
    （settled_hours），None 表示那一刻还没有这一笔（新记的、整笔删掉的）。
    label、old、new 是给审计页直接念的人话；student_id、name、old_hours、
    new_hours、reason 留着结构化的原值，导出、核对时不必再从人话里拆。
    """
    name = u.name if u else "?"
    sid = u.student_id if u else ""
    who = f"{name}（{sid}）" if sid else name

    def text(v: float | None) -> str:
        return "无记录" if v is None else f"{v:g}h"

    return {"field": "hours", "label": f"{who} · {reason}" if reason else who,
            "old": text(old), "new": text(new),
            "student_id": sid, "name": name,
            "old_hours": old, "new_hours": new, "reason": reason}


def default_appeal_deadline() -> datetime:
    """默认申诉截止：第二天中午。大家一般当天就自己看了，留一夜足够。"""
    t = now() + timedelta(days=1)
    return t.replace(hour=12, minute=0, second=0, microsecond=0)


def revoke_approval(db: OrmSession, act: Activity) -> bool:
    """核准后账变了：撤销活动的核准与截止时间，要求管理者重新核准。返回是否撤销了。

    自动报批只看活动级截止时间；不撤销就可能把新增或改过的时长按旧截止时间
    直接送审，志愿者没有完整的确认/申诉机会。

    只撤销活动这一级。没改到的人，上次通知过的数值（approved_hours）和本人
    的确认都留着：重新核准时只通知新增的、时长变了的人（见
    staff_ops.hours_approve），改一个人不该惊动整份名单。这一轮提过申诉、
    处理完还没重新确认的人例外，清掉他的 approved_hours，重新核准时照样通知
    到他；已经对着改判后的数重新确认过的，和没申诉过的人一样留着。
    """
    if act.hours_approved_at is None:
        return False
    appealed = {a.record_id for a in db.query(HoursAppeal).filter(
        HoursAppeal.activity_id == act.id,
        HoursAppeal.created_at >= act.hours_approved_at)}
    act.hours_approved_at = None
    act.appeal_deadline = None
    for rec in (db.query(HoursRecord)
                .filter(HoursRecord.activity_id == act.id,
                        HoursRecord.id.in_(appealed or [""]),
                        HoursRecord.confirmed_at.is_(None)).all()):
        rec.approved_hours = None
    return True


def reopen_record(db: OrmSession, act: Activity, rec: HoursRecord | None) -> bool:
    """管理者改了这一笔的数（手动加扣、删段、核定）：本人得对着新数重新表态。

    确认作废、劳务选择清掉（本人是对着旧数选的，得对着新数重新选），重新
    核准时一定通知到他（approved_hours 清空）。核准过的活动撤销核准。rec 为 None 是这一笔整个删掉了，只撤销核准。
    返回是否撤销了核准。
    """
    if rec is not None:
        rec.confirmed_at = None
        rec.approved_hours = None
        rec.clear_pay()
    return revoke_approval(db, act)


def lock_records(db: OrmSession, activity_id: str) -> list[HoursRecord]:
    """锁住这场活动（活动行）与它的时长记录，返回这些记录，按 id 顺序取锁。

    先锁活动行：两个请求同时给同一个人记第一笔时，记录行还不存在、锁不住，
    两边都会去建，撞上「一人一场一笔」的唯一约束；活动行锁让它们排队，后来的
    那个看得到先来的那一笔。改了数要撤销核准时，改的也是活动行。

    要动段的路径先过这一步：段是行，「读出现有的几段 → 加减 → 写回」中间被别人
    插一脚，两条路径各写各的段，拼出来的是谁都没写过的组合（手动加减、本人选
    报酬方式、名单导入、锁定时清掉未表态的报酬，都是这种）。**锁在读之前**，
    整段「读 → 改 → 写回」才排他；锁到手也顺带取库里的最新值
    （populate_existing），不用会话里的旧快照。按 id 排序是为了让并发进来的
    两个批量操作取锁顺序一致。
    """
    (db.query(Activity).filter(Activity.id == activity_id)
     .populate_existing().with_for_update().one_or_none())
    return (db.query(HoursRecord).filter(HoursRecord.activity_id == activity_id)
            .populate_existing().with_for_update().order_by(HoursRecord.id).all())


def is_party_school(db: OrmSession, activity_id: str, user_id: str) -> bool:
    """这个人是不是以党校同学身份参加这场活动。"""
    return (db.query(Enrollment.id)
            .filter(Enrollment.activity_id == activity_id,
                    Enrollment.user_id == user_id,
                    Enrollment.source == PARTY_SCHOOL).first() is not None)


# 活动的报酬方式（Activity.pay_mode）。补记录活动没有岗位，只给前两种
PAY_MODES = {"hours": "仅记志愿时长", "whole": "整场统一选择",
             "position": "按岗位分别选择"}
RECORD_PAY_MODES = ("hours", "whole")
# 整场统一选时，本人那一次选择的 key
WHOLE_KEY = "all"


def unit_key(shift_id: str | None, position_id: str | None) -> str:
    """一项（岗位或培训彩排）的 key：签到段按（场次, 岗位）认，本人也按它选。

    同一项的几个时段算一项：本人确认时选一次，几段一起走。"""
    return f"u:{shift_id or ''}:{position_id or ''}"


def seg_key(seg: HoursSegment) -> str:
    """不计入任何一项、单独可选劳务的那一段的 key。"""
    return f"s:{seg.id}"


def _unit_of(seg: HoursSegment) -> str | None:
    return unit_key(seg.shift_id, seg.position_id) if seg.shift_id else None


def _own_choice(seg: HoursSegment) -> bool:
    """不计入任何一项、单独可选劳务的调整段。"""
    return (seg.kind in ADJUST_KINDS and seg.anchored and not seg.shift_id
            and seg.pay_optional)


def record_units(rec: HoursRecord) -> list[str]:
    """这笔时长里签到算出来的那几项，按出现顺序去重。"""
    out: list[str] = []
    for s in rec.live_segments():
        if s.kind == "shift" and s.shift_id:
            k = _unit_of(s)
            if k not in out:
                out.append(k)
    return out


def follow_unit(seg: HoursSegment, units: list[str]) -> str | None:
    """这一段跟着哪一项的报酬选择走（按岗位分别选时）。

    签到段就是它自己那一项。调整段指定过的跟着指定的那一项（明确不计入的是
    None）；没指定过的，本人只参加过一项就跟着那一项，多项的不跟（待指定，按
    志愿时长记）。名单导入段不跟任何一项。"""
    if seg.kind == "shift":
        return _unit_of(seg)
    if seg.kind in ADJUST_KINDS:
        if seg.anchored:
            return _unit_of(seg)
        return units[0] if len(units) == 1 else None
    return None


def needs_anchor(seg: HoursSegment, units: list[str]) -> bool:
    """按岗位分别选时，这一段调整还没指定计入哪一项、本人又参加过多项。"""
    return seg.kind in ADJUST_KINDS and not seg.anchored and len(units) > 1


def pay_units(db: OrmSession, rec: HoursRecord) -> dict[str, str]:
    """按岗位分别选时，这笔时长里开了可选劳务的那几项：{项的 key: 劳务标准}。

    按岗位、培训彩排现在的设置判断：管理者在核准后才开劳务，本人照样能选。
    服务岗位看 Position.pay_optional，培训彩排看 Shift.pay_optional。"""
    pairs = {(s.shift_id, s.position_id) for s in rec.live_segments()
             if s.kind == "shift" and s.shift_id}
    if not pairs:
        return {}
    shifts = {g.id: g for g in db.query(Shift)
              .filter(Shift.id.in_({p[0] for p in pairs}))}
    pos_ids = {p[1] for p in pairs if p[1]}
    positions = ({p.id: p for p in db.query(Position)
                  .filter(Position.id.in_(pos_ids))} if pos_ids else {})
    out = {}
    for shift_id, position_id in pairs:
        g = shifts.get(shift_id)
        if g is None:
            continue
        if g.is_attached():
            if g.pay_optional:
                out[unit_key(shift_id, position_id)] = g.pay_note
            continue
        pos = positions.get(position_id)
        if pos is not None and pos.pay_optional:
            out[unit_key(shift_id, position_id)] = pos.pay_note
    return out


def choices(db: OrmSession, rec: HoursRecord,
            act: Activity | None = None) -> list[dict]:
    """本人确认时能选报酬方式的那几处：[{key, note}]，一处都没有就不用选。

    党校同学只记志愿时长（见 PARTY_SCHOOL），没有可选的。"""
    act = act or db.get(Activity, rec.activity_id)
    if act is None or act.pay_mode not in ("whole", "position"):
        return []
    segs = rec.live_segments()
    if not segs or is_party_school(db, rec.activity_id, rec.user_id):
        return []
    if act.pay_mode == "whole":
        return [{"key": WHOLE_KEY, "note": act.pay_note}]
    pay = pay_units(db, rec)
    out = [{"key": k, "note": pay[k]} for k in record_units(rec) if k in pay]
    out += [{"key": seg_key(s), "note": s.pay_note} for s in segs
            if _own_choice(s)]
    return out


def chosen_pay(rec: HoursRecord, mode: str) -> set[str]:
    """本人现在选了劳务的那几处（choices 的 key），从段上记的 reward 读出来。"""
    segs = rec.live_segments()
    if mode == "whole":
        return {WHOLE_KEY} if any(s.reward == "pay" for s in segs) else set()
    out = set()
    for s in segs:
        if s.reward != "pay":
            continue
        if s.kind == "shift" and s.shift_id:
            out.add(_unit_of(s))
        elif _own_choice(s):
            out.add(seg_key(s))
    return out


def choice_key(seg: HoursSegment, mode: str, units: list[str]) -> str | None:
    """这一段归在哪一处选择下（不论那一处现在能不能选）。"""
    if mode == "whole":
        return WHOLE_KEY
    if mode != "position":
        return None
    if _own_choice(seg):
        return seg_key(seg)
    return follow_unit(seg, units)


def sync_rewards(db: OrmSession, rec: HoursRecord,
                 chosen: set[str] | None = None,
                 act: Activity | None = None) -> None:
    """按活动的报酬方式，把这笔时长各段的 reward 写好。不提交事务。

    reward 是结算的依据（见 models.part_is_pay），这里是写它的唯一一处：哪一段
    能选、跟着谁走只在这里定。chosen 是本人选了劳务的那几处（choices 的 key）；
    None 表示沿用段上现在的选择——段变了（重算签到、岗位开关了劳务、调整段
    指定了归属）之后调一次，让跟着走的段和能不能选的规则重新对齐。
    """
    act = act or db.get(Activity, rec.activity_id)
    mode = act.pay_mode if act else "hours"
    allowed = {c["key"] for c in choices(db, rec, act)}
    if chosen is None:
        chosen = chosen_pay(rec, mode)
    picked = chosen & allowed
    units = record_units(rec)
    for s in rec.live_segments():
        s.reward = "pay" if choice_key(s, mode, units) in picked else ""


def has_pay_choice(db: OrmSession, rec: HoursRecord) -> bool:
    """这个人确认时要不要选报酬方式：通知里那句「请选择报酬方式」看它。"""
    return bool(choices(db, rec))


def parts_view(db: OrmSession, rec: HoursRecord) -> list[dict]:
    """给本人看的明细：每段带上它归在哪一处选择下（key，为空就是不能选、只记
    志愿时长）和眼下记的报酬方式（reward，同 HoursRecord.split 的口径，跟合计
    对得上）。"""
    act = db.get(Activity, rec.activity_id)
    mode = act.pay_mode if act else "hours"
    notes = {c["key"]: c["note"] for c in choices(db, rec, act)}
    units = record_units(rec)
    out = []
    for s in rec.live_segments():
        k = choice_key(s, mode, units)
        k = k if k in notes else None
        # unit：这一段计入哪一项（按岗位分别选时）。那一项不能选劳务时 key 为空，
        # 弹窗仍靠它把计入的手动加扣并进那一项显示
        unit = (follow_unit(s, units)
                if mode == "position" and not _own_choice(s) else None)
        out.append({**s.out(), "key": k, "unit": unit, "pay_ok": k is not None,
                    "pay_note": notes.get(k, "") if k else "",
                    "reward": "pay" if s.is_pay() else "hours"})
    return out


def result_text(rec: HoursRecord) -> str:
    """通知里的一句话：记几小时，有没有按劳务计的部分。

    报的是结算口径的那个数（志愿时长那一半），跟本人页面上看到的一致——
    通知里写原始合计，本人对着页面上的数会以为算错了。"""
    counted, pay = rec.split()
    if pay <= 0:
        return f"本次记 {counted:g} 小时"
    if counted <= 0:
        return "本次按劳务计，不记入志愿时长"
    return f"本次记 {counted:g} 小时志愿时长，另有 {pay:g} 小时按劳务计"


def vb_line(rec: HoursRecord, party: set[str]) -> str:
    """锁定通知里「将录入志愿北京」那一句。

    整笔按劳务计的人没有志愿时长，党校同学的时长不进志愿北京（见 PARTY_SCHOOL），
    这两类人说这句会自相矛盾，不说。"""
    counted, _pay = rec.split()
    if counted <= 0 or rec.user_id in party:
        return ""
    return "\n志愿时长将稍后录入志愿北京。"


def lock_hours(db: OrmSession, act: Activity, actor: User | None,
               reason: str, *, to_liaison: bool = True) -> int:
    """锁定这场活动的时长，逐个通知本人。不提交事务。

    没表态的人按「没问题 + 各段都记志愿时长」处理，锁定时补上确认时间；
    这样锁定之后每条记录都有本人（或视同本人）的确认。
    锁定之后还有志愿北京这一步：管理者提交时长审核时填的志愿北京活动名称
    推给志愿北京对接部门，对接部门在志愿北京核对并确认后活动才算「已完成」（见
    routers/liaison.decide_vb_confirm）。内部、外部活动一样走这一步。解锁后
    重新锁定、名称没变的，接着上一次推送的结果走，不再让外联重复核对（见
    liaison.settle_vb_on_lock）。
    to_liaison=False：一条时长都没有，志愿北京那边没什么可录的，直接完成。
    """
    from . import liaison

    t = now()
    # 没表态的那些记录要把各段的报酬选择清掉（clear_pay 逐段改写）：先锁住这场
    # 活动的记录行再读改写。名单导入/编辑是先拿活动行锁再拿记录行锁，但那条路
    # 要求「没有待审批的锁定申请」，而走到这里时申请还挂着（同一事务里才改成
    # 已通过）：两边不会成环
    rows = lock_records(db, act.id)
    for r in rows:
        if r.confirmed_at is None:
            r.confirmed_at = t
            r.clear_pay()
    act.hours_locked_at = t
    if to_liaison:
        liaison.settle_vb_on_lock(db, act, actor)
        detail = ("志愿北京确认沿用，活动已完成" if act.status == "completed"
                  else f"志愿北京活动名称{liaison.names_text(act.vb_names)}"
                       f"推送{liaison.vb_dept_name(db)}确认")
    else:
        act.status = "completed"
        detail = "活动已完成"
    audit_log(db, actor=actor, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"锁定志愿时长，通知 {len(rows)} 人（{detail}）：{reason}")
    party = party_school_users(db, act.id)
    for r in rows:
        u = db.get(User, r.user_id)
        if u is not None:
            msgcenter.send_user(db, u, "hours_locked", data={"activity_id": act.id},
                            activity=act.title, result=result_text(r),
                            vb_line=vb_line(r, party))
    return len(rows)
