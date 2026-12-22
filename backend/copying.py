"""复制活动 / 批量复制岗位。

多天活动、每年重办的固定活动，岗位表几乎一模一样，一个个重建既慢又容易漏。
复制**只带结构**：活动信息、场次、岗位、岗位冲突、岗位学习材料。报名、签到、时长、
留痕、管理者名单、活动资料库里别的资料一概不带——那些属于上一次活动，跟着复制
过来就是脏数据。

岗位学习材料在活动资料库的「岗位学习材料」文件夹里（见 library）。同一活动里
复制岗位，是让新岗位也看得到原岗位的那几份；复制整个活动，是在新活动里新建
记录、和原记录共用同一个物理文件（见 filestore）。
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session as OrmSession

from . import library
from .enroll_logic import conflict_pairs, pair_key
from .models import (Activity, ActivityManager, FormQuestion,
                     Position, Shift, ShiftConflict, ShiftPeriod, User, iso,
                     parse_local_dt, uid)


def copy_position(db: OrmSession, src: Position, target: Shift,
                  operator: User, *, sort: int) -> Position:
    p = Position(id=uid("p"), shift_id=target.id, name=src.name,
                 location=src.location, quota=src.quota,
                 waitlist_quota=src.waitlist_quota,
                 requirement_tags=dict(src.requirement_tags or {}),
                 service_task=src.service_task,
                 position_requirement=src.position_requirement,
                 training_note=src.training_note,
                 needs_leader=src.needs_leader, leader_task=src.leader_task,
                 leader_count=src.leader_count, leader_auto=src.leader_auto,
                 attire=src.attire,
                 attire_note=src.attire_note,
                 pay_optional=src.pay_optional, pay_note=src.pay_note,
                 group_name=src.group_name,
                 is_placeholder=src.is_placeholder, sort=sort)
    db.add(p)
    db.flush()
    # 复制整个活动时，岗位学习材料等全部岗位复制完再一起带（见 copy_activity）
    if target.activity_id == src.shift.activity_id:
        library.share_posts(db, target.activity_id, src.id, p.id)
    return p


def copy_positions_to(db: OrmSession, sources: list[Position],
                      targets: list[Shift], operator: User) -> dict:
    """把一批岗位复制到若干场次。同名岗位跳过——重复的名字会让跨场次
    连续性分不清谁是谁，也让现场对不上人。"""
    copied, skipped = 0, []
    for target in targets:
        existing = {p.name for p in target.positions}
        sort = len(target.positions)
        for src in sources:
            if src.name in existing:
                skipped.append(f"{target.name}·{src.name}")
                continue
            copy_position(db, src, target, operator, sort=sort)
            existing.add(src.name)
            sort += 1
            copied += 1
    return {"copied": copied, "skipped": skipped}


def copy_activity(db: OrmSession, src: Activity, operator: User, *,
                  title: str, shift_days: int, contact_group_qr: str) -> Activity:
    """整活动复制。所有时间整体平移 shift_days 天，落「筹备中」。"""
    delta = timedelta(days=shift_days)
    # 联络群二维码不带：每场活动一个新群，复制时就要求传新图
    act = Activity(id=uid("act"), title=title, recruit_mode=src.recruit_mode,
                   intro=src.intro, organizer=src.organizer,
                   co_organizer=src.co_organizer,
                   location=src.location, location_point=src.location_point,
                   contacts=[dict(c) for c in (src.contacts or [])],
                   contact_group_qr=contact_group_qr, cover_hue=src.cover_hue,
                   volunteer_requirement=src.volunteer_requirement,
                   precautions=src.precautions,
                   volunteer_benefit=src.volunteer_benefit,
                   pay_mode=src.pay_mode, pay_note=src.pay_note,
                   recruit_campuses=list(src.recruit_campuses or []),
                   recruit_stages=list(src.recruit_stages or []),
                   recruit_colleges=list(src.recruit_colleges or []),
                   approval_dept_id=src.approval_dept_id,
                   status="draft",
                   reg_start=(src.reg_start + delta) if src.reg_start else None,
                   reg_end=(src.reg_end + delta) if src.reg_end else None,
                   held_periods=[
                       {"start_time": iso(parse_local_dt(p["start_time"]) + delta),
                        "end_time": iso(parse_local_dt(p["end_time"]) + delta)}
                       for p in src.held_periods or []],
                   created_by=operator.id)
    db.add(act)
    db.flush()
    # 只有复制的人是管理者：上一次的共管名单未必还对
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=operator.id, added_by=operator.id))

    def clone(src_shift: Shift, position_map: dict[str, str]) -> Shift:
        shift = Shift(id=uid("s"), activity_id=act.id, name=src_shift.name,
                      mode=src_shift.mode,
                      flexible_time=src_shift.flexible_time,
                      note=src_shift.note, sort=src_shift.sort,
                      location=src_shift.location, kind=src_shift.kind,
                      hours_mode=src_shift.hours_mode,
                      pay_optional=src_shift.pay_optional,
                      pay_note=src_shift.pay_note,
                      # 适用岗位要换成新岗位的 id，照抄会指向旧活动
                      applies_to_positions=[
                          position_map[i]
                          for i in (src_shift.applies_to_positions or [])
                          if i in position_map])
        db.add(shift)
        db.flush()
        for i, p in enumerate(src_shift.sorted_periods()):
            shift.periods.append(ShiftPeriod(
                id=uid("sp"), shift_id=shift.id, sort=i,
                start_time=p.start_time + delta, end_time=p.end_time + delta))
        db.flush()
        return shift

    all_positions: dict[str, str] = {}
    shift_map: dict[str, str] = {}
    for src_shift in sorted(src.main_shifts(), key=lambda s: s.sort):
        shift = clone(src_shift, {})
        shift_map[src_shift.id] = shift.id
        for i, src_pos in enumerate(sorted(src_shift.positions,
                                           key=lambda p: p.sort)):
            all_positions[src_pos.id] = copy_position(
                db, src_pos, shift, operator, sort=i).id
    # 岗位冲突换成新场次的 id
    for a, b in conflict_pairs(db, src.id):
        if a in shift_map and b in shift_map:
            na, nb = pair_key(shift_map[a], shift_map[b])
            db.add(ShiftConflict(id=uid("sc"), activity_id=act.id,
                                 shift_a_id=na, shift_b_id=nb,
                                 created_by=operator.id))
    library.copy_position_materials(db, src.id, act.id, all_positions, operator.id)
    # 培训/彩排挂在整个活动上，等全部岗位复制完再建，要叫的岗位才换得成新 id
    for t in src.trainings():
        clone(t, all_positions)
    # 题目里指着别的东西的两处都要换成新 id：适用岗位、显示条件依赖的前一道题。
    # 题目按 sort 复制，显示条件只指向前面的题，所以边复制边建映射就够了
    question_map: dict[str, str] = {}
    for q in (db.query(FormQuestion).filter(FormQuestion.activity_id == src.id)
              .order_by(FormQuestion.sort).all()):
        cond = q.show_if or {}
        src_q = cond.get("question_id")
        show_if = ({"question_id": question_map[src_q],
                    "values": list(cond.get("values") or [])}
                   if src_q in question_map else {})
        row = FormQuestion(id=uid("q"), activity_id=act.id, kind=q.kind,
                           title=q.title, options=list(q.options or []),
                           required=q.required, show_if=show_if,
                           applies_to_positions=[
                               all_positions[i]
                               for i in (q.applies_to_positions or [])
                               if i in all_positions],
                           applies_to_campuses=list(q.applies_to_campuses or []),
                           applies_to_stages=list(q.applies_to_stages or []),
                           sort=q.sort)
        db.add(row)
        question_map[q.id] = row.id
    return act


def describe(act: Activity) -> str:
    mains = act.main_shifts()
    n_pos = sum(len(s.positions) for s in mains)
    extra = len(act.shifts) - len(mains)
    return (f"{len(mains)} 个场次、{n_pos} 个岗位"
            + (f"、{extra} 个培训/彩排" if extra else ""))
