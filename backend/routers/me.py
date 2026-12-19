"""学生端「我的」：报名记录、消息通知、志愿时长。"""
from __future__ import annotations

import re
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session as OrmSession, selectinload

from .. import config
from .. import enroll_logic as logic
from .. import hours as hours_flow
from ..database import db_session
from ..deps import current_user
from ..integrations import msgcenter
from ..models import (Activity, CheckinRecord, Enrollment,
                      HoursAppeal, HoursRecord, Notification, Shift, Position,
                      User, group_qr_fields, iso, now, uid)
from ..notify import notify_managers
from ..serializers import iso_of

router = APIRouter(prefix="/api/me", tags=["me"])

ID_CARD_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
ID_CARD_CHECK = "10X98765432"


def valid_id_card(value: str) -> bool:
    """18 位居民身份证号校验（含末位校验码）。

    在校学生均为 18 位号，不放行 15 位旧号——填错一位就是一条对不上人的记录，
    而这个号是志愿服务记录对到人身上的依据。
    """
    if not re.fullmatch(r"\d{17}[\dX]", value):
        return False
    total = sum(int(c) * w for c, w in zip(value[:17], ID_CARD_WEIGHTS))
    return value[17] == ID_CARD_CHECK[total % 11]


def _checkin_state(db: OrmSession, enr: Enrollment, g: Shift,
                   act: Activity) -> dict:
    """这一行现在能不能签，只回状态、**不回码**。

    码要本人到现场扫出来——接口把码发给每个报名的人，「我的报名」里点一下
    就能签，动态码防代签那套就白做了。这里只回答「按钮要不要亮、亮的是签到
    还是签退、点了之后调扫码还是调定位」。

    method：有坐标锚点就是 geo（点到场按钮、平台比距离），否则是 scan
    （调起扫一扫）。两条路都不能凭这个字段直接签成——见 routers/checkin.py。
    """
    from .checkin import geo_anchor, resolve_task, self_sign

    task = resolve_task(db, g, enr.position_id, enr.user_id)
    if task is None:
        return {"state": "none", "method": "scan", "open": False,
                "action": None}
    method = "geo" if geo_anchor(db, task) else "scan"
    t = now()
    period = g.period_of(task.period_id)
    # 和扫码那边同一个时段（老数据留空的一端按默认补上），按钮亮不亮才跟
    # 扫了能不能成对得上。签退也在这段里：过了「to」就不能自己签退了
    start, end = task.window(period)
    if t < start:
        state = "early"
    elif t > end:
        state = "expired"
    else:
        state = "active"
    # action：此刻点一下签得成什么（checkin / checkout / wait），和首页卡片、活动详情同一份
    # 判定（见 checkin.self_sign）；签不了是 None
    sign = self_sign(db, enr, g, act, t)
    return {"state": state, "method": method, "open": state == "active",
            "action": sign["action"] if sign else None,
            "from": iso_of(start), "to": iso_of(end),
            "period_id": period.id, "period_text": period.text()}


def _checkout_view(db: OrmSession, g, period, rec, task, t) -> tuple[str, str | None]:
    """一条签到记录的签退在「我的报名」里怎么说：(状态, 兜底时刻)。

    状态 done 已签退、open 还能自己签退、auto 签不了了（码关了或过了截止），
    按时段结束兜底；没签到是空串。判定和算时长用的是同一套（staff_ops 的
    effective_checkout / record_deadline / checkin.checkout_open），不另写一份。
    """
    if rec is None:
        return "", None
    if rec.checkout_at:
        return "done", None
    if period is None:
        return "open", None
    from .checkin import checkout_open
    from .staff_ops import effective_checkout, record_deadline
    fallback = record_deadline(g, period, task)
    _at, kind = effective_checkout(rec, g, checkout_open(db, g, t, period, task),
                                   fallback)
    return ("auto", iso(fallback)) if kind == "auto" else ("open", None)


def _period_row(db: OrmSession, g, p, period_recs: list, t) -> dict:
    """多时段岗位逐段的签到情况：每段一行写签到、签退时间。"""
    rec = next((r for r in period_recs if r.period_id == p.id), None)
    state, auto_at = (("", None) if g.flexible_time
                      else _checkout_view(db, g, p, rec, None, t))
    return {**p.out(),
            "checked_in": rec is not None,
            "checked_out": bool(rec and rec.checkout_at),
            "checkin_at": iso(rec.checkin_at) if rec else None,
            "checkout_at": iso(rec.checkout_at) if rec and rec.checkout_at else None,
            "checkout_state": state, "auto_checkout_at": auto_at}


def _enrollment_row(db: OrmSession, enr: Enrollment) -> dict:
    act = db.get(Activity, enr.activity_id)
    g = db.get(Shift, enr.shift_id)
    st = db.get(Position, enr.position_id) if enr.position_id else None
    from .checkin import checkin_count, find_record, resolve_slot

    # 多时段的场次：哪几段已经签到、签退，报名卡片上逐段给出来，不让人猜
    # 「这一场的签到做完了没有」。一人一段一条记录，按段号对上
    period_recs = (db.query(CheckinRecord)
                   .filter(CheckinRecord.shift_id == g.id,
                           CheckinRecord.user_id == enr.user_id).all())
    # 时间灵活的场次一张码一轮：签到/签退按钮跟着现在开着的那张码走，这张码上
    # 没有他的记录就是「签到」（新的一轮）；签过几轮另给 checkin_count。
    # 一般场次看的是此刻该签的那一段，上一段的记录不能算成「已经签过了」
    # 按码的可签时段选段（见 checkin.resolve_slot）：前一段服务结束、码还开着，
    # 仍看前一段，签退按钮和「已签到」才对得上
    period, slot_task = resolve_slot(db, g, enr.position_id, enr.user_id)
    if g.flexible_time:
        task = slot_task
        rec = find_record(db, enr.user_id, g, task)
    else:
        task = None
        rec = next((r for r in period_recs
                    if period is not None and r.period_id == period.id), None)
    ck = (_checkin_state(db, enr, g, act) if enr.status == "enrolled" else None)
    # 没签退的按算时长的同一条规则现算：还能自己签退是 open，签不了了就是
    # 按时段结束兜底的 auto（见 staff_ops.effective_checkout），页面和最后
    # 记的时长说的是同一件事
    t = now()
    out_now = _checkout_view(db, g, period, rec, slot_task if g.flexible_time
                             else None, t)
    # 刚签完到的这段时间里点了「签退」也是白点：服务端十分钟内不认（防手滑，
    # 见 config.CHECKOUT_MIN_GAP_MINUTES），扫完码只会被挡回来。把「几点之后
    # 才能签退」一并给出，前端点下去就能当场说明白，不用先支使人去扫一遍。
    if ck is not None and rec is not None and rec.checkout_at is None:
        ck["checkout_from"] = iso(rec.checkin_at + timedelta(
            minutes=config.CHECKOUT_MIN_GAP_MINUTES))
    return {
        "id": enr.id,
        "activity": {"id": act.id, "title": act.title,
                     "recruit_mode": act.recruit_mode,
                     "status": act.status, "location": act.location},
        # 普通岗位一岗一场，name 就是岗位名；display_name 是给志愿者看的叫法
        # （统一分配写「上午场志愿者」），needs_assign 时才另外显示分到的岗位
        "shift": {"id": g.id, "name": g.name, "display_name": g.volunteer_label(),
                  "needs_assign": g.needs_assign(), "time_text": g.span_text(),
                  "start_time": iso_of(g.start_time),
                  "end_time": iso_of(g.end_time),
                  # 此刻该看的那一段的结束时间：判断「服务中 / 未签退」用它，
                  # 拿整场最后一段会被前一段的漏签退骗过去
                  "period_end": iso_of(period.end_time) if period else None,
                  "periods": [_period_row(db, g, p, period_recs, t)
                              for p in g.sorted_periods()],
                  "location": g.location,
                  # 培训/彩排随服务岗位的报名产生，学生不能单独退，只能请假
                  "kind": g.kind, "kind_label": g.kind_label(),
                  "attached": g.is_attached(),
                  "flexible_time": g.flexible_time,
                  "hours_mode": g.hours_mode},
        "position": ({"id": st.id, "name": st.name, "time_text": st.time_text(),
                      "is_placeholder": st.is_placeholder,
                      "location": st.location} if st else None),
        "status": enr.status, "cancel_type": enr.cancel_type,
        # 候补第几位：队列按岗位排（见 logic.waitlist_position），报上名的人
        # 没有名次，给 0
        "waitlist_position": (logic.waitlist_position(db, enr)
                              if enr.status == "waitlisted" else 0),
        "excused": enr.excused, "excuse_reason": enr.excuse_reason,
        # 名单已锁定（整场或他的岗位）：此时退出会记一次「锁定后退出」
        "list_locked": logic.position_locked(g, st),
        "lock_hours": g.lock_hours,
        "is_leader": enr.is_leader,
        # 组长任务：任命通知里发过一次，这里随时能翻回来。一个岗位组共用一名
        # 组长、也共用一份任务，所以按组取，不看他占的是组里哪个岗位
        "leader_task": (logic.group_leader_task(logic.group_positions(db, st))
                        if (enr.is_leader and st) else ""),
        "allow_reassign": enr.allow_reassign,
        "joined_at": iso_of(enr.joined_at),
        "confirm_deadline": iso_of(enr.confirm_deadline),
        "checked_in": rec is not None,
        "checkin_count": (checkin_count(db, enr.user_id, g) if g.flexible_time
                          else int(rec is not None)),
        "checkin_at": iso(rec.checkin_at) if rec else None,
        "checkout_at": iso(rec.checkout_at) if rec else None,
        # done 已签退 / open 还能自己签退 / auto 签不了了、按 auto_checkout_at 兜底；
        # 没签到是空串
        "checkout_state": out_now[0],
        "auto_checkout_at": out_now[1],
        "checkin": ck,
        # 联络群二维码只给已报上的人，「我的报名」里按需点开
        "contact_group_qr": (act.contact_group_qr
                             if enr.status == "enrolled" else ""),
        # 岗位群码：按他现在所在的岗位给，「我的报名」里点「岗位群」看
        **group_qr_fields(enr, g, st),
    }


@router.get("/enrollments")
def my_enrollments(db: OrmSession = Depends(db_session),
                   user=Depends(current_user)):
    from .. import enroll_logic as logic
    # 只收口本人的超时确认窗：页面只显示自己的报名，没必要、也不该替全站
    # 逐个场次抢锁（抢报高峰时那会把这条只读请求拖成 503），见函数注释
    logic.expire_stale_promotions(db, user_id=user.id)
    rows = (db.query(Enrollment)
            .filter(Enrollment.user_id == user.id)
            .order_by(Enrollment.joined_at.desc()).all())
    # 同组去重：只显示最新一条状态
    seen: set[str] = set()
    out = []
    for r in rows:
        if r.shift_id in seen and r.status == "cancelled":
            continue
        # 筛选录取时没选中的意向场次：那几条意向记录没有信息量，不列
        # 账号转接时两个账号报了同一场、作废掉的那条：另一条还在，不重复列
        if r.cancel_type in ("not_chosen", "merged"):
            continue
        if r.status != "cancelled":
            seen.add(r.shift_id)
        out.append(_enrollment_row(db, r))
    return out


def _sign_place(enr: Enrollment, g: Shift, act: Activity,
                pos: Position | None) -> tuple[str, str]:
    """（叫法, 地点）：统一分配的批次分到了岗位就写岗位名，否则写场次的叫法。"""
    real = pos is not None and not pos.is_placeholder
    name = pos.name if (real and g.needs_assign()) else g.volunteer_label()
    place = pos.place() if real else (g.location or act.location or "")
    return name, place


@router.get("/checkin-now")
def checkin_now(db: OrmSession = Depends(db_session),
                user=Depends(current_user)):
    """首页「今天要参加的」卡片和活动详情「您报的」签到按钮：此刻能签什么、今天有哪几班。

    items：此刻能签到、签退，或刚签到在等签退（action=wait）的那几行，判定与
    签到接口共用 checkin.self_sign。today：今天有服务时段的报名，按开始时间排。
    前端在打开页面、切回前台、以及这里给出的下一个时刻（可签退、截止、开始
    签到）到了时才重取，不轮询。
    """
    from .checkin import _period_task, find_record, self_sign
    from ..models import CheckinTask, ShiftPeriod

    t = now()
    day0 = t.replace(hour=0, minute=0, second=0, microsecond=0)
    day1 = day0 + timedelta(days=1)
    enrs = (db.query(Enrollment)
            .filter(Enrollment.user_id == user.id,
                    Enrollment.status == "enrolled").all())
    ids = [e.shift_id for e in enrs]
    out = {"items": [], "today": [],
           "server_time": t.isoformat(timespec="seconds")}
    if not ids:
        return out
    # 只看此刻有码开着的、今天有班的场次：报名记录攒了几年，逐条算太浪费
    open_ids = {x for (x,) in db.query(CheckinTask.shift_id).filter(
        CheckinTask.shift_id.in_(ids), CheckinTask.active.is_(True),
        (CheckinTask.valid_to.is_(None)) | (CheckinTask.valid_to >= t))}
    today_ids = {x for (x,) in db.query(ShiftPeriod.shift_id).filter(
        ShiftPeriod.shift_id.in_(ids), ShiftPeriod.start_time < day1,
        ShiftPeriod.end_time > day0)}

    for enr in enrs:
        if enr.shift_id not in open_ids | today_ids:
            continue
        g = db.get(Shift, enr.shift_id)
        act = db.get(Activity, enr.activity_id)
        if g is None or act is None:
            continue
        pos = db.get(Position, enr.position_id) if enr.position_id else None
        name, place = _sign_place(enr, g, act, pos)
        sign = self_sign(db, enr, g, act, t)
        base = {"enrollment_id": enr.id, "activity_id": act.id,
                "activity_title": act.title, "name": name, "place": place}
        if sign is not None:
            p = sign["period"]
            rec = sign["record"]
            out["items"].append({
                **base, "action": sign["action"], "method": sign["method"],
                "time": f"{p.start_time:%H:%M}-{p.end_time:%H:%M}",
                "deadline": iso(sign["end"]),
                "checkin_at": iso(rec.checkin_at) if rec else None,
                "checkout_from": iso(sign["checkout_from"])})
        if enr.shift_id not in today_ids or (g.is_attached() and enr.excused):
            continue
        todays = [p for p in g.sorted_periods()
                  if p.start_time < day1 and p.end_time > day0]
        if sign is not None and sign["period"] in todays:
            period = sign["period"]
        else:
            period = next((p for p in todays if p.end_time > t), todays[-1])
        task = _period_task(db, g, period, enr.position_id)
        if task is not None and task.position_id not in (None, enr.position_id):
            task = None
        rec = (sign["record"] if sign is not None and sign["period"] is period
               else find_record(db, enr.user_id, g, task) if task is not None
               else None)
        if rec is not None and not g.flexible_time and rec.period_id != period.id:
            rec = None
        start = task.window(period)[0] if task is not None else None
        out["today"].append({
            **base, "start_time": iso(period.start_time),
            "time": f"{period.start_time:%H:%M}-{period.end_time:%H:%M}",
            "action": (sign["action"] if sign is not None
                       and sign["period"] is period else None),
            "method": (sign["method"] if sign is not None else None),
            # 码还没到可签时段：卡片上写「13:30 开始签到」
            "sign_from": iso(start) if start is not None and start > t else None,
            "checkin_at": iso(rec.checkin_at) if rec else None,
            "checkout_at": iso(rec.checkout_at) if rec and rec.checkout_at else None,
            "checkout_from": (iso(sign["checkout_from"]) if sign is not None
                              and sign["period"] is period else None)})
    out["today"].sort(key=lambda x: x["start_time"])
    return out


@router.get("/enrollments/{enrollment_id}/team")
def my_team(enrollment_id: str, db: OrmSession = Depends(db_session),
            user=Depends(current_user)):
    """组长看本组组员的联系方式。

    范围是**同一岗位组**（同一活动里组名相同的岗位共用组长，不同时段也算），
    这正是组长的管辖范围。这是把一批同学的手机号给另一个同学，所以每次查看
    都留痕——志愿者侧看不到这条记录，出事时管理员查得到。
    """
    from .. import enroll_logic as logic
    from ..audit import log as audit_log

    enr = db.get(Enrollment, enrollment_id)
    if enr is None or enr.user_id != user.id:
        raise HTTPException(404, "报名记录不存在")
    if not enr.is_leader:
        raise HTTPException(403, "只有组长可以查看组员联系方式")
    position = db.get(Position, enr.position_id) if enr.position_id else None
    if position is None:
        raise HTTPException(409, "您还没有岗位，暂时没有组员")

    siblings = logic.group_positions(db, position)
    ids = [p.id for p in siblings]
    rows = (db.query(Enrollment, User)
            .join(User, Enrollment.user_id == User.id)
            .filter(Enrollment.position_id.in_(ids),
                    Enrollment.status == "enrolled")
            .order_by(User.name).all())
    members = [{
        "name": u.name, "student_id": u.student_id, "college": u.college,
        "phone": u.phone, "wechat": u.wechat,
        "position": next((p.name for p in siblings
                          if p.id == e.position_id), ""),
        "is_leader": e.is_leader, "is_me": u.id == user.id,
    } for e, u in rows]

    act = db.get(Activity, enr.activity_id)
    shift = db.get(Shift, enr.shift_id)
    audit_log(db, actor=user, action="view_team", target_type="enrollment",
              target_id=enr.id, target_label=user.name,
              activity_id=enr.activity_id,
              summary=f"组长{user.name} 查看了"
                      f"「{logic.leader_scope_label(siblings, position)}」"
                      f"{len(members)} 位组员的联系方式")
    db.commit()
    return {"activity_title": act.title if act else "",
            "time_text": shift.span_text() if shift else "",
            "scope": logic.leader_scope_label(siblings, position),
            "members": members}


# ======================= 活动上新提醒 =======================

def _watch_out(db: OrmSession, w) -> dict:
    from .. import watch
    slots = list(w.slots or []) if w else []
    organizers = list(w.organizers or []) if w else []
    keywords = list(w.keywords or []) if w else []
    options = watch.organizer_options(db)
    # 关注过、但现在已公开的活动里找不到的单位也列着，免得一打开就被悄悄去掉
    options += [o for o in organizers if o not in options]
    return {"slots": slots, "organizers": organizers, "keywords": keywords,
            "max_keywords": watch.MAX_KEYWORDS,
            "max_keyword_len": watch.MAX_KEYWORD_LEN,
            "organizer_options": options,
            "parts": [{"key": k, "label": label, "start": h0, "end": h1}
                      for k, label, h0, h1 in watch.PARTS]}


def _no_teacher(user: User) -> None:
    if user.user_type == "teacher":
        raise HTTPException(403, "教师用户不参与志愿报名")


@router.get("/activity-watch")
def get_activity_watch(db: OrmSession = Depends(db_session),
                       user: User = Depends(current_user)):
    """我的活动上新提醒订阅：勾了哪些每周时段、关注了哪些主单位、订了哪些
    活动名关键词，以及可选的主单位。"""
    from ..models import ActivityWatch
    _no_teacher(user)
    return _watch_out(db, db.get(ActivityWatch, user.id))


class WatchBody(BaseModel):
    slots: list[str] = []
    organizers: list[str] = []
    keywords: list[str] = []


@router.put("/activity-watch")
def put_activity_watch(body: WatchBody, db: OrmSession = Depends(db_session),
                       user: User = Depends(current_user)):
    """保存上新提醒订阅（整份替换）。三样都清空就是不订阅。"""
    from .. import watch
    from ..models import ActivityWatch
    _no_teacher(user)
    bad = [s for s in body.slots if s not in watch.SLOT_KEYS]
    if bad:
        raise HTTPException(400, "时段格式不正确")
    # 按周一到周日、上午到晚上排好再存，读出来的顺序和格子一致
    slots = [k for k in watch.SLOT_KEYS if k in set(body.slots)]
    organizers: list[str] = []
    for o in body.organizers:
        o = (o or "").strip()
        if o and o not in organizers:
            organizers.append(o)
    if len(organizers) > watch.MAX_ORGANIZERS:
        raise HTTPException(400, f"关注的组织单位最多 {watch.MAX_ORGANIZERS} 个")
    if any(len(o) > 64 for o in organizers):
        raise HTTPException(400, "组织单位名称太长")
    keywords = watch.clean_keywords(body.keywords)
    if len(keywords) > watch.MAX_KEYWORDS:
        raise HTTPException(400, f"关键词最多 {watch.MAX_KEYWORDS} 个")
    if any(len(k) > watch.MAX_KEYWORD_LEN for k in keywords):
        raise HTTPException(400, f"关键词每个最多 {watch.MAX_KEYWORD_LEN} 个字")
    w = db.get(ActivityWatch, user.id)
    if w is None:
        w = ActivityWatch(user_id=user.id)
        db.add(w)
    w.slots, w.organizers, w.keywords = slots, organizers, keywords
    w.updated_at = now()
    db.commit()
    return _watch_out(db, w)


@router.get("/notifications")
def my_notifications(page: int = Query(1, ge=1),
                     size: int = Query(20, ge=1, le=100),
                     db: OrmSession = Depends(db_session),
                     user=Depends(current_user)):
    """消息列表，新的在前，分页（页面上是「加载更多」）。

    id 兜底排序：同一秒发出的几条通知 created_at 相同，只按时间排的话
    翻页时它们的先后不固定，会一条出现两次、另一条一次都不出现。
    """
    mine = db.query(Notification).filter(Notification.user_id == user.id)
    total = mine.count()
    rows = (mine.order_by(Notification.created_at.desc(), Notification.id.desc())
            .offset((page - 1) * size).limit(size).all())
    unread = (db.query(func.count(Notification.id))
              .filter(Notification.user_id == user.id,
                      Notification.read.is_(False)).scalar() or 0)
    pending_ack = (db.query(func.count(Notification.id))
                   .filter(Notification.user_id == user.id,
                           Notification.need_ack.is_(True),
                           Notification.acked_at.is_(None)).scalar() or 0)
    # page：点开去哪一页。由后端按通知算，企业微信卡片的跳转链接出自同一份
    # 规则（msgcenter.page_for），站内和企业微信里点同一条不会各去各的
    return {"unread": unread, "pending_ack": pending_ack, "total": total,
            "has_more": page * size < total,
            "items": [{**n.out(), "page": msgcenter.page_for(n.template_key, n.data)}
                      for n in rows]}


@router.get("/notifications/unread")
def notifications_unread(db: OrmSession = Depends(db_session),
                         user: User = Depends(current_user)):
    """只要两个数：未读数、待签收数。

    给顶上那个 30 秒轮询用。走完整的 /notifications 会把一页通知的
    正文一并拉回来，而轮询只用到其中一个数字——开着的每个页面每 30 秒拉
    一次几十 KB 的正文，纯浪费。
    """
    return {
        "unread": (db.query(func.count(Notification.id))
                   .filter(Notification.user_id == user.id,
                           Notification.read.is_(False)).scalar() or 0),
        "pending_ack": (db.query(func.count(Notification.id))
                        .filter(Notification.user_id == user.id,
                                Notification.need_ack.is_(True),
                                Notification.acked_at.is_(None)).scalar() or 0),
    }


@router.post("/notifications/read-all")
def read_all(db: OrmSession = Depends(db_session), user=Depends(current_user)):
    """全部标为已读。待签收的通知只标已读，签收仍需本人逐条点。"""
    (db.query(Notification)
     .filter(Notification.user_id == user.id, Notification.read.is_(False))
     .update({"read": True}, synchronize_session=False))
    db.commit()
    return {"ok": True}


@router.post("/notifications/{notification_id}/read")
def read_notification(notification_id: str,
                      db: OrmSession = Depends(db_session),
                      user=Depends(current_user)):
    """标记一条已读。点开哪条算哪条，不用非得「全部已读」。"""
    n = db.get(Notification, notification_id)
    if n is None or n.user_id != user.id:
        raise HTTPException(404, "通知不存在")
    if not n.read:
        n.read = True
        db.commit()
    return {"ok": True}


@router.post("/notifications/{notification_id}/ack")
def ack_notification(notification_id: str,
                     db: OrmSession = Depends(db_session),
                     user=Depends(current_user)):
    """签收一条通知。已读只说明打开过消息中心，签收才是本人确认看到了。"""
    n = db.get(Notification, notification_id)
    if n is None or n.user_id != user.id:
        raise HTTPException(404, "通知不存在")
    if not n.need_ack:
        raise HTTPException(400, "该通知无需签收")
    if n.acked_at is None:
        n.acked_at = now()
        n.read = True
        db.commit()
    return {"ok": True, "acked_at": iso(n.acked_at)}


@router.get("/hours")
def my_hours(db: OrmSession = Depends(db_session), user=Depends(current_user)):
    rows = (db.query(HoursRecord)
            .options(selectinload(HoursRecord.segments))
            .filter(HoursRecord.user_id == user.id)
            .order_by(HoursRecord.created_at.desc()).all())
    # 选了劳务的那几段不计入时长：账上只有志愿时长（见 HoursRecord.split）。
    # 党校同学的那几场也不计入：不能同时拿去做学分认定（见 hours.PARTY_SCHOOL），
    # 明细里照样列、带标签
    party = hours_flow.party_school_activities(db, user.id)
    counted = [r for r in rows if r.activity_id not in party]
    total = sum(r.counted_hours() for r in counted)
    acts = {a.id: a for a in db.query(Activity)
            .filter(Activity.id.in_([r.activity_id for r in rows] or [""])).all()}
    locked = sum(r.counted_hours() for r in counted
                 if acts.get(r.activity_id) and acts[r.activity_id].hours_locked())
    appeals = {a.record_id: a for a in db.query(HoursAppeal)
               .filter(HoursAppeal.user_id == user.id)
               .order_by(HoursAppeal.created_at).all()}
    out = []
    for r in rows:
        act = acts.get(r.activity_id)
        a = appeals.get(r.id)
        # 确认与申诉只在「已核准、还没锁定、且没到截止时间」这段窗口里开着
        open_window = bool(
            act and act.hours_approved_at and not act.hours_locked()
            and (act.appeal_deadline is None or now() < act.appeal_deadline))
        parts = hours_flow.parts_view(db, r)
        out.append({"id": r.id, "activity_title": act.title if act else "",
                    "activity_id": r.activity_id,
                    # 补记录活动不公开：前端别给它挂活动详情的链接
                    "record_only": bool(act and act.is_record()),
                    "party_school": r.activity_id in party,
                    # 显示的是结算合计：志愿时长与劳务各自取整之后的和，
                    # 各段的原始值在 parts 里（见 HoursRecord.split）
                    "hours": r.settled_hours(), "parts": parts,
                    "counted_hours": r.counted_hours(), "pay_hours": r.pay_hours(),
                    "reward_label": r.reward_label(),
                    "confirmed_at": iso_of(r.confirmed_at),
                    "approved": bool(act and act.hours_approved_at),
                    "locked": bool(act and act.hours_locked()),
                    "appeal_deadline": iso_of(act.appeal_deadline) if act else None,
                    "created_at": iso_of(r.created_at),
                    # 有申诉在处理中就先别确认；处理完再核准一次会重新问
                    "can_confirm": open_window and (
                        a is None or a.status != "pending"),
                    # 本人说了「确认无误」就不再给申诉入口：那句话是对着这个
                    # 数字说的，说过之后又反悔，该找负责人核对，而不是自己再点
                    "can_appeal": (open_window and r.confirmed_at is None
                                   and (a is None or a.status == "rejected")),
                    # 有哪一段可选劳务，确认时才需要选报酬方式
                    "pay_allowed": any(p["pay_ok"] for p in parts),
                    "appeal": ({"status": a.status, "label": a.status_label(),
                                "claimed_hours": a.claimed_hours,
                                "reason": a.reason, "reply": a.reply}
                               if a else None)})
    return {"total": round(total, 1), "locked": round(locked, 1),
            "records": out}


class ConfirmHoursBody(BaseModel):
    # 各段的报酬方式 [{shift_id, position_id, reward}]，reward 为 hours 记志愿时长 /
    # pay 劳务（该段岗位可选劳务时才行）。没列到的可劳务段按志愿时长记。
    parts: list[dict] = []


@router.post("/hours/{record_id}/confirm")
def confirm_hours(record_id: str, body: ConfirmHoursBody,
                  db: OrmSession = Depends(db_session), user=Depends(current_user)):
    """本人确认这条时长没问题，并给每一段选定报酬方式。截止前可以改主意再点一次。

    报酬方式按段（场次 + 岗位）选：同一场活动里有的岗位可选劳务、有的只记志愿
    时长，一笔账里两种可以并存。"""
    # 确认要按段改写报酬方式：先把这一行锁住再读改写，否则和
    # 管理端的手动加减、名单导入、申诉改值并发时，后提交的那次会把对方
    # 刚写进去的段与报酬选择一起盖上
    r = db.get(HoursRecord, record_id, with_for_update=True)
    if r is None or r.user_id != user.id:
        raise HTTPException(404, "时长记录不存在")
    act = db.get(Activity, r.activity_id)
    if act is None or act.hours_approved_at is None:
        raise HTTPException(409, "该时长尚未核准")
    if act.hours_locked():
        raise HTTPException(409, "该活动的时长已锁定")
    if act.appeal_deadline and now() > act.appeal_deadline:
        raise HTTPException(409, f"确认已于 {act.appeal_deadline:%Y-%m-%d %H:%M} 截止，"
                                 f"已按志愿时长记")
    if (db.query(HoursAppeal)
            .filter(HoursAppeal.record_id == r.id,
                    HoursAppeal.status == "pending").first()):
        raise HTTPException(409, "您的申诉正在处理中，处理完成后会重新核准")
    segments = r.live_segments()
    pay_ok = hours_flow.pay_positions(db, r)
    # 党校同学只记志愿时长（见 hours.PARTY_SCHOOL）：下面按岗位的报错文案是
    # 「岗位没有开放劳务」，对党校同学说不通，这里单独挡一道、说明原因
    is_party = hours_flow.is_party_school(db, r.activity_id, r.user_id)
    segs = {(s.shift_id, s.position_id): s for s in segments if s.kind == "shift"}
    chosen: dict[tuple, str] = {}
    for it in body.parts:
        key = (it.get("shift_id"), it.get("position_id"))
        reward = it.get("reward")
        if reward not in HoursRecord.REWARD_LABELS:
            raise HTTPException(400, "报酬方式只能是 志愿时长 / 劳务")
        seg = segs.get(key)
        if seg is None:
            # 匹配不到就报错，不静默跳过：签到重算过之后段可能已经变了，
            # 悄悄不生效的话，本人以为选了劳务，账上还是志愿时长
            raise HTTPException(400, "这笔时长里没有这一段：签到重算后段可能"
                                     "已经变了，请刷新后重试")
        if reward == "pay" and is_party:
            raise HTTPException(400, "党校同学只记志愿时长，不能选劳务")
        if reward == "pay" and key[1] not in pay_ok:
            raise HTTPException(400, f"「{seg.label}」{seg.position_name}的岗位"
                                     f"没有开放劳务，只能记志愿时长")
        chosen[key] = reward
    for s in segments:
        if s.kind == "shift":
            s.reward = ("pay" if chosen.get((s.shift_id, s.position_id)) == "pay"
                        else "")
    r.confirmed_at = now()
    db.commit()
    return {"ok": True, "counted_hours": r.counted_hours(),
            "pay_hours": r.pay_hours(), "reward_label": r.reward_label()}


class AppealBody(BaseModel):
    # NaN/inf 跟任何数比都是假，会一路混进时长的比较和格式化里，落库之后
    # 每个返回这笔账的接口都序列化不出 JSON。这一层先挡掉，回 422。
    claimed_hours: float = Field(allow_inf_nan=False)
    reason: str


@router.post("/hours/{record_id}/appeal")
def appeal_hours(record_id: str, body: AppealBody,
                 db: OrmSession = Depends(db_session), user=Depends(current_user)):
    """对某条时长提异议。一条记录同时只能有一个待处理的申诉。"""
    r = db.get(HoursRecord, record_id)
    if r is None or r.user_id != user.id:
        raise HTTPException(404, "时长记录不存在")
    act = db.get(Activity, r.activity_id)
    if act is None or act.hours_approved_at is None:
        raise HTTPException(409, "该时长尚未核准")
    if act.hours_locked():
        raise HTTPException(409, "该活动的时长已锁定，不可再申诉；请联系负责人")
    if act.appeal_deadline and now() > act.appeal_deadline:
        raise HTTPException(
            409, f"申诉已于 {act.appeal_deadline:%Y-%m-%d %H:%M} 截止；"
                 f"如确有问题请联系负责人")
    if r.confirmed_at is not None:
        # 前端已经不给入口了，这里再挡一道：确认过的时长不能再申诉，
        # 否则「确认无误」就成了可以反悔的一句话
        raise HTTPException(409, "您已确认过这条时长，如确有问题请联系负责人")
    reason = body.reason.strip()
    if len(reason) < 5:
        raise HTTPException(400, "请写明具体情况（至少 5 个字）")
    if body.claimed_hours <= 0:
        raise HTTPException(400, "申报时长必须大于 0")
    if body.claimed_hours > 24:
        raise HTTPException(400, "申报时长不能超过 24 小时")
    pending = (db.query(HoursAppeal)
               .filter(HoursAppeal.record_id == r.id,
                       HoursAppeal.status == "pending").first())
    if pending is not None:
        raise HTTPException(409, "已有一条申诉在处理中，请等待答复")
    # 留证与通知里写的都是本人页面上看到的那个数（结算合计）：跟申报值对不上时，
    # 管理者一眼看得出差在哪
    db.add(HoursAppeal(id=uid("apl"), record_id=r.id, activity_id=r.activity_id,
                       user_id=user.id, old_hours=r.settled_hours(),
                       claimed_hours=round(body.claimed_hours, 2),
                       reason=reason))
    r.confirmed_at = None       # 提了异议就不算确认过，改完再问一次
    notify_managers(db, r.activity_id, f"志愿时长申诉待处理｜{act.title}",
                    f"{user.name}（{user.student_id}）对时长提出异议：\n"
                    f"{r.settled_hours():g}h → 申报 {body.claimed_hours:g}h\n"
                    f"理由：{reason}\n"
                    f"申诉待处理，时长不会自动锁定，"
                    f"请到活动的「时长管理」页处理。", duty="hours", tab="hours")
    db.commit()
    return {"ok": True}


class ProfileBody(BaseModel):
    phone: str
    wechat: str
    campus: str = ""
    id_card: str = ""
    no_mainland_id: bool = False


@router.post("/test-notification")
def send_test_notification(db: OrmSession = Depends(db_session),
                           user: User = Depends(current_user)):
    """发送测试通知：给本人发一条，当场说企业微信送到没有。

    每人每 10 分钟一次，按他最近一条测试通知的时间算（多进程也一样）。
    outcome：sent 送达 / no_account 消息中心找不到他 / failed 推送失败或超时 /
    site_only 平台没开企业微信推送。提示的字在前端。
    """
    import math
    last = (db.query(func.max(Notification.created_at))
            .filter(Notification.user_id == user.id,
                    Notification.template_key == "test_notify").scalar())
    wait = timedelta(minutes=msgcenter.TEST_COOLDOWN_MINUTES)
    if last is not None and now() - last < wait:
        left = math.ceil((last + wait - now()).total_seconds() / 60)
        raise HTTPException(
            429, f"测试通知 {msgcenter.TEST_COOLDOWN_MINUTES} 分钟内只能发送一次，"
                 f"请 {max(left, 1)} 分钟后再试。")
    return {"outcome": msgcenter.send_test(db, user)}


@router.put("/profile")
def update_profile(body: ProfileBody,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(current_user)):
    """完善/修改个人资料：手机号、微信号、校区、身份证号。

    这四项学校接口里都没有（校区是 2026-09-22 与学校确认过的），只能本人填。
    港澳台学生与留学生可勾选「无内地身份证号」，这一项留空即可。
    """
    phone = (body.phone or "").strip()
    wechat = (body.wechat or "").strip()
    campus = (body.campus or "").strip()
    id_card = (body.id_card or "").strip().upper()

    if not (phone and wechat):
        raise HTTPException(400, "手机号与微信号均为必填项")
    if campus not in config.CAMPUSES:
        # 校区同时是招募范围的筛选项：写个不在册的值进去，人会静默匹配不上
        # 任何「限校区」的活动，且事后查不出原因（同 integrations/sso.py 的学段）
        raise HTTPException(400, "请选择所在校区")
    if not re.fullmatch(r"1[3-9]\d{9}", phone):
        raise HTTPException(400, "手机号格式不正确")
    # 微信号不卡格式——有人填昵称，有人填「同手机号」，卡死只会误伤；
    # 库里这一列就是 64 位，超了存不进去，所以只留长度上限。
    # 像公式的开头这类值照样能填，导出那边把可能的公式按文本存。
    if len(wechat) > 64:
        raise HTTPException(400, "微信号最长 64 个字符")

    if body.no_mainland_id:
        id_card = ""
    elif not id_card:
        # 留空 = 不修改已填的号：修改资料时前端只显示脱敏值，不会把原号回填
        if not user.id_card:
            raise HTTPException(400, "请填写身份证号；港澳台学生与留学生"
                                     "可勾选「无内地身份证号」")
        id_card = user.id_card
    elif not valid_id_card(id_card):
        raise HTTPException(400, "身份证号不合法，请核对后重填")

    user.phone = phone
    user.wechat = wechat
    user.campus = campus
    user.id_card = id_card
    user.no_mainland_id = body.no_mainland_id
    db.commit()
    from ..liaison import session_user
    return {"ok": True, "user": session_user(db, user)}


class LegalConsentBody(BaseModel):
    # 版本号是前端协议目录里定的一串字（如 2026-12-01），这里只管存，不认内容
    version: str = Field(min_length=1, max_length=32, pattern=r"^[\w.\-]+$")


@router.post("/legal-consent")
def agree_legal(body: LegalConsentBody,
                db: OrmSession = Depends(db_session),
                user: User = Depends(current_user)):
    """本人同意用户协议与隐私政策：记下同意的版本和时刻。

    用的是 current_user 而不是工作台那套依赖：部门成员（学习权限）也得能点
    同意，不然同意框关不掉、平台用不了。同一版重复同意不改时刻，留着第一次
    同意的那一刻。
    """
    if user.legal_version != body.version:
        user.legal_version = body.version
        user.legal_agreed_at = now()
        db.commit()
    from ..liaison import session_user
    return {"ok": True, "user": session_user(db, user)}
