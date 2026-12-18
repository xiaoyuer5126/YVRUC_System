"""报名核心逻辑：冲突检测、名额账本、候补流转。

关键机制：
  · 时段冲突：只比场次的时间区间（含申请中、候补中的场次——占着这段就预留了
    这段时间）。跨活动、以及涉及培训/彩排的重叠只提示：志愿者或管理者看过提示、
    确认仍要报（confirm_conflict）就放行，见 conflict_error；同一活动里两个
    服务场次压在一起的硬拦，确认也不放行，见 same_activity_clashes；候补转正、
    一键排班这类没人可问的自动路径不查冲突；
  · 岗位冲突：管理者手动设的「不能同时报」的一对场次（ShiftConflict），口径与
    同活动的时段重叠完全一样：志愿者自己报名、排候补硬拦，管理者补招、录取、
    调岗只提示，见 manual_partners；
  · 名额账本：已报名 + 候补转正待确认（确认窗内位子给他留着）；
  · 候补按 joined_at 排队，退选释放名额 → 队首转正，2 小时确认窗口
    （夜间 23:00–8:00 不计时，且不晚于场次开始，见 promote_confirm_deadline）；
  · 暂停报名时候补不自动顶上（见 promotion_blocked）：暂停是在调岗，期间
    名单不动，恢复时补齐。名单确认（代码里叫 locked）不挡报名也不挡递补，
    只决定正式报名的人这时退出记不记一次「确认后退出」（见 shift_locked）。

调用容量相关函数前必须持有 locks.shift_lock(db, shift_id)，且判定与落库在同一个
事务里（锁随事务结束而放，见 locks.py）。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import NamedTuple

from fastapi import HTTPException
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session as OrmSession, selectinload
from sqlalchemy.orm.attributes import set_committed_value

from . import rules
from .integrations import msgcenter
from .models import (Activity, CheckinRecord, Enrollment, Shift, ShiftConflict,
                     ShiftPeriod, Position, User, now, paren, uid, where_text)

# 申请中的场次同样占着时段：申请时就提示冲突，不等录取
ACTIVE = ("applied", "enrolled", "waitlisted", "pending_confirm")

# 真把这段时间占下来了的状态：正式报名、候补、候补转正待确认。「申请中」不算——
# 报名后筛选里同一时间勾两个意向是「哪个都行」，录取时管理者挑一个，
# 所以志愿者报名时，意向不按「同一时间只能站一个岗位」硬拦
# （见 same_activity_clashes）。
HOLDING = ("enrolled", "waitlisted", "pending_confirm")


# 报名问卷可以沿用答案的报名：即选即得里还算数的那几种（申请中只出现在报名后
# 筛选的活动里，那边一人一份申请表，不走沿用）
ANSWER_SOURCES = ("enrolled", "waitlisted", "pending_confirm")


def reusable_answers(db: OrmSession, activity_id: str, user_id: str) -> dict:
    """这个人在本活动里还有效的报名上答过的题：{题目 id: 答案}。

    同一活动报第二个场次时，这些题不再问，报名时并进新报名的答案里（见
    routers.activities.enroll）。全部退掉之后就是空的，再报从头答——这是他改
    答案的唯一途径。答过的题在每条报名上答案相同（后报的那条就是沿用来的），
    按报名先后合并，后面的覆盖前面的。
    """
    rows = (db.query(Enrollment.answers)
            .filter(Enrollment.activity_id == activity_id,
                    Enrollment.user_id == user_id,
                    Enrollment.status.in_(ANSWER_SOURCES))
            .order_by(Enrollment.joined_at).all())
    out: dict = {}
    for (answers,) in rows:
        out.update(answers or {})
    return out


def overlaps(a1, a2, b1, b2) -> bool:
    """两个时间区间 [start,end) 是否重叠。"""
    return a1 < b2 and b1 < a2


def active_rows(db: OrmSession, user: User) -> list[tuple]:
    """该用户全部有效报名（跨活动），连同场次、时段与活动。

    活动详情页要拿它和本活动的每个场次各比一遍：逐场次去查就是一个场次
    一条 SQL，查一次在内存里比就够了——见 conflicts_among。
    """
    return (db.query(Enrollment, Shift, Activity)
            .options(selectinload(Shift.periods))
            .join(Shift, Enrollment.shift_id == Shift.id)
            .join(Activity, Enrollment.activity_id == Activity.id)
            .filter(Enrollment.user_id == user.id,
                    Enrollment.status.in_(ACTIVE)).all())


def periods_overlap(left: list[ShiftPeriod],
                    right: list[ShiftPeriod]) -> bool:
    """两组时段里任意两段是否重叠。一个场次有几个时段就比几段，不拿整段跨度比：
    10-25~28 与 10-31~11-03 之间空着的那几天不该算冲突。"""
    return any(overlaps(a.start_time, a.end_time, b.start_time, b.end_time)
               for a in left for b in right)


# ======================= 岗位冲突（手动设的） =======================

def pair_key(a: str, b: str) -> tuple[str, str]:
    """一对场次在 shift_conflicts 里的存法：小的在前。"""
    return (a, b) if a < b else (b, a)


def conflict_pairs(db: OrmSession, activity_id: str) -> list[tuple[str, str]]:
    """本活动手动设的全部冲突对。"""
    return [(a, b) for a, b in db.query(ShiftConflict.shift_a_id,
                                        ShiftConflict.shift_b_id)
            .filter(ShiftConflict.activity_id == activity_id)
            .order_by(ShiftConflict.created_at).all()]


def partners_of(pairs: list[tuple[str, str]]) -> dict[str, set[str]]:
    """冲突对摊成 {场次: 与它冲突的场次}，两头都记。"""
    out: dict[str, set[str]] = defaultdict(set)
    for a, b in pairs:
        out[a].add(b)
        out[b].add(a)
    return out


def manual_partners(db: OrmSession, shift_id: str) -> set[str]:
    """与这一场手动设了冲突的场次。"""
    rows = (db.query(ShiftConflict.shift_a_id, ShiftConflict.shift_b_id)
            .filter(or_(ShiftConflict.shift_a_id == shift_id,
                        ShiftConflict.shift_b_id == shift_id)).all())
    return {b if a == shift_id else a for a, b in rows}


def set_conflict_pairs(db: OrmSession, activity_id: str,
                       pairs: set[tuple[str, str]], user_id: str | None) -> None:
    """把本活动的冲突对整份换成 pairs（已按 pair_key 规整、只含本活动的场次）。"""
    now_rows = {(r.shift_a_id, r.shift_b_id): r for r in db.query(ShiftConflict)
                .filter(ShiftConflict.activity_id == activity_id).all()}
    for key, row in now_rows.items():
        if key not in pairs:
            db.delete(row)
    for a, b in pairs - set(now_rows):
        db.add(ShiftConflict(id=uid("sc"), activity_id=activity_id,
                             shift_a_id=a, shift_b_id=b, created_by=user_id))
    db.flush()


def inherit_conflicts(db: OrmSession, src_id: str, new_ids: list[str],
                      user_id: str | None) -> None:
    """新场次照抄 src 的冲突：复制岗位、开放选岗拆批时，原来那一场跟谁冲突，
    新的那几场也跟谁冲突。"""
    src = db.get(Shift, src_id)
    for partner in manual_partners(db, src_id):
        for new_id in new_ids:
            if new_id == partner:
                continue
            a, b = pair_key(new_id, partner)
            exists = (db.query(ShiftConflict.id)
                      .filter(ShiftConflict.shift_a_id == a,
                              ShiftConflict.shift_b_id == b).first())
            if exists is None:
                db.add(ShiftConflict(id=uid("sc"), activity_id=src.activity_id,
                                     shift_a_id=a, shift_b_id=b,
                                     created_by=user_id))
    db.flush()


def shift_labels(shifts: list[Shift]) -> dict[str, str]:
    """岗位冲突里怎么称呼每一场：给志愿者的叫法；同名的几场后面带上时段，
    不然「检录引导」和「检录引导」分不清是哪一个。"""
    names = defaultdict(int)
    for g in shifts:
        names[g.volunteer_label()] += 1
    return {g.id: (f"{g.volunteer_label()}（{g.span_text()}）"
                   if names[g.volunteer_label()] > 1 else g.volunteer_label())
            for g in shifts}


def overlap_pairs(shifts: list[Shift]) -> set[tuple[str, str]]:
    """服务场次里时段重叠、本来就不能同时报的那几对（按 pair_key 规整）。"""
    rows = [g for g in shifts if g.kind == "service"]
    return {pair_key(a.id, b.id)
            for i, a in enumerate(rows) for b in rows[i + 1:]
            if periods_overlap(a.periods, b.periods)}


def both_enrolled_counts(db: OrmSession, activity_id: str,
                         pairs: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """每一对里同时占着两场的人数（正式、候补、待确认都算，口径同 HOLDING）。
    设冲突之前就报上的人不受影响，弹窗里列出来由管理者自己决定怎么处理。"""
    if not pairs:
        return {}
    mine: dict[str, set[str]] = defaultdict(set)
    for user_id, shift_id in (db.query(Enrollment.user_id, Enrollment.shift_id)
                              .filter(Enrollment.activity_id == activity_id,
                                      Enrollment.status.in_(HOLDING)).all()):
        mine[user_id].add(shift_id)
    return {(a, b): sum(1 for ids in mine.values() if a in ids and b in ids)
            for a, b in pairs}


def conflicts_among(rows, target: Shift,
                    manual: set[str] | frozenset = frozenset()) -> list[dict]:
    """在 active_rows 查回来的报名里挑出与 target 冲突的（本场次自己除外）：
    时段重叠，或者是 manual 里手动设了冲突的场次（见 manual_partners）。"""
    return [conflict_row(enr, g, act, manual=g.id in manual)
            for enr, g, act in rows
            if enr.shift_id != target.id
            and (g.id in manual or periods_overlap(g.periods, target.periods))]


def conflict_row(enr: Enrollment, g: Shift, act: Activity, *,
                 manual: bool = False) -> dict:
    """冲突列表里的一行：撞上的是哪个活动、哪条岗位、什么时候、什么状态。
    志愿者看得到这一行，岗位用给志愿者的叫法（统一分配写「上午场志愿者」）。
    manual：这一场与目标手动设了岗位冲突。"""
    return {"enrollment_id": enr.id, "activity_id": act.id,
            "activity_title": act.title, "shift_name": g.volunteer_label(),
            "time": g.span_text(), "status": enr.status, "manual": manual}


def same_activity_clashes(rows, target: Shift,
                          manual: set[str] | frozenset = frozenset()) -> list[dict]:
    """在 active_rows 查回来的报名里挑出「同一活动、两个服务场次压在一起」的。

    一个人在同一个活动里同一时间只能站一个岗位：岗位自带时段，两个时段重叠的
    岗位都报上，现场必然有一个空着，签到、时长、名单全都对不上。所以这一类
    重叠在志愿者自己报名时硬拦（见 same_activity_clash_error），不给「确认后
    仍要报」的余地；管理者补招、录取只提示，确认后照加。培训/彩排不算——它附属于服务场次，跟服务场次压上是排期的事，由人判断；
    「申请中」的意向也不算（见 HOLDING）。
    manual 里手动设了冲突的场次（见 manual_partners）不看时段，同样算。
    """
    if target.kind != "service":
        return []
    return [conflict_row(enr, g, act, manual=g.id in manual)
            for enr, g, act in rows
            if enr.shift_id != target.id
            and g.activity_id == target.activity_id
            and g.kind == "service"
            and enr.status in HOLDING
            and (g.id in manual or periods_overlap(g.periods, target.periods))]


def my_clash_reasons(act: Activity, rows,
                     partners: dict[str, set[str]]) -> dict[str, str]:
    """详情页上这个人报不了的岗位：{场次 id: 一句原因}。

    口径就是志愿者自己报名时的硬拦（same_activity_clashes + 手动设的冲突），
    前端据此把「选中」「候补」灰掉，悬停或点一下说原因。不另算一套：页面上
    灰着的，点了一定被拦；能点的，不会因为这一条被拦。rows 是 active_rows
    查回来的报名，partners 是本活动手动设的冲突（见 partners_of）。没有冲突的
    场次不进结果。
    """
    out: dict[str, str] = {}
    for g in act.shifts:
        clashes = same_activity_clashes(rows, g, partners.get(g.id, frozenset()))
        if clashes:
            out[g.id] = clash_reason(dedupe_conflicts(clashes))
    return out


def clash_reason(clashes: list[dict]) -> str:
    """灰按钮上的原因。手动设的冲突优先说：那几场不看时段，说「时间重叠」不对。"""
    manual = [c for c in clashes if c.get("manual")]
    picked = manual or clashes
    names = "、".join(f"「{c['shift_name']}」" for c in picked[:3])
    if manual:
        return f"与您已报的{names}不能同时报名"
    return f"与您已报的{names}时间重叠"


# 冲突行末尾挂的状态：申请中、候补中、待确认转正各说各的。
# 只有「已报名」不带尾巴——默认就是报上了，写了反而啰嗦。
STATUS_TAIL = {"applied": "（申请中）", "waitlisted": "（候补中）",
               "pending_confirm": "（待确认）"}


def status_tail(status: str) -> str:
    """该状态在冲突行末尾挂什么；空串 = 不挂。"""
    return STATUS_TAIL.get(status, "")


def clash_with(pairs: list[tuple[Shift, Shift]]) -> bool:
    """两两之间有没有时段重叠（录取时比选中的几场）。"""
    return any(periods_overlap(a.periods, b.periods) for a, b in pairs)


def enroll_deadline(act: Activity, shift: Shift) -> datetime:
    """本场次实际什么时候停止收人：活动报名截止与本场次开场时间里更早的那个。

    活动的报名窗可以跨很多天——支教连着办八周，第三周还想让人报第五周那场，
    很正常。但没有哪一场能在**自己开场之后**还收人：报进去的人签不了到，
    也退不了选（活动已开始一律不许退），最后只会挂在名单上算一个未签到。
    所以截止时间按场次各算各的，活动那个只是总闸。
    """
    if act.reg_end and act.reg_end < shift.start_time:
        return act.reg_end
    return shift.start_time


def applies_to_shift(s: Shift, g: Shift) -> bool:
    """培训/彩排 s 叫不叫服务场次 g 的人：全体，或者圈到了 g 的某个岗位。"""
    return (not s.applies_to_positions
            or any(p.id in s.applies_to_positions for p in g.positions))


def attached_shifts(db: OrmSession, shift_id: str,
                    position_id: str | None = None) -> list[Shift]:
    """对某服务场次生效的培训/彩排；给了岗位就只留对该岗位生效的。"""
    g = db.get(Shift, shift_id)
    rows = (db.query(Shift)
            .filter(Shift.activity_id == g.activity_id, Shift.kind != "service")
            .order_by(Shift.start_time).all())
    return for_position([s for s in rows if applies_to_shift(s, g)], position_id)


def for_position(attached: list[Shift], position_id: str | None) -> list[Shift]:
    """在 attached_shifts(db, shift_id) 查回来的那批里挑出对这个岗位生效的，不再查库。"""
    if position_id is None:
        return attached
    return [s for s in attached
            if not s.applies_to_positions
            or position_id in s.applies_to_positions]


def service_posts(db: OrmSession, activity_id: str, user_ids
                  ) -> dict[str, list[tuple[str | None, str]]]:
    """每人在这个活动里报上的服务岗位：[(岗位 id, 岗位名)]，按时段先后。

    培训/彩排的报名不挂岗位，管理者在培训名单上要认出「这个人是哪个组的」，
    看的就是这一份。统一分配里还没分岗的写「批名（待分配）」，岗位被删了
    的写场次名。岗位 id 给名单按岗位筛选用（待分配的是占位岗位的 id）。
    """
    ids = set(user_ids)
    if not ids:
        return {}
    rows = (db.query(Enrollment, Shift)
            .join(Shift, Enrollment.shift_id == Shift.id)
            .filter(Shift.activity_id == activity_id, Shift.kind == "service",
                    Enrollment.status == "enrolled",
                    Enrollment.user_id.in_(ids))
            .order_by(Shift.start_time, Shift.sort).all())
    out: dict[str, list[tuple[str | None, str]]] = defaultdict(list)
    for enr, g in rows:
        p = next((x for x in g.positions if x.id == enr.position_id), None)
        if p is None:
            label = g.name
        elif p.is_placeholder:
            label = f"{g.name}（待分配）"
        else:
            label = p.name
        if all(name != label for _, name in out[enr.user_id]):
            out[enr.user_id].append((enr.position_id, label))
    return dict(out)


def service_posts_text(posts: list[tuple[str | None, str]]) -> str:
    """名单「岗位」一格：几个岗位用顿号连起来，一个都没有写「—」。"""
    return "、".join(name for _, name in posts) or "—"


def training_over(s: Shift, t: datetime | None = None) -> bool:
    """这场培训/彩排最后一个时段已经结束。

    报名、转正、补招、调岗时不再把人绑进已经结束的培训：绑上只会让名单里多一个
    永远「未签到」的人，拉低签到率，「我的报名」里也挂着一条过期的培训。
    正在进行中的照绑，中途报上的人还赶得上。没有时段的算没结束。"""
    end = s.end_time
    return end is not None and end <= (t or now())


def bindable(attached: list[Shift], t: datetime | None = None) -> list[Shift]:
    """这批培训/彩排里还没结束、此刻还能连带报上的那些。"""
    return [s for s in attached if not training_over(s, t)]


def sync_attached(db: OrmSession, enr: Enrollment,
                  attached: list[Shift] | None = None, *,
                  bind_ended: bool = False) -> None:
    """主报名有变化之后，同步这个人的培训/彩排报名。

    一个入口管所有变化——报名、候补转正、退选、改岗——省得每处各写一遍
    然后漏掉一处。改岗尤其要紧：东门组周五彩排，人被调去检录组之后，
    那场彩排就不该再叫他。
    一场培训可能管好几个场次的人，所以看的是他在本活动**全部**正式报名的
    岗位：任一个被圈到就该去，一个都不剩才退。
    已经签到过的不删：人确实来了，记录不能凭空消失。

    attached：调用方已经查过的 attached_shifts(db, enr.shift_id)（不按岗位
    过滤）。报名在锁外为比时段查过一遍，锁里直接用；这一场的变化也只可能
    影响这几场培训。一场培训都没有时什么也不查。

    已经结束的培训不新绑（见 training_over），已经绑上的照旧按岗位退。
    bind_ended：管理者新建培训或改了它的时间、范围时（见
    staff_activities._resync_training）照范围全部绑上，结没结束都绑：那是
    管理者此刻对这一场名单的安排，比如事后补一场培训的出勤。
    """
    if attached is None:
        attached = attached_shifts(db, enr.shift_id)
    if not attached:
        return
    # 会话不自动 flush：enr 自己的最新状态单独算，库里只取他别的报名
    others = (db.query(Enrollment.position_id)
              .join(Shift, Enrollment.shift_id == Shift.id)
              .filter(Enrollment.user_id == enr.user_id,
                      Enrollment.activity_id == enr.activity_id,
                      Enrollment.id != enr.id,
                      Enrollment.status == "enrolled",
                      Shift.kind == "service").all())
    pids = {pid for (pid,) in others}
    if enr.status == "enrolled":
        pids.add(enr.position_id)
    enrolled_any = bool(pids)
    pids.discard(None)
    t = now()
    for s in attached:
        want = enrolled_any and (not s.applies_to_positions
                                 or bool(pids & set(s.applies_to_positions)))
        # 只认有效的那条：退选留下的旧记录不算「已在培训名单里」，也不能被当成
        # 该删的那条（口径同唯一索引 uq_enrollment_live）
        row = (db.query(Enrollment)
               .filter(Enrollment.shift_id == s.id,
                       Enrollment.user_id == enr.user_id,
                       Enrollment.status.in_(ACTIVE)).first())
        if want and row is None:
            if not bind_ended and training_over(s, t):
                continue
            db.add(Enrollment(id=uid("enr"), activity_id=enr.activity_id,
                              shift_id=s.id, user_id=enr.user_id,
                              position_id=None, status="enrolled",
                              joined_at=now()))
        elif not want and row is not None:
            been = db.query(CheckinRecord).filter(
                CheckinRecord.shift_id == s.id,
                CheckinRecord.user_id == enr.user_id).count()
            if not been:
                db.delete(row)


def conflict_message(clashes: list[dict], activity_id: str = "") -> str:
    """冲突列表拼成一句话。给了 activity_id 时，本活动里的那几场写成「本活动 xx 场」。"""
    parts = []
    for c in clashes[:3]:
        where = ("本活动" if activity_id and c["activity_id"] == activity_id
                 else f"「{c['activity_title']}」")
        parts.append(f"{where}{c['shift_name']}（{c['time']}）"
                     f"{status_tail(c['status'])}"
                     f"{'（已设岗位冲突）' if c.get('manual') else ''}")
    return "；".join(parts)


def clash_phrase(clashes: list[dict], activity_id: str = "") -> str:
    """「时段与……冲突」；里面有手动设的岗位冲突时不提时段，写「与……冲突」。"""
    head = "与" if any(c.get("manual") for c in clashes) else "时段与"
    return f"{head}{conflict_message(clashes, activity_id)}冲突"


TIME_CONFLICT = "time_conflict"
SAME_ACTIVITY_CLASH = "same_activity_clash"


def conflict_error(message: str, clashes: list[dict]):
    """时段冲突的 409：前端认 code 弹确认框，列出 conflicts，确认后带
    confirm_conflict 重发。跨活动的冲突只提示不硬拦——同一时段两场都报、
    到时候请假一场，是志愿者自己能拿主意的事。"""
    return HTTPException(409, {"code": TIME_CONFLICT, "message": message,
                               "conflicts": clashes})


def same_activity_clash_error(clashes: list[dict], prefix: str = ""):
    """同一活动内两个服务场次时段重叠的 409：硬拦，confirm_conflict 也不放行。

    code 与 time_conflict 分开：前端按 code 决定弹不弹「仍要报名」的确认框，
    这一类没有「仍要」可言，只把这句话原样显示出来。
    prefix 写在句首（管理者补招、录取时写上是谁）。
    手动设的岗位冲突（manual）写「冲突，不能同时报名」，岗位名后带时段：
    同名岗位分在几个时段时，单写名字分不清是哪一个。
    """
    if any(c.get("manual") for c in clashes):
        names = "、".join(f"「{c['shift_name']}」（{c['time']}）"
                         for c in clashes[:3])
        message = f"{prefix}与你已报的{names}冲突，本活动规定这些岗位不能同时报名"
    else:
        names = "、".join(f"「{c['shift_name']}」" for c in clashes[:3])
        message = (f"{prefix}与本活动已报的{names}时间重叠，"
                   f"同一时间只能报一个岗位")
    return HTTPException(409, {
        "code": SAME_ACTIVITY_CLASH, "message": message, "conflicts": clashes})


def block_same_activity(rows, target: Shift, prefix: str = "",
                        manual: set[str] | frozenset = frozenset()) -> None:
    """同一活动里的服务场次时段重叠、或手动设了冲突（manual）就抛 409，
    没有就什么也不做。"""
    clashes = same_activity_clashes(rows, target, manual)
    if clashes:
        raise same_activity_clash_error(dedupe_conflicts(clashes), prefix)


def dedupe_conflicts(clashes: list[dict]) -> list[dict]:
    """同一条报名跟好几场都压上时只留一行。"""
    seen: set[str] = set()
    out = []
    for c in clashes:
        if c["enrollment_id"] in seen:
            continue
        seen.add(c["enrollment_id"])
        out.append(c)
    return out


# ======================= 名额账本 =======================

def shift_enrolled_count(db: OrmSession, shift_id: str) -> int:
    """正式报名人数（用于展示「已报名 N 人」）。"""
    return db.query(Enrollment).filter(
        Enrollment.shift_id == shift_id,
        Enrollment.status == "enrolled").count()


def shift_occupied_count(db: OrmSession, shift_id: str) -> int:
    """场次已消耗的名额 = 正式报名 + 待确认。"""
    return db.query(Enrollment).filter(
        Enrollment.shift_id == shift_id,
        Enrollment.status.in_(("enrolled", "pending_confirm"))).count()


def position_enrolled_count(db: OrmSession, position_id: str) -> int:
    return db.query(Enrollment).filter(
        Enrollment.position_id == position_id,
        Enrollment.status == "enrolled").count()


def position_occupied_count(db: OrmSession, position_id: str) -> int:
    """岗位已消耗的名额。

    待确认（候补转正的确认窗内）也算：位子是给他留的，这两小时里别人不能占，
    否则他确认回来时名额已经没了。超时未确认会转成 cancelled，位子自然放开。
    """
    return db.query(Enrollment).filter(
        Enrollment.position_id == position_id,
        Enrollment.status.in_(("enrolled", "pending_confirm"))).count()


class Occupancy:
    """一个活动里各场次/岗位的人数，**一次查完**。

    展示页要列十几个岗位的「已报 / 占用 / 候补」，一个岗位一条 count
    就是几十条 SQL（实测：一个活动详情页 80 条，大头在这儿）。这里按
    (场次, 岗位, 状态) 分组取回来，之后都在内存里加。

    只给展示路径用；报名、抢名额那些地方仍走单条 count——那里要的是此刻
    这一刻的准确值，缓存下来反而危险。
    """

    def __init__(self, db: OrmSession, activity_id: str):
        n = lambda: defaultdict(int)                       # noqa: E731
        self._shift = {"enrolled": n(), "occupied": n(), "wait": n(),
                       "excused": n(), "unplaced": n()}
        self._pos = {"enrolled": n(), "occupied": n(), "wait": n()}
        rows = (db.query(Enrollment.shift_id, Enrollment.position_id,
                         Enrollment.status, Enrollment.excused)
                .filter(Enrollment.activity_id == activity_id).all())
        for sid, pid, status, excused in rows:
            enr = status == "enrolled"
            occ = status in ("enrolled", "pending_confirm")
            wait = status in ("waitlisted", "pending_confirm")
            if enr:
                self._shift["enrolled"][sid] += 1
                if pid:
                    self._pos["enrolled"][pid] += 1
                else:
                    self._shift["unplaced"][sid] += 1
                if excused:
                    self._shift["excused"][sid] += 1
            if occ:
                self._shift["occupied"][sid] += 1
                if pid:
                    self._pos["occupied"][pid] += 1
            if wait:
                self._shift["wait"][sid] += 1
                if pid:
                    self._pos["wait"][pid] += 1

    def shift_enrolled(self, shift_id: str) -> int:
        return self._shift["enrolled"][shift_id]

    def shift_occupied(self, shift_id: str) -> int:
        return self._shift["occupied"][shift_id]

    def shift_wait(self, shift_id: str) -> int:
        """候补队列长度（waitlisted + pending_confirm），同 waitlist_rows。"""
        return self._shift["wait"][shift_id]

    def shift_excused(self, shift_id: str) -> int:
        """已报名但请了假的人数（培训/彩排）。"""
        return self._shift["excused"][shift_id]

    def shift_unplaced(self, shift_id: str) -> int:
        """已报名却没有岗位的人数（岗位被删或管理员补录留下的）。"""
        return self._shift["unplaced"][shift_id]

    def position_enrolled(self, position_id: str) -> int:
        return self._pos["enrolled"][position_id]

    def position_occupied(self, position_id: str) -> int:
        return self._pos["occupied"][position_id]

    def position_wait(self, position_id: str) -> int:
        return self._pos["wait"][position_id]


def shift_counts(db: OrmSession,
                 activity_ids: list[str]) -> dict[str, tuple[int, int, int]]:
    """一批活动里每个场次的（正式报名, 已消耗名额, 候补）三个数，一条分组查询。

    广场一页十几个活动，逐个活动逐个场次 count 的话，SQL 条数跟着活动数涨
    （实测一页 39 条）。口径与 shift_enrolled_count / shift_occupied_count /
    waitlist_rows 相同。
    """
    if not activity_ids:
        return {}
    enrolled = Enrollment.status == "enrolled"
    occupied = Enrollment.status.in_(("enrolled", "pending_confirm"))
    waiting = Enrollment.status.in_(("waitlisted", "pending_confirm"))
    rows = (db.query(Enrollment.shift_id,
                     func.count(case((enrolled, 1))),
                     func.count(case((occupied, 1))),
                     func.count(case((waiting, 1))))
            .filter(Enrollment.activity_id.in_(activity_ids))
            .group_by(Enrollment.shift_id).all())
    return {sid: (e, o, w) for sid, e, o, w in rows}


def has_room(db: OrmSession, shift: Shift, position=None) -> bool:
    """还有没有正式名额。名额只记在岗位上，场次不另存一份。

    assign 模式下报名时看似「没有岗位可选」，其实落在占位岗位上——
    调用方（报名接口）负责把它解析成 shift.placeholder()。占位岗位按整场
    数人：分到真实岗位的人还在这一场里，只数占位岗位的话，人一挪出去
    就像空出了位子，会再招进来一批。
    """
    if position is None:
        return False
    if position.is_placeholder:
        return shift_occupied_count(db, shift.id) < position.quota
    return position_occupied_count(db, position.id) < position.quota


class EnrollLedger(NamedTuple):
    """报名锁里要的全部账目，见 enroll_ledger。"""
    mine: str | None     # 本人在这一场的有效记录的状态（没有为 None）
    occupied: int        # 岗位已消耗的名额，口径同 position_occupied_count
    queued: int          # 岗位候补队列人数，口径同 waitlist_rows 按岗位过滤
    editing: bool        # 活动此刻是否处于编辑态
    listed: bool         # 活动此刻仍在报名中（排锁期间可能被撤回发布）
    clash: bool          # 本人已有的有效报名与 targets 里某一场时段重叠
    gone: bool           # 要报的岗位已经不在了（锁外解析之后被删掉）
    shift_flags: tuple   # 场次此刻的暂停开关，按 SHIFT_FLAGS 的顺序
    position_flags: tuple  # 岗位此刻的暂停开关，按 POSITION_FLAGS 的顺序


# 决定「收不收报名」的那几列（见 closed_reason）：报名锁里随 enroll_ledger 重读一遍
SHIFT_FLAGS = ("enroll_paused",)
POSITION_FLAGS = ("enroll_paused",)


def enroll_ledger(db: OrmSession, activity_id: str, shift_id: str,
                  position_id: str, user_id: str,
                  targets: list[Shift], *, whole_shift: bool = False) -> EnrollLedger:
    """报名锁里的「查重 + 数名额 + 数候补 + 看编辑态 + 有没有时段冲突」，**一条 SQL**。

    分开查要四五条：查重一条、has_room 一条、没位子时把整场候补行全捞回来
    在内存里按岗位筛一遍。锁里每多一个往返，排在后面的几百人就多等一个
    往返，所以合成一次：只扫「本人这一场」和「这个岗位」两小撮行，用带
    FILTER 的聚合各数各的。

    gone：锁外解析出来的岗位此刻还在不在。「开放选岗」不进编辑态、会删掉
    「待分配」，锁外落在它上面的报名排到锁里时它可能已经没了；不看一眼就会
    撞上外键，回一个 500。

    shift_flags / position_flags：暂停也不进编辑态，锁外判过的「还收报名」
    排到锁里可能已经不成立了（负责人刚点了暂停），
    交给 take_flags 写回对象后再判一次。

    口径与下列函数逐条对齐（改其中一边要同时改另一边）：
      · 查重：status ∈ ACTIVE（唯一索引 uq_enrollment_live 的口径，
        所以最多一行，max 取到的就是那一行）；
      · 名额：position_occupied_count——正式 + 待确认；
        whole_shift（报的是占位岗位）时按整场数，同 has_room；
      · 候补：waitlist_rows——waitlisted + pending_confirm，限本场次本岗位。
        待确认既占名额又在队列里，两边都算；
      · 冲突：conflicts_among——本人 ACTIVE 的报名，时段与 targets 里任一场
        （主场次和它的培训/彩排）的任一时段重叠，比某一场时不算那一场自己。
        这里只要「有没有」；真有的话调用方再走 active_rows 拼出详细的提示，
        那是少见的路径，常见路径省下一个往返。本人已确认冲突仍要报时，调用方
        仍要拿这一项去查同活动的硬拦（见 same_activity_clashes）。
    """
    live = Enrollment.status.in_(ACTIVE)
    mine = (Enrollment.shift_id == shift_id) & (Enrollment.user_id == user_id)
    at_pos = Enrollment.position_id == position_id
    seats = (Enrollment.shift_id == shift_id) if whole_shift else at_pos
    editing = (select(Activity.editing_since.isnot(None))
               .where(Activity.id == activity_id).scalar_subquery())
    listed = (select(Activity.status == "published")
              .where(Activity.id == activity_id).scalar_subquery())
    target_ids = [t.id for t in targets]
    against = (select(ShiftPeriod.start_time, ShiftPeriod.end_time)
               .where(ShiftPeriod.shift_id.in_(target_ids)).subquery())
    clash = (select(Enrollment.id)
             .join(Shift, Enrollment.shift_id == Shift.id)
             .join(ShiftPeriod, ShiftPeriod.shift_id == Shift.id)
             .where(Enrollment.user_id == user_id,
                    Enrollment.status.in_(ACTIVE),
                    Enrollment.shift_id.notin_(target_ids),
                    select(1).where(
                        against.c.start_time < ShiftPeriod.end_time,
                        against.c.end_time > ShiftPeriod.start_time).exists())
             .exists())
    gone = ~select(Position.id).where(Position.id == position_id).exists()
    flags = ([select(getattr(Shift, c)).where(Shift.id == shift_id).scalar_subquery()
              for c in SHIFT_FLAGS]
             + [select(getattr(Position, c)).where(Position.id == position_id)
                .scalar_subquery() for c in POSITION_FLAGS])
    row = db.execute(
        select(func.max(Enrollment.status).filter(mine & live),
               func.count().filter(
                   seats & Enrollment.status.in_(("enrolled", "pending_confirm"))),
               func.count().filter(
                   at_pos & (Enrollment.shift_id == shift_id)
                   & Enrollment.status.in_(("waitlisted", "pending_confirm"))),
               editing, listed, clash, gone, *flags)
        .where(or_(mine, seats))).one()
    n = len(SHIFT_FLAGS)
    return EnrollLedger(row[0], row[1], row[2], bool(row[3]), bool(row[4]),
                        bool(row[5]), bool(row[6]), tuple(row[7:7 + n]),
                        tuple(row[7 + n:]))


# 占着名额或还在流程里的报名：撤回发布只在一个都没有时放行。
# 申请中（报名后筛选还没处理）也算：他在等结果，活动不能悄悄消失
OCCUPYING = ("applied", "enrolled", "waitlisted", "pending_confirm")


def occupying_count(db: OrmSession, activity_id: str) -> int:
    """本活动此刻报名、候补、待确认转正或申请中的人数（按人去重）。"""
    return (db.query(func.count(func.distinct(Enrollment.user_id)))
            .filter(Enrollment.activity_id == activity_id,
                    Enrollment.status.in_(OCCUPYING)).scalar() or 0)


def take_flags(shift: Shift, position: Position, ledger: EnrollLedger) -> None:
    """把报名锁里读到的暂停、锁定开关写回对象，closed_reason 判的就是此刻的状态。

    按「库里的值」写回（set_committed_value），不算改动：提交时不会被当成
    这次报名改了场次、岗位而写回去。
    """
    for name, value in zip(SHIFT_FLAGS, ledger.shift_flags):
        set_committed_value(shift, name, value)
    for name, value in zip(POSITION_FLAGS, ledger.position_flags):
        set_committed_value(position, name, value)


# ======================= 暂停与名单确认 =======================
# 名单确认在代码里沿用 locked / lock_* 的名字：开场前 lock_hours 小时自动确认，
# 管理者也可以手动确认、取消。确认期间报名和候补递补照常，只有正式报名的人
# 退出时记一次「确认后退出」（cancel_type=locked）。

def lock_at(shift: Shift) -> datetime | None:
    """这一场自动锁定名单的时刻；不自动锁定（N = 0）为 None。"""
    if not shift.lock_hours:
        return None
    return shift.start_time - timedelta(hours=shift.lock_hours)


def auto_locked(shift: Shift, t: datetime | None = None) -> bool:
    """到了自动锁定时刻、且这次自动锁定还没被管理者手动解锁过。"""
    at = lock_at(shift)
    return (not shift.auto_lock_spent and at is not None
            and (t or now()) >= at)


def shift_locked(shift: Shift, t: datetime | None = None) -> bool:
    """这一场的名单此刻是否已确认：手动确认了，或到了自动确认时刻。

    自动确认不靠定时任务落库，每次用到时按时刻算：退选拿到的是这一刻的准确
    状态，定时任务慢了一分钟，那一分钟里退出的人也照样记上。
    """
    return shift.list_locked or auto_locked(shift, t)


def position_locked(shift: Shift, position: Position | None) -> bool:
    """这个岗位的名单是否锁定：岗位自己锁着，或整场锁着。"""
    return shift_locked(shift) or (position is not None and position.list_locked)


def closed_reason(shift: Shift, position: Position | None) -> str:
    """这一场 / 这个岗位此刻为什么不收新报名、新候补；收的话返回空串。

    只有暂停报名会挡；名单确认不挡。已开场的不在这里拦：那时都报不进去，
    由报名窗口那一关说「已开场」。
    """
    if now() >= shift.start_time:
        return ""
    if shift.enroll_paused:
        return f"「{shift.volunteer_label()}」暂停报名，请过一会儿再来看看"
    if position is not None and position.enroll_paused:
        return f"岗位「{position.name}」暂停报名，请过一会儿再来看看"
    return ""


def reload_shift(db: OrmSession, shift: Shift) -> None:
    """在场次锁里重读这一场和它的全部岗位。

    会话是 expire_on_commit=False，锁外读到的暂停、锁定开关到锁里可能已经
    旧了：负责人刚解锁时有人退出，拿旧的开关会把他记成「锁定后退出」、
    空出的位子也不给候补；反过来暂停中的岗位会被自动递补。凡是锁里要判
    「锁没锁、停没停」的地方，拿到锁先调它。
    """
    db.refresh(shift)
    (db.query(Position).filter(Position.shift_id == shift.id)
     .populate_existing().all())
    db.expire(shift, ["positions"])


def promotion_blocked(shift: Shift, position: Position | None) -> bool:
    """候补此刻能不能自动顶上：场次或这个岗位暂停报名时不能。

    暂停是在调岗，期间名单不动，恢复时 fill_vacancies 补齐。名单确认不挡递补：
    确认期间空出的位子照样先给排队的人，不然新来报名的人就插到了他们前面。
    """
    return (shift.enroll_paused
            or (position is not None and position.enroll_paused))


def set_lock_hours(shift: Shift, hours: int) -> None:
    """改这一场的自动锁定小时数。

    改之前先把此刻的锁定状态落实下来：已经自动锁上的，N 改小也不会自己解开
    （要解锁就手动点）。自动锁定按新的 N 重新生效：新锁定点已经过了的，立即锁定。
    """
    shift.list_locked = shift_locked(shift)
    shift.lock_hours = hours
    shift.auto_lock_spent = False
    if not shift_locked(shift) and lock_at(shift) is not None:
        # 锁定点挪到了以后：到时候再统一提醒一次组长空缺
        shift.leader_alert_sent = False


def set_shift_locked(shift: Shift, locked: bool) -> None:
    """手动锁定 / 解锁这一场。

    过了自动锁定时刻再解锁，这次自动锁定就算用掉了：不然下一秒又被锁回去。
    """
    shift.list_locked = locked
    if not locked and auto_locked(shift):
        shift.auto_lock_spent = True
    if not locked:
        at = lock_at(shift)
        if at is not None and now() < at:
            # 还没到自动锁定点就解开了：到点自动锁定时再统一提醒一次组长空缺
            shift.leader_alert_sent = False


# ======================= 硬性条件（场次与岗位共用） =======================

def profile_fields(user: User) -> dict[str, str]:
    """条件标签 → 志愿者档案里对应的值。场次、岗位、招募范围都按这张表匹配。"""
    return {"性别": user.gender or "", "学院": user.college or "",
            "年级": str(user.grade or ""),
            "校区": user.campus or "", "学段": user.stage or ""}


def unmet_for_tags(user: User, tags: dict | None) -> list[str]:
    """志愿者不满足 {标签: 值或值列表} 里的哪几条。空 = 都满足。"""
    fields = profile_fields(user)
    unmet = []
    for tag, value in (tags or {}).items():
        mine = fields.get(tag)
        if mine is None:      # 未知标签不拦人，否则一个错别字能把所有人挡在外面
            continue
        allowed = value if isinstance(value, list) else [value]
        allowed = [str(v) for v in allowed if str(v).strip()]
        if allowed and mine not in allowed:
            unmet.append(f"{tag}需为 {'/'.join(allowed)}（您是 {mine or '未填写'}）")
    return unmet


def unmet_requirements(user: User, position: Position) -> list[str]:
    """志愿者不满足该岗位的哪些硬性条件。空 = 可以报。

    报名时直接拦截，一键分配时同样作为硬约束。
    """
    return unmet_for_tags(user, position.requirement_tags)


def unmet_shift_requirements(user: User, shift) -> list[str]:
    """场次级的硬性条件。assign 模式下报名时还没有岗位，只能靠这一层筛人。"""
    return unmet_for_tags(user, shift.requirement_tags)


def recruit_scope_tags(campuses, stages, colleges) -> dict:
    """招募范围 → 条件标签。哪一项空就是那一项不限。

    活动详情、广场列表（只取了这几列，没有 Activity 对象）都走这里，
    免得加一个维度时漏改一处——漏了就是广场上看得见、点进去被拦。
    """
    tags = {}
    if campuses:
        tags["校区"] = campuses
    if stages:
        tags["学段"] = stages
    if colleges:
        tags["学院"] = colleges
    return tags


def unmet_recruit_scope(user: User, act) -> list[str]:
    """招募范围：活动一刀切限定校区/学段/学院，空 = 不限。"""
    return unmet_for_tags(user, recruit_scope_tags(
        act.recruit_campuses, act.recruit_stages, act.recruit_colleges))


# ======================= 组长 =======================

def group_positions(db: OrmSession, position: Position) -> list[Position]:
    """与该岗位同组的全部岗位（含自己）。

    **同一活动里**组名相同即同组，跨场次也算；没填组名的岗位自成一组，占位
    岗位不进组。分组是为了让相邻岗位共用组长——「东门片区」的引导、检录、
    医疗点现场本来就归同一组人协调，这些岗位各带自己的时段，不一定落在同一个
    场次里，按场次分组就会给同一片区各派一套组长。
    """
    if not (position.group_name or "").strip():
        return [position]
    # 活动按 shift_id 取，不走 position.shift：新建岗位时对齐组长任务那一步，
    # 这个对象还没进会话，关系取不到（见 staff_activities.create_position）
    shift = db.get(Shift, position.shift_id)
    return (db.query(Position)
            .join(Shift, Position.shift_id == Shift.id)
            .filter(Shift.activity_id == shift.activity_id,
                    Shift.kind == "service",
                    Position.is_placeholder.is_(False),
                    Position.group_name == position.group_name)
            .order_by(Shift.sort, Position.sort).all())


def group_time_warning(db: OrmSession, position: Position) -> str:
    """同组岗位所在场次的时段不完全相同时的提醒语；一样（或自成一组）为空串。

    组长管的是全组，而一个人只站一个时段：组里的岗位时段不一样，总有一段
    没有组长在场。保存照常放行——上下午轮岗、一人盯两段是常见安排，到底
    怎么排由负责人定，平台只提醒一句。
    """
    if not (position.group_name or "").strip():
        return ""
    shift_ids = {position.shift_id} | {p.shift_id
                                       for p in group_positions(db, position)}
    if len(shift_ids) <= 1:
        return ""
    spans = {periods_key(db.get(Shift, sid)) for sid in shift_ids}
    if len(spans) <= 1:
        return ""
    return "本组岗位时间不完全相同，组长可能无法全程在场"


def periods_key(shift: Shift) -> tuple:
    """这一场的时段指纹，用来判断两场的时间是不是完全一样。"""
    return tuple((p.start_time, p.end_time) for p in shift.sorted_periods())


# 一个组能要几位组长。上限拦的是填错：一个组几十位组长就没有组长可言了，
# 真要那么多人带队，该拆成几个组
LEADER_COUNT_MIN, LEADER_COUNT_MAX = 1, 20


def group_needs_leader(positions: list[Position]) -> bool:
    """组里只要有一个岗位标了需要组长，这个组就要有组长。"""
    return any(p.needs_leader for p in positions)


def group_leader_task(positions: list[Position]) -> str:
    """这个组的组长任务。组长任务是整组一份，几位组长做的是同一件事。

    保存岗位时会把它对齐到全组（见 staff_activities._sync_group_leader_task），
    所以正常情况下组里几个岗位写的是同一句；这里按 sort 取第一个非空的，
    让「念给组长听的是哪一份」不取决于他恰好占了组里哪个岗位。
    """
    return next((p.leader_task for p in positions
                 if (p.leader_task or "").strip()), "")


def group_leader_count(positions: list[Position]) -> int:
    """这个组要几位组长。

    和组长任务一样整组一份，保存岗位时对齐到全组（见
    staff_activities._sync_group_leader_setup），所以按 sort 取第一个就行，
    「要几位」不取决于谁恰好占了组里哪个岗位。
    """
    return positions[0].leader_count if positions else LEADER_COUNT_MIN


def group_leader_auto(positions: list[Position]) -> bool:
    """这个组是否按报名意愿自动设组长。整组一份，口径同 group_leader_count。"""
    return positions[0].leader_auto if positions else False


def notify_leader_vacancy(db: OrmSession, position: Position) -> bool:
    """本组的组长不够数了，提醒管理者去指定。返回是否真的不够。"""
    label = vacant_leader_label(db, position)
    if not label:
        return False
    send_leader_vacancy(db, position.shift.activity_id, [label])
    return True


def vacant_leader_label(db: OrmSession, position: Position) -> str:
    """本组需要组长、现任又少于要的位数时，返回通知里称呼它的那一句；否则空串。"""
    positions = group_positions(db, position)
    if not group_needs_leader(positions):
        return ""
    if len(group_leaders(db, position)) >= group_leader_count(positions):
        return ""
    return f"「{leader_scope_label(positions, position)}」"


# 组长不够数时发给管理者的正文。N = 1 时也用这一句：少一位和少三位要管理者
# 做的事一模一样，分两套说法只会让人以为是两回事
LEADER_VACANCY_BODY = "{labels}组长人数不足，请在「志愿者管理」中指定。"


def send_leader_vacancy(db: OrmSession, activity_id: str,
                        labels: list[str]) -> None:
    """组长不够数的那几个组合成一条发给管理者。

    发给管理者的活动通知一律活动级，所以收件单位是活动，不是场次：
    labels 里可以是几个场次的组（见 scheduled.send_leader_vacancy_alerts）。
    """
    from .notify import notify_managers

    activity = db.get(Activity, activity_id)
    notify_managers(db, activity.id, f"志愿活动组长空缺｜{activity.title}",
                    LEADER_VACANCY_BODY.format(
                        labels="、".join(dict.fromkeys(labels))),
                    duty="roster", tab="roster")


def shift_leader_vacancy_labels(db: OrmSession, shift: Shift) -> list[str]:
    """这一场组长不够数的组各一句，并记下这一场的统一提醒已经发过。

    同一个组可能在本活动几个场次里都有岗位，拿到的是同一句（组名加组内岗位），
    合成一条时由 send_leader_vacancy 去重。
    """
    shift.leader_alert_sent = True
    labels, seen = [], set()
    for p in sorted(shift.positions, key=lambda x: x.sort):
        if p.is_placeholder:
            continue
        key = (p.group_name or "").strip() or p.id
        if key in seen:
            continue
        seen.add(key)
        label = vacant_leader_label(db, p)
        if label:
            labels.append(label)
    return labels


def notify_shift_leader_vacancies(db: OrmSession, shift: Shift) -> int:
    """名单锁定时（或不自动锁定的场次报名截止时）统一提醒一次组长空缺。

    名单敲定之前组长空着很正常：岗位刚建好、报名还没开始，管理者也没法
    指定谁。所以开「需要组长」、锁定前组长退选都不提醒，等名单定下来，
    把这一场所有组长不够数的组合成一条发给管理者。发过就记在场次上，之后
    组长再空出来按组立即提醒（见 on_leader_vacated）。返回不够数的组数。

    手动锁定一个场次就是一次独立的事件，所以一场一条；定时任务同一轮里
    到点的几个场次合成一条（见 scheduled.send_leader_vacancy_alerts）。
    """
    labels = shift_leader_vacancy_labels(db, shift)
    if labels:
        send_leader_vacancy(db, shift.activity_id, labels)
    return len(labels)


def leader_scope_label(positions: list[Position], own: Position) -> str:
    """通知里怎么称呼组长的管辖范围。

    一个组的岗位可以分布在几个时段上，所以成了组就只写组名和组里的岗位；
    不分组的岗位自成一组：普通岗位同名的可能有好几个时段，写「岗位名（时段）」；
    统一分配里的岗位写「批名·岗位名」。
    """
    if len(positions) <= 1:
        if own.shift.needs_assign():
            return where_text(own.shift, own)
        return paren(own.name, own.shift.span_text())
    names = "、".join(p.name for p in positions)
    return f"{positions[0].group_name}（{names}）"


def group_leaders(db: OrmSession, position: Position) -> list[Enrollment]:
    """这个组现任的组长，按报名先后。一个组可以有好几位（见 group_leader_count）。"""
    ids = [p.id for p in group_positions(db, position)]
    return (db.query(Enrollment)
            .filter(Enrollment.position_id.in_(ids),
                    Enrollment.is_leader.is_(True),
                    Enrollment.status == "enrolled")
            .order_by(Enrollment.joined_at).all())


def group_leader(db: OrmSession, position: Position) -> Enrollment | None:
    """组里任一位现任组长，用在「找个组长通知他」这类地方。

    要判断够不够数走 group_leaders，组长可以有好几位。
    """
    return next(iter(group_leaders(db, position)), None)


def leader_candidates(db: OrmSession, position: Position) -> list[Enrollment]:
    """组里可以按意愿自动设为组长的人，按报名先后。

    四个条件：正式报名在这个组的岗位上、报名时表示愿意担任、管理者没有撤过
    他的组长身份（leader_unset）、现在还不是组长。报名先后是唯一的排序依据
    ——先报的先担，才解释得清为什么是他。
    """
    ids = [p.id for p in group_positions(db, position)]
    return (db.query(Enrollment)
            .filter(Enrollment.position_id.in_(ids),
                    Enrollment.status == "enrolled",
                    Enrollment.leader_willing.is_(True),
                    Enrollment.leader_unset.is_(False),
                    Enrollment.is_leader.is_(False))
            .order_by(Enrollment.joined_at).all())


def appoint_auto_leader(db: OrmSession, enr: Enrollment, position: Position,
                        positions: list[Position]) -> None:
    """按报名意愿把他设成组长：落标记、通知本人、留一条痕。

    留痕的 actor 是他自己：这一步没有管理者在操作，记成管理者会让
    「谁动了我的岗位」指向一个没按过按钮的人。
    """
    from .audit import log as audit_log

    enr.is_leader = True
    db.flush()
    target = db.get(User, enr.user_id)
    activity = db.get(Activity, enr.activity_id)
    scope = leader_scope_label(positions, position)
    msgcenter.send_user(db, target, "leader_auto",
                        activity=activity.title, position=scope,
                        position_time=position.time_text(),
                        position_loc=position.place(),
                        leader_task=(group_leader_task(positions)
                                     or "请与负责人确认"))
    audit_log(db, actor=target, action="update", target_type="enrollment",
              target_id=enr.id, target_label=target.name,
              activity_id=enr.activity_id,
              summary=f"按报名意愿自动设 {target.name} 为「{scope}」组长")


def auto_leader_on_join(db: OrmSession, enr: Enrollment) -> bool:
    """有人成为组内正式志愿者时按报名意愿设他为组长，返回设了没有。

    报名即正式、候补转正确认、统一分配分到岗、筛选录取、跨场次调岗进组这几条
    路都调它：组开了「按意愿自动设组长」，谁先报上又愿意带队，位子就是他的，
    不必等管理者挨个点。组长已经够数、他没表示愿意、或者管理者撤过他的组长
    身份，都不设。
    """
    if enr.status != "enrolled" or not enr.position_id:
        return False
    if not enr.leader_willing or enr.leader_unset or enr.is_leader:
        return False
    position = db.get(Position, enr.position_id)
    # 占位岗位是「这一场怎么报」的说明，不是岗位，组长等分到真实岗位再说
    if position is None or position.is_placeholder:
        return False
    positions = group_positions(db, position)
    if not (group_needs_leader(positions) and group_leader_auto(positions)):
        return False
    if len(group_leaders(db, position)) >= group_leader_count(positions):
        return False
    appoint_auto_leader(db, enr, position, positions)
    return True


def auto_fill_leaders(db: OrmSession, position: Position) -> int:
    """组长不够数时按报名意愿补到要的位数，返回补了几位。

    组长退选、被调走、被取消之后调：现场缺的是人，不是一条通知，组里本来就
    有愿意带队的人时先补上，补不满再去麻烦管理者。
    """
    positions = group_positions(db, position)
    if not (group_needs_leader(positions) and group_leader_auto(positions)):
        return 0
    gap = group_leader_count(positions) - len(group_leaders(db, position))
    if gap <= 0:
        return 0
    by_id = {p.id: p for p in positions}
    filled = 0
    for enr in leader_candidates(db, position)[:gap]:
        # 通知里的时间地点按他自己站的那个岗位写：同组岗位可以分布在几个时段上
        appoint_auto_leader(db, enr, by_id[enr.position_id], positions)
        filled += 1
    return filled


def on_leader_vacated(db: OrmSession, position_id: str | None, *,
                      refill: bool = True) -> None:
    """组长退选、被调走、被取消，或岗位新勾了「需要组长」之后调一次。

    先按报名意愿补位（只在组开了「按意愿自动设组长」时），补不满再提醒管理者。
    名单锁定之前不提醒，锁定时会统一提醒（见 notify_shift_leader_vacancies）；
    锁定后（或兜底提醒已发过）不够数就立即提醒管理者。

    refill=False 用在管理者刚手动取消一位组长时：那一刻补位会把他的决定在
    下一秒顶回去，所以只提醒、不补。
    """
    if not position_id:
        return
    position = db.get(Position, position_id)
    if position is None:
        return
    if refill:
        auto_fill_leaders(db, position)
    shift = position.shift
    if shift.leader_alert_sent:
        notify_leader_vacancy(db, position)
    elif shift_locked(shift):
        # 刚过自动锁定点、定时任务还没轮到这一场：现在就把整场的提醒发掉
        notify_shift_leader_vacancies(db, shift)


# ======================= 人员变动流水 =======================

def record_change(db: OrmSession, user: User, enr: Enrollment, action: str,
                  detail: str = "") -> None:
    """记一条人员变动。

    审计要是只记管理者操作，学生自己报名、退选就不留痕：活动前一天少了三个人，
    老师可能到现场才发现。这里用同一套审计设施记学生自己的动作，
    actor 就是学生本人；不对外公开（其他志愿者不该看到谁退了）。
    """
    from .audit import log as audit_log

    shift = db.get(Shift, enr.shift_id)
    position = db.get(Position, enr.position_id) if enr.position_id else None
    where = where_text(shift, position)
    audit_log(db, actor=user, action=action, target_type="enrollment",
              target_id=enr.id, target_label=user.name,
              activity_id=enr.activity_id,
              summary=f"{user.name}（{user.student_id}）{ROSTER_ACTIONS[action]}"
                      f"「{where}」" + (f"：{detail}" if detail else ""))


ROSTER_ACTIONS = {
    "enroll": "报名", "waitlist": "加入候补", "cancel": "退选",
    "quit_queue": "退出候补", "abandon": "放弃候补转正",
    "expire": "候补转正超时未确认",
    "promote": "候补转正",
    "excuse": "请假", "unexcuse": "销假",
}


# ======================= 候补队列 =======================

def waitlist_rows(db: OrmSession, shift_id: str) -> list[Enrollment]:
    """候补队列：waitlisted + pending_confirm，按排队时间先后。"""
    return (db.query(Enrollment)
            .filter(Enrollment.shift_id == shift_id,
                    Enrollment.status.in_(("waitlisted", "pending_confirm")))
            .order_by(Enrollment.joined_at).all())


def position_waitlist_count(db: OrmSession, shift_id: str,
                            position_id: str) -> int:
    """岗位候补队列的人数：waitlist_rows 按岗位筛出来的条数，只数不取行。"""
    return db.query(Enrollment).filter(
        Enrollment.shift_id == shift_id,
        Enrollment.position_id == position_id,
        Enrollment.status.in_(("waitlisted", "pending_confirm"))).count()


def waitlist_position(db: OrmSession, enr: Enrollment) -> int:
    """排在第几位。

    pick 模式的队列是按岗位分的，只能和同岗位的人比——按整个场次排名的话，
    排在「引导岗」第一位的人会因为「检录岗」前面有两个人而被告知「第 3 位」，
    白白以为自己没希望。
    """
    rows = waitlist_rows(db, enr.shift_id)
    if enr.position_id:
        rows = [r for r in rows if r.position_id == enr.position_id]
    for i, row in enumerate(rows):
        if row.id == enr.id:
            return i + 1
    return 0


def promote_head(db: OrmSession, shift: Shift,
                 position: Position | None = None) -> Enrollment | None:
    """有名额释放时，把候补队首转为「待确认」，开确认窗（2 小时，夜间不计时）并通知。

    pick 模式下队列是按岗位分的，只提升该岗位的队首。
    暂停时不自动提升（见 promotion_blocked）；场次开场后也不再自动提升，
    开场后再进来的人赶不上，要不要补人由管理者手动转。
    """
    if promotion_blocked(shift, position) or now() >= shift.start_time:
        return None
    if not has_room(db, shift, position):
        return None
    rows = waitlist_rows(db, shift.id)
    if position is not None:
        rows = [r for r in rows if r.position_id == position.id]
    head = next((r for r in rows if r.status == "waitlisted"), None)
    if head is None:
        return None
    return start_confirm(db, head, shift)


def confirm_deadline_from(start: datetime) -> datetime:
    """从 start 起只累计白天（PROMOTE_QUIET_END 点到 PROMOTE_QUIET_START 点）的时间，
    累计满 PROMOTE_CONFIRM_HOURS 小时的那一刻就是截止。纯函数，不看场次。

    例（2 小时，夜间 23:00–8:00）：14:00 → 16:00；22:30 → 次日 9:30；
    1:00 → 10:00；7:00 → 10:00；恰好 23:00 → 次日 10:00；21:00 → 23:00
    （刚好在夜间开始那一刻用满，不再拖到第二天）。
    """
    remaining = timedelta(hours=rules.PROMOTE_CONFIRM_HOURS)
    t = start
    while True:
        if t.hour >= rules.PROMOTE_QUIET_START:        # 深夜：跳到次日早上
            t = (t + timedelta(days=1)).replace(
                hour=rules.PROMOTE_QUIET_END, minute=0, second=0, microsecond=0)
        elif t.hour < rules.PROMOTE_QUIET_END:         # 凌晨：跳到当天早上
            t = t.replace(hour=rules.PROMOTE_QUIET_END, minute=0, second=0,
                          microsecond=0)
        day_end = t.replace(hour=rules.PROMOTE_QUIET_START, minute=0, second=0,
                            microsecond=0)
        if t + remaining <= day_end:
            return t + remaining
        remaining -= day_end - t
        t = day_end


def promote_confirm_deadline(start: datetime, shift: Shift) -> datetime:
    """转正确认窗的截止时间：夜间不计时（confirm_deadline_from），且不晚于
    场次开始。

    转正只发生在开场前（开场后候补自动结束，见 close_waitlists_at_start）。
    手动转正可能贴着开场（比如开场前 1 小时、或前一晚 23 点后转正），过了
    开场还在等确认没有意义。窗口因此可能短于 2 小时，这是负责人选择贴近
    开场转正的代价，通知里写的是封顶后的时间。
    """
    deadline = confirm_deadline_from(start)
    first = shift.start_time
    return deadline if first is None else min(deadline, first)


def start_confirm(db: OrmSession, enr: Enrollment, shift: Shift) -> Enrollment:
    """把一条候补转为「待确认」，开确认窗并通知本人。

    名额从这一刻起就占住了：本人在窗口内确认才成为正式报名，超时按放弃处理、
    名额顺延下一位。自动递补与管理者手动转正走的是同一条路。
    """
    t = now()
    enr.status = "pending_confirm"
    enr.promoted_at = t
    enr.confirm_deadline = promote_confirm_deadline(t, shift)
    user = db.get(User, enr.user_id)
    activity = db.get(Activity, enr.activity_id)
    # 带上 activity_id：这条通知看完就要去活动页确认，消息卡片据此可点击跳转
    msgcenter.send_user(db, user, "waitlist_promoted",
                    data={"activity_id": activity.id},
                    activity=activity.title, shift=shift.volunteer_label(),
                    deadline=f"{enr.confirm_deadline:%Y-%m-%d %H:%M}")
    return enr


def _settle_position(db: OrmSession, enr: Enrollment, user: User,
                     shift: Shift) -> None:
    """转正后落实岗位并发「候补转正成功」：assign 模式候补时没选岗位，这里挑一个。

    以前这里发的是「岗位分配通知」，那是一个场次下多个岗位、候补不选岗位
    时的说法；岗位自带时段之后候补时岗位已定，再叫「分配」就让人以为是
    负责人排的（2026-12-18 负责人定改为「候补转正成功」）。

    暂停、锁定的岗位不挑：那里的名单此刻不该有变动。
    """
    if not enr.position_id and shift.positions:
        ok = [p for p in shift.positions
              if not unmet_requirements(user, p)
              and not p.enroll_paused and not p.list_locked]
        if ok:
            best = max(ok, key=lambda p: p.quota - position_occupied_count(db, p.id))
            enr.position_id = best.id
            enr.assigned_at = now()
            enr.assign_forced = False
    sync_attached(db, enr)
    position = db.get(Position, enr.position_id) if enr.position_id else None
    activity = db.get(Activity, enr.activity_id)
    # 连带报上的培训/彩排逐行列出，写法同报名成功
    extra = "".join(
        f"\n{s.kind_label()}：{s.span_text()}"
        f"（{s.location or activity.location or '地点待定'}）"
        for s in bindable(attached_shifts(db, shift.id, enr.position_id)))
    msgcenter.send_user(db, user, "waitlist_confirmed", activity=activity.title,
                        shift=shift.volunteer_label(), time=shift.span_text(),
                        detail=signup_place(shift, position) + extra)


def signup_place(g: Shift, position: Position | None) -> str:
    """报名成功、候补转正成功通知里的岗位一行。普通岗位一岗一场，前面
    「· 场次名」已经是岗位名，这里只写地点；统一分配的批次（岗位还没分）
    说什么时候公布。"""
    if position is None or position.is_placeholder:
        return "具体岗位将于报名截止后公布"
    if position.name == g.volunteer_label():
        return f"地点：{position.place()}"
    return f"岗位：{position.name}（{position.place()}）"


def confirm_promotion(db: OrmSession, enr: Enrollment, user: User) -> Enrollment:
    """确认候补转正：成为正式报名。

    有岗位的场次自动挑剩余名额最多的岗位——岗位之间互斥且无独立时间，
    不需要再做时段过滤。
    """
    shift = db.get(Shift, enr.shift_id)
    enr.status = "enrolled"
    enr.confirm_deadline = None
    _settle_position(db, enr, user, shift)
    return enr


def expire_stale_promotions(db: OrmSession, user_id: str | None = None) -> int:
    """扫掉超时未确认的转正：记放弃 → 计数 → 顺延下一位。

    由 main.py 的后台协程每分钟调用，收口全站超时的确认窗；学生打开「我的
    报名」时也会顺手触发一次，让页面上看到的状态和实际一致。

    **只读页面进来的那条路带 user_id**：确认窗超时是**本人**的报名在超时，
    打开自己的页面顶多替自己收口一次就够了。不带 user_id 的话，一次 GET 会
    去扫全站所有待确认、逐个场次抢咨询锁——抢报高峰时，别人的锁正被报名/
    退选拿着，这条只读请求要么白等 3 秒，要么直接撞上「当前操作人数较多」
    503，学生什么都没做就看到报错。分角色收窄后，锁只落在自己待确认的
    那几场，页面不再替全站背这个锅。
    """
    from .locks import shift_lock

    q = (db.query(Enrollment)
         .filter(Enrollment.status == "pending_confirm",
                 Enrollment.confirm_deadline < now()))
    if user_id is not None:
        q = q.filter(Enrollment.user_id == user_id)
    expired = q.all()
    if not expired:
        return 0
    by_shift: dict[str, list[str]] = defaultdict(list)
    for enr in expired:
        by_shift[enr.shift_id].append(enr.id)
    db.commit()      # 读完先还连接，别占着连接排锁（理由同报名）

    # 一个场次一个事务：放弃与顺延一起提交。场次锁随事务结束而放，要是
    # 「先提交放弃、再另拿一次锁递补」，中间那一瞬，别人能看到空出来的位子
    # 抢在队首前面报上；合成一个事务就没有这个窗口
    n = 0
    for sid, ids in by_shift.items():
        with shift_lock(db, sid):
            left: list[Enrollment] = []
            for enr_id in ids:
                fresh = db.get(Enrollment, enr_id)
                db.refresh(fresh)
                if (fresh.status != "pending_confirm"
                        or fresh.confirm_deadline >= now()):
                    continue      # 用户在这一瞬间点了确认
                fresh.status = "cancelled"
                fresh.cancel_type = "expired"
                fresh.cancelled_at = now()
                # 超时没有操作人：留痕挂在本人名下，记的是他的报名变动
                record_change(db, db.get(User, fresh.user_id), fresh, "expire")
                left.append(fresh)
            if left:
                db.flush()        # 递补要按落库后的人数算（会话不自动 flush）
                shift = db.get(Shift, sid)
                reload_shift(db, shift)     # 锁里要判「锁没锁、停没停」，先重读
                promote_all(db, shift)
            db.commit()
            n += len(left)
    return n


def close_waitlists_at_start(db: OrmSession) -> int:
    """场次开始时还在候补的人，候补自动结束并通知「未能递补」。

    开场后不再转正候补（自动、手动都不转），要补人由管理者补招：开场后才
    接到通知的人多半赶不上。结束的候补记 cancel_type=unfilled，不算本人
    退出，不进退选画像、不扣分。每个场次在自己的场次锁里重读再改，只认
    waitlisted，重跑不会重复通知。
    """
    from .audit import log as audit_log
    from .locks import shift_lock

    t = now()
    shift_ids = [sid for (sid,) in (
        db.query(Enrollment.shift_id)
        .join(Shift, Enrollment.shift_id == Shift.id)
        .filter(Enrollment.status == "waitlisted", Shift.start_time <= t)
        .distinct())]
    db.commit()          # 还连接再排锁，理由同报名
    n = 0
    for sid in shift_ids:
        with shift_lock(db, sid):
            g = db.get(Shift, sid)
            enrs = (db.query(Enrollment)
                    .filter(Enrollment.shift_id == sid,
                            Enrollment.status == "waitlisted").all())
            if not enrs:
                db.rollback()
                continue
            act = db.get(Activity, g.activity_id)
            names = []
            for e in enrs:
                e.status, e.cancel_type, e.cancelled_at = "cancelled", "unfilled", t
                u = db.get(User, e.user_id)
                names.append(u.name)
                msgcenter.send_user(db, u, "waitlist_closed",
                                    data={"activity_id": act.id},
                                    activity=act.title, shift=g.volunteer_label())
            audit_log(db, actor=None, action="update", target_type="enrollment",
                      target_id=g.id, target_label=g.name, activity_id=act.id,
                      summary=f"场次「{g.name}」已开始，候补自动结束（未能递补）："
                              + "、".join(names))
            db.commit()
            n += len(enrs)
    return n


def promote_all(db: OrmSession, shift: Shift) -> int:
    """把该场次所有空出名额的队列各提升一位。

    pick 模式下队列按岗位分，得逐个岗位看；assign 模式只有一条队。
    暂停的场次或岗位不动（见 promotion_blocked）。
    """
    if shift.needs_assign():
        # 队列排在占位岗位上，名额按整场数（见 has_room）
        return 1 if promote_head(db, shift, shift.placeholder()) else 0
    n = 0
    for position in shift.positions:
        if promote_head(db, shift, position):
            n += 1
    return n


def fill_vacancies(db: OrmSession, shift: Shift) -> int:
    """把空着的名额一次填满。

    退选一次只空一个位，promote_all 提一位就够；扩容一次可能空出好几个，
    得一直提到没名额或没人排队。待确认也占名额，所以循环必然收敛。
    """
    total = 0
    while True:
        n = promote_all(db, shift)
        if not n:
            return total
        total += n
