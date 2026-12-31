"""教师/青协端：签到任务、导出中心、时长核准。"""
from __future__ import annotations

import json
import math
import urllib.request
from datetime import datetime, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session as OrmSession, selectinload

from ..account_merge import resolve_student_id
from ..audit import log as audit_log
from ..codes import insert_with_unique_code
from .. import config, downloads, hours as hours_flow, liaison, rules
from ..stage import ensure_hours_editable, ensure_not_finished
from ..database import db_session
from ..deps import require_manager, require_manager_download
from ..exporter import (build_activity_workbook, build_answers_workbook,
                        build_application_workbook, build_hours_workbook)
from ..enroll_logic import (Occupancy, closed_reason, enroll_deadline,
                            service_posts, service_posts_text, shift_locked)
from ..perm import ensure_activity_manager
from ..qrcodes import trusted_root
from ..integrations import msgcenter
from ..locks import current_checkin_code
from ..notify import notify, notify_checkin
from ..models import (ADJUST_KINDS, Activity, ActivitySubscription, CheckinGeo, CheckinRecord, CheckinTask,
                      Department, Enrollment, HoursAppeal, HoursRecord,
                      HoursRequest, HoursSegment, Shift, ShiftPeriod,
                      Position, User,
                      ViolationRecord, day_of, iso, new_checkin_token, now,
                      day_text, parse_local_dt, part_is_pay, segment_out,
                      join_names, span_text, uid)
from ..serializers import (applies_text, iso_of, recruit_scope_phrase,
                           reg_started)
from .checkin import (MOVED, active_period, checkout_open, find_record,
                      group_head, group_tasks, tasks_of_user)
from .geo import tiles_configured

router = APIRouter(prefix="/api/staff", tags=["staff-ops"])


def _act(db: OrmSession, activity_id: str, *,
         for_update: bool = False) -> Activity:
    act = ((db.query(Activity).filter(Activity.id == activity_id)
            .populate_existing().with_for_update().one_or_none())
           if for_update else db.get(Activity, activity_id))
    if act is None:
        raise HTTPException(404, "活动不存在")
    return act


# ======================= 签到任务 =======================

class TaskBody(BaseModel):
    """整场统一码（旧接口）：一个场次的一个时段一张，这一段的所有人扫同一张。

    页面上已经不用它：生成签到码统一走 POST /activities/{id}/checkin-tasks，
    一张码可以同时管岗位、统一分配的批次和培训/彩排。这里留着给旧调用方。
    """
    # 哪一段的码：多时段场次必填；只有一个时段的场次可以不给
    period_id: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None


class GroupTaskBody(BaseModel):
    """一张签到码管哪些「签到对象」，可以混着选：

    - position_ids：即选岗位，这个岗位上的人扫；
    - shift_ids：整组的人都扫——「报名后统一分配」的一批（还没分到岗位的人
      也算），以及培训/彩排。
    """
    position_ids: list[str] = []
    shift_ids: list[str] = []
    # 所选对象里有多时段的时，这一天开始的那一段才是这张码管的那一段
    date: str | None = None             # YYYY-MM-DD
    valid_from: str | None = None
    valid_to: str | None = None


def _live_tasks_query(db: OrmSession):
    """开着的码：开关是开的，不管过没过可签截止。

    一个签到对象同一时间只能有一张开着的码；要重新生成，先把旧码关掉
    （2026-12-19 马霄宇定）。过了截止没关的码也算开着：否则同一个对象会同时
    开着两张码，管理者分不清现在用的是哪张。生成时的冲突检查和「生成签到码」
    下拉里哪些对象灰掉，都按这一个口径算，两边才对得上。
    """
    return db.query(CheckinTask).filter(CheckinTask.active.is_(True))


def _clashes(t: CheckinTask, position_id: str | None) -> bool:
    """同一段里开着的码 t 跟管 position_id（None 是整组）的新码撞不撞。

    **统一码算「这一段的所有岗位」**：统一码开着的时候，再给某个岗位开一张，
    学生扫的是哪张、记录落到哪张任务下都说不清（看板还会各算各的）。反过来也
    一样——某个岗位开着码时再开统一的，同样会让两拨人扫到不同的任务。
    """
    return t.position_id is None or position_id is None \
        or t.position_id == position_id


def live_task_conflict(db: OrmSession, shift_id: str, period_id: str,
                       position_id: str | None,
                       *, exclude_id: str | None = None) -> CheckinTask | None:
    """这一段的码里有没有已经开着的跟它冲突（「开着」见 _live_tasks_query，
    撞不撞见 _clashes）。不同的时段互不冲突：上午一张、下午一张才是常态。

    自己跟自己不算冲突（改时段、重新开启时要把自己排除掉）。
    """
    q = _live_tasks_query(db).filter(CheckinTask.shift_id == shift_id,
                                     CheckinTask.period_id == period_id)
    if exclude_id:
        q = q.filter(CheckinTask.id != exclude_id)
    for t in q.all():
        if _clashes(t, position_id):
            return t
    return None


def _hm(t: datetime | None) -> str:
    """可签时段的一端；留空表示这一端不限。"""
    return f"{t:%Y-%m-%d %H:%M}" if t else "不限"


def _conflict_message(db: OrmSession, t: CheckinTask, g: Shift) -> str:
    # 普通岗位一岗一场，岗位名就是场次名，括号里不再写一遍
    label = _row_label(db, t)
    return (f"「{g.name}」这一段已经有开启的签到码"
            f"{'' if label == g.name else f'（{label}）'}，请先把它关掉再开新的")


def _row_label(db: OrmSession, t: CheckinTask) -> str:
    """码里一行管的是谁：挂岗位的写岗位名，整组的写那一组（统一分配的一批、
    培训/彩排）的名字。"""
    if t.position_id:
        return db.get(Position, t.position_id).name
    return db.get(Shift, t.shift_id).name


def _code_label(db: OrmSession, rows: list[CheckinTask]) -> str:
    """留痕里怎么称呼这一张码：组里各行管的对象连起来写。"""
    return "、".join(dict.fromkeys(_row_label(db, t) for t in rows))


@router.post("/shifts/{shift_id}/checkin-tasks")
def create_task(shift_id: str, body: TaskBody,
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """整场统一码：这一段的人都扫它，包括还没分到岗位的
    （「截止后统一分配」场次里待在占位岗位上的那些人）。"""
    g = db.get(Shift, shift_id)
    if g is None:
        raise HTTPException(404, "岗位不存在")
    ensure_activity_manager(db, user, g.activity_id)
    act = db.get(Activity, g.activity_id)
    ensure_not_finished(act)
    periods = g.sorted_periods()
    if body.period_id:
        period = g.period_of(body.period_id)
        if period is None:
            raise HTTPException(400, "所选时段不属于该场次")
    elif len(periods) == 1:
        period = periods[0]
    else:
        raise HTTPException(400, "这场有多个时段，请指定是哪个时段的签到码")
    try:
        valid_from = parse_local_dt(body.valid_from) if body.valid_from else None
        valid_to = parse_local_dt(body.valid_to) if body.valid_to else None
    except ValueError:
        raise HTTPException(400, "时间格式不正确") from None
    live = live_task_conflict(db, g.id, period.id, None)
    if live is not None:
        raise HTTPException(409, _conflict_message(db, live, g))
    pad = timedelta(minutes=rules.CHECKIN_WINDOW_PAD_MINUTES)
    task = insert_with_unique_code(
        db, CheckinTask.token, new_checkin_token,
        lambda code: CheckinTask(
            id=uid("tsk"), activity_id=act.id, shift_id=g.id,
            period_id=period.id, mode="shift", token=code,
            valid_from=valid_from or period.start_time - pad,
            valid_to=valid_to or period.end_time + pad,
            created_by=user.id))
    audit_log(db, actor=user, action="checkin_task", target_type="checkin",
              target_id=task.id,
              target_label=f"{act.title}·{g.name}·{period.text()}·统一签到",
              activity_id=act.id,
              summary=f"生成签到码：{task.token}（统一模式，"
                      f"有效 {task.valid_from:%H:%M}~{task.valid_to:%H:%M}）")
    db.commit()
    return {"id": task.id, "token": task.token,
            "tasks": [{"id": task.id, "token": task.token}]}


def _group_period(name: str, g: Shift, day: datetime | None,
                  valid_from: datetime | None,
                  valid_to: datetime | None) -> ShiftPeriod:
    """这个签到对象（岗位，或整组）的码管它那一组时段里的哪一段。

    岗位的时间就是它场次的时间：场次只有一段就是那一段；多段的场次按管理者
    选的日期取那一天开始的那一段，没选日期就按手填的可签时间窗去套（填了
    9:00~12:00 就是上午那一段）。定不下来时报错说清是哪个岗位——随手猜一段，
    现场扫的是哪天的码就没人说得清了。
    """
    periods = g.sorted_periods()
    where = f"「{name}」"
    if not periods:
        raise HTTPException(400, where + "还没有服务时段")
    if len(periods) == 1:
        return periods[0]
    cands = periods
    if day is not None:
        cands = [p for p in cands if day_of(p.start_time) == day]
        if not cands:
            raise HTTPException(400, f"{where}在 {day:%Y-%m-%d} 没有服务时段")
    if len(cands) > 1 and valid_from and valid_to:
        cands = [p for p in cands
                 if p.start_time < valid_to and p.end_time > valid_from]
    if len(cands) != 1:
        raise HTTPException(
            400, f"{where}当天有多个时段，请分别为每一段建码" if day
            else f"{where}有多个时段，请选择签到日期")
    return cands[0]


# 一行一格：(岗位或 None, 所属那一组, 那一段)
TargetRow = tuple


def _target_rows(db: OrmSession, act: Activity, position_ids: list[str],
                 shift_ids: list[str], day: datetime | None,
                 valid_from: datetime | None,
                 valid_to: datetime | None) -> list[TargetRow]:
    """页面选的签到对象 → 一行一格（岗位或 None, 所属那一组, 那一段）。

    岗位为 None 是整组签（统一分配的一批、培训/彩排）。生成签到码和调整签到
    对象共用这一份校验：哪些能选、整批和其中岗位不能同时选，两处必须一样。
    """
    # 去重：同一个岗位勾两次会在组里开出两行同岗位的，冲突检查只比库里已有的
    wanted = list(dict.fromkeys([p for p in position_ids if p]))
    whole = list(dict.fromkeys([x for x in shift_ids if x]))
    rows: list[TargetRow] = []
    whole_ids = set()
    for sid in whole:
        g = db.get(Shift, sid)
        if g is None or g.activity_id != act.id:
            raise HTTPException(400, "签到对象不属于本活动")
        whole_ids.add(g.id)
        rows.append((None, g, _group_period(g.name, g, day, valid_from, valid_to)))
    for pid in wanted:
        st = db.get(Position, pid)
        g = db.get(Shift, st.shift_id) if st is not None else None
        if st is None or g is None or g.activity_id != act.id \
                or g.kind != "service":
            raise HTTPException(400, "签到岗位只认本活动的服务岗位")
        if st.is_placeholder:
            # 占位岗位不是一个岗位，是「这一批还没分岗」：选整批
            raise HTTPException(
                400, f"「{st.name}」不是具体岗位，请选它所在的那一批")
        if g.id in whole_ids:
            # 整批已经在码里了，再挂其中一个岗位就是同一批人两行，冲突检查也拦不住
            raise HTTPException(400, f"「{st.name}」已包含在「{g.name}」里，不用再单选")
        rows.append((st, g, _group_period(st.name, g, day, valid_from, valid_to)))
    return rows


def _new_row(db: OrmSession, act: Activity, user: User, group: str,
             row: TargetRow, valid_from: datetime, valid_to: datetime,
             active: bool = True) -> CheckinTask:
    st, g, period = row
    return insert_with_unique_code(
        db, CheckinTask.token, new_checkin_token,
        lambda code: CheckinTask(
            id=uid("tsk"), activity_id=act.id, shift_id=g.id,
            period_id=period.id, position_id=st.id if st else None,
            mode="position" if st else "shift", token=code, code_group=group,
            valid_from=valid_from, valid_to=valid_to, active=active,
            created_by=user.id))


def _rows_text(rows: list[TargetRow]) -> str:
    return "、".join(f"{st.name if st else g.name}（{period.text()}）"
                     for st, g, period in rows)


@router.post("/activities/{activity_id}/checkin-tasks")
def create_group_task(activity_id: str, body: GroupTaskBody,
                      db: OrmSession = Depends(db_session),
                      user: User = Depends(require_manager)):
    """生成签到码：一张码管几个签到对象——即选岗位、统一分配的批次、培训/彩排。

    岗位自带时段（一岗一场），所以多选往往就是跨场次。建出来的仍是一行
    一格（场次, 时段, 岗位），共用一个 code_group：对外一张码，扫码的人按
    他的报名落到自己那一格（见 checkin.task_of_user）。整组的那几行岗位留空，
    这一组报上名的人都对得上，统一分配里还没分到岗位的人也在内。

    **可签时段整张码一个**（2026-12-31 马霄宇定）：没填时取所选各项里最早
    开始往前、最晚结束往后各放宽 CHECKIN_WINDOW_PAD_MINUTES。不分项各算各的：
    要单独调某一项，就把它从这张码里取消、给它另开一张。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    ensure_not_finished(act)
    if not [p for p in body.position_ids if p] and not [x for x in body.shift_ids if x]:
        raise HTTPException(400, "请选择这张码的签到对象")
    try:
        valid_from = parse_local_dt(body.valid_from) if body.valid_from else None
        valid_to = parse_local_dt(body.valid_to) if body.valid_to else None
        day = day_of(parse_local_dt(body.date)) if body.date else None
    except ValueError:
        raise HTTPException(400, "时间格式不正确") from None
    if valid_from and valid_to and valid_to <= valid_from:
        raise HTTPException(400, "结束时间要晚于开始时间")

    rows = _target_rows(db, act, body.position_ids, body.shift_ids, day,
                        valid_from, valid_to)

    # 先把冲突查完再建：一处撞上就整张码不建，别开出半张
    for st, g, period in rows:
        live = live_task_conflict(db, g.id, period.id, st.id if st else None)
        if live is not None:
            raise HTTPException(409, _conflict_message(db, live, g))

    pad = timedelta(minutes=rules.CHECKIN_WINDOW_PAD_MINUTES)
    valid_from = valid_from or min(p.start_time for _, _, p in rows) - pad
    valid_to = valid_to or max(p.end_time for _, _, p in rows) + pad
    group = uid("cg")
    made = [_new_row(db, act, user, group, row, valid_from, valid_to)
            for row in rows]
    head = made[0]
    # 一张码一条留痕，写清它管哪些岗位：一组一行地记，事后翻起来认不出
    # 这几行本来是同一张码
    audit_log(db, actor=user, action="checkin_task", target_type="checkin",
              target_id=head.id, target_label=f"{act.title}·签到码",
              activity_id=act.id,
              summary=f"生成签到码：{head.token}（"
                      f"{len(rows)} 项共用一张：{_rows_text(rows)}）")
    db.commit()
    return {"id": head.id, "token": head.token, "code_group": group,
            # 组里每一行各是一格（场次, 时段, 岗位）
            "tasks": [{"id": t.id, "token": t.token, "shift_id": t.shift_id,
                       "period_id": t.period_id, "position_id": t.position_id,
                       "valid_from": iso(t.valid_from),
                       "valid_to": iso(t.valid_to)} for t in made]}


class MembersBody(BaseModel):
    """调整后这张码管的全部签到对象（不是增量），写法同 GroupTaskBody。

    confirm：取消的项里有人签了到还没签退时，第一次不改、只回人数，
    管理者确认后带 confirm=true 再提交一次。
    """
    position_ids: list[str] = []
    shift_ids: list[str] = []
    confirm: bool = False


def _open_records(db: OrmSession, t: CheckinTask, g: Shift) -> int:
    """这一行管的人里，签了到还没签退的有几个。

    一般场次一人一段只有一条记录，可能是之前那张码上签的，所以按「场次 +
    时段 + 岗位」数；时间灵活的场次一张码一轮，只数这张码上的。
    """
    q = db.query(func.count(CheckinRecord.id)).filter(
        CheckinRecord.shift_id == t.shift_id,
        CheckinRecord.checkout_at.is_(None))
    if g.flexible_time:
        q = q.filter(CheckinRecord.task_id == t.id)
    else:
        q = q.filter(CheckinRecord.period_id == t.period_id)
        if t.position_id:
            q = q.filter(CheckinRecord.position_id == t.position_id)
    return q.scalar() or 0


@router.put("/checkin-tasks/{task_id}/members")
def set_members(task_id: str, body: MembersBody,
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """调整签到对象：给一张已经生成的码加项、取消项，二维码不变。

    2026-12-31 马霄宇定：abc 一张码，想单独调 a，就从这张码里取消 a，再给 a
    另开一张。
    - 加的项：沿用这张码的可签时段、开关和定位锚点；码开着时同样遵守「一个
      岗位只能有一张开着的码」（live_task_conflict）。码关着时不查，重新开启
      时 toggle_task 会查。
    - 取消的项：行不删（记录还挂着，第一行还决定二维码），标 removed_at 并
      关掉，之后这张码上没有它；已有的签到签退记录不动。里面有人签了到还没
      签退时先回人数等确认，确认后照样取消——他们到这一项的新码上签退，
      find_record 会接上原来那一条。
    - 至少留一项。
    """
    task = db.get(CheckinTask, task_id)
    if task is None or task.removed_at is not None:
        raise HTTPException(404, "签到码不存在")
    ensure_activity_manager(db, user, task.activity_id)
    act = _act(db, task.activity_id)
    ensure_not_finished(act)
    if not [p for p in body.position_ids if p] and not [x for x in body.shift_ids if x]:
        raise HTTPException(400, "请至少保留一个签到对象")

    current = group_tasks(db, task)
    head = current[0]
    valid_from, valid_to = head.valid_from, head.valid_to
    key = lambda shift_id, position_id: (shift_id, position_id)  # noqa: E731
    have = {key(t.shift_id, t.position_id): t for t in current}
    # 已经在码里的项不再按时段重新推：多时段的岗位只认码里已有的那一段
    keep_pos = [p for p in body.position_ids if p]
    keep_whole = [x for x in body.shift_ids if x]
    wanted_keys = set()
    for pid in keep_pos:
        st = db.get(Position, pid)
        if st is not None:
            wanted_keys.add(key(st.shift_id, st.id))
    for sid in keep_whole:
        wanted_keys.add(key(sid, None))
    new_pos = [pid for pid in keep_pos
               if not any(k[1] == pid for k in have)]
    new_whole = [sid for sid in keep_whole if key(sid, None) not in have]
    for pid in new_pos:
        st = db.get(Position, pid)
        if st is not None and st.shift_id in keep_whole:
            sh = db.get(Shift, st.shift_id)
            raise HTTPException(400, f"「{st.name}」已包含在「{sh.name}」里，不用再单选")
    # 新加的项落在哪一段：按这张码的可签时段去套（多时段的岗位套不上就报错）
    try:
        adding = (_target_rows(db, act, new_pos, new_whole, None,
                               valid_from, valid_to)
                  if new_pos or new_whole else [])
    except HTTPException as e:
        if e.status_code == 400 and "多个时段" in str(e.detail):
            name = str(e.detail).split("」")[0] + "」"
            raise HTTPException(400, f"{name}有多个时段，与这张签到码的可签时段"
                                     "不一致，请为该项单独生成签到码") from None
        raise
    removing = [t for k, t in have.items() if k not in wanted_keys]
    if not adding and not removing:
        return {"ok": True}

    if head.active:
        for st, g, period in adding:
            live = live_task_conflict(db, g.id, period.id, st.id if st else None)
            if live is not None:
                raise HTTPException(409, _conflict_message(db, live, g))

    if removing and not body.confirm:
        pending = []
        for t in removing:
            n = _open_records(db, t, db.get(Shift, t.shift_id))
            if n:
                pending.append({"label": _row_label(db, t), "count": n})
        if pending:
            return {"ok": False, "need_confirm": True, "open": pending}

    t_now = now()
    for t in removing:
        t.removed_at = t_now
        t.active = False

    if not head.code_group:
        # 改版前独享一张码的行没有组号：要加项先给它编上
        head.code_group = uid("cg")
    group = head.code_group
    anchor = (db.query(CheckinGeo)
              .filter(CheckinGeo.task_id.in_([t.id for t in current])).first())
    removed = {(t.shift_id, t.position_id, t.period_id): t
               for t in group_tasks(db, head, with_removed=True)
               if t.removed_at is not None and t not in removing}
    added: list[CheckinTask] = []
    for st, g, period in adding:
        # 之前从这张码里取消过的同一格，接着用那一行：记录还挂在它下面
        row = removed.get((g.id, st.id if st else None, period.id))
        if row is not None:
            row.removed_at = None
            row.active = head.active
            row.valid_from, row.valid_to = valid_from, valid_to
        else:
            row = _new_row(db, act, user, group, (st, g, period),
                           valid_from, valid_to, active=head.active)
        added.append(row)
        geo = db.query(CheckinGeo).filter(CheckinGeo.task_id == row.id).first()
        if anchor is None:
            if geo is not None:
                db.delete(geo)
        else:
            if geo is None:
                geo = CheckinGeo(id=uid("geo"), task_id=row.id)
                db.add(geo)
            geo.lat, geo.lng = anchor.lat, anchor.lng
            geo.radius_m, geo.accuracy_m = anchor.radius_m, anchor.accuracy_m
            geo.set_by, geo.set_at = anchor.set_by, anchor.set_at

    parts = []
    if adding:
        parts.append(f"加上 {_rows_text(adding)}")
    if removing:
        parts.append(f"取消 {_code_label(db, removing)}")
    audit_log(db, actor=user, action="checkin_task", target_type="checkin",
              target_id=head.id, target_label=f"{act.title}·签到码",
              activity_id=act.id,
              summary=f"调整签到对象：{group_head(db, head).token}，"
                      + "；".join(parts))
    db.commit()
    return {"ok": True}


@router.get("/activities/{activity_id}/checkin-targets")
def checkin_targets(activity_id: str, db: OrmSession = Depends(db_session),
                    user: User = Depends(require_manager)):
    """「生成签到码」里哪些签到对象已经有开着的码，前端据此把它们排到最后、灰掉。

    签到对象的键和页面一致：即选岗位是 "p:岗位id"，统一分配的一批和培训/彩排
    整组签，是 "s:场次id"。一个对象按时段算：某一段已有开着的码、再给这一段
    生成就会撞（见 live_task_conflict），这一段就算开着。

    只列至少有一段开着的对象：
    - all_open：每一段都开着，整个对象没得选；
    - open_dates：哪几天开始的时段全都开着（YYYY-MM-DD），多时段的对象选
      「签到日期」时这几天没得选。同一天还有一段没开的，那一天照样能选。
    """
    ensure_activity_manager(db, user, activity_id)
    _act(db, activity_id)
    live: dict[tuple[str, str], list[CheckinTask]] = {}
    for t in _live_tasks_query(db).filter(CheckinTask.activity_id == activity_id):
        live.setdefault((t.shift_id, t.period_id), []).append(t)
    if not live:
        return {"targets": {}}
    out = {}
    shifts = (db.query(Shift).filter(Shift.activity_id == activity_id)
              .options(selectinload(Shift.periods), selectinload(Shift.positions))
              .all())
    for g in shifts:
        if g.kind != "service" or g.mode == "assign":
            targets = [(f"s:{g.id}", None)]
        else:
            targets = [(f"p:{p.id}", p.id) for p in g.positions if not p.is_placeholder]
        periods = g.sorted_periods()
        for key, pos_id in targets:
            opened = {p.id for p in periods
                      if any(_clashes(t, pos_id) for t in live.get((g.id, p.id), []))}
            if not opened:
                continue
            days: dict[str, bool] = {}
            for p in periods:
                d = f"{p.start_time:%Y-%m-%d}"
                days[d] = days.get(d, True) and p.id in opened
            out[key] = {"all_open": len(opened) == len(periods),
                        "open_dates": sorted(d for d, ok in days.items() if ok)}
    return {"targets": out}


@router.get("/activities/{activity_id}/checkin-tasks")
def list_tasks(activity_id: str, db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    """这个活动的签到码，一张码一行。

    多选岗位建出来的几行共用一个 code_group，对外是一张码，所以在这里合成
    一行：岗位名连起来、已签人数相加，开关/改时段/大屏/补签对任一行发起都
    作用于整组。组里每一行（场次, 时段, 岗位）另放在 members 里，前端要据它
    认出这张码管不管当前大屏那一场。

    expected 是应签人数，口径同签到大屏的「应到岗」（shift_board）：这一行
    管的正式报名人数，请了假又没签到的不算。
    """
    ensure_activity_manager(db, user, activity_id)
    _act(db, activity_id)
    tasks = (db.query(CheckinTask)
             .filter(CheckinTask.activity_id == activity_id)
             .order_by(CheckinTask.created_at.desc()).all())
    ids = [t.id for t in tasks] or [""]
    # 锚点、已签人数各一次查完按 task_id 归位，别在循环里一行一次查询
    geos = {x.task_id: x for x in db.query(CheckinGeo)
            .filter(CheckinGeo.task_id.in_(ids)).all()}
    counts = dict(db.query(CheckinRecord.task_id, func.count(CheckinRecord.id))
                  .filter(CheckinRecord.task_id.in_(ids))
                  .group_by(CheckinRecord.task_id).all())
    expected = _expected_by_task(db, tasks)

    # 同一张码的几行归到一起，顺序还是按码的新旧（组里第一行代表这张码）
    codes: list[list[CheckinTask]] = []
    by_group: dict[str, list[CheckinTask]] = {}
    for t in tasks:
        if not t.code_group:
            codes.append([t])
            continue
        rows = by_group.get(t.code_group)
        if rows is None:
            rows = by_group[t.code_group] = []
            codes.append(rows)
        rows.append(t)

    out = []
    for rows in codes:
        rows.sort(key=lambda t: (t.created_at, t.id))
        # 二维码按组里第一行出，哪怕它已被取消（见 checkin.group_head）；
        # 其余全按还在码里的那几行算
        token = rows[0].token
        rows = [t for t in rows if t.removed_at is None]
        if not rows:
            continue
        head = rows[0]
        g = db.get(Shift, head.shift_id)
        members = []
        for t in rows:
            shift = db.get(Shift, t.shift_id)
            period = shift.period_of(t.period_id)
            st = db.get(Position, t.position_id) if t.position_id else None
            members.append({
                "task_id": t.id,
                # shift_id 前端要用：一个活动多场次时，码表要按场次分辨，
                # 手动补签也只能打到当前这块大屏对应的那一场上
                "shift_id": t.shift_id, "shift_name": shift.name,
                # 这一行属于哪一段：多时段的场次一个时段一张码
                "period_id": t.period_id,
                "period_text": period.text() if period else "",
                "period_count": len(shift.periods),
                "position_name": st.name if st else "",
                # 和「生成签到码」下拉同一套键（p:岗位 / s:整组），「调整签到
                # 对象」据它勾上这张码现有的项
                "target_key": f"p:{st.id}" if st else f"s:{shift.id}",
                # 这一行管的签到对象：岗位名，或整组签的那一组的名字
                "label": st.name if st else shift.name,
                # 培训/彩排要在页面上标出来，一张码里可能混着服务岗位
                "kind": shift.kind, "kind_label": shift.kind_label(),
                "count": counts.get(t.id, 0),
                "expected": expected.get(t.id, 0),
                "valid_from": iso(t.valid_from), "valid_to": iso(t.valid_to),
                # 截止早于这一段结束、或这一段没完就关码，前端要先提醒：
                # 那之后没签退的人都按这一段结束兜底、进待核
                "shift_end": iso(period.end_time if period else shift.end_time),
            })
        x = geos.get(head.id)
        names = [m["position_name"] for m in members if m["position_name"]]
        out.append({
            "id": head.id, "token": token, "mode": head.mode,
            "code_group": head.code_group or "",
            "shift_id": head.shift_id,
            # 一张码可以跨场次，所以场次、时段都把组里几行的写全
            "shift_name": "、".join(dict.fromkeys(m["shift_name"] for m in members)),
            "period_id": head.period_id,
            "period_text": "、".join(dict.fromkeys(
                m["period_text"] for m in members if m["period_text"])),
            "period_count": max(m["period_count"] for m in members),
            # 提醒「截止早于场次结束」按组里最晚的那一段算：早于它就有人会被兜底
            "shift_end": max(m["shift_end"] for m in members),
            "shift_kind": g.kind, "shift_kind_label": g.kind_label(),
            "position_name": "、".join(names),
            # 这张码管的签到对象，页面上按它称呼这张码
            "target_name": "、".join(dict.fromkeys(m["label"] for m in members)),
            # 可签时段给整张码的范围：管理者没手动设时，组里各行按自己那一段
            # 外扩，范围是「最早能签」到「最晚能签」。window_varies 说明各行
            # 并不一致，前端要标出来，别让人以为所有岗位都从同一刻开始
            "valid_from": min(m["valid_from"] for m in members),
            "valid_to": max(m["valid_to"] for m in members),
            "window_varies": len({(m["valid_from"], m["valid_to"])
                                  for m in members}) > 1,
            "active": head.active,
            "count": sum(m["count"] for m in members),
            "expected": sum(m["expected"] for m in members),
            # 有锚点 = 这张码走定位签到，前端据此显示「方式」列
            "geo": ({"lat": x.lat, "lng": x.lng, "radius_m": x.radius_m,
                     "accuracy_m": x.accuracy_m} if x else None),
            "members": members,
        })
    return out


def _expected_by_task(db: OrmSession, tasks: list[CheckinTask]) -> dict[str, int]:
    """每张码（每一行）的应签人数，口径同 shift_board 的应到岗。

    报名和签到记录按场次各查一次再在内存里归位，别在循环里一行一次查询。
    请假的人只要在这一段签到过，仍算应签：人来了就该进分母。
    """
    shift_ids = list({t.shift_id for t in tasks}) or [""]
    enrolled = (db.query(Enrollment.shift_id, Enrollment.position_id,
                         Enrollment.user_id, Enrollment.excused)
                .filter(Enrollment.shift_id.in_(shift_ids),
                        Enrollment.status == "enrolled").all())
    came = {(r.shift_id, r.period_id, r.user_id) for r in
            db.query(CheckinRecord.shift_id, CheckinRecord.period_id,
                     CheckinRecord.user_id)
            .filter(CheckinRecord.shift_id.in_(shift_ids)).all()}
    out: dict[str, int] = {}
    for t in tasks:
        out[t.id] = sum(
            1 for e in enrolled
            if e.shift_id == t.shift_id
            and (t.position_id is None or e.position_id == t.position_id)
            and not (e.excused and (t.shift_id, t.period_id, e.user_id) not in came))
    return out


# ======================= 定位签到的坐标锚点 =======================

# 天地图的地名搜索。它的密钥分类型不能混用，这类接口要的是**服务端** tk，
# 而服务端 tk 绝不能进前端——所以由后端转一手，前端只跟我们说话。
GEO_SEARCH_URL = "https://api.tianditu.gov.cn/v2/search"
GEO_SEARCH_TIMEOUT = 8
# 搜索范围：以当前签到点为中心画一个方框（单位：度）。0.15° 约 16 公里，
# 盖得住一个校区和周边。不限定的话，「明德楼」能搜出桂林和深圳的来。
GEO_SEARCH_SPAN = 0.15


@router.get("/geo/search")
def geo_search(q: str, lat: float | None = None, lng: float | None = None,
               user: User = Depends(require_manager)):
    """按地名找坐标：管理端输「明德楼」，给一串候选点和它们的经纬度。

    给了中心点就在那附近搜（管理端多半已经选过校区或量过位置），没给就搜全国
    ——那样同名异地会很多，界面上要把地址一并列出来让人认。
    """
    kw = (q or "").strip()
    if len(kw) < 2:
        raise HTTPException(400, "请至少输入两个字")
    if not config.TIANDITU_TK_SERVER:
        # 没配服务端 tk：说清楚是没配，而不是「没搜到」，免得人反复换关键词
        return {"configured": False, "items": []}
    if lat is None or lng is None:
        bound = "-180,-90,180,90"
    else:
        bound = (f"{lng - GEO_SEARCH_SPAN},{lat - GEO_SEARCH_SPAN},"
                 f"{lng + GEO_SEARCH_SPAN},{lat + GEO_SEARCH_SPAN}")
    # queryType 必须是 1（普通搜索）：7 是「地名搜索」，但**它不认 mapBound**，
    # 实测会把桂林、深圳的同名楼一起返回
    post = {"keyWord": kw, "mapBound": bound, "level": 16, "queryType": 1,
            "start": 0, "count": 10}
    url = GEO_SEARCH_URL + "?" + urlencode({
        "postStr": json.dumps(post, ensure_ascii=False),
        "type": "query", "tk": config.TIANDITU_TK_SERVER})
    try:
        with urllib.request.urlopen(url, timeout=GEO_SEARCH_TIMEOUT) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        # 天地图挂了不该把人堵在这一步：手填坐标那条路照旧
        raise HTTPException(502, "地名搜索暂时不可用，请稍后再试或直接填坐标")
    items = []
    for p in (data.get("pois") or []):
        parts = (p.get("lonlat") or "").split(",")
        if len(parts) != 2:
            continue
        try:
            lo, la = float(parts[0]), float(parts[1])
        except ValueError:
            continue
        items.append({"name": p.get("name") or "", "address": p.get("address") or "",
                      "lat": la, "lng": lo})
    return {"configured": True, "items": items}


@router.get("/map-config")
def map_config(user: User = Depends(require_manager)):
    """管理端画地图要的参数。

    不给任何 tk：瓦片由本站转发（见 routers/geo.py），画图的令牌由 GeoMap 自己去
    /api/geo/tile-token 领。tiles 只说「配没配」，没配前端就只显示坐标。
    """
    return {"provider": "tianditu", "tiles": tiles_configured(),
            "campuses": config.CAMPUS_PRESETS}


class GeoBody(BaseModel):
    """签到点的坐标。前端三种给法：站在现场用 navigator.geolocation 取（gps）、
    在管理端的地图上点/拖（map）、点校区快捷按钮落到校区中心（campus）。
    **只有 gps 能说明「人到过现场」**，所以 source 要传上来，写进审计——
    另两种也允许（有时候没别的办法），但得留下「这个点不是现场量的」这个事实。"""
    lat: float
    lng: float
    accuracy: float = 0
    radius_m: int | None = None    # 不传按平台设置里的默认半径
    source: str = "gps"        # gps 现场量的 / map 图上点的 / campus 校区预设点


# 审计里怎么写这个坐标的来历：只有 gps 能说明「人到过现场」，其余三种要写明
GEO_SOURCE_TEXT = {
    "gps": "坐标来源：现场测量",
    "map": "坐标来源：在地图上点选（不是站在现场量的）",
    "campus": "坐标来源：校区预设点（多半不是具体岗位），落点未经现场核对",
    "search": "坐标来源：地名搜索，落点未经现场核对",
}


@router.put("/checkin-tasks/{task_id}/geo")
def set_geo(task_id: str, body: GeoBody,
            db: OrmSession = Depends(db_session),
            user: User = Depends(require_manager)):
    """把这张码改成定位签到（已有锚点则改半径/位置）。

    坐标就是「人在哪儿算到场」的唯一依据，所以最好由管理者**在现场**用手机量。
    图上点的、校区预设的也收，但审计里写明来源（见 GeoBody）：日后有人质疑
    签到判定，得查得出这个点是不是坐办公室定的。

    一张码管好几个岗位时，锚点落到组里每一行：对外是一张码，组里一半扫码
    一半定位的话，志愿者看到的「该怎么签」就各不相同了。
    """
    task = db.get(CheckinTask, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    ensure_activity_manager(db, user, task.activity_id)
    ensure_not_finished(_act(db, task.activity_id))

    if not (-90 <= body.lat <= 90 and -180 <= body.lng <= 180):
        raise HTTPException(400, "坐标不合法")
    if body.lat == 0 and body.lng == 0:
        # 浏览器取不到定位时会给 (0,0)（几内亚湾），照单全收就成了一个
        # 谁都不在范围内的签到点，现场还查不出原因
        raise HTTPException(400, "没有取到有效定位，请到现场重新量一次")
    radius = (rules.GEO_RADIUS_DEFAULT_M if body.radius_m is None
              else body.radius_m)
    if not (rules.GEO_RADIUS_MIN_M <= radius <= rules.GEO_RADIUS_MAX_M):
        raise HTTPException(
            400, f"签到范围请填 {rules.GEO_RADIUS_MIN_M}~"
                 f"{rules.GEO_RADIUS_MAX_M} 米")

    lat, lng = round(body.lat, 6), round(body.lng, 6)
    accuracy = round(body.accuracy, 1)
    rows = group_tasks(db, task)
    for t in rows:
        geo = (db.query(CheckinGeo).filter(CheckinGeo.task_id == t.id).first())
        if geo is None:
            geo = CheckinGeo(id=uid("geo"), task_id=t.id, set_by=user.id)
            db.add(geo)
        geo.lat, geo.lng = lat, lng
        geo.radius_m = radius
        geo.accuracy_m = accuracy
        geo.set_by, geo.set_at = user.id, now()

    label = _code_label(db, rows)
    audit_log(db, actor=user, action="checkin_geo", target_type="checkin",
              target_id=rows[0].id,
              target_label=f"{_act(db, task.activity_id).title}·{label}",
              activity_id=task.activity_id,
              summary=f"把「{label}」改成定位签到："
                      f"({lat:.5f}, {lng:.5f})，半径 {radius} 米"
                      + (f"，量点时误差 ±{accuracy:.0f} 米" if accuracy else "")
                      + "；" + GEO_SOURCE_TEXT.get(body.source, GEO_SOURCE_TEXT["gps"]))
    db.commit()
    return {"ok": True, "geo": {"lat": lat, "lng": lng,
                               "radius_m": radius,
                               "accuracy_m": accuracy}}


@router.delete("/checkin-tasks/{task_id}/geo")
def clear_geo(task_id: str, db: OrmSession = Depends(db_session),
              user: User = Depends(require_manager)):
    """撤销定位签到，改回扫码；一张码管好几个岗位时整组一起改回。"""
    task = db.get(CheckinTask, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    ensure_activity_manager(db, user, task.activity_id)
    ensure_not_finished(_act(db, task.activity_id))
    rows = group_tasks(db, task)
    geos = (db.query(CheckinGeo)
            .filter(CheckinGeo.task_id.in_([t.id for t in rows])).all())
    if geos:
        label = _code_label(db, rows)
        audit_log(db, actor=user, action="checkin_geo", target_type="checkin",
                  target_id=rows[0].id,
                  target_label=f"{_act(db, task.activity_id).title}·{label}",
                  activity_id=task.activity_id,
                  summary=f"取消定位签到，改回扫码：「{label}」")
        for geo in geos:
            db.delete(geo)
        db.commit()
    return {"ok": True}


@router.get("/checkin-tasks/{task_id}/code")
def checkin_code(task_id: str, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """取这张码此刻的动态签到码（没有就发一张），管理端每 30 秒来取一次。

    **换码不删旧码**：新码发出后旧码还有一段寿命，留给正在排队扫码的人。
    所以前端拿到 expires_in 后照着它定时刷新即可，不必自己算时间。

    一张码管好几个岗位时按组里第一行发：那块屏上只有一张码，组里每行各发
    一张的话，现场就得摆几块屏，扫到哪张全凭运气。
    """
    task = db.get(CheckinTask, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    ensure_activity_manager(db, user, task.activity_id)
    code, expires_in = current_checkin_code(
        group_head(db, task).id, config.CHECKIN_CODE_TTL_SECONDS,
        config.CHECKIN_CODE_REFRESH_SECONDS)
    # refresh 一并返回：前端照着它说明「多久换一张」，节奏只在 config 里写一份
    return {"code": code, "expires_in": expires_in,
            "ttl": config.CHECKIN_CODE_TTL_SECONDS,
            "refresh": config.CHECKIN_CODE_REFRESH_SECONDS}


@router.patch("/checkin-tasks/{task_id}")
def toggle_task(task_id: str, body: dict,
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """开启/关闭，改可签时段。

    开启时同样要查冲突：关掉一张、再打开另一张，很容易凑出两张同时开着的
    （同一个岗位的两张、或者一张整场的一张分岗位的），现场就说不清该扫哪张了。

    一张码管好几个岗位时整组一起改：对外只有一张码，开一半关一半的话，
    现场没人说得清这张码到底还能不能扫。手动设的可签时段也整组统一——
    管理者填的那一段就是这张码的那一段，各行各按自己时段算的是默认窗。
    """
    task = db.get(CheckinTask, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    ensure_activity_manager(db, user, task.activity_id)
    ensure_not_finished(_act(db, task.activity_id))
    rows = group_tasks(db, task)
    head = rows[0]
    label = _code_label(db, rows)

    if "valid_from" in body or "valid_to" in body:
        # 现场最常见的意外是场次提前或拖堂。关掉重建会让已经扫过的那张码
        # 作废（记录还挂在老任务下），所以时段要能直接改
        window = {"valid_from": head.valid_from, "valid_to": head.valid_to}
        for key in window:
            if key in body:
                raw = (body[key] or "").strip()
                # 起止都不许留空：截止同时是签退截止，过了它没签退的人按场次
                # 结束兜底——「不限」就永远判不出来。开始也一并要求，和生成时
                # 总会填上起止保持一致，不留一种「一端不限」的特例
                if not raw:
                    raise HTTPException(
                        400, "开放和停止签到的时间都要填" if key == "valid_from"
                        else "停止签到时间必填：过了它还没签退的人按场次结束时间记时长")
                try:
                    window[key] = parse_local_dt(raw)
                except ValueError:
                    raise HTTPException(400, "时间格式不正确") from None
        if window["valid_from"] and window["valid_to"] \
                and window["valid_to"] <= window["valid_from"]:
            raise HTTPException(400, "结束时间要晚于开始时间")
        for t in rows:
            t.valid_from, t.valid_to = window["valid_from"], window["valid_to"]
        audit_log(db, actor=user, action="checkin_task", target_type="checkin",
                  target_id=head.id,
                  target_label=f"{_act(db, task.activity_id).title}·{label}",
                  activity_id=task.activity_id,
                  summary=f"改可签时段：{_hm(head.valid_from)} ~ {_hm(head.valid_to)}")

    if "active" in body:
        want = bool(body["active"])
        if want:
            for t in rows:
                live = live_task_conflict(db, t.shift_id, t.period_id,
                                          t.position_id, exclude_id=t.id)
                if live is not None:
                    raise HTTPException(
                        409, _conflict_message(db, live, db.get(Shift, t.shift_id)))
        # 开/关一张码是现场的分水岭：开着才有人能签。改这一次也一样留痕，
        # 事后才说得清某一刻哪张码是开的
        if want != head.active:
            audit_log(db, actor=user, action="checkin_task", target_type="checkin",
                      target_id=head.id,
                      target_label=f"{_act(db, task.activity_id).title}·{label}",
                      activity_id=task.activity_id,
                      summary=f"{'开启' if want else '关闭'}签到码："
                              f"{group_head(db, head).token}")
        for t in rows:
            t.active = want
    db.commit()
    return {"ok": True, "active": head.active,
            "valid_from": iso(head.valid_from), "valid_to": iso(head.valid_to)}


class ReminderBody(BaseModel):
    """范围三选一：整场次 / 指定岗位组 / 指定岗位。"""
    position_ids: list[str] = []
    group_name: str = ""
    # 多时段的场次催的是哪一段；不给就取此刻正在进行的、或下一段
    period_id: str | None = None
    need_ack: bool = False   # 要求志愿者点「我已知悉」，管理端能看到谁没回


def _group_members(db: OrmSession, g: Shift, group_name: str) -> list[Position]:
    """本活动里这个岗位组的全部岗位，口径同 enroll_logic.group_positions。"""
    return (db.query(Position)
            .join(Shift, Position.shift_id == Shift.id)
            .filter(Shift.activity_id == g.activity_id,
                    Shift.kind == "service",
                    Position.is_placeholder.is_(False),
                    Position.group_name == group_name).all())


# 补发签到提醒一个人都发不出去时，接在范围后面说原因
NO_SIGNABLE = ("此刻没有可签到的志愿者（没有开启且在可签时段内的签到码，"
               "或都已签到）")


@router.post("/shifts/{shift_id}/checkin-reminder")
def send_reminder(shift_id: str, body: ReminderBody | None = None,
                  db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    """手动补发签到提醒。

    自动提醒在每一段开始前发一次，不看签到码；这个按钮用于临时催场——
    只发给此刻能签到（码开着、在可签时段里）还没签到的正式志愿者，
    已经到岗的不再打扰，签不上的人收到也没用（见 notify_checkin）。
    可只催某几个岗位或某个岗位组：现场往往是「东门那三个人没到」。岗位组按
    整个活动认（口径同 enroll_logic.group_positions），催到的仍只是这一段里
    没签到的人——别处的组员这会儿不在岗。
    勾选签收后，这一批会出现在活动的「待签收批次」里，能看到谁还没回。
    """
    g = db.get(Shift, shift_id)
    if g is None:
        raise HTTPException(404, "岗位不存在")
    ensure_activity_manager(db, user, g.activity_id)
    ensure_not_finished(_act(db, g.activity_id))

    body = body or ReminderBody()
    # 不限岗位时话里只写这一场的名字：普通岗位一岗一场，场次名就是岗位名
    ids, scope = None, f"「{g.name}」"
    if body.group_name.strip():
        ids = [p.id for p in _group_members(db, g, body.group_name.strip())]
        if not ids:
            raise HTTPException(400, f"本活动没有岗位组「{body.group_name}」")
        scope = f"岗位组「{body.group_name}」"
    elif body.position_ids:
        known = {p.id: p for p in g.positions}
        bad = [i for i in body.position_ids if i not in known]
        if bad:
            raise HTTPException(400, "所选岗位不属于该批次")
        ids = list(body.position_ids)
        scope = "岗位" + "、".join(f"「{known[i].name}」" for i in ids)

    period = (g.period_of(body.period_id) if body.period_id
              else active_period(g, now()))
    if period is None:
        raise HTTPException(400, "该场次没有服务时段")
    if len(g.periods) > 1:
        scope = join_names(scope, period.text())
    batch_id = uid("bat") if body.need_ack else None
    n = notify_checkin(db, g, period=period, position_ids=ids, signable_only=True,
                       need_ack=body.need_ack, batch_id=batch_id)
    if not n:
        raise HTTPException(400, f"{scope}{NO_SIGNABLE}")
    period.reminder_sent_at = now()
    audit_log(db, actor=user, action="update", target_type="notify",
              target_id=g.id, target_label=g.name, activity_id=g.activity_id,
              summary=f"补发签到提醒：{scope} {n} 人（未签到）"
                      + ("，要求签收" if body.need_ack else ""))
    db.commit()
    return {"ok": True, "count": n, "scope": scope, "batch_id": batch_id}


@router.post("/activities/{activity_id}/checkout-reminder")
def send_checkout_reminder(activity_id: str,
                           db: OrmSession = Depends(db_session),
                           user: User = Depends(require_manager)):
    """手动补发签退提醒：本活动开着、还没过截止的签到码上，签了到没签退的人。

    定时提醒在每段结束前发一次；现场拖堂、或者结束了还有人没签退时，管理者
    点一下再催一遍。「几点前」取他签到的那张码的截止，过了它就只能等兜底、
    标待核。只催按签到签退计时、时间确定的场次，口径同定时提醒
    （scheduled.send_checkout_reminders）：固定时长、不计时长的签不签退
    时长都一样，时间待定的场次没有「几点结束」可说。
    """
    from ..scheduled import remind_checkout

    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    ensure_not_finished(act)
    t = now()
    tasks = {x.id: x for x in db.query(CheckinTask)
             .filter(CheckinTask.activity_id == act.id,
                     CheckinTask.active.is_(True)).all()}
    recs = (db.query(CheckinRecord)
            .filter(CheckinRecord.activity_id == act.id,
                    CheckinRecord.task_id.in_(list(tasks) or [""]),
                    CheckinRecord.checkout_at.is_(None))
            .order_by(CheckinRecord.checkin_at).all())
    sent = 0
    for rec in recs:
        task, g = tasks[rec.task_id], db.get(Shift, rec.shift_id)
        if g is None or g.flexible_time or g.hours_mode != "checkin":
            continue
        pid = rec.period_id or task.period_id
        period = (g.period_of(pid) if pid
                  else g.periods[0] if len(g.periods) == 1 else None)
        if period is None or task.window(period)[1] <= t:
            continue
        sent += remind_checkout(db, act, g, period, rec, task, t)
    if not sent:
        raise HTTPException(400, "当前开启的签到码上暂无已签到、尚未签退的志愿者")
    audit_log(db, actor=user, action="update", target_type="notify",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"补发签退提醒：{sent} 人（已签到未签退）")
    db.commit()
    return {"ok": True, "count": sent}


@router.get("/checkin-tasks/{task_id}/board")
def board(task_id: str, db: OrmSession = Depends(db_session),
          user: User = Depends(require_manager)):
    """签到实时大屏。以已报名报名名单为主表（含未签到者），前端 5s 轮询。

    一张码管好几个岗位时，把组内各行的名单合在一起：现场盯的是这张码前面
    排的队，组里哪一行是哪个场次的，由每人那一行各自算到岗、签退。
    """
    task = db.get(CheckinTask, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    ensure_activity_manager(db, user, task.activity_id)
    act = db.get(Activity, task.activity_id)
    rows = group_tasks(db, task)
    head = rows[0]
    g = db.get(Shift, head.shift_id)

    items = []
    expected = checked = checked_out = 0
    # 分母是「分到这个岗位的人数」，不是名额——同 shift_board 里的说明
    cards: list[dict] = []
    for t in rows:
        shift = db.get(Shift, t.shift_id)
        q = (db.query(Enrollment, User)
             .join(User, Enrollment.user_id == User.id)
             .filter(Enrollment.shift_id == shift.id,
                     Enrollment.status == "enrolled"))
        # 分岗位的那一行只算它那个岗位的人：别的岗位扫的是别的码
        if t.position_id is not None:
            q = q.filter(Enrollment.position_id == t.position_id)
        roster = q.order_by(User.college, User.name).all()
        # 培训/彩排的报名不挂岗位：岗位一格写本人报的服务岗位
        posts = (service_posts(db, act.id, [u.id for _, u in roster])
                 if shift.is_attached() else {})
        # 这一段的码：大屏说的是这一段到了多少人，不把上午的记录算进下午
        recs = (db.query(CheckinRecord)
                .filter(CheckinRecord.shift_id == shift.id,
                        CheckinRecord.period_id == t.period_id)
                .order_by(CheckinRecord.checkin_at).all())
        rec_by_user, rounds = _board_records(shift, recs, t)
        by_position: dict[str, int] = {}
        expected_by_position: dict[str, int] = {}
        for enr, u in roster:
            st = db.get(Position, enr.position_id) if enr.position_id else None
            rec = rec_by_user.get(u.id)
            key = enr.position_id or "_shift"
            expected += 1
            expected_by_position[key] = expected_by_position.get(key, 0) + 1
            if rec:
                checked += 1
                if rec.checkout_at:
                    checked_out += 1
                by_position[key] = by_position.get(key, 0) + 1
            items.append({
                "record_id": rec.id if rec else "",
                "name": u.name, "student_id": u.student_id,
                "college": u.college or "",
                "position": (service_posts_text(posts.get(u.id, []))
                             if shift.is_attached()
                             else st.name if st else "待分配"),
                "is_leader": enr.is_leader,
                "checked_in": bool(rec),
                "method": rec.method if rec else "",
                "time": (rec.checkin_at.strftime("%H:%M:%S") if rec else ""),
                "checkout_at": (rec.checkout_at.strftime("%H:%M:%S")
                                if rec and rec.checkout_at else ""),
                "checkout_method": (rec.checkout_method or "") if rec else "",
                "checkin_count": rounds.get(u.id, 0),
            })
        # 这一行管哪些岗位的卡片：分岗位的只有它自己那个，整场统一的是全场
        wanted = ([db.get(Position, t.position_id)] if t.position_id
                  else sorted(shift.positions, key=lambda x: x.sort))
        cards += [{"id": s.id, "name": s.name, "quota": s.quota,
                   "checked": by_position.get(s.id, 0),
                   "expected": expected_by_position.get(s.id, 0)}
                  for s in wanted]
    return {
        "flexible_time": g.flexible_time,
        "task": {"id": head.id, "token": group_head(db, head).token, "mode": head.mode,
                 "active": head.active, "code_group": head.code_group or ""},
        "activity_title": act.title, "shift_name": g.name,
        "period_id": head.period_id,
        "period_text": (g.period_of(head.period_id).text()
                        if head.period_id else ""),
        "expected": expected, "checked": checked,
        "checked_out": checked_out,
        "positions": cards, "records": items[:500],
    }


def _board_records(g: Shift, recs: list[CheckinRecord],
                   task: CheckinTask | None
                   ) -> tuple[dict[str, CheckinRecord], dict[str, int]]:
    """大屏上每人显示哪条签到记录，以及各人一共签过几轮。

    recs 按签到时间排好。一般场次一人一条。时间灵活的场次一张码一轮：给了
    task（大屏对应的那张码、或这一场现在开着的码）就只看这张码上的那一轮——
    现场关心的是这一轮谁到了、谁还没签退；没有码开着时显示各人最近的一轮。
    """
    by_user: dict[str, CheckinRecord] = {}
    rounds: dict[str, int] = {}
    for r in recs:
        rounds[r.user_id] = rounds.get(r.user_id, 0) + 1
        if g.flexible_time and task is not None and r.task_id != task.id:
            continue
        by_user[r.user_id] = r
    return by_user, rounds


def _live_task(db: OrmSession, g: Shift, period) -> CheckinTask | None:
    """这一段现在开着的那张码（同一时间只开一张，见 live_task_conflict；
    分岗位的码可能有几张，取最新的，跟签到面板补签用的那张一致）。"""
    return (db.query(CheckinTask)
            .filter(CheckinTask.shift_id == g.id,
                    CheckinTask.period_id == period.id,
                    CheckinTask.active.is_(True))
            .order_by(CheckinTask.created_at.desc()).first())


# 到场名单的状态和排列顺序：现场点名先看还没来的，再看在岗的，签退的和请了假的放后面。
# 请了假但又来签到的人按签到状态算
BOARD_STATUS_ORDER = ("absent", "in", "out", "excused")


def _board_status(enr: Enrollment, rec: CheckinRecord | None) -> str:
    if rec:
        return "out" if rec.checkout_at else "in"
    return "excused" if enr.excused else "absent"


# 到场名单一次最多回这么多行（前端 5 秒轮询一次）；更多的人用筛选、搜索去找，
# 筛选在后端做，名单再长也找得到每一个人
BOARD_ROWS_MAX = 500


def _board_match(item: dict, text: str) -> bool:
    """到场名单的搜索：姓名、学号、手机号里包含输入的字（不分大小写）。"""
    t = text.strip().lower()
    if not t:
        return True
    return any(t in (item[k] or "").lower() for k in ("name", "student_id", "phone"))


@router.get("/shifts/{shift_id}/board")
def shift_board(shift_id: str, period_id: str = "",
                search: str = Query("", alias="q"),
                status: str = "", position: str = "",
                limit: int = Query(BOARD_ROWS_MAX, ge=1, le=BOARD_ROWS_MAX),
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """按场次聚合的签到实时大屏（不依赖激活的签到任务，
    任务关闭/不存在时仍可查看到场名单）。前端 5s 轮询。

    以已报名报名（Enrollment.status=enrolled）join User 为主表，
    每人配上这一段的签到记录：一般场次一人一段一条；时间灵活的场次一人可能
    签过好几轮，配哪一轮见 _board_records。
    给了 period_id 就只看这一段；不给时把各段合在一起看。

    到场名单的筛选在这里做：q 搜姓名、学号、手机号，status 按到场状态，
    position 按岗位一格写的名字；records 只回筛出来的前 limit 行，matched 是
    筛出来的总人数。上面的到岗统计、各状态人数、岗位选项都按整份名单算，
    不随筛选变。
    """
    g = db.get(Shift, shift_id)
    if g is None:
        raise HTTPException(404, "岗位不存在")
    ensure_activity_manager(db, user, g.activity_id)
    act = db.get(Activity, g.activity_id)
    period = g.period_of(period_id) if period_id else None

    roster = (db.query(Enrollment, User)
              .join(User, Enrollment.user_id == User.id)
              .filter(Enrollment.shift_id == g.id,
                      Enrollment.status == "enrolled")
              .order_by(User.college, User.name).all())
    q = db.query(CheckinRecord).filter(CheckinRecord.shift_id == g.id)
    if period is not None:
        q = q.filter(CheckinRecord.period_id == period.id)
    recs = q.order_by(CheckinRecord.checkin_at).all()
    show_period = period or active_period(g, now())
    task = (_live_task(db, g, show_period) if g.flexible_time else None)
    rec_by_user, rounds = _board_records(g, recs, task)
    # 先按状态排（顺序见 BOARD_STATUS_ORDER），同一状态里按签到时间先后；
    # 没签到的没有时间，保持学院、姓名的顺序（sorted 是稳定排序）
    rows = sorted(((enr, u, rec_by_user.get(u.id)) for enr, u in roster),
                  key=lambda x: (BOARD_STATUS_ORDER.index(_board_status(x[0], x[2])),
                                 x[2].checkin_at if x[2] else datetime.min))
    # 培训/彩排的报名不挂岗位：岗位一格写本人报的服务岗位
    posts = (service_posts(db, act.id, [u.id for _, u in roster])
             if g.is_attached() else {})

    items = []
    checked = checked_out = excused = 0
    # 两个都按**名单上分的岗位**归堆（不按签到记录里的岗位）：岗位卡片回答的是
    # 「分给我的这几个人来了没有」。用名额当分母会把人吓一跳——名额 5、只排了
    # 2 个人时写「0/5 到岗」，看着像缺 5 个，其实是名额没招满，那是另一回事
    by_position: dict[str, int] = {}          # 到岗
    expected_by_position: dict[str, int] = {}  # 应到岗
    for enr, u, rec in rows:
        key = enr.position_id or "_shift"
        if enr.excused and not rec:
            excused += 1
        else:
            expected_by_position[key] = expected_by_position.get(key, 0) + 1
        st = db.get(Position, enr.position_id) if enr.position_id else None
        if rec:
            checked += 1
            if rec.checkout_at:
                checked_out += 1
            by_position[key] = by_position.get(key, 0) + 1
        items.append({
            "record_id": rec.id if rec else "",
            "name": u.name, "student_id": u.student_id,
            "college": u.college or "",
            # 现场联系不上人时才找得到人：手机号和微信号跟着名单一起给
            "phone": u.phone or "", "wechat": u.wechat or "",
            "position": (service_posts_text(posts.get(u.id, []))
                         if g.is_attached()
                         else st.name if st else "待分配"),
            "is_leader": enr.is_leader,
            "checked_in": bool(rec),
            "status": _board_status(enr, rec),
            "method": rec.method if rec else "",
            "time": (rec.checkin_at.strftime("%H:%M:%S") if rec else ""),
            "checkout_at": (rec.checkout_at.strftime("%H:%M:%S")
                            if rec and rec.checkout_at else ""),
            "checkout_method": (rec.checkout_method or "") if rec else "",
            "excused": enr.excused, "excuse_reason": enr.excuse_reason,
            "checkin_count": rounds.get(u.id, 0),
        })
    positions = [{"id": s.id, "name": s.name, "quota": s.quota,
                  "checked": by_position.get(s.id, 0),
                  "expected": expected_by_position.get(s.id, 0)}
                 for s in sorted(g.positions, key=lambda x: x.sort)]
    status_counts: dict[str, int] = {}
    for it in items:
        status_counts[it["status"]] = status_counts.get(it["status"], 0) + 1
    position_names = list(dict.fromkeys(it["position"] for it in items
                                        if it["position"]))
    picked = [it for it in items
              if (not status or it["status"] == status)
              and (not position or it["position"] == position)
              and _board_match(it, search)]
    return {
        "activity_id": act.id, "activity_title": act.title,
        "shift_id": g.id, "shift_name": g.name,
        "kind": g.kind, "kind_label": g.kind_label(),
        # 多时段的场次：大屏可以按段切换；不给段时是各段合在一起看的数
        "periods": [{**p.out(),
                     "active": show_period is not None and p.id == show_period.id}
                    for p in g.sorted_periods()],
        "period_id": period.id if period else "",
        # 时间灵活的场次：到岗、签退说的是当前开着的那张码这一轮
        "flexible_time": g.flexible_time,
        # 请假的人不进应到岗的分母：他事先说了不来，不该拉低到岗率
        "expected": len(rows) - excused, "checked": checked,
        "excused": excused,
        "checked_out": checked_out,
        "positions": positions,
        # 整份名单的人数、各状态人数、岗位一格的取值：筛选下拉用
        "total": len(items), "status_counts": status_counts,
        "position_names": position_names,
        "matched": len(picked), "records": picked[:limit],
    }


@router.post("/checkin-tasks/{task_id}/batch")
def batch_op(task_id: str, body: dict,
             db: OrmSession = Depends(db_session),
             user: User = Depends(require_manager)):
    """批量签到/签退/取消签到/取消签退（多选志愿者）。

    body: {"action": "checkin|checkout|cancel_checkin|cancel_checkout",
           "student_ids": ["2023…", …]}
    全部计入留痕。

    时间灵活的场次一张码一轮，补签、签退、取消都作用在这张码的那一轮上，
    而且这张码要开着：补签补的是「现在这一轮」，没开码就没有这一轮。要补
    以前某一轮，先把那张码重新开启。

    一张码管好几个岗位时，每个人补到**他自己那一行**（同扫码的解析口径，见
    checkin.tasks_of_user）：补签要和他自己扫出来的那条记录落在同一格上。
    """
    task = db.get(CheckinTask, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    ensure_activity_manager(db, user, task.activity_id)
    # 补签卡在「时长封账」而不是「活动结束」：签到记录是算时长的依据，
    # 账没结完就还得能补
    ensure_hours_editable(db, _act(db, task.activity_id))
    rows = group_tasks(db, task)
    head = rows[0]
    g = db.get(Shift, head.shift_id)
    if g.flexible_time and not head.active:
        raise HTTPException(409, "时间灵活的场次按签到码分轮次，补签要落在开着的签到码上；"
                                 "请先开启签到码")
    action = body.get("action")
    sids = [s.strip() for s in (body.get("student_ids") or []) if s.strip()]
    if action not in ("checkin", "checkout", "cancel_checkin", "cancel_checkout"):
        raise HTTPException(400, "未知操作")
    if not sids:
        raise HTTPException(400, "未选择志愿者")

    done, skipped, who = [], [], []
    for sid in sids:
        u = resolve_student_id(db, sid)
        if u is None:
            skipped.append(f"{sid}（学号不存在）")
            continue
        # 他在这张码里的那一行：一张码管好几个岗位时，场次、时段、岗位
        # 都按这一行算
        mine = tasks_of_user(db, task, u.id)
        if not mine:
            # 不回姓名：这条提示等于「输个学号就能查出他叫什么」——不是本场次
            # 的人，管理者本来也不该从这儿认识他。学号是他自己填进来的，还给他
            skipped.append(f"{sid}（非本场次确认志愿者）")
            continue
        row = mine[0]
        shift = db.get(Shift, row.shift_id)
        # 行锁读这一人的报名行：同一人同场次的补签/退签（含志愿者自己扫码）
        # 在这里串行，下面「找记录再插入」不会各插一条重复签到
        enr = (db.query(Enrollment)
               .filter(Enrollment.shift_id == row.shift_id,
                       Enrollment.user_id == u.id,
                       Enrollment.status == "enrolled").with_for_update().first())
        if enr is None:
            skipped.append(f"{sid}（非本场次确认志愿者）")
            continue
        rec = find_record(db, u.id, shift, row)

        if action == "checkin":
            if rec:
                skipped.append(f"{u.name}（已签到）")
                continue
            db.add(CheckinRecord(id=uid("ckr"), task_id=row.id,
                                 activity_id=row.activity_id,
                                 shift_id=row.shift_id,
                                 period_id=row.period_id,
                                 position_id=enr.position_id, user_id=u.id,
                                 method="manual", by_user=user.id))
            done.append(u.name)
            who.append(f"{u.name}（{u.student_id}）")
        elif action == "checkout":
            if not rec:
                skipped.append(f"{u.name}（尚未签到）")
                continue
            if rec.checkout_at:
                skipped.append(f"{u.name}（已签退）")
                continue
            rec.checkout_at = now()
            rec.checkout_method = "manual"
            rec.checkout_by = user.id
            done.append(u.name)
            who.append(f"{u.name}（{u.student_id}）")
        elif action == "cancel_checkin":
            if not rec:
                skipped.append(f"{u.name}（无签到记录）")
                continue
            db.delete(rec)
            done.append(u.name)
            who.append(f"{u.name}（{u.student_id}）")
        else:  # cancel_checkout
            if not rec or not rec.checkout_at:
                skipped.append(f"{u.name}（无签退记录）")
                continue
            rec.checkout_at = None
            rec.checkout_method = ""
            rec.checkout_by = None
            done.append(u.name)
            who.append(f"{u.name}（{u.student_id}）")

    ACTION_SUMMARY = {
        "checkin": "手动签到", "checkout": "手动签退",
        "cancel_checkin": "取消签到", "cancel_checkout": "取消签退",
    }
    # 留痕里写清动了谁、学号是多少：只写人数，事后翻这一条根本认不出是哪几个人。
    # 人多时列前 5 个再报总数，不至于把一条留痕撑成几十个人的名单
    named = ("：" + "、".join(who[:5]) + (f" 等 {len(who)} 人" if len(who) > 5 else "")) if who else ""
    audit_log(db, actor=user, action="manual_checkin", target_type="checkin",
              target_id=head.id, target_label=_code_label(db, rows),
              activity_id=task.activity_id,
              summary=f"{ACTION_SUMMARY[action]} {len(done)} 人" + named
                      + (f"（跳过：{'、'.join(skipped[:5])}"
                         + ("…" if len(skipped) > 5 else "") + "）"
                         if skipped else ""))
    db.commit()
    return {"ok": True, "done": len(done), "names": done, "skipped": skipped}


# ======================= 导出 =======================

# 问卷结果与报名问卷结果都可能带问卷里上传的文件。表格和附件分开下：
# 「导出」只给 .xlsx；附件包另有接口，前端先问一句附件数（<a> 直链下载
# 拿不到响应头，所以数目走一个单独的 JSON 接口），有附件才询问要不要一起下。

def _applications_export(db: OrmSession, user: User, activity_id: str):
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    if not act.is_screened():
        raise HTTPException(409, "只有「报名后筛选」的活动有报名问卷")
    return act, build_application_workbook(db, act), f"{act.title}_报名问卷"


def _ids(raw: str) -> set[str]:
    return {x for x in (raw or "").split(",") if x.strip()}


def _answers_export(db: OrmSession, user: User, activity_id: str,
                    positions: str):
    """问卷结果；positions 是逗号分隔的岗位 id，空表示不限。"""
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    ex = build_answers_workbook(db, act, _ids(positions))
    return act, ex, f"{act.title}_问卷结果"


def _attachments_download(db: OrmSession, user: User, act: Activity, ex,
                          name: str, what: str) -> StreamingResponse:
    buf = ex.attachments_zip()
    if buf is None:
        raise HTTPException(404, "本次导出没有附件")
    stamp = now().strftime("%Y%m%d_%H%M")
    filename = f"{name}_附件_{stamp}.zip"
    audit_log(db, actor=user, action="export", target_type="export",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"导出{what}附件《{filename}》，{len(ex.files)} 个文件")
    db.commit()
    return _download(buf, filename)


@router.get("/activities/{activity_id}/export.xlsx")
def export(activity_id: str, db: OrmSession = Depends(db_session),
           user: User = Depends(require_manager_download)):
    """排班表：活动概览、志愿者信息、一张排班总表（一人一个岗位一行）。"""
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    filename = f"{act.title}_排班表_{now():%Y%m%d_%H%M}.xlsx"
    # 下载留痕：后台记录每一次下载操作
    audit_log(db, actor=user, action="export", target_type="export",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"导出排班表《{filename}》")
    db.commit()
    return _download(build_activity_workbook(db, act), filename)


@router.get("/activities/{activity_id}/answers.xlsx")
def export_answers(activity_id: str, positions: str = "",
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager_download)):
    """问卷结果：在册志愿者按岗位挑出来，一题一列。"""
    act, ex, name = _answers_export(db, user, activity_id, positions)
    filename = f"{name}_{now():%Y%m%d_%H%M}.xlsx"
    audit_log(db, actor=user, action="export", target_type="export",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"导出问卷结果《{filename}》")
    db.commit()
    return _download(ex.xlsx(), filename)


@router.get("/activities/{activity_id}/answers/attachments")
def export_answer_attachment_count(activity_id: str, positions: str = "",
                                   db: OrmSession = Depends(db_session),
                                   user: User = Depends(require_manager)):
    """问卷结果的附件数：前端据此决定要不要问「是否同时打包下载」。"""
    _, ex, _ = _answers_export(db, user, activity_id, positions)
    return {"count": len(ex.files)}


@router.get("/activities/{activity_id}/answers/attachments.zip")
def export_answer_attachments(activity_id: str, positions: str = "",
                              db: OrmSession = Depends(db_session),
                              user: User = Depends(require_manager_download)):
    """问卷结果里文件题的附件包，按「场次/岗位」分文件夹；没有附件时 404。"""
    act, ex, name = _answers_export(db, user, activity_id, positions)
    return _attachments_download(db, user, act, ex, name, "问卷结果")


def _download(buf, filename: str) -> StreamingResponse:
    """带中文文件名的下载响应：.xlsx 表格，或 .zip 附件包。"""
    media = downloads.ZIP if filename.endswith(".zip") else downloads.XLSX
    return downloads.stream_response(buf, filename, media)


@router.get("/activities/{activity_id}/hours.xlsx")
def export_hours(activity_id: str, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager_download)):
    """时长记录导出：姓名、学号、身份证号、时长、备注（明细拼一行）。
    选了劳务的不在其中——平台不给他们记时长。
    另附「劳务」页：本活动有劳务的人一人一行，列出劳务时长与所在时段岗位，
    给发劳务用；党校同学不能选劳务，不会出现在这页。"""
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    buf = build_hours_workbook(db, act)
    stamp = now().strftime("%Y%m%d_%H%M")
    filename = f"{act.title}_时长记录_{stamp}.xlsx"
    audit_log(db, actor=user, action="export", target_type="export",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"导出时长记录《{filename}》")
    db.commit()
    return _download(buf, filename)


@router.get("/activities/{activity_id}/applications.xlsx")
def export_applications(activity_id: str, db: OrmSession = Depends(db_session),
                        user: User = Depends(require_manager_download)):
    """报名问卷结果导出。筛选是在表格里做的事，答案摊平成一人一行。"""
    act, ex, name = _applications_export(db, user, activity_id)
    stamp = now().strftime("%Y%m%d_%H%M")
    filename = f"{name}_{stamp}.xlsx"
    audit_log(db, actor=user, action="export", target_type="export",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"导出报名问卷结果《{filename}》")
    db.commit()
    return _download(ex.xlsx(), filename)


@router.get("/activities/{activity_id}/applications/attachments")
def export_application_attachment_count(activity_id: str,
                                        db: OrmSession = Depends(db_session),
                                        user: User = Depends(require_manager)):
    """报名问卷附件数，用法同问卷结果那个。"""
    _, ex, _ = _applications_export(db, user, activity_id)
    return {"count": len(ex.files)}


@router.get("/activities/{activity_id}/applications/attachments.zip")
def export_application_attachments(activity_id: str,
                                   db: OrmSession = Depends(db_session),
                                   user: User = Depends(require_manager_download)):
    """报名问卷里上传的文件打成的包；没有附件时 404。"""
    act, ex, name = _applications_export(db, user, activity_id)
    return _attachments_download(db, user, act, ex, name, "报名问卷")


def _one_line(text: str) -> str:
    """多行文字并成一行（分号隔开），接在「岗位名 N人：」后面。"""
    return "；".join(s.strip() for s in (text or "").splitlines() if s.strip())


def _poster_slots(db: OrmSession, act: Activity, mains: list[Shift]
                  ) -> list[tuple[Shift, int, list[tuple[Position, int]]]]:
    """招募文案里还招得进人的场次和岗位，各带剩余人数。

    剩余 = 名额 − 正式报名 − 候补转正待确认，口径同详情页的剩余名额
    （serializers._position_public / _shift_public）。候补、筛选活动的申请中
    不占名额。满员、暂停报名、名单锁定、过了这一场的报名截止（含已开场）的
    都不写：文案是发出去招人的，写了也报不进来。
    统一分配按整批算：「待分配」那一份名额就是这一批招多少人，分到具体岗位的人
    仍算在这一批里；这一批不收人了，候选岗位也一起不写，候选岗位本身不收报名，
    照旧全列、不写人数。
    """
    occ = Occupancy(db, act.id)
    t = now()
    out = []
    for g in mains:
        if t >= enroll_deadline(act, g) or closed_reason(g, None):
            continue
        real = sorted(g.real_positions(), key=lambda x: x.sort)
        if g.needs_assign():
            hold = g.placeholder()
            if hold is None or closed_reason(g, hold):
                continue
            left = hold.quota - occ.shift_occupied(g.id)
            if left > 0:
                out.append((g, left, [(p, 0) for p in real]))
            continue
        plist = [(p, p.quota - occ.position_occupied(p.id)) for p in real
                 if not closed_reason(g, p)]
        plist = [(p, n) for p, n in plist if n > 0]
        if plist:
            out.append((g, 0, plist))
    return out


@router.get("/activities/{activity_id}/poster")
def poster(activity_id: str, request: Request, base: str = "",
           db: OrmSession = Depends(db_session),
           user: User = Depends(require_manager)):
    """招募文案（纯文本，复制到群里/推送），格式由校青协定。

    只写对外能公开的：时间地点、岗位与名额、要求与保障。不含任何志愿者名单——
    名单要用「导出排班表」，那条路有下载留痕。选填的段（培训与彩排、志愿者
    要求）有内容才出现，放在「服务内容」与「志愿者保障」之间。活动时间与网页上的
    「活动时间」是同一句（只有一个时段时带钟点，见 Activity.headline_time）；
    服务内容里一条岗位一行「  · 」，时段不止一种时带上这条岗位的时段（同名
    岗位分几个时段招人，靠时段分得清）；统一分配先一行「◆ 某某志愿者」写时段
    与招募人数，它的候选岗位跟在下面；岗位的补充信息再缩进一层。
    [玫瑰] 原样写：发到微信里显示成玫瑰表情。报名链接的域名同活动二维码：base
    由前端传当前站点地址，只认本平台的域名。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    link = f"{trusted_root(request, base)}/activity/{act.id}"
    mains = sorted(act.main_shifts(), key=lambda x: x.start_time)
    # 简介后面要接「。现面向……」，句末的标点先去掉
    intro = (act.intro or "").strip().rstrip("。！!；;，,、.． ")
    L: list[str] = [
        f"志愿招募|{act.title}", "各位同学大家好！",
        "【活动内容简介】",
        f"{intro}{'。' if intro else ''}现面向{recruit_scope_phrase(act)}招募志愿者[玫瑰]",
        "【活动主办单位】", act.organizer_text() or "—",
        "【活动时间】", act.headline_time(),
        "【活动地点】", act.location or "待定",
        "【服务内容及招募人数】"]
    # 人数写还剩几个位子，招不了人的岗位不出现（见 _poster_slots）
    slots = _poster_slots(db, act, mains)
    if not slots:
        L.append("各岗位均已招满")
    # 只有一个时段时活动时间那句已经带了钟点，岗位行不用再写
    many = len({g.span_text() for g, _left, _ps in slots}) > 1
    for g, left, plist in slots:
        if g.needs_assign():
            assign = f"招募 {left} 人，岗位于报名截止后统一分配"
            L.append(f"◆ {g.volunteer_label()}"
                     + (f"　{g.span_text()}" if many else "") + f"　{assign}")
        for p, p_left in plist:
            task = _one_line(p.service_task)
            when = f"　{g.span_text()}" if many and not g.needs_assign() else ""
            L.append("  · " + p.name + ("" if g.needs_assign() else f" {p_left}人")
                     + when + (f"：{task}" if task else ""))
            extra = [x for x in (
                f"岗位地点：{p.location}" if p.location and p.location != act.location else "",
                f"志愿服装：{p.attire_text()}" if p.attire_text() else "",
                f"报酬方式：{p.pay_text()}" if p.pay_text() else "") if x]
            if extra:
                L.append("    " + "；".join(extra))
    attached = [
        f"{s.span_text()} {s.kind_label()}"
        + (f"，{s.location}" if s.location else "")
        + f"（{applies_text(act, s)}需参加，"
          f"{'不计时长' if s.hours_mode == 'none' else '计入时长'}）"
        + (f"；{_one_line(s.note)}" if s.note else "")
        for s in act.trainings()]
    if attached:
        L += ["【培训与彩排】", *attached]
    if (act.volunteer_requirement or "").strip():
        L += ["【志愿者要求】", act.volunteer_requirement.strip()]
    if (act.precautions or "").strip():
        L += ["【注意事项】", act.precautions.strip()]
    L += ["【志愿者保障】",
          (act.volunteer_benefit or "").strip() or config.DEFAULT_VOLUNTEER_BENEFIT,
          "【报名方式】",
          # 链接两边留空格：紧挨着别的字，微信识别网址时可能把旁边的字一起吞进去
          f"有意愿参加的同学请【点击链接 {link} 或 扫描下方二维码】(二选一)报名，"
          f"报名成功情况将在志愿服务管理平台进行通知。十分感谢大家对志愿活动的支持！"]
    return {"text": "\n".join(L)}


# ======================= 时长核准与锁定 =======================

def _vb_brief(row) -> dict | None:
    """最近一次外联确认，时长管理页顶上的一句话用。"""
    if row is None:
        return None
    return {"id": row.id, "status": row.status, "status_label": row.status_label(),
            "names": row.names, "reply": row.reply}


class ApproveHoursBody(BaseModel):
    appeal_deadline: str = ""     # 留空 = 明天中午


def _parse_deadline(raw: str) -> datetime:
    if not raw.strip():
        return hours_flow.default_appeal_deadline()
    try:
        deadline = parse_local_dt(raw)
    except ValueError:
        raise HTTPException(400, "申诉截止时间格式不正确") from None
    if deadline <= now():
        raise HTTPException(400, "申诉截止时间要晚于现在")
    return deadline


def _hours_approvers(db: OrmSession, act: Activity) -> list[User]:
    """谁能拍锁定与解锁：归口部门的部长（启用值班的部门加上值班人），
    加上会长团与平台管理员。"""
    out = []
    if act.approval_dept_id:
        out += (db.query(User)
                .filter(User.department_id == act.approval_dept_id,
                        User.qingxie_post == "head").all())
        duty = liaison.on_duty(db, db.get(Department, act.approval_dept_id))
        if duty is not None:
            out.append(duty)
    # 管理员与会长团：按真实身份查，只取这两类人。用户表只增不减，
    # 整表读出来再在内存里筛会随办学年份越来越慢
    out += (db.query(User)
            .filter(or_(User.roles.contains(["admin"]),
                        and_(User.roles.contains(["qingxie"]),
                             User.qingxie_post == "council"))).all())
    seen, uniq = set(), []
    for u in out:
        if u.id not in seen:
            seen.add(u.id)
            uniq.append(u)
    return uniq


def council_members(db: OrmSession) -> list[User]:
    """全体会长团。按真实身份：问的是这些人是谁，不是当前操作者此刻的视角。"""
    return [u for u in db.query(User).filter(User.qingxie_post == "council").all()
            if u.is_council(real=True)]


def dept_council(db: OrmSession, dept_id: str | None) -> list[User]:
    """某个部门的事抄送会长团里的谁（超时催办、找不到对接人时的兜底）。

    发给分管这个部门的会长团成员（角色管理里勾的「分管部门」，remind_dept_ids）。
    一个都没勾的人不分管任何部门，哪个部门的都不收。
    这个部门没有人分管（或者压根没有部门）时发给标为会长的那位；连会长都没标
    （换届空档），才发全体会长团，保证总有人收到。
    分管范围里已经删掉的部门不算数：只勾了已删部门的人等于没勾。
    """
    rows = council_members(db)
    if dept_id and db.get(Department, dept_id) is not None:
        mine = [u for u in rows if dept_id in (u.remind_dept_ids or [])]
        if mine:
            return mine
    return [u for u in rows if u.is_president] or rows


def _hours_notify_targets(db: OrmSession, act: Activity) -> list[User]:
    """时长审批（锁定与解锁）逐条通知谁：只发归口部门的对接人——有值班人发
    值班人，否则发部长。会长团与管理员照样能在审批页拍板，但不逐条收通知：
    时长审批量大，逐条抄送的结果是他们把通知关掉；放太久没人处理，另有
    scheduled.remind_stale_hours_requests 催对接人并抄送分管会长。

    对接人找不到（没有归口部门、部门没设部长）就兜底发分管会长：这时候没有
    别人会收到这条审批，不发就只能等超时催办才有人知道。
    """
    contacts = liaison.approval_contacts(db, act.approval_dept_id)
    if contacts:
        return contacts
    return dept_council(db, act.approval_dept_id)


def effective_checkout(rec: CheckinRecord, g: Shift, still_open: bool,
                       fallback: datetime):
    """签退时间判定：
       · 已签退 → 实际签退时间；
       · 未签退、已经没有能签退的码了（码过了截止，或被关掉/删掉）
         → 按 fallback 兜底（auto，待核）；
       · 未签退、码还开着没过截止 → None（时长待定，pending）。

    still_open 由调用方用 checkin.checkout_open 算好传进来（一段算一次；时间
    灵活的场次一张码算一次）。fallback 一般是这一段的结束时间；时间灵活的
    场次一张码一轮，是这条记录那张码的截止时间（见 record_deadline）。
    签退没有另外的宽限：自己能签退的时段就是码的可签时段，两边必须说同一件事。
    关掉的码再开、或把截止往后改，只要人还没被补签，这里就回到 pending——
    判定是每次现算的，不落库。"""
    if rec.checkout_at:
        return rec.checkout_at, "actual"
    if not still_open:
        return fallback, "auto"
    return None, "pending"


def record_deadline(g: Shift, period, task: CheckinTask | None) -> datetime:
    """一条签到记录没签退时按哪个时刻兜底：时间灵活的场次是那张码的截止，
    别的场次是这一段的结束。"""
    if g.flexible_time and task is not None:
        return task.window(period)[1]
    return period.end_time


def shift_hours(rec: CheckinRecord, g: Shift, period, t: datetime,
                still_open: bool, fallback: datetime):
    """一条签到记录在这一段记多少小时、要不要人工过目，**以及按哪段时间算的**。

    时长认定方式是建场次时定下的一次决定，不是事后逐条判断：
      fixed  到场即按这一段时长计——两小时的彩排人就在那儿，不值得卡分钟，
             顺带消灭了「忘记签退」这类麻烦的一大半；
      none   只记出勤，不产生时长（线上培训）；
      checkin 签退 − 签到，码关了/过了截止还没签退的按 fallback（这一段结束；
             时间灵活的场次是那张码的截止）兜底并标记待核。

    返回 (小时数, 待核标记, 计时起点, 计时终点)。时段跟着一起给：备注里写的
    就是它，只回小时数的话，明细和数字会各说各的。
    """
    if g.hours_mode == "none":
        return 0.0, "", None, None
    if g.hours_mode == "fixed":
        # 到场即按这一段时长：写这一段的起止，不写他实际几点到的。
        # 中途调岗的那一头按调岗时刻切开（见 checkin.carry_over_checkin）：
        # 原岗位记到调岗为止，新岗位从调岗起算，两边合起来不会重复记
        start = (max(rec.checkin_at, period.start_time)
                 if rec.method == MOVED else period.start_time)
        end = (min(rec.checkout_at, period.end_time)
               if rec.checkout_method == MOVED and rec.checkout_at
               else period.end_time)
        end = max(start, end)
        return (end - start).total_seconds() / 3600, "", start, end
    checkout, kind = effective_checkout(rec, g, still_open, fallback)
    if checkout is None:
        end = min(t, fallback)
        return ((end - rec.checkin_at).total_seconds() / 3600, "pending",
                rec.checkin_at, end)
    return ((checkout - rec.checkin_at).total_seconds() / 3600,
            "auto" if kind == "auto" else "", rec.checkin_at, checkout)


def hours_record_of(db: OrmSession, activity_id: str, user_id: str
                    ) -> HoursRecord | None:
    """一个人在一场活动里的那一笔时长。

    **一场活动一个人只有一笔**：签到算出来的和手动补录的合在一起（手动的那些
    段是 kind="manual" 的段）。分开记的话，合计是两处、通知是两条、本人还得
    分别确认两回——同一个活动的同一笔账，没有理由拆开。
    """
    return (db.query(HoursRecord)
            .filter(HoursRecord.activity_id == activity_id,
                    HoursRecord.user_id == user_id)
            .order_by(HoursRecord.created_at).first())


def manual_parts(rec: HoursRecord | None) -> list[HoursSegment]:
    """这一笔里不是签到算出来的那几段：手动补录/扣减的，和补记录活动导入名单的。

    两种都是人交进来的账，删除只认手动那种（见 hours_manual_delete），导入的在
    「名单导入」里改。"""
    return [s for s in ((rec.live_segments() if rec else None) or [])
            if s.kind != "shift"]


def checkin_segments(db: OrmSession, act: Activity) -> dict[str, dict]:
    """这场活动按签到签退算出来的账：{用户 id: {"segments", "total", "flags"}}。

    段的字段名就是列名，管理端的预览、「确认」写进去的段、导出备注都由这一份
    数据来——分两处各算一遍，看到的数和入账的数迟早不一样。

    计时方式按建场次时定下的 `hours_mode` 走（见 shift_hours）：未签退、签到码
    还开着没过截止 → 标记 pending（暂按当前时间估算）；码已过截止或被关掉仍未
    签退 → 按场次结束时间兜底，并标记 auto_checkout **待核**：到场扫个码就走的
    人和全程服务的人算出来一样多，这类记录必须由管理者过目——「确认全部」会
    跳过它们，见 hours_confirm。
    """
    t = now()
    records = (db.query(CheckinRecord)
               .filter(CheckinRecord.activity_id == act.id)
               .order_by(CheckinRecord.checkin_at).all())
    # 本人已经选了劳务的那几处（见 hours.chosen_pay），重算时原样带上——
    # 不然管理者每点一次「确认全部」，本人的选择就被抹回志愿时长
    # 明细一次带出来：逐条记录各取一次，查询条数就跟着人数涨了
    # 党校同学不带：他们只记志愿时长（见 hours.PARTY_SCHOOL）
    party = hours_flow.party_school_users(db, act.id)
    mode = act.pay_mode
    chose_pay = ({r.user_id: hours_flow.chosen_pay(r, mode)
                  for r in db.query(HoursRecord)
                  .options(selectinload(HoursRecord.segments))
                  .filter(HoursRecord.activity_id == act.id,
                          HoursRecord.user_id.notin_(party or [""])).all()}
                 if mode in ("whole", "position") else {})
    out: dict[str, dict] = {}
    # 还能不能自己签退、没签退按哪个时刻兜底：一段查一次；时间灵活的场次
    # 一张码一轮，按（场次, 时段, 码）各查一次
    open_by: dict[tuple, tuple[bool, datetime]] = {}
    for rec in records:
        g = db.get(Shift, rec.shift_id)
        if g is None:
            continue
        period = g.period_of(rec.period_id)
        if period is None:
            continue
        key = (g.id, period.id, rec.task_id if g.flexible_time else "")
        if key not in open_by:
            task = db.get(CheckinTask, rec.task_id) if g.flexible_time else None
            open_by[key] = (checkout_open(db, g, t, period, task),
                            record_deadline(g, period, task))
        still_open, fallback = open_by[key]
        hours, flag, start, end = shift_hours(rec, g, period, t, still_open,
                                              fallback)
        mine = out.setdefault(rec.user_id, {"segments": [], "total": 0.0,
                                            "flags": set()})
        if flag:
            mine["flags"].add(flag)
        hours = max(0.0, hours)
        mine["total"] += hours
        # 明细一段一段记：哪一场、什么时段、什么岗位、几小时。
        # 时段用的是**这次计时实际依据的那一段**，跟上面那个小时数同源——
        # 备注要能解释这个数，各写各的就没法对账。0 小时的场次不占一行
        if hours <= 0:
            continue
        pos = db.get(Position, rec.position_id) if rec.position_id else None
        if pos is None and not g.is_attached():
            enr = (db.query(Enrollment)
                   .filter(Enrollment.shift_id == g.id,
                           Enrollment.user_id == rec.user_id,
                           Enrollment.status == "enrolled").first())
            pos = db.get(Position, enr.position_id) if enr and enr.position_id else None
        # 岗位、培训彩排后来关了劳务的，这一段回到志愿时长
        mine_pay = chose_pay.get(rec.user_id, set())
        pay_ok = (g.pay_optional if g.is_attached()
                  else pos is not None and pos.pay_optional)
        reward = ("pay" if (mode == "whole" and hours_flow.WHOLE_KEY in mine_pay)
                  or (mode == "position" and pay_ok
                      and hours_flow.unit_key(g.id, pos.id if pos else None)
                      in mine_pay)
                  else "")
        mine["segments"].append({
            "kind": "shift",
            # 服务日期是这一段开始的那一天：跨天的时段算开头那天
            "date": day_of(period.start_time),
            "hours": round(hours, 2), "reward": reward,
            "label": g.name if not g.is_attached() else f"{g.name}（{g.kind_label()}）",
            "position_name": pos.name if pos and not pos.is_placeholder else "",
            "time_text": span_text(start, end) if start and end else period.text(),
            "shift_id": g.id, "period_id": period.id,
            "position_id": pos.id if pos else None})
    return out


def compute_hours(db: OrmSession, act: Activity,
                  checkin: dict[str, dict] | None = None) -> list[dict]:
    """管理端那张时长总表：签到算出来的 + 手动补录/导入的，一人一行。

    手动补录的时长也算进合计、并按其原样列进明细：管理者看到的这张表就是这场
    活动的总账，漏了手动那部分，这个数就是错的。

    checkin 传现算出来的签到账（checkin_segments）：调用方还要拿它写段时传进来，
    免得同一份账算两遍——两遍之间签到记录变了，看到的和写进去的就不是一份。
    """
    if act.is_record():
        return _record_hours(db, act)
    if checkin is None:
        checkin = checkin_segments(db, act)
    mine = {r.user_id: r for r in db.query(HoursRecord)
            .options(selectinload(HoursRecord.segments))
            .filter(HoursRecord.activity_id == act.id).all()}
    extra = {uid_: manual_parts(r) for uid_, r in mine.items()}
    per_user: dict[str, float] = {uid_: info["total"]
                                  for uid_, info in checkin.items()}
    # 只有手动补录、一场都没签到过的人也要出现在表里：不然这笔账管理者看不见，
    # 也就无从核准
    for uid_ in extra:
        per_user.setdefault(uid_, 0.0)

    party = hours_flow.party_school_users(db, act.id)
    out = []
    for uid_, raw in sorted(per_user.items(), key=lambda kv: -kv[1]):
        mine_info = checkin.get(uid_, {})
        segs = mine_info.get("segments", [])
        manual = extra.get(uid_, [])
        if raw <= 0 and not manual:
            # 只去了「不计时长」的场合（如线上培训）：出勤在签到那边看。
            # 有手动段的留着——扣到 0 的人也得在表里，不然那几段加减没处看、没处删
            continue
        u = db.get(User, uid_)
        existing = mine.get(uid_)
        # 这一行现在算几小时：按结算口径（两半各自按 round_hours 取整）合起来，
        # 跟导出去、锁定时用的是同一套数
        counted, pay = HoursRecord.settle(
            [(float(s["hours"]), part_is_pay(s["kind"], s["reward"]))
             for s in segs] + [(s.hours, s.is_pay()) for s in manual])
        fl = mine_info.get("flags", set())
        units = _units_of(segs, existing)
        manual_out = []
        for s in manual:
            row = s.out()
            if act.pay_mode == "position" and s.kind in ADJUST_KINDS:
                row["needs_anchor"] = hours_flow.needs_anchor(s, list(units))
                row["anchor_label"] = (units.get(hours_flow.unit_key(
                    s.shift_id, s.position_id), "") if s.shift_id else "")
            manual_out.append(row)
        out.append({
            "user": {"id": u.id, "name": u.name,
                     "student_id": u.student_id, "college": u.college},
            "hours": counted + pay,
            "pending": "pending" in fl,      # 未签退（码还开着）
            "auto_checkout": "auto" in fl,   # 码关了/过期仍未签退，按场次结束（时间灵活的场次按那张码的截止）
            "confirmed": existing is not None,
            # 手动加的那几段要能删，得让前端拿到这一笔的 id（还没确认过的人
            # 没有记录，也就没有可删的段）
            "record_id": existing.id if existing else "",
            # 签到算出来的在前、手动补录的追加在后：后者是对这笔账的补充说明
            "parts": [segment_out(s) for s in segs] + manual_out,
            # 这个人参加过的岗位与培训彩排：手动加扣、指定调整段计入哪一项时选
            "units": [{"key": k, "label": v} for k, v in units.items()],
            "party_school": uid_ in party,
            **_volunteer_side(existing),
        })
    return out


def _unit_label(seg: dict) -> str:
    """一项（岗位或培训彩排）在下拉里的说法：名称、分到的岗位、时段。"""
    name = seg.get("label") or ""
    pos = seg.get("position_name") or ""
    parts = [name] + ([pos] if pos and pos != name else []) + [seg.get("time_text") or ""]
    return " ".join(x for x in parts if x)


def _units_of(segs: list[dict], rec: HoursRecord | None) -> dict[str, str]:
    """一个人参加过的那几项：{key: 说法}。现算的签到段在前，账上已有、现在
    算不出来的签到段（签到记录被改过）也列上，调整段指定过的那一项才认得出。"""
    out: dict[str, str] = {}
    rows = list(segs) + ([s.out() | {"time_text": s.time_text,
                                     "position_name": s.position_name}
                          for s in rec.live_segments() if s.kind == "shift"]
                         if rec else [])
    for seg in rows:
        if not seg.get("shift_id"):
            continue
        key = hours_flow.unit_key(seg["shift_id"], seg.get("position_id"))
        out.setdefault(key, _unit_label(seg))
    return out


def _record_hours(db: OrmSession, act: Activity) -> list[dict]:
    """补记录活动的总账：就是导进来的那些记录，数值以记录为准（申诉采纳改过
    的也在里面），没有签到可算、也没有待核的标记。"""
    rows = (db.query(HoursRecord, User)
            .options(selectinload(HoursRecord.segments))
            .join(User, HoursRecord.user_id == User.id)
            .filter(HoursRecord.activity_id == act.id)
            .order_by(HoursRecord.created_at).all())
    return [{"user": {"id": u.id, "name": u.name, "student_id": u.student_id,
                      "college": u.college},
             "hours": rec.settled_hours(), "pending": False,
             "auto_checkout": False, "confirmed": True, "record_id": rec.id,
             "parts": [s.out() for s in rec.live_segments()],
             **_volunteer_side(rec)}
            for rec, u in rows]


def _volunteer_side(rec: HoursRecord | None) -> dict:
    """志愿者本人那一边的表态：报酬方式（按段选，这里给合计）与确认时间。"""
    if rec is None:
        return {"pay_hours": 0.0, "reward_label": "志愿时长",
                "volunteer_confirmed_at": None}
    return {"pay_hours": rec.pay_hours(), "reward_label": rec.reward_label(),
            "volunteer_confirmed_at": iso_of(rec.confirmed_at)}


# 管理者核定与申诉改判都不动签到算出来的那几段：差额单独记成一段（kind 是
# override / appeal），明细里看得出这个数是人改的，按 kind 认出上一次的调整段
# （见 HoursRecord.settle_to）。核定那段的说明固定；申诉改判那段的说明是
# 「申诉改判：采纳理由」，同手动加扣的备注一样，管理端明细和本人确认时都看得到
OVERRIDE_LABEL = "管理者核定时调整"
APPEAL_PREFIX = "申诉改判："
# 采纳理由要整句放进段的说明（列宽 128）：留出前缀，免得理由被截掉一截
APPEAL_REASON_MAX = 100
# 人判出来的调整段：不能在明细里单独删，要改就重新核定、重新判
JUDGED_KINDS = {"override": "管理者核定时的调整", "appeal": "申诉改判"}


def _segment_day(rec: HoursRecord, act: Activity) -> datetime:
    """一段调整记在哪一天：取已有段里最晚的服务日期。

    调整说的不是某一场服务，挂在最后一天上，按服务日期统计时才不会把它算到
    活动之外的某一天。一段都没有（只被手动补录过）就取活动时间那天。
    """
    days = [s.date for s in rec.live_segments() if s.date]
    if days:
        return max(days)
    span = act.time_span()
    return day_of(span[0] if span else now())


def _align_shift_segments(rec: HoursRecord, computed: list[dict]) -> None:
    """把这一笔里签到算出来的那几段对齐到现算的结果。

    同一（场次, 时段, 岗位）的就地改写：seq 不动，明细的顺序就还是写入的顺序——
    管理者加了手动段之后再点一次「确认全部」，签到段不会跑到手动段后面去。
    签到记录改了、场次没了的那几段删掉，新出现的补上。
    """
    left = list(rec.live_segments())
    for fields in computed:
        key = (fields["shift_id"], fields["period_id"], fields["position_id"])
        seg = next((s for s in left
                    if s.kind == "shift"
                    and (s.shift_id, s.period_id, s.position_id) == key),
                   None)
        if seg is None:
            rec.add_segment(**fields)
            continue
        left.remove(seg)
        seg.refill(hours=fields["hours"], date=fields["date"],
                   label=fields["label"], position_name=fields["position_name"],
                   time_text=fields["time_text"], reward=fields["reward"])
    for seg in left:
        if seg.kind == "shift":
            rec.drop_segment(seg)


@router.get("/activities/{activity_id}/hours")
def hours_preview(activity_id: str, db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    pending_appeals = (db.query(HoursAppeal)
                       .filter(HoursAppeal.activity_id == act.id,
                               HoursAppeal.status == "pending").count())
    req = (db.query(HoursRequest)
           .filter(HoursRequest.activity_id == act.id)
           .order_by(HoursRequest.created_at.desc()).first())
    return {"items": compute_hours(db, act),
            "status_label": act.label_status(),
            # 核准状态：这一页所有按钮都按它来
            "approved_at": iso_of(act.hours_approved_at),
            "appeal_deadline": iso_of(act.appeal_deadline),
            "locked_at": iso_of(act.hours_locked_at),
            "pending_appeals": pending_appeals,
            # 「提醒未确认的人」：还有几人可提醒、为什么不能点（空串 = 能点）
            "unconfirmed": (len(_remind_targets(db, act))
                            if act.hours_approved_at else 0),
            "remind_block": (_remind_block(db, act)
                             if act.hours_approved_at else ""),
            "default_deadline": iso(hours_flow.default_appeal_deadline()),
            # 锁定审批挂着的时候整页冻结：部长看的和最终封的得是同一份账
            "lock_pending": hours_flow.pending_lock(db, act.id) is not None,
            # 二级团体活动还缺哪几份盖章材料：报批按钮前先提示，别点了才被拦
            "stamped_missing": liaison.missing_stamped(db, act),
            # 志愿北京活动名称：提交时长审核时一并填，提交框里预先填上已存的
            "vb_names": list(act.vb_names or []),
            "vb_confirm": _vb_brief(liaison.latest_vb_confirm(db, act.id)),
            "request": ({"id": req.id, "kind": req.kind,
                         "kind_label": req.kind_label(), "status": req.status,
                         "status_label": req.status_label(),
                         "reason": req.reason, "reply": req.reply,
                         "created_at": iso(req.created_at)}
                        if req else None)}


class ManualHoursBody(BaseModel):
    """手动加/扣时长。items: [{student_id, hours, note}]，hours 为负就是扣减；
    date 是这一段算哪一天的服务，一次批量共用一个。

    备注必填：手动改的是账，事后只有审计和这条备注能说明为什么——「场外支援
    2 小时」和「扣掉中途离场 1 小时」在台账上得看得出来。
    """
    items: list[dict]
    date: str = Field(default="", max_length=32)
    # 报酬方式按岗位分别选时才用：计入这些人参加过的哪一项（hours.unit_key），
    # 空 = 不计入具体岗位；不计入时 pay_optional 决定本人能否单独选劳务。
    # 扣减必须计入某一项（只参加过一项的可以不给，自动跟着那一项）
    unit: str = Field(default="", max_length=80)
    pay_optional: bool = False
    pay_note: str = Field(default="", max_length=256)


def _manual_day(raw: str) -> datetime:
    """手动那一段的服务日期：客户端说哪天就哪天，不做范围限制（未来的日期也收，
    补录明天已经定下来的服务是常事）。

    解析走 models.parse_local_dt：带时区的串先换算成本地时间，接口里的时间
    一律是不带时区的本地时间。
    """
    text = (raw or "").strip()
    if not text:
        raise HTTPException(400, "缺少服务日期")
    try:
        moment = parse_local_dt(text)
    except ValueError:
        raise HTTPException(400, "服务日期格式不正确") from None
    return day_of(moment)


def _enrolled(db: OrmSession, act: Activity, u: User) -> bool:
    """这个人在这场活动里有没有已确认的报名。

    手动加/扣给的是这场活动的时长，界面上的下拉也是从各场次的正式报名里取的：
    接受别的学号，加出来的就是一笔没有服务依据的账。
    """
    return (db.query(Enrollment.id)
            .filter(Enrollment.activity_id == act.id,
                    Enrollment.user_id == u.id,
                    Enrollment.status == "enrolled").first()) is not None


@router.post("/activities/{activity_id}/hours/manual")
def hours_manual(activity_id: str, body: ManualHoursBody,
                 db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """管理者为志愿者手动添加或扣减时长（不依赖签到），可批量。

    并进这个人在这场活动里的那一笔（见 hours_record_of），不另起一条：合计要
    是一个数，通知才只发一条，本人也只需确认一次。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    if act.is_record():
        raise HTTPException(409, "补记录活动的时长请在「名单导入」里改")
    ensure_hours_editable(db, act)
    if not body.items:
        raise HTTPException(400, "空列表")
    day = _manual_day(body.date)
    by_unit = act.pay_mode == "position"
    pay_note = body.pay_note.strip()
    if by_unit and not body.unit and body.pay_optional and not pay_note:
        raise HTTPException(400, "请填写劳务备注")
    # 这一批要往这一笔里加段：先把这场活动的记录行按 id 顺序都锁住，再读改写。
    # 锁在读之前，中间插进来的「确认全部」「本人选报酬方式」就不会和这次写入
    # 交错成谁都没写过的组合
    hours_flow.lock_records(db, act.id)
    added = []
    changes = []
    revoked = False
    checkin = checkin_segments(db, act) if by_unit else {}
    for it in body.items:
        u = resolve_student_id(db, (it.get("student_id") or "").strip())
        if u is None:
            raise HTTPException(404, f"学号 {it.get('student_id')} 不存在")
        if u.user_type == "teacher":
            # 与名单导入一个口径：老师不参与志愿，也不记时长
            raise HTTPException(400, "教师用户不参与志愿，不记时长")
        if not _enrolled(db, act, u):
            raise HTTPException(
                400, f"{u.name}（{u.student_id}）没有报名这场活动，不能直接加时长；"
                     f"这类时长请在补记录活动里记")
        try:
            hours = float(it.get("hours"))
        except (TypeError, ValueError):
            raise HTTPException(400, f"{u.name} 的时长不是数字")
        if not math.isfinite(hours):
            # NaN / inf 能过下面所有比较（NaN 跟谁比都是假），存进去之后
            # 每个返回这笔账的接口都序列化不出 JSON
            raise HTTPException(400, f"{u.name} 的时长不是有效数字")
        if hours == 0:
            raise HTTPException(400, f"{u.name} 的时长不能是 0")
        note = (it.get("note") or "").strip()
        if not note:
            # 手动动的就是账：事后只有这条备注能说明为什么加、为什么扣
            raise HTTPException(400, f"{u.name} 的备注必填（写明加/扣的原因）")
        rec = hours_record_of(db, act.id, u.id)
        anchor: dict = {}
        if by_unit:
            units = _units_of(checkin.get(u.id, {}).get("segments", []), rec)
            anchor = _manual_anchor(u, units, body.unit, hours < 0,
                                    body.pay_optional, pay_note)
        if hours < 0:
            if rec is None:
                raise HTTPException(400, f"{u.name} 这场活动还没有时长记录，"
                                         f"没有可扣的")
            if (rec.hours or 0) + hours < 0:
                # 不偷偷扣到 0 了事：说清楚现在有多少，让管理者自己决定。
                # 还没「确认全部」时，这一笔里只有手动补录的那几段——签到算出来
                # 的时长还没进账，扣不到它头上，得先确认
                hint = ("（签到算出的时长还没核准进账，请先「确认全部」再扣）"
                        if not any(s.kind == "shift"
                                   for s in rec.live_segments()) else "")
                raise HTTPException(
                    400, f"{u.name} 当前只有 {rec.hours:g} 小时，"
                         f"扣不了 {-hours:g} 小时{hint}")
        before = rec.settled_hours() if rec is not None else None
        if rec is None:
            rec = HoursRecord(id=uid("hrs"), activity_id=act.id, user_id=u.id,
                              source="manual", note=note, confirmed_by=user.id)
            db.add(rec)
        else:
            rec.confirmed_by = user.id
        # 数值变了：本人对着旧数的确认与劳务选择作废，核准过的撤销核准。先清
        # 劳务再加段——扣减记在志愿时长上，劳务留着就可能把志愿那一半扣成负数
        revoked = hours_flow.reopen_record(db, act, rec) or revoked
        # 段的 id 是这一段的编号，删除时按它找（见 hours_manual_delete）
        rec.add_segment(kind="manual", date=day, hours=hours, label=note,
                        time_text=day_text(day), **anchor)
        # 加完就 flush：同一批里这个人再出现一次时，hours_record_of 查不到刚建的
        # 这条、扣减也看不到刚加上去的那一段（合计是 flush 时按段重算的）
        db.flush()
        verb = f"{'手动扣减' if hours < 0 else '手动添加'} {abs(hours):g}h"
        added.append(f"{u.name} {verb}")
        changes.append(hours_flow.hours_change(u, before, rec.settled_hours(),
                                               f"{verb}：{note}"))
    audit_log(db, actor=user, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"手动调整时长：{'、'.join(added)}"
                      + ("（原核准已撤销）" if revoked else ""),
              changes=changes)
    db.commit()
    return {"ok": True, "count": len(added), "reapproval_required": revoked}


def _manual_anchor(u: User, units: dict[str, str], unit: str, deduct: bool,
                   pay_optional: bool, pay_note: str) -> dict:
    """手动加扣那一段的归属（报酬方式按岗位分别选时）：段上要写的几列。

    计入某一项的，那一项得是这个人参加过的；扣减必须计入某一项，才扣得到他在
    那一项所选的那一边，只参加过一项的不给也行（没指定过的段自动跟着那唯一
    一项，见 hours.follow_unit）。不计入的加时长，本人能否单独选劳务看
    pay_optional。"""
    if unit:
        if unit not in units:
            raise HTTPException(400, f"{u.name}未参加所选岗位，无法计入该项。")
        shift_id, position_id = unit[2:].split(":", 1)
        return {"anchored": True, "shift_id": shift_id,
                "position_id": position_id or None}
    if deduct:
        if len(units) > 1:
            raise HTTPException(400, f"{u.name}参加了多个岗位，扣减须选择岗位")
        return {}
    return {"anchored": True, "pay_optional": pay_optional,
            "pay_note": pay_note if pay_optional else ""}


class AnchorBody(BaseModel):
    """调整段计入哪一项：unit 取 hours.unit_key，空 = 不计入具体岗位。"""
    unit: str = Field(default="", max_length=80)
    pay_optional: bool = False
    pay_note: str = Field(default="", max_length=256)


@router.post("/activities/{activity_id}/hours/segments/{record_id}/{part_id}/anchor")
def hours_segment_anchor(activity_id: str, record_id: str, part_id: str,
                         body: AnchorBody, db: OrmSession = Depends(db_session),
                         user: User = Depends(require_manager)):
    """指定一段调整（手动加扣、核定、申诉改判）计入这人参加过的哪一项，或者
    不计入、能否单独选劳务。报酬方式按岗位分别选时才有意义。

    归属变了，这一段记志愿时长还是劳务跟着变：本人得重新表态，核准过的撤销
    核准（同手动加扣，见 hours.reopen_record）。"""
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id, for_update=True)
    if act.pay_mode != "position":
        raise HTTPException(409, "报酬方式为「按岗位分别选择」时才需要指定计入哪一项")
    rec = db.get(HoursRecord, record_id, with_for_update=True)
    if rec is None or rec.activity_id != act.id:
        raise HTTPException(404, "时长记录不存在")
    ensure_hours_editable(db, act)
    seg = next((s for s in rec.live_segments() if s.id == part_id), None)
    if seg is None or seg.kind not in ADJUST_KINDS:
        raise HTTPException(404, "这一段不是手动加扣或调整的时长")
    pay_note = body.pay_note.strip()
    if not body.unit and body.pay_optional and not pay_note:
        raise HTTPException(400, "请填写劳务备注")
    u = db.get(User, rec.user_id)
    checkin = checkin_segments(db, act)
    units = _units_of(checkin.get(rec.user_id, {}).get("segments", []), rec)
    anchor = _manual_anchor(u, units, body.unit, seg.hours < 0,
                            body.pay_optional, pay_note)
    before = (seg.anchored, seg.shift_id, seg.position_id, seg.pay_optional,
              seg.pay_note)
    seg.shift_id = anchor.get("shift_id")
    seg.position_id = anchor.get("position_id")
    seg.anchored = anchor.get("anchored", False)
    seg.pay_optional = anchor.get("pay_optional", False)
    seg.pay_note = anchor.get("pay_note", "")
    after = (seg.anchored, seg.shift_id, seg.position_id, seg.pay_optional,
             seg.pay_note)
    if before == after:
        return {"ok": True, "reapproval_required": False}
    revoked = hours_flow.reopen_record(db, act, rec)
    where = (units.get(body.unit, "") if body.unit
             else "不计入具体岗位" + ("，可选劳务" if seg.pay_optional else ""))
    audit_log(db, actor=user, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"指定 {u.name if u else '?'} 的「{seg.label}」"
                      f"{seg.hours:g} 小时计入：{where}"
                      + ("（原核准已撤销）" if revoked else ""))
    db.commit()
    return {"ok": True, "reapproval_required": revoked}


@router.delete("/activities/{activity_id}/hours/manual/{record_id}/{part_id}")
def hours_manual_delete(activity_id: str, record_id: str, part_id: str,
                        db: OrmSession = Depends(db_session),
                        user: User = Depends(require_manager)):
    """删掉手动加的那**一段**（不是整笔账），按补录时发的那一段的编号找。

    不能按「它在明细里排第几」找：管理端看到的明细是现算出来的（签到段与手动段
    拼在一起），按位置取会删掉另一段，合计和审计也跟着错。

    只认 kind="manual" 的段：签到算出来的那些段是账的依据，删不得——要改就改
    签到，或者用「手动加/扣」。
    """
    ensure_activity_manager(db, user, activity_id)
    # 删一段要连着改合计、可能还要撤销核准：先锁活动行，再锁这一笔（顺序同
    # lock_records），再读改写
    act = _act(db, activity_id, for_update=True)
    rec = db.get(HoursRecord, record_id, with_for_update=True)
    if rec is None or rec.activity_id != act.id:
        raise HTTPException(404, "时长记录不存在")
    ensure_hours_editable(db, act)
    segs = rec.live_segments()
    seg = next((s for s in segs if s.id == part_id), None)
    if seg is not None and seg.kind in JUDGED_KINDS:
        raise HTTPException(409, f"{JUDGED_KINDS[seg.kind]}不能删除；"
                                 f"要改请重新核定或重新处理申诉")
    if seg is None or seg.kind != "manual":
        raise HTTPException(404, "这一段不是手动添加的时长")
    rest = [s for s in segs if s is not seg]
    before = rec.settled_hours()
    hours = round(float(seg.hours or 0), 2)
    left = round(sum(s.hours for s in rest), 2)
    if left < 0:
        # 不能截到 0 了事：截掉的那一截会在删扣减段时被「加回来」，账凭空变多
        # （加 2、扣 5 → 合计 0，删掉加的那段 → 截成 0，再删扣的那段 → 多出 3 小时）
        raise HTTPException(
            409, f"删掉这段后合计会变成 {left:g} 小时：它已经被后面的扣减用掉了，"
                 f"请先删掉扣减的那段")
    rec.drop_segment(seg)
    u = db.get(User, rec.user_id)
    # 这笔账本来就是手动加出来的，删空了就该消失，别留一条 0 小时的记录在表里
    if not rest:
        db.delete(rec)
    # 数值变了：本人得重新表个态，核准过的撤销核准
    revoked = hours_flow.reopen_record(db, act, rec if rest else None)
    audit_log(db, actor=user, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"删除手动时长：{u.name if u else '?'} {hours:g} 小时"
                      f"（{seg.label}）" + ("（原核准已撤销）" if revoked else ""),
              changes=[hours_flow.hours_change(
                  u, before, rec.settled_hours() if rest else None,
                  f"删除手动段 {hours:g}h：{seg.label}")])
    db.commit()
    return {"ok": True, "reapproval_required": revoked}


class HoursConfirmBody(BaseModel):
    items: list[dict] | None = None   # [{student_id, hours}] 指定部分志愿者并覆盖时长


@router.post("/activities/{activity_id}/hours/confirm")
def hours_confirm(activity_id: str, body: HoursConfirmBody | None = None,
                  db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    """确认时长（依据签到记录），幂等可重复执行。

    · 不带 items → 全部志愿者按签到算出来的数确认；
    · 带 items   → 只确认所选志愿者，时长以请求值为准（覆盖签到算出来的数）。

    确认只是把账算出来放在这儿，志愿者还看不到——要「核准」了才通知本人。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    if act.is_record():
        # 没有签到可依据：导进来的就是确认过的账，改数在「名单导入」里改
        raise HTTPException(409, "补记录活动的时长以导入的名单为准，无需确认；"
                                 "如需修改请到「名单导入」里改")
    ensure_hours_editable(db, act)

    # 重算要读现有的段与本人选的报酬方式，写回要按场次对齐签到段：先按 id 顺序
    # 把这场活动的记录行都锁住，让「读 → 重算 → 写回」整段排他。锁在读之前，
    # 不然这中间插进来的手动加减、本人确认会和这次重算交错
    hours_flow.lock_records(db, act.id)

    kept: list[str] = []
    changes: list[dict] = []
    revoked = False
    # 这一份签到账既用来出表格，也用来写段：算两遍的话，两遍之间签到变了，
    # 看到的和写进去的就不是一份
    checkin = checkin_segments(db, act)
    items = compute_hours(db, act, checkin)
    computed_segments = {user_id: info["segments"] for user_id, info in checkin.items()}

    def upsert(user_id: str, hours: float | None, *, force: bool = False,
               reason: str) -> None:
        """这一笔的签到段对齐到现算的结果；管理者点名给了数就按那个数定合计。

        手动补录的那几段（kind="manual"）不动：它们不是签到算出来的，重算时
        原样留着。本人给各段选的报酬方式在 checkin_segments 里按（场次, 岗位）
        带上了，对齐时一起写回去，所以「确认全部」不会把本人的选择抹掉。
        结算合计因此变了（含新记一笔）的，本人重新表态，核准过的撤销核准。
        """
        nonlocal revoked
        existing = hours_record_of(db, act.id, user_id)
        if existing is not None:
            # 采纳过申诉的记录不被「确认全部」推回计算值：那次改判是人判的
            settled = db.query(HoursAppeal).filter(
                HoursAppeal.record_id == existing.id,
                HoursAppeal.status == "accepted").first()
            if settled is not None and not force:
                u = db.get(User, user_id)
                kept.append(u.name if u else user_id)
                return
            rec = existing
        else:
            rec = HoursRecord(id=uid("hrs"), activity_id=act.id, user_id=user_id,
                              source="checkin", confirmed_by=user.id)
            db.add(rec)
        before = existing.settled_hours() if existing is not None else None
        _align_shift_segments(rec, computed_segments.get(user_id, []))
        # 签到段变了，跟着某一项走的调整段要重新对齐
        hours_flow.sync_rewards(db, rec, act=act)
        if hours is not None and rec.settled_hours() != HoursRecord.round_hours(hours):
            # 管理者给的数就是这一笔的结算合计：差额记成一段核定调整（见
            # HoursRecord.settle_to），改回签到算出的数时那段调整随之去掉。
            # 跟表上一样就什么也不动——「勾选几个人确认」发回来的就是表上那个数。
            # 先清劳务：差额落在志愿时长上，取整后的合计才恰好是给的数
            rec.clear_pay()
            rec.settle_to(hours, kind="override", label=OVERRIDE_LABEL,
                          date=_segment_day(rec, act))
        after = rec.settled_hours()
        if after != before:
            revoked = hours_flow.reopen_record(db, act, rec) or revoked
        if after != before or force:
            # 逐个点名确认的人都记，数没变的也记：点名本身就是一次人判；
            # 「确认全部」只记数变了的人，名单上几百个原样不动的人不必各占一行
            changes.append(hours_flow.hours_change(
                db.get(User, user_id), before, after, reason))

    chosen = (body.items if body else None) or []
    if chosen:
        # 同一个学号在一批里出现两次时只认最后一条：一笔账不能在一个请求里
        # 分成两笔写（库上「一人一场一笔」是唯一约束）
        targets: dict[str, float] = {}
        for it in chosen:
            sid = str(it.get("student_id") or "").strip()
            if not sid:
                raise HTTPException(400, "缺少学号")
            try:
                hours = float(it.get("hours"))
            except (TypeError, ValueError):
                raise HTTPException(400, f"学号 {sid} 的时长不是数字")
            if not math.isfinite(hours):
                raise HTTPException(400, f"学号 {sid} 的时长不是有效数字")
            if hours < 0:
                raise HTTPException(400, f"学号 {sid} 的时长不能为负数")
            u = resolve_student_id(db, sid)
            if u is None:
                raise HTTPException(404, f"学号 {sid} 不存在")
            if u.user_type == "teacher":
                raise HTTPException(400, "教师用户不参与志愿，不记时长")
            if not _enrolled(db, act, u):
                raise HTTPException(
                    400, f"{u.name}（{u.student_id}）没有报名这场活动，不能直接加时长；"
                         f"这类时长请在补记录活动里记")
            targets[u.id] = round(hours, 2)
        for uid_, h in targets.items():
            # 逐个点名改，就是人判的，照改
            upsert(uid_, h, force=True, reason="部分确认（以管理端填写为准）")
        count = len(targets)
        summary = f"部分确认 {count} 人志愿时长（以管理端填写为准）"
    else:
        if not items:
            raise HTTPException(400, "暂无签到数据，无法确认时长")
        # 未签退（码还开着）与码关了/过期后自动兜底的记录不在此列：时长存疑，
        # 需要管理者在表格里逐条核对数值后单独确认
        clear = [it for it in items
                 if not it["pending"] and not it["auto_checkout"]]
        review = [it for it in items if it not in clear]
        if not clear:
            raise HTTPException(
                400, f"{len(review)} 条记录未正常签退，时长待核，"
                     f"请在表格中逐条核对后确认")
        for it in clear:
            upsert(it["user"]["id"], None, reason="按签到签退记录确认")
        count = len(clear) - len(kept)
        summary = (f"确认 {count} 人志愿时长（依据签到签退记录）"
                   + (f"（{len(review)} 人未正常签退，时长待核未确认）"
                      if review else "")
                   + (f"（{'、'.join(kept)} 的时长由申诉改判过，保留不覆盖）"
                      if kept else "")
                   + (f"（{len(changes)} 人时长有变动）" if changes else ""))
    if revoked:
        summary += "；时长有变动，原核准已撤销，请重新核准"
    audit_log(db, actor=user, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=summary, changes=changes)
    db.commit()
    return {"ok": True, "count": count, "message": summary,
            "reapproval_required": revoked}


# ======================= 时长申诉 =======================

# ======================= 活动概况 =======================

@router.get("/activities/{activity_id}/overview")
def activity_overview(activity_id: str, db: OrmSession = Depends(db_session),
                      user: User = Depends(require_manager)):
    """活动管理页顶上那张概况卡：本活动的报名、签到、时长、违规一眼看完。

    口径：
    · 只算服务场次。培训/彩排不招人、不设名额（跟着服务场次的报名连带进来），
      算进来同一个人会被数两三遍。
    · 报名按人次（一条正式报名记录算一次，一人报两场算两次），另给去重人数；
      名额同 Shift.total_capacity（截止后分配的场次按占位岗位的整场名额）；
      候补 = 排队中 + 转正待确认，同 waitlist_rows。
    · 签到率 = 已签到的正式报名 / 已开始场次的正式报名（人次）。还没开始的
      场次不进分母，否则活动进行到一半，签到率看着永远偏低。
    · 未签退：「扫码计时」场次里签了到还没签退的人次。固定计时/不计时长的
      场次本来就不用签退，算进来全是假警报。
    · 时长：已入账（HoursRecord）里计入志愿时长的合计（选了劳务的段不算，
      见 HoursRecord.split），劳务另给 pay，同一套结算（settle_sums 的第二项），
      与活动汇总表的「劳务时数」一致；两个数不相加，用处不同；党校同学的照算
      （同数据总览，那是平台自己的数），另单独给出党校部分。approved 说明
      这笔账是否已经核准。
    · 锁定后退出：本活动服务场次里有过锁定后退出（cancel_type=locked）的人数。
    补记录活动没有场次与报名，只给名单人数、时长和违规。

    cards：下面的卡片按岗位合（场次在界面上已经消失，一个普通岗位一个看不见的
    场次）。同名岗位跨时段合成一张卡，slots 一个时段一行；统一分配的场次自成一张
    卡，positions 列它的岗位。每行的报名、候补、签到、未签退、锁定后退出口径
    同上面的全活动数，卡头 total 是各行之和。时长和违规不按时段拆：违规记录不挂
    场次，时长按人结算取整、核定与申诉的调整也不挂场次，拆开加不回总数。
    shifts 是改版前按场次的那份，留着给还没改过来的调用方。

    全部是按活动聚合的几条查询，条数不随人数、岗位数涨。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    t = now()

    party_ids = hours_flow.party_school_users(db, act.id)
    # 志愿时长那一半：按笔把两半各自求和交给 SQL（段上的 record_id 有索引），
    # 结算只走一处（HoursRecord.settle_sums），不在这儿另写一个取整——两处各写
    # 一个，界面上看到的和这张卡上的迟早差 0.5
    is_pay = HoursSegment.reward == "pay"
    ledger = (db.query(HoursRecord.user_id,
                       func.coalesce(func.sum(HoursSegment.hours).filter(~is_pay),
                                     0.0),
                       func.coalesce(func.sum(HoursSegment.hours).filter(is_pay),
                                     0.0))
              .outerjoin(HoursSegment, HoursSegment.record_id == HoursRecord.id)
              .filter(HoursRecord.activity_id == act.id)
              .group_by(HoursRecord.id, HoursRecord.user_id).all())
    roster = len(ledger)
    settled = [(u, *HoursRecord.settle_sums(volunteer, paid))
               for u, volunteer, paid in ledger]
    total = sum(c for _u, c, _p in settled)
    pay_total = sum(p for _u, _c, p in settled)
    party_total = sum(c for u, c, _p in settled if u in party_ids)
    violations = (db.query(func.count(ViolationRecord.id))
                  .filter(ViolationRecord.activity_id == act.id).scalar())
    out = {"record": act.is_record(),
           "hours": {"total": round(total, 2), "party_school": round(party_total, 2),
                     "pay": round(pay_total, 2),
                     "records": roster,
                     "approved": act.hours_approved_at is not None,
                     "locked": act.hours_locked_at is not None},
           "violations": violations}
    if act.is_record():
        out["roster"] = roster
        return out

    shifts = (db.query(Shift).options(selectinload(Shift.positions))
              .filter(Shift.activity_id == act.id, Shift.kind == "service")
              .order_by(Shift.sort, Shift.start_time).all())
    occ = Occupancy(db, act.id)
    service = and_(Enrollment.shift_id == Shift.id, Shift.kind == "service")
    enrolled = Enrollment.status == "enrolled"
    people, applied, locked_quit = (
        db.query(func.count(func.distinct(Enrollment.user_id)).filter(enrolled),
                 func.count(Enrollment.id).filter(Enrollment.status == "applied"),
                 func.count(func.distinct(Enrollment.user_id))
                 .filter(Enrollment.cancel_type == "locked"))
        .join(Shift, service).filter(Enrollment.activity_id == act.id).one())
    # 应到：已开始的服务场次里的正式报名；签到记录按（人, 场次）对上
    signed = and_(CheckinRecord.shift_id == Enrollment.shift_id,
                  CheckinRecord.user_id == Enrollment.user_id)
    due, arrived = (
        db.query(func.count(func.distinct(Enrollment.id)),
                 func.count(func.distinct(Enrollment.id))
                 .filter(CheckinRecord.id.isnot(None)))
        .join(Shift, service).outerjoin(CheckinRecord, signed)
        .filter(Enrollment.activity_id == act.id, enrolled,
                Shift.start_time <= t).one())
    open_out = (db.query(func.count(CheckinRecord.id))
                .join(Shift, CheckinRecord.shift_id == Shift.id)
                .filter(CheckinRecord.activity_id == act.id,
                        Shift.kind == "service", Shift.hours_mode == "checkin",
                        CheckinRecord.checkout_at.is_(None)).scalar())
    # 同样几项按场次分组再取一遍，给卡片里每个时段一行用
    due_by = {sid: (n, k) for sid, n, k in (
        db.query(Enrollment.shift_id, func.count(func.distinct(Enrollment.id)),
                 func.count(func.distinct(Enrollment.id))
                 .filter(CheckinRecord.id.isnot(None)))
        .join(Shift, service).outerjoin(CheckinRecord, signed)
        .filter(Enrollment.activity_id == act.id, enrolled,
                Shift.start_time <= t)
        .group_by(Enrollment.shift_id).all())}
    open_by = dict(db.query(CheckinRecord.shift_id, func.count(CheckinRecord.id))
                   .join(Shift, CheckinRecord.shift_id == Shift.id)
                   .filter(CheckinRecord.activity_id == act.id,
                           Shift.kind == "service", Shift.hours_mode == "checkin",
                           CheckinRecord.checkout_at.is_(None))
                   .group_by(CheckinRecord.shift_id).all())
    quit_by = dict(db.query(Enrollment.shift_id,
                            func.count(func.distinct(Enrollment.user_id)))
                   .filter(Enrollment.activity_id == act.id,
                           Enrollment.cancel_type == "locked")
                   .group_by(Enrollment.shift_id).all())

    rows = []
    for g in shifts:
        cap = g.total_capacity()
        holder = g.placeholder()
        positions = []
        for p in g.real_positions():
            n = occ.position_occupied(p.id)
            positions.append({"id": p.id, "name": p.name, "group": p.group_name,
                              "enrolled": occ.position_enrolled(p.id),
                              "occupied": n, "quota": p.quota,
                              "waitlist": occ.position_wait(p.id),
                              "paused": p.enroll_paused,
                              "locked": p.list_locked,
                              "full": n >= p.quota})
        rows.append({"id": g.id, "name": g.name, "time": g.span_text(),
                     "periods": [p.out() for p in g.sorted_periods()],
                     "mode": g.mode, "started": g.start_time <= t,
                     "enrolled": occ.shift_enrolled(g.id),
                     "occupied": occ.shift_occupied(g.id),
                     "capacity": cap, "waitlist": occ.shift_wait(g.id),
                     "paused": g.enroll_paused,
                     "locked": shift_locked(g),
                     "full": cap > 0 and occ.shift_occupied(g.id) >= cap,
                     # 截止后分配的场次：还在占位岗位里、没分到岗位的人
                     "unassigned": occ.position_enrolled(holder.id) if holder else 0,
                     "positions": positions})
    cards = _overview_cards(shifts, rows, due_by, open_by, quit_by)
    out.update({
        "enroll": {"count": sum(r["enrolled"] for r in rows), "people": people,
                   "capacity": sum(r["capacity"] for r in rows),
                   "occupied": sum(r["occupied"] for r in rows),
                   "waitlist": sum(r["waitlist"] for r in rows),
                   "applied": applied},
        "checkin": {"due": due, "arrived": arrived,
                    "rate": round(arrived / due, 4) if due else None,
                    "not_checked_out": open_out},
        "locked_quit": locked_quit,
        # 订阅了报名开始提醒的人数：开抢前预估热度用
        "subscribers": db.query(func.count(ActivitySubscription.id))
                         .filter(ActivitySubscription.activity_id == act.id)
                         .scalar(),
        "reg_started": reg_started(act.reg_start, now()),
        "shifts": rows,
        "cards": cards})
    return out


# 卡头把各时段一行加起来的几项
_CARD_SUMS = ("enrolled", "occupied", "capacity", "waitlist", "due", "arrived",
              "not_checked_out", "locked_quit")


def _overview_cards(shifts: list[Shift], rows: list[dict], due_by: dict,
                    open_by: dict, quit_by: dict) -> list[dict]:
    """概览的卡片：同名岗位跨时段合一张，统一分配的场次一张（见 activity_overview）。

    rows 是按场次算好的那份（与 shifts 一一对应），这里只重新分组、补上按场次
    分组查出来的签到几项，不再查库。卡片按第一个时段的开始时间排。
    """
    by_id = {r["id"]: r for r in rows}
    cards: list[dict] = []
    merged: dict[str, dict] = {}
    for g in sorted(shifts, key=lambda g: (g.start_time or datetime.max, g.sort)):
        r = by_id[g.id]
        due, arrived = due_by.get(g.id, (0, 0))
        slot = {"shift_id": g.id, "position_id": None, "time": r["time"],
                "periods": r["periods"], "started": r["started"],
                "enrolled": r["enrolled"], "occupied": r["occupied"],
                "capacity": r["capacity"], "waitlist": r["waitlist"],
                "due": due, "arrived": arrived,
                "rate": round(arrived / due, 4) if due else None,
                "not_checked_out": open_by.get(g.id, 0),
                "locked_quit": quit_by.get(g.id, 0),
                "paused": r["paused"], "locked": r["locked"], "full": r["full"]}
        real = r["positions"]
        if g.needs_assign() or len(real) > 1:
            # 统一分配（老数据里一个场次挂好几个岗位的也这样）：一张卡，列岗位
            cards.append({"key": g.id, "kind": "assign" if g.needs_assign() else "shift",
                          "name": g.name, "group": "", "slots": [slot],
                          "unassigned": r["unassigned"], "positions": real})
            continue
        p = real[0] if real else None
        slot["group"] = p["group"] if p else ""
        if p:
            slot["position_id"] = p["id"]
            # 暂停、锁定场次和岗位各有一个开关，哪个开着这个时段都算
            slot["paused"] = slot["paused"] or p["paused"]
            slot["locked"] = slot["locked"] or p["locked"]
        name = p["name"] if p else g.name
        card = merged.get(name)
        if card is None:
            card = merged[name] = {"key": f"position:{name}", "kind": "position",
                                   "name": name, "group": "",
                                   "slots": [], "unassigned": 0, "positions": []}
            cards.append(card)
        card["slots"].append(slot)
    for card in cards:
        slots = card["slots"]
        # 卡头的组名只在各时段同属一个岗位组时才写；不一样时卡头只写岗位名，
        # 组名留在每个时段那一行（slot["group"]），免得卡头只显示第一个时段的组
        groups = {x.get("group", "") for x in slots}
        if card["kind"] == "position":
            card["group"] = groups.pop() if len(groups) == 1 else ""
        total = {k: sum(x[k] for x in slots) for k in _CARD_SUMS}
        total["rate"] = (round(total["arrived"] / total["due"], 4)
                         if total["due"] else None)
        total["full_slots"] = sum(1 for x in slots if x["full"])
        card["total"] = total
        card["full"] = all(x["full"] for x in slots)
    return cards


@router.get("/activities/{activity_id}/hours-appeals")
def list_appeals(activity_id: str, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    rows = (db.query(HoursAppeal)
            .filter(HoursAppeal.activity_id == activity_id)
            .order_by(HoursAppeal.status.desc(),
                      HoursAppeal.created_at.desc()).all())
    out = []
    for a in rows:
        u = db.get(User, a.user_id)
        rec = db.get(HoursRecord, a.record_id)
        out.append({"id": a.id, "status": a.status, "label": a.status_label(),
                    "name": u.name if u else "?",
                    "student_id": u.student_id if u else "",
                    "old_hours": a.old_hours, "claimed_hours": a.claimed_hours,
                    "current_hours": rec.settled_hours() if rec else None,
                    "locked": act.hours_locked(),
                    "reason": a.reason, "reply": a.reply,
                    "final_hours": a.final_hours,
                    "created_at": iso(a.created_at)})
    return out


class ResolveAppealBody(BaseModel):
    accept: bool
    # 可改判成第三个数，留空则按申报值。NaN/inf 挡在这一层：它会一路混进
    # 时长比较和格式化，落库后每个返回这笔账的接口都序列化不出 JSON。
    hours: float | None = Field(default=None, allow_inf_nan=False)
    # 理由必填：采纳的写进这笔调整的说明（明细里解释这个数为什么改），
    # 驳回的随结果发给本人。两种都随通知发给本人
    reply: str = Field(default="", max_length=500)


@router.post("/hours-appeals/{appeal_id}/resolve")
def resolve_appeal(appeal_id: str, body: ResolveAppealBody,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """采纳或驳回一条时长申诉。采纳即改写时长，全程留痕并回告本人。"""
    a = db.get(HoursAppeal, appeal_id)
    if a is None:
        raise HTTPException(404, "申诉不存在")
    ensure_activity_manager(db, user, a.activity_id)
    ensure_hours_editable(db, _act(db, a.activity_id))
    if a.status != "pending":
        raise HTTPException(409, f"该申诉已{a.status_label()}")
    rec = db.get(HoursRecord, a.record_id)
    if rec is None:
        raise HTTPException(404, "对应的时长记录已不存在")
    act = _act(db, a.activity_id)
    who = db.get(User, a.user_id)
    reason = body.reply.strip()
    if not reason:
        raise HTTPException(400, "请填写理由")
    if body.accept and len(reason) > APPEAL_REASON_MAX:
        raise HTTPException(400, f"采纳理由不超过 {APPEAL_REASON_MAX} 字")

    if body.accept:
        # 采纳要改这一笔的段：先把这一行锁住再读改写，免得和本人确认、名单导入
        # 互相盖掉刚写的段
        db.refresh(rec, with_for_update=True)
        hours = a.claimed_hours if body.hours is None else round(body.hours, 2)
        if hours <= 0:
            raise HTTPException(400, "时长必须大于 0")
        before = rec.settled_hours()
        rec.confirmed_by = user.id
        # 改判后本人对着新数重新确认、重新选报酬方式（核准不撤销：申诉本来就
        # 发生在核准之后，改判是这段时间里该做的事）。先清劳务：差额落在志愿
        # 时长上，取整后的合计才恰好是改判的数，也不会把志愿那一半扣成负数
        rec.confirmed_at = None
        rec.clear_pay()
        label = APPEAL_PREFIX + reason
        if act.is_record():
            # 补记录的一笔只有导入那一段：段上的数跟着改，名单里看到的才是新值。
            # 导入段的说明就是名单的「备注」，理由写在那儿，名单上看得出这个数
            # 是改判过的；之后再导入覆盖这个人，备注跟着导入的那一版走
            seg = next((s for s in rec.live_segments() if s.kind == "import"), None)
            if seg is None:
                raise HTTPException(409, "这条记录没有导入明细，"
                                         "请到「名单导入」里重新导入")
            seg.refill(hours=hours, label=label)
        else:
            # 改判说的是「这一笔就是这么多」：差额记成一段申诉改判，签到段上的
            # 原始值不动——动了它，明细就解释不了这个数是从哪来的。同一笔只有一段
            # 申诉改判，再采纳一次就按新的数和新的理由改写它
            rec.settle_to(hours, kind="appeal", label=label,
                          date=_segment_day(rec, act))
        # 核准着的时候，改判通知里写着新数和截止时间：之后按这个数判断变没
        # 变，本人对着它重新确认过、之后没再变的，再核准时不打扰。核准已经
        # 撤销时通知里没有截止时间，approved_hours 留空，再核准时照样通知他
        if act.hours_approved_at is not None:
            rec.approved_hours = rec.settled_hours()
        a.final_hours = hours
        a.status = "accepted"
        summary = (f"采纳 {who.name if who else ''} 的时长申诉："
                   f"{before:g}h → {hours:g}h（申报 {a.claimed_hours:g}h）")
        changes = [hours_flow.hours_change(
            who, before, rec.settled_hours(),
            f"采纳时长申诉（申报 {a.claimed_hours:g}h）")]
    else:
        changes = []
        a.status = "rejected"
        summary = (f"驳回 {who.name if who else ''} 的时长申诉"
                   f"（申报 {a.claimed_hours:g}h，维持 {rec.settled_hours():g}h）")
    a.reply = reason
    a.handled_by = user.id
    a.handled_at = now()

    if who is not None:
        # 采纳后数变了：请本人重新确认；这一笔里有可选劳务的岗位才提报酬方式
        again = ""
        if body.accept:
            again = "\n请重新确认时长" + (
                "并重新选择报酬方式（志愿时长或劳务）"
                if hours_flow.has_pay_choice(db, rec) else "")
            again += (f"，{act.appeal_deadline:%Y-%m-%d %H:%M} 前未确认默认记为志愿时长。"
                      if act.appeal_deadline else "。")
        msgcenter.send_user(
            db, who, "custom", data={"route": "hours"},
            title=f"时长申诉{'已采纳' if body.accept else '未采纳'}｜{act.title}",
            content=(f"您对「{act.title}」时长的申诉已处理。\n"
                     f"结果：{'采纳' if body.accept else '未采纳'}，"
                     f"当前时长 {rec.settled_hours():g} 小时。"
                     + again
                     + f"\n理由：{a.reply}"))
    audit_log(db, actor=user, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=summary + f"（理由：{a.reply}）",
              changes=changes)
    db.commit()
    return {"ok": True, "status": a.status, "hours": rec.settled_hours()}


@router.post("/activities/{activity_id}/hours/approve")
def hours_approve(activity_id: str, body: ApproveHoursBody,
                  db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    """确认核准时长：把账定下来，逐个通知本人，并给一段确认/申诉时间。

    截止之前志愿者要么确认无误（顺带选志愿时长还是劳务），要么提申诉；
    到点没表态的按「没问题 + 志愿时长」处理，定时任务自动提交校青协审批，
    通过即锁定，活动落「待外联确认」。
    有人申诉就通知管理者，采纳、驳回各自通知本人，不撤销核准。核准之后
    只能改截止时间（见 hours_deadline）；改了谁的时长，核准自动撤销
    （hours.revoke_approval），再核准时只惊动数值变过、或者申诉后还没重新
    确认的人，别人的确认照旧有效。

    「通知过」看每条记录的 approved_hours（通知时记下的数值）：补记录活动
    改名单会撤销活动级核准，但留着没改到的人的 approved_hours（见
    hours.revoke_approval），重新核准时同样只通知变了的人。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id, for_update=True)
    ensure_hours_editable(db, act)
    if act.status != "finished":
        raise HTTPException(409, "活动结束后才能核准时长")
    if act.hours_approved_at is not None:
        # 核准着再核准一遍，只会把申诉过、已经重新确认的人再惊动一次；
        # 要延期用「修改确认截止时间」，要改数就改，改了核准自动撤销
        raise HTTPException(409, "时长已核准，如需延长请修改确认截止时间")
    deadline = _parse_deadline(body.appeal_deadline)
    rows = (db.query(HoursRecord)
            .filter(HoursRecord.activity_id == act.id).all())
    if not rows:
        # 一条时长都没有的活动没什么可申诉的，直接结账；志愿北京那边也没有
        # 可录的，不必推外联确认，活动直接完成
        hours_flow.lock_hours(db, act, user, "没有任何时长记录，核准时直接锁定",
                              to_liaison=False)
        db.commit()
        return {"ok": True, "locked": True, "count": 0,
                "message": "本活动没有时长记录，已直接锁定，活动已完成"}

    act.hours_approved_at = now()
    act.appeal_deadline = deadline
    notified = 0
    for r in rows:
        # 申诉后还没重新确认的人，撤销核准时已经清掉了 approved_hours
        fresh = (r.approved_hours is None
                 or r.approved_hours != r.settled_hours())
        if not fresh:
            continue          # 通知过这个数值、没变：不打扰
        r.approved_hours = r.settled_hours()
        r.confirmed_at = None
        u = db.get(User, r.user_id)
        if u is None:
            continue
        notified += 1
        # 有能选劳务的地方才需要选报酬方式（见 hours.choices），别人不必看到这一句
        pay_line = PAY_LINE if hours_flow.has_pay_choice(db, r) else ""
        # 点开去「我的志愿时长」而不是活动详情：要确认/要申诉的那笔账在那儿，
        # 活动详情页上看不到本人在这个活动里有多少时长
        msgcenter.send_user(
            db, u, "hours_approved", data={"route": "hours"},
            activity=act.title, hours=f"{r.settled_hours():g}",
            deadline=f"{deadline:%Y-%m-%d %H:%M}", pay_line=pay_line)
    audit_log(db, actor=user, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=(f"核准志愿时长，通知 {notified} 人，"
                       f"确认/申诉截止 {deadline:%Y-%m-%d %H:%M}"))
    db.commit()
    return {"ok": True, "locked": False, "count": notified,
            "message": f"已核准并通知 {notified} 人，"
                       f"{deadline:%Y-%m-%d %H:%M} 前无人申诉即自动锁定"}


# 时长通知里提报酬方式的那一句：这一笔里有能选劳务的地方才加（见
# hours.has_pay_choice）。核准、提醒、改截止时间三种通知用同一句
PAY_LINE = "\n请在「报酬方式」中选择「志愿时长」或「劳务」，超时未确认默认选择「志愿时长」。"


def _appealing_users(db: OrmSession, act: Activity) -> set[str]:
    """这场活动里申诉还没处理完的人：他们在等结果，提醒和重新核准都不该
    催他们确认。"""
    return {uid_ for (uid_,) in db.query(HoursAppeal.user_id)
            .filter(HoursAppeal.activity_id == act.id,
                    HoursAppeal.status == "pending").all()}


# 「提醒未确认的人」两次之间至少隔这么久：防连点把同一条提醒发好几遍
REMIND_GAP = timedelta(minutes=30)


def _remind_targets(db: OrmSession, act: Activity) -> list[HoursRecord]:
    """该提醒确认时长的那几笔：收到过核准通知（approved_hours 有值）、还没
    确认、也没有申诉挂着的。"""
    pending = _appealing_users(db, act)
    return [r for r in db.query(HoursRecord)
            .filter(HoursRecord.activity_id == act.id,
                    HoursRecord.approved_hours.isnot(None),
                    HoursRecord.confirmed_at.is_(None)).all()
            if r.user_id not in pending]


def _remind_block(db: OrmSession, act: Activity) -> str:
    """提醒按钮现在为什么不能点；空串 = 能点。锁定、审核中由
    ensure_hours_editable 另外挡。"""
    if act.hours_approved_at is None or act.appeal_deadline is None:
        return "请先核准时长"
    if act.appeal_deadline <= now():
        return "确认截止时间已过"
    if act.hours_reminded_at and act.hours_reminded_at + REMIND_GAP > now():
        nxt = act.hours_reminded_at + REMIND_GAP
        return (f"{REMIND_GAP.seconds // 60} 分钟内仅可提醒一次，"
                f"{nxt:%H:%M} 后可再次提醒")
    return ""


@router.post("/activities/{activity_id}/hours/remind")
def hours_remind(activity_id: str, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """截止前手动提醒还没确认时长的志愿者，内容带确认截止时间。

    不改任何确认状态，也不动截止时间：要延长截止用「重新核准」。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id, for_update=True)
    ensure_hours_editable(db, act)
    block = _remind_block(db, act)
    if block:
        raise HTTPException(409, block)
    targets = _remind_targets(db, act)
    if not targets:
        raise HTTPException(409, "志愿者均已确认")
    deadline = f"{act.appeal_deadline:%Y-%m-%d %H:%M}"
    sent = 0
    for r, u, pay_line in _remind_rows(db, targets):
        sent += 1
        msgcenter.send_user(
            db, u, "hours_remind", data={"route": "hours"},
            activity=act.title, hours=f"{r.settled_hours():g}",
            deadline=deadline, pay_line=pay_line)
    act.hours_reminded_at = now()
    audit_log(db, actor=user, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"提醒 {sent} 位未确认时长的志愿者，确认截止 {deadline}")
    db.commit()
    return {"ok": True, "count": sent}


def _remind_rows(db: OrmSession, targets: list[HoursRecord]):
    """要发确认提醒的 (记录, 本人, 报酬方式那一句)。"""
    for r in targets:
        u = db.get(User, r.user_id)
        if u is None:
            continue
        yield r, u, PAY_LINE if hours_flow.has_pay_choice(db, r) else ""


class DeadlineBody(BaseModel):
    appeal_deadline: str = Field(max_length=40)


@router.post("/activities/{activity_id}/hours/deadline")
def hours_deadline(activity_id: str, body: DeadlineBody,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """核准之后改确认截止时间：只改时间，不动谁的确认。

    新时间通知给还没确认、也没有申诉挂着的人；已经确认的不打扰。截止过了
    但还没提交审核（比如申诉还挂着）也能改，给晚处理的申诉留出重新确认的
    时间。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id, for_update=True)
    ensure_hours_editable(db, act)
    if act.hours_approved_at is None:
        raise HTTPException(409, "请先核准时长")
    if not body.appeal_deadline.strip():
        raise HTTPException(400, "请选择确认截止时间")
    deadline = _parse_deadline(body.appeal_deadline)
    before = act.appeal_deadline
    act.appeal_deadline = deadline
    text = f"{deadline:%Y-%m-%d %H:%M}"
    sent = 0
    for r, u, pay_line in _remind_rows(db, _remind_targets(db, act)):
        sent += 1
        msgcenter.send_user(
            db, u, "hours_deadline_changed", data={"route": "hours"},
            activity=act.title, hours=f"{r.settled_hours():g}",
            deadline=text, pay_line=pay_line)
    was = f"{before:%Y-%m-%d %H:%M}" if before else "未设"
    audit_log(db, actor=user, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=(f"修改确认截止时间：{was} → {text}，"
                       f"通知 {sent} 位未确认的志愿者"))
    db.commit()
    return {"ok": True, "count": sent, "appeal_deadline": iso(deadline)}


class LockHoursBody(BaseModel):
    note: str = ""
    # 志愿北京上的活动名称，至少一个；不传就用之前存过的（审核页签里可以先填）
    vb_names: list[str] | None = None


def save_vb_names(db: OrmSession, act: Activity, user: User, raw) -> list[str]:
    """校验并存下志愿北京活动名称，有变化才记审计。不提交事务。"""
    try:
        names = liaison.clean_vb_names(raw)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    if names != list(act.vb_names or []):
        before = liaison.names_text(act.vb_names) or "（未填）"
        act.vb_names = names
        audit_log(db, actor=user, action="vb_confirm", target_type="activity",
                  target_id=act.id, target_label=act.title, activity_id=act.id,
                  summary=f"志愿北京活动名称：{before} → {liaison.names_text(names)}")
    return names


def vb_names_block(db: OrmSession, act: Activity) -> str:
    """志愿北京名称现在能不能改（提交时长审核之前随时改）；空串 = 能改。
    锁定之后被外联退回，走「重提」，不走这里。"""
    if act.hours_locked():
        return "时长已锁定，志愿北京活动名称只能在外联退回后重新提交"
    if hours_flow.pending_lock(db, act.id) is not None:
        return "时长正在等待审核，审核期间不能修改志愿北京活动名称"
    return ""


@router.post("/activities/{activity_id}/hours/lock-request")
def hours_lock_request(activity_id: str, body: LockHoursBody | None = None,
                       db: OrmSession = Depends(db_session),
                       user: User = Depends(require_manager)):
    """提前提交锁定审批。不等申诉期满、有申诉没处理，都由管理者判断。"""
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id, for_update=True)
    ensure_hours_editable(db, act)
    if act.status != "finished":
        raise HTTPException(409, "活动结束后才能提交时长审核")
    if act.hours_approved_at is None:
        raise HTTPException(409, "请先核准时长")
    # 二级团体活动的时长要凭盖章立项书和盖章结项书报批，缺一份都不往上送
    missing = liaison.missing_stamped(db, act)
    if missing:
        raise HTTPException(400, f"二级团体活动须先上传{'和'.join(missing)}，才能提交时长审核")
    # 志愿北京活动名称随时长一起报：审的人看得到，锁定后推给志愿北京对接部门
    save_vb_names(db, act, user,
                   body.vb_names if body and body.vb_names is not None
                   else act.vb_names)
    pending = (db.query(HoursAppeal)
               .filter(HoursAppeal.activity_id == act.id,
                       HoursAppeal.status == "pending").count())
    note = (body.note.strip() if body and body.note else "")
    reason = "管理者提交" + (f"（{note}）" if note else "")
    if pending:
        reason += f"；{pending} 条申诉未处理"
    req = hours_flow.submit_lock(db, act, user, reason)
    _notify_lock_approvers(db, act, user.name, reason)
    db.commit()
    return {"ok": True, "id": req.id if req else "", "pending_appeals": pending}


def _notify_lock_approvers(db: OrmSession, act: Activity, who: str,
                           reason: str) -> None:
    for approver in _hours_notify_targets(db, act):
        notify(db, approver, f"志愿活动结项审批｜{act.title}",
               f"{who}提交了「{act.title}」的志愿时长，等待校青协结项审核。\n"
               f"说明：{reason}\n志愿北京活动名称：{liaison.names_text(act.vb_names)}\n"
               f"通过后时长锁定，名称推给{liaison.vb_dept_name(db)}确认；"
               f"驳回则退回管理者修改。\n请到「活动审批」处理。",
               data={"activity_id": act.id, "route": "approvals"})


class UnlockRequestBody(BaseModel):
    reason: str


@router.post("/activities/{activity_id}/hours/unlock-request")
def request_unlock(activity_id: str, body: UnlockRequestBody,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """锁定之后要改时长，报归口部长审批。"""
    ensure_activity_manager(db, user, activity_id)
    # 「有没有挂着一条」的判断得在锁里做，两次连点才不会各插一条
    act = _act(db, activity_id, for_update=True)
    if not act.hours_locked():
        raise HTTPException(409, "时长尚未锁定，可直接修改")
    reason = body.reason.strip()
    if len(reason) < 5:
        raise HTTPException(400, "请写明修改内容与原因（至少 5 个字）")
    if (db.query(HoursRequest)
            .filter(HoursRequest.activity_id == act.id,
                    HoursRequest.kind == "unlock",
                    HoursRequest.status == "pending").first()):
        raise HTTPException(409, "已有一条解锁申请在审批中")
    req = HoursRequest(id=uid("hrq"), activity_id=act.id, kind="unlock",
                       reason=reason, requested_by=user.id)
    db.add(req)
    audit_log(db, actor=user, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"申请解锁时长：{reason}")
    for approver in _hours_notify_targets(db, act):
        notify(db, approver, f"志愿时长解锁申请｜{act.title}",
               f"{user.name} 申请解锁「{act.title}」已锁定的志愿时长。\n"
               f"理由：{reason}\n请到「活动审批」处理。",
               data={"activity_id": act.id, "route": "approvals"})
    db.commit()
    return {"ok": True, "id": req.id}


class HoursDecideBody(BaseModel):
    approve: bool
    reply: str = ""


@router.post("/hours-requests/{request_id}/decide")
def decide_hours_request(request_id: str, body: HoursDecideBody,
                         db: OrmSession = Depends(db_session),
                         user: User = Depends(require_manager)):
    """归口部长（或会长团/管理员）拍板锁不锁、解不解。

    锁定通过 = 这场活动的时长经校青协审核，就此封账、活动落「待外联确认」，
    志愿北京活动名称推给志愿北京对接部门（外联确认后才算已完成）；驳回则解冻，
    管理者改完重新核准，再提交一次。
    解锁通过 = 回到「已结束」：不管此前停在待外联确认还是已完成，账重新
    打开就回到结账之前。志愿北京确认是时长之后的附加步骤，解锁不动它：已经
    确认的继续有效，重新锁定、名称没变的直接回到「已完成」。
    通过可以附意见（选填），驳回必须写理由；意见随通知发给申请人。
    """
    req = db.get(HoursRequest, request_id)
    if req is None:
        raise HTTPException(404, "申请不存在")
    # 先锁活动（与核准、提交审批同一个加锁顺序），再拿锁把人读一遍：并发点两次
    # 「通过」时只有一个请求能看到 pending，另一个进来时已经是已同意/已驳回
    act = _act(db, req.activity_id, for_update=True)
    req = (db.query(HoursRequest)
           .filter(HoursRequest.id == request_id)
           .populate_existing().with_for_update().one_or_none())
    if req.status != "pending":
        raise HTTPException(409, f"该申请{req.status_label()}")
    if user.id not in {u.id for u in _hours_approvers(db, act)}:
        raise HTTPException(403, f"只有归口部门的部长可以处理时长{req.kind_label()}申请")
    reply = body.reply.strip()
    if not body.approve and len(reply) < 2:
        raise HTTPException(400, "驳回时须填写理由")
    # 自己提的申请自己拍板：审批记录和意见里都标出来，事后看得出是本人批的
    self_review = req.requested_by == user.id
    prefix = "【本人审批】" if self_review else ""
    # 先拼再截：截在前面会把标记吃掉，落库的意见就看不出是本人批的
    marked_reply = (f"{prefix}{reply}")[:512]
    req.status = "approved" if body.approve else "rejected"
    req.reply, req.handled_by, req.handled_at = marked_reply, user.id, now()
    if body.approve and req.kind == "lock":
        hours_flow.lock_hours(db, act, user, f"校青协审核通过（{req.reason}）")
    elif body.approve:
        act.hours_locked_at = None
        act.status = "finished"
    audit_log(db, actor=user, action="hours_confirm", target_type="hours",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=prefix + (f"同意{req.kind_label()}时长（{req.reason}）"
                                + (f"（意见：{reply}）" if reply else "")
                                if body.approve
                                else f"驳回时长{req.kind_label()}申请：{reply}"))
    requester = db.get(User, req.requested_by)
    if requester is not None:
        what = "志愿活动结项" if req.kind == "lock" else "志愿时长解锁"
        notify(db, requester,
               f"{what}{'已通过' if body.approve else '未通过'}｜{act.title}",
               _decide_text(db, act, req, body.approve, marked_reply),
               data={"activity_id": act.id, "route": "manage", "tab": "hours"})
    db.commit()
    return {"ok": True, "status": req.status}


def _decide_text(db: OrmSession, act: Activity, req, approve: bool,
                 reply: str) -> str:
    what = "志愿活动结项" if req.kind == "lock" else "志愿时长解锁"
    if not approve:
        return (f"{what}申请未通过。意见：{reply}\n"
                + ("请修改后重新核准，再提交一次审批。" if req.kind == "lock"
                   else "如仍需修改，请补充说明后重新申请。"))
    tail = f"\n审批意见：{reply}" if reply else ""
    if req.kind == "lock":
        if act.status == "completed":
            return f"「{act.title}」的志愿时长已通过校青协审核并锁定，活动已完成。{tail}"
        names = liaison.names_text(act.vb_names)
        last = liaison.latest_vb_confirm(db, act.id)
        if last is not None and last.status == "returned":
            nxt = (f"志愿北京活动名称{names}此前被{liaison.vb_dept_name(db)}退回，"
                   f"请到「审核」页签修改后重新提交，"
                   f"外联确认后活动即标记为已完成。")
        else:
            nxt = (f"志愿北京活动名称{names}已推给{liaison.vb_dept_name(db)}，"
                   f"外联在志愿北京核对确认后活动即标记为已完成。")
        return f"「{act.title}」的志愿时长已通过校青协审核并锁定。\n{nxt}{tail}"
    return f"「{act.title}」的时长已解锁，修改后请重新核准。{tail}"


@router.get("/activities/{activity_id}/hours-requests")
def activity_hours_requests(activity_id: str, db: OrmSession = Depends(db_session),
                            user: User = Depends(require_manager)):
    """这场活动所有的时长审核（锁定与解锁），新的在前。给活动管理页「审核」
    页签看：提交在「时长管理」里点，审到哪一步、谁批的、意见是什么在这里看。
    管理者与这场活动的时长审批人都能看。"""
    act = _act(db, activity_id)
    approvers = _hours_approvers(db, act)
    if user.id not in {u.id for u in approvers}:
        ensure_activity_manager(db, user, activity_id)
    rows = (db.query(HoursRequest)
            .filter(HoursRequest.activity_id == act.id)
            .order_by(HoursRequest.created_at.desc()).all())

    def name(uid_):
        u = db.get(User, uid_) if uid_ else None
        return u.name if u else ""
    dept = db.get(Department, act.approval_dept_id) if act.approval_dept_id else None
    heads = liaison.dept_heads(db, dept.id) if dept else []
    head_names = "、".join(h.name for h in heads)
    duty = liaison.on_duty(db, dept)
    return {
        "department": dept.name if dept else "",
        # 等谁处理：启用值班的部门是值班人，否则是部长（会长团、管理员也能批）
        "handler": (f"{duty.name}（值班）" if duty
                    else (f"{head_names}（部长）" if head_names else "")),
        "locked_at": iso_of(act.hours_locked_at),
        "items": [{
            "id": r.id, "kind": r.kind, "kind_label": r.kind_label(),
            "status": r.status, "status_label": r.status_label(),
            "reason": r.reason, "reply": r.reply,
            "requested_by": name(r.requested_by) or "系统",
            "created_at": iso(r.created_at),
            "handled_by": name(r.handled_by),
            "handled_at": iso_of(r.handled_at),
            # 申请人自己批的：前端把这条标成「本人审批」
            "self_review": bool(r.handled_by and r.handled_by == r.requested_by),
        } for r in rows],
    }


@router.get("/hours-requests")
def my_hours_requests(db: OrmSession = Depends(db_session),
                      user: User = Depends(require_manager)):
    """待我处理的时长审批（锁定与解锁），挂在「活动审批」页上。"""
    rows = (db.query(HoursRequest, Activity)
            .join(Activity, HoursRequest.activity_id == Activity.id)
            .filter(HoursRequest.status == "pending")
            .order_by(HoursRequest.created_at).all())
    out = []
    for req, act in rows:
        if user.id not in {u.id for u in _hours_approvers(db, act)}:
            continue
        who = db.get(User, req.requested_by)
        out.append({"id": req.id, "kind": req.kind,
                    "kind_label": req.kind_label(), "activity_id": act.id,
                    "activity_title": act.title, "reason": req.reason,
                    # 归口外联的才有结项材料，「结项通过 / 不通过」常用语只给它们
                    "external": liaison.is_external(db, act),
                    # 不公开的补记录活动在志愿者端没有详情页：前端据此决定标题能否点开
                    "record_only": act.is_record(),
                    "vb_names": (list(act.vb_names or []) if req.kind == "lock"
                                 else []),
                    # 盖章材料就在这张卡片上给：审批人多半不是这场活动的管理者，
                    # 进不了活动管理页，别处看不到要审的东西
                    "files": [{"label": liaison.SLOTS[s], "id": f.id, "title": f.title}
                              for s in liaison.STAMPED_SLOTS
                              if (f := liaison.project_file(db, act.id, s))],
                    "requested_by": who.name if who else "系统",
                    "self_review": req.requested_by == user.id,
                    "created_at": iso(req.created_at)})
    return out
