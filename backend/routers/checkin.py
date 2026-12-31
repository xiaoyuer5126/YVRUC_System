"""签到/签退：任务信息、扫码核验（学生）、定位核验（学生）、二维码 SVG。

同一个签到码：第一次扫 = 签到，第二次扫 = 签退——但刚签完就再扫一遍不算数，
按「重复操作」挡回去（见 _apply_checkin 里的最短间隔）。
签到、签退都只在签到码的可签时段内（且任务开着）才能自己扫，签退没有另外的
宽限：码过了截止或被关掉时还没签退的人，时长按场次结束时间兜底并标记待核
（见 staff_ops.effective_checkout）。管理者手动补签/签退不受这个限制。

**时间灵活的场次（Shift.flexible_time）一张码一轮**：每张签到码每人签一次到、
一次退，同一张码签退后再扫就挡回去；负责人开一张新码，就能再签一轮。时长按
各轮累加；某一轮没签退的，按那张码的截止时间兜底并标记待核。别的场次一人一场
只有一条记录，换码也还是那一条。

**一张码可以管好几个岗位**（CheckinTask.code_group，可以跨场次）：扫码的人
由他的正式报名解析到组里自己那一行（task_of_user），记录、时段、可签时间窗
都按那一行算。管理者没手动设时间窗时，各行各按自己那一段起止外扩——甲岗位
上午那一段已经能签时，乙岗位下午那一段还不能。

**两类签到码都从这个入口进**：
  · 动态码——管理端每 30 秒换一张，只活在 Redis 里（见 locks.py）。默认用这个，
    因为固定码拍张照发群里就能代签；
  · 固定码——建任务时生成、存在 CheckinTask.token 里，可以打印出来贴到现场。
学生端拿到的就是串字符，不区分，由这里认。

**定位签到是另一条入口**（/enrollments/{id}）：那种岗位现场没人能出示二维码，
学生点一下按钮、平台比对他的坐标与管理者量下的锚点。判定规则和扫码共用
_apply_checkin，不另写一份。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session as OrmSession

from .. import config
from .. import hours as hours_flow
from ..database import db_session
from ..deps import current_user
from ..locks import redeem_checkin_code
from ..models import (Activity, CheckinGeo, CheckinRecord, CheckinTask,
                      Enrollment, Shift, Position, User, now, uid)
from ..qrcodes import page_qr

router = APIRouter(prefix="/api/checkin", tags=["checkin"])


def _task_by_code(db: OrmSession, code: str) -> CheckinTask | None:
    """签到码 → 任务。先查动态码：它有寿命，晚一步就没了。"""
    task_id = redeem_checkin_code(code)
    if task_id:
        return db.get(CheckinTask, task_id)
    return db.query(CheckinTask).filter(CheckinTask.token == code.upper()).first()


def _load_task(db: OrmSession, code: str) -> tuple[CheckinTask, Activity, Shift]:
    task = _task_by_code(db, code)
    if task is None:
        raise HTTPException(404, "签到码无效")
    act = db.get(Activity, task.activity_id)
    g = db.get(Shift, task.shift_id)
    return task, act, g


def group_tasks(db: OrmSession, task: CheckinTask, *,
                with_removed: bool = False) -> list[CheckinTask]:
    """共用一张码的那几行，按建的先后排；独享一张码的行只有它自己。

    一张码管好几个岗位（可以跨场次）：组里每行仍是（场次, 时段, 岗位）一格，
    按组做的事（开关、改时段、锚点、大屏、补签）都从这一份名单出发。
    「调整签到对象」时取消的行（removed_at）不算在内，with_removed 才带上。
    """
    if not task.code_group:
        return [task]
    q = db.query(CheckinTask).filter(CheckinTask.code_group == task.code_group)
    if not with_removed:
        q = q.filter(CheckinTask.removed_at.is_(None))
    return q.order_by(CheckinTask.created_at, CheckinTask.id).all()


def group_head(db: OrmSession, task: CheckinTask) -> CheckinTask:
    """对外的那一行：固定码、动态码都按组里第一行出。

    一张码只能有一串字符——组里每行各出一串的话，现场那块屏要么同时亮几张，
    要么谁扫到哪张全凭运气。第一行被取消了也还按它出：打印出去、亮在屏上的
    那张二维码不能因为调整签到对象就换掉。
    """
    return group_tasks(db, task, with_removed=True)[0]


def tasks_of_user(db: OrmSession, task: CheckinTask,
                  user_id: str) -> list[CheckinTask]:
    """这张码里跟某个人对得上的那些行：他在那一场有正式报名、岗位又对得上。

    开着的排在前面——都关着时也照样给出来，好让调用方按「码关了」说清楚，
    而不是说成「这张码里没有你」。
    """
    mine = []
    for x in group_tasks(db, task):
        enr = (db.query(Enrollment)
               .filter(Enrollment.shift_id == x.shift_id,
                       Enrollment.user_id == user_id,
                       Enrollment.status == "enrolled").first())
        if enr is None:
            continue
        if x.position_id is not None and enr.position_id != x.position_id:
            continue
        mine.append(x)
    return sorted(mine, key=lambda x: not x.active)


def task_of_user(db: OrmSession, task: CheckinTask,
                 user_id: str) -> CheckinTask:
    """扫到这张码的人落在组里哪一行：他在那一场有正式报名、岗位又对得上的那行。

    一张码管好几个岗位时，记录要落到**他自己的岗位**那一格上：时段、可签时间
    窗、到岗名单、时长全按那一格算。独享一张码的行原样返回（没报名、岗位对
    不上由 _apply_checkin 分别说明是哪一种）。
    组里一行都对不上他，就是拿错了码——这张码上没有他该签的那一格。
    """
    if not task.code_group:
        return task
    mine = tasks_of_user(db, task, user_id)
    if not mine:
        raise HTTPException(403, "这张签到码不包含您报名的岗位")
    return mine[0]


def load_for_user(db: OrmSession, code: str,
                  user_id: str) -> tuple[CheckinTask, Activity, Shift]:
    """扫到的码 → 这个人该签的那一行，以及它所属的活动和场次。

    组里几行可以跨场次，所以场次必须按解析出来的那一行取：拿扫到的那行的
    场次去找名单、算时段，签到就记到别人的岗位上去了。
    """
    task, act, g = _load_task(db, code)
    mine = task_of_user(db, task, user_id)
    if mine.id == task.id:
        return task, act, g
    return mine, db.get(Activity, mine.activity_id), db.get(Shift, mine.shift_id)


def active_period(g: Shift, t: datetime):
    """此刻该看哪一段：正在进行的，没有就取下一段，都完了取最后一段。

    「我的报名」上的签到按钮和定位签到入口都按它选码，才不会拿上一段的码
    去签下一段的到。
    """
    periods = g.sorted_periods()
    if not periods:
        return None
    return (g.current_period(t) or g.next_period(t) or periods[-1])


def _period_task(db: OrmSession, g: Shift, period,
                 position_id: str | None) -> CheckinTask | None:
    """这一段里这个岗位认哪张码：优先本岗位那张，没有就退回这一段的统一码。"""
    tasks = (db.query(CheckinTask)
             .filter(CheckinTask.shift_id == g.id,
                     CheckinTask.period_id == period.id,
                     CheckinTask.active.is_(True))
             .order_by(CheckinTask.created_at.desc()).all())
    if not tasks:
        return None
    return (next((x for x in tasks if x.position_id == position_id), None)
            or next((x for x in tasks if not x.position_id), None) or tasks[0])


def signable_task(db: OrmSession, g: Shift, period, position_id: str | None,
                  t: datetime) -> CheckinTask | None:
    """这一段里这个岗位的人此刻能扫来签到的那张码，没有为 None。

    口径同 self_sign：码开着（_period_task 只取开着的）、是本岗位或整场统一的
    那张、此刻在它的可签时段里。签到提醒只发给这样的人：码没开或过了截止，
    提醒到了他也签不上，只能去找管理者补签。
    """
    task = _period_task(db, g, period, position_id)
    if task is None:
        return None
    if task.position_id is not None and task.position_id != position_id:
        return None
    start, end = task.window(period)
    return task if start <= t <= end else None


def _has_open_record(db: OrmSession, g: Shift, period, task: CheckinTask,
                     user_id: str) -> bool:
    """他在这一段（时间灵活的场次：这张码）签了到、还没签退。"""
    q = db.query(CheckinRecord).filter(CheckinRecord.user_id == user_id,
                                       CheckinRecord.shift_id == g.id,
                                       CheckinRecord.checkout_at.is_(None))
    if g.flexible_time:
        q = q.filter(CheckinRecord.task_id == task.id)
    else:
        q = q.filter(CheckinRecord.period_id == period.id)
    return q.first() is not None


def resolve_slot(db: OrmSession, g: Shift, position_id: str | None,
                 user_id: str | None = None, t: datetime | None = None):
    """此刻这个人该认哪一段、哪张码，返回 (段, 码)；码可能为 None。

    按**码的可签时段**选，不只看服务时段：前一段 9:00 结束、它的码开到 9:30，
    9:05 时还得认前一段，人才签得了退（2026-12-12 四六级考务现场碰上过）。
    几段的码可签时段叠在一起时：在其中一段签了到、还没签退的人认那一段（签退），
    其他人认最后开的那一段（签到）。
    此刻没有哪张码能签，退回 active_period 那一段，好让调用方说清「还没开 / 已过」。
    """
    t = t or now()
    usable = []
    for p in g.sorted_periods():
        task = _period_task(db, g, p, position_id)
        if task is None:
            continue
        start, end = task.window(p)
        if start <= t <= end:
            usable.append((p, task))
    if usable:
        if user_id is not None:
            for p, task in usable:
                if _has_open_record(db, g, p, task, user_id):
                    return p, task
        return usable[-1]
    period = active_period(g, t)
    if period is None:
        return None, None
    return period, _period_task(db, g, period, position_id)


def resolve_task(db: OrmSession, g: Shift, position_id: str | None,
                 user_id: str | None = None,
                 t: datetime | None = None) -> CheckinTask | None:
    """这一场次、这个岗位、这个人此刻该认哪张签到任务（见 resolve_slot）。

    「我的报名」那边亮不亮按钮、这边落不落记录，两边必须指向同一个任务——
    各判各的，就会出现「按钮亮的是定位签到、提交时算的却是扫码那张」。
    """
    return resolve_slot(db, g, position_id, user_id, t)[1]


def find_record(db: OrmSession, user_id: str, g: Shift,
                task: CheckinTask | None) -> CheckinRecord | None:
    """扫这张码该落在哪条签到记录上。

    一般场次按「人 + 场次 + 时段」只有一条：签到用 A 码、A 关了再开 B 码，
    扫 B 照样是给这一时段那条签退。时间灵活的场次一张码一轮，按
    「人 + 场次 + 码」找——这张码上没有他的记录，扫了就是新的一轮签到。
    """
    q = db.query(CheckinRecord).filter(CheckinRecord.user_id == user_id,
                                       CheckinRecord.shift_id == g.id)
    if g.flexible_time:
        if task is None:
            return None
        rec = (q.filter(CheckinRecord.task_id == task.id)
               .order_by(CheckinRecord.checkin_at.desc()).first())
        if rec is not None:
            return rec
        # 他这一轮是用另一张码签的到，那一项后来被从那张码里取消了（调整签到
        # 对象）：取消时说好了这些人到新码上签退，所以接上那一条，而不是在新码
        # 上另起一轮、把原来那一轮丢给兜底
        return (q.join(CheckinTask, CheckinTask.id == CheckinRecord.task_id)
                .filter(CheckinRecord.checkout_at.is_(None),
                        CheckinTask.removed_at.is_not(None),
                        CheckinTask.period_id == task.period_id)
                .order_by(CheckinRecord.checkin_at.desc()).first())
    elif task is not None:
        q = q.filter(CheckinRecord.period_id == task.period_id)
    return q.order_by(CheckinRecord.checkin_at.desc()).first()


def checkin_count(db: OrmSession, user_id: str, g: Shift) -> int:
    """他在这一场签过几轮到（时间灵活的场次才会多于一次）。"""
    return (db.query(CheckinRecord)
            .filter(CheckinRecord.user_id == user_id,
                    CheckinRecord.shift_id == g.id).count())


def checkout_open(db: OrmSession, g: Shift, t: datetime,
                  period, task: CheckinTask | None = None) -> bool:
    """这一段的码此刻还能不能自己签退：这一段下有任一张签到码开着、且没过截止。

    看的是**这一段**的码而不只是签到时扫的那张：签到用 A 码、A 关了再开 B 码，
    扫 B 照样能签退。只看 A 的话，人明明还能签退，时长这边却已经按这一段结束
    兜底了，两边说的不是一回事。签到时那张码被删了也一样。

    时间灵活的场次一张码一轮，只看这条记录签到时那张码（task）：它关了或过了
    截止，这一轮就签不了退了，换新码签的是下一轮。
    """
    if g.flexible_time:
        return (task is not None and task.active
                and t <= task.window(period)[1])
    tasks = (db.query(CheckinTask)
             .filter(CheckinTask.shift_id == g.id,
                     CheckinTask.period_id == period.id,
                     CheckinTask.active.is_(True)).all())
    return any(t <= x.window(period)[1] for x in tasks)


MOVED = "moved"      # 签到记录的 method / checkout_method：调岗时由系统接续


def carry_over_checkin(db: OrmSession, user_id: str, src: Shift, dst: Shift,
                       position: Position, actor: User,
                       t: datetime | None = None) -> datetime | None:
    """调岗时他在原岗位签了到还没签退：按调岗那一刻签退原岗位、签到新岗位。

    人在现场服务，调岗那一刻就是换岗的那一刻：要是原岗位那条一直挂着，最后
    会按原岗位的时段结束兜底、标待核，和他实际干的对不上；新岗位上又没有记录，
    他扫新岗位的码就成了签到而不是签退。所以两边在这里一次接上，之后他在
    新岗位的码上签退。

    新岗位此刻认的码按 resolve_slot 取（本岗位的码优先，再退到整场统一码）；
    新岗位一张码都还没有时只签退原岗位，返回 None，他到新岗位扫码签到即可。
    返回新岗位那条记录的签到时刻。调用方持有两边的场次锁。
    """
    t = t or now()
    rec = (db.query(CheckinRecord)
           .filter(CheckinRecord.shift_id == src.id,
                   CheckinRecord.user_id == user_id,
                   CheckinRecord.checkout_at.is_(None))
           .order_by(CheckinRecord.checkin_at.desc()).first())
    if rec is None:
        return None
    rec.checkout_at = t
    rec.checkout_method = MOVED
    rec.checkout_by = actor.id
    period, task = resolve_slot(db, dst, position.id, t=t)
    if task is None or period is None:
        return None
    db.add(CheckinRecord(id=uid("ckr"), task_id=task.id,
                         activity_id=dst.activity_id, shift_id=dst.id,
                         period_id=period.id, position_id=position.id,
                         user_id=user_id, method=MOVED, by_user=actor.id,
                         checkin_at=t))
    return t


def geo_anchor(db: OrmSession, task: CheckinTask) -> CheckinGeo | None:
    """这个任务是不是定位签到：有锚点就是（见 CheckinGeo 的说明）。"""
    return (db.query(CheckinGeo)
            .filter(CheckinGeo.task_id == task.id).first())


def _distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """两个坐标之间的地面距离（米），Haversine。

    不用等距圆柱投影之类的近似：几百米这个尺度上两者的差远小于手机定位
    本身的误差（几十米起步），但 Haversine 写起来一样短。
    """
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = (math.sin(dp / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


def _apply_checkin(db: OrmSession, task: CheckinTask, act: Activity, g: Shift,
                   user: User, *, method: str, note: str = "") -> dict:
    """签到/签退的判定只写这一份。

    扫码和定位是两条入口，但「什么时候算签到、什么时候算签退、什么时候该
    挡回去」是同一件事。各写一遍早晚会分叉——比如 10 分钟那道保护窗只加在
    扫码那一侧，定位签到就悄悄成了「当场签退」的后门。
    """
    # 时长封账或正等校青协核准，这场活动就不能再产生签到/签退记录：记录一变
    # 时长就要重算，而部长看的和最终封的必须同一份账。面向志愿者的说法和管理端
    # 的 ensure_hours_editable 不同，另行写。
    if act.hours_locked() or hours_flow.pending_lock(db, act.id) is not None:
        raise HTTPException(409, "本活动的志愿时长已封账，不能再签到签退，请联系负责人")

    t = now()
    period = g.period_of(task.period_id)
    if period is None:
        raise HTTPException(409, "这张签到码没有对应的服务时段，请联系负责人")
    # 签到和签退一样卡在可签时段里：签退没有另外的宽限。过了截止还没签退的，
    # 时长由系统按这一段的结束时间兜底、标记待核，不是让人事后再补扫
    if not task.active:
        raise HTTPException(409, "该签到任务已关闭")
    start, end = task.window(period)
    if t < start:
        raise HTTPException(409, f"签到未开始（{start:%H:%M} 起）")
    if t > end:
        raise HTTPException(409, f"签到已截止（{end:%H:%M} 止）")

    # 岗位模式只用于按摊位分别核验；岗位无独立时间，可签时段 = 场次时段
    position = db.get(Position, task.position_id) if task.position_id else None

    # 必须是该场次的正式成员。行锁读本人的报名行：同一人同场次的签到/签退
    # （相机连读两下、或与管理员补签相撞）在这里串行，下面去找记录再插入
    # 不会各插一条的重复签到记录
    enr = (db.query(Enrollment)
           .filter(Enrollment.shift_id == g.id, Enrollment.user_id == user.id,
                   Enrollment.status == "enrolled").with_for_update().first())
    if enr is None:
        raise HTTPException(403, f"您不是「{act.title}·{g.volunteer_label()}」的志愿者")

    # 分岗位的码只认本岗位的人：码是这个摊位专有的凭据，别的岗位的人扫了它、
    # 记录就落到这个摊位名下。还没定岗（position_id 还是占位岗位「待分配」或
    # 为空）的人也不认这张——他们的码是整场那张统一码。
    if task.position_id is not None and enr.position_id != task.position_id:
        pos = db.get(Position, task.position_id)
        raise HTTPException(
            403, f"这是「{pos.name if pos else '本岗位'}」的签到码，"
                 f"您的岗位不是它，请扫本岗位的码")

    rec = find_record(db, user.id, g, task)

    if rec is None:
        # ---- 签到 ----
        rec = CheckinRecord(id=uid("ckr"), task_id=task.id, activity_id=act.id,
                            shift_id=g.id, period_id=period.id,
                            position_id=(enr.position_id
                                        or (position.id if position else None)),
                            user_id=user.id, method=method, checkin_at=t)
        db.add(rec)
        db.commit()
        rounds = (f"（本岗位第 {checkin_count(db, user.id, g)} 次签到）"
                  if g.flexible_time else "")
        return {"ok": True, "action": "checkin",
                "message": f"签到成功，{user.name} 已到岗{rounds}。" + note,
                "time": t.isoformat(timespec="minutes"),
                "location": (position.location if position and position.location
                             else act.location)}

    if rec.checkout_at:
        if g.flexible_time:
            raise HTTPException(409, "您已用这张签到码签到并签退过；"
                                     "再来服务请扫负责人新开的签到码")
        raise HTTPException(409, "您已完成本岗位的签到与签退，请勿重复操作")

    # 刚签完又扫一遍，多半是「以为没成功」或相机连读了两下。这条要是当成签退，
    # 人就当场被签退了、时长按 0 算——而他自己看不出发生了什么。所以挡回去。
    gap = t - rec.checkin_at
    floor = timedelta(minutes=config.CHECKOUT_MIN_GAP_MINUTES)
    if gap < floor:
        left = math.ceil((floor - gap).total_seconds() / 60)
        raise HTTPException(
            409, f"您 {int(gap.total_seconds() // 60)} 分钟前刚签到，无需重复扫码；"
                 f"{left} 分钟后才能签退")

    # ---- 签退 ----
    rec.checkout_at = t
    rec.checkout_method = method
    db.commit()
    return {"ok": True, "action": "checkout",
            "message": f"签退成功，{user.name} 本次服务时长将按签到签退计算。" + note,
            "time": t.isoformat(timespec="minutes")}


def self_sign(db: OrmSession, enr: Enrollment, g: Shift, act: Activity,
              t: datetime | None = None) -> dict | None:
    """本人此刻自己点一下能签什么：签到、签退，还是刚签到、要等一会儿才能签退。

    「我的报名」里那一行亮不亮、首页卡片和活动详情上放不放签到按钮，都看
    这里；判定和 _apply_checkin 逐条对上（封账、码开没开、在不在可签时段、
    岗位对不对、有没有记录、十分钟那道窗）。前端另算一套的话，就会出现「按钮
    亮着、点了却被挡回来」。

    返回 None 表示现在什么都签不了；否则 {"action": checkin / checkout / wait,
    "method": geo / scan, "task", "period", "start", "end", "record",
    "checkout_from"}。wait 是刚签到、还在保护窗里，checkout_from 是几点起能签退。
    """
    if enr.status != "enrolled":
        return None
    if act.hours_locked() or hours_flow.pending_lock(db, act.id) is not None:
        return None
    t = t or now()
    period, task = resolve_slot(db, g, enr.position_id, enr.user_id, t)
    if task is None or period is None or not task.active:
        return None
    # resolve_slot 找不到本岗位的码、也没有整场统一码时会退到别的岗位那张，
    # 那张扫了只会被「这是别的岗位的签到码」挡回来
    if task.position_id is not None and task.position_id != enr.position_id:
        return None
    start, end = task.window(period)
    if not (start <= t <= end):
        return None
    rec = find_record(db, enr.user_id, g, task)
    if rec is not None and rec.checkout_at:
        return None
    action, checkout_from = "checkin", None
    if rec is not None:
        checkout_from = rec.checkin_at + timedelta(
            minutes=config.CHECKOUT_MIN_GAP_MINUTES)
        action = "wait" if t < checkout_from else "checkout"
        # 等到能签退时码已经过了截止，这一轮就签不了退了
        if action == "wait" and checkout_from > end:
            return None
    return {"action": action,
            "method": "geo" if geo_anchor(db, task) else "scan",
            "task": task, "period": period, "start": start, "end": end,
            "record": rec, "checkout_from": checkout_from}


@router.get("/task/{token}")
def task_info(token: str, db: OrmSession = Depends(db_session),
              user: User = Depends(current_user)):
    """签到落地页要显示的一切：这张码是哪一场哪一段的、现在能不能签、他签过没有。

    一张码管好几个岗位时，显示的是**他自己那一格**（见 task_of_user）：页面上
    写的时段、可签时间和下面按钮按的必须是同一行。
    """
    task, act, g = load_for_user(db, token, user.id)
    position = db.get(Position, task.position_id) if task.position_id else None
    t = now()
    period = g.period_of(task.period_id)
    rec = find_record(db, user.id, g, task)
    start, end = task.window(period)
    state = "active"
    if not task.active:
        state = "closed"
    elif t < start:
        state = "early"
    elif t > end:
        state = "expired"
    mine = (db.query(Enrollment)
            .filter(Enrollment.shift_id == g.id, Enrollment.user_id == user.id,
                    Enrollment.status == "enrolled").first())
    # 统一分配的整场码不带岗位：分到了真实岗位的人看到自己的岗位
    if position is None and mine is not None and mine.position_id:
        own = db.get(Position, mine.position_id)
        position = own if own is not None and not own.is_placeholder else None
    return {
        # 普通岗位一岗一场，shift_name 就是岗位名；统一分配是「上午场志愿者」，
        # 这时页面再单列一行「您的岗位」
        "activity_title": act.title, "shift_name": g.volunteer_label(),
        "needs_assign": g.needs_assign(),
        "group_time": g.span_text(),
        # 这张码属于哪一段：多时段的场次里，签到页要让人认得出今天这一场
        "period_text": period.text(), "period_id": period.id,
        "position": ({"name": position.name, "time_text": position.time_text(),
                     "location": position.place()} if position else None),
        "mode": task.mode, "state": state,
        # 定位签到的场次现场没有码可扫。扫开了这个页面（老二维码打印件还在），
        # 得告诉人该怎么办，而不是等他点了按钮再报错
        "method": "geo" if geo_anchor(db, task) else "scan",
        "enrolled": mine is not None,
        # 时间灵活的场次：checked_in / checked_out 说的是**这张码**这一轮，
        # checkin_count 是本场一共签过几轮
        "flexible_time": g.flexible_time,
        "checkin_count": checkin_count(db, user.id, g),
        "checked_in": rec is not None,
        "checked_out": bool(rec and rec.checkout_at),
        "my_checkin_at": rec.checkin_at.isoformat(timespec="minutes") if rec else None,
        "my_checkout_at": (rec.checkout_at.isoformat(timespec="minutes")
                           if rec and rec.checkout_at else None),
        # 签退截止就是这张码的截止：签退没有另外的宽限（码被提前关掉的话
        # 更早，那时 state 已是 closed）
        "checkout_deadline": end.isoformat(timespec="minutes"),
        "server_time": now().isoformat(timespec="seconds"),
    }


@router.post("/task/{token}")
def do_checkin(token: str, db: OrmSession = Depends(db_session),
               user: User = Depends(current_user)):
    """扫码签到：同一签到码，无记录 → 签到；已签未退 → 签退；已签已退 → 拒绝重复
    （时间灵活的场次换一张新码可以再签一轮，见文件头）。

    但「已签未退」里分两种：刚签完又扫一遍（手滑）和散场回来签退。前者挡回去，
    见下面 CHECKOUT_MIN_GAP_MINUTES。

    一张码管好几个岗位时，先解析出扫码人自己那一行（见 task_of_user），后面的
    判定全按那一行走：他的时段、他的可签时间窗、他那一格的记录。
    """
    task, act, g = load_for_user(db, token, user.id)
    # 这个任务已经改成定位签到了：码要是还能用，定位那道「人在不在场」的
    # 判定当场作废——谁都会挑松的那条路走（老二维码打印件、截图都还在传）。
    # 判的是**他解析到的那一行**有没有锚点，不是这一场有没有：同一场次里
    # 「东门那三个用定位、其余人扫统一码」是正当安排，那种统一码不该被误伤。
    if geo_anchor(db, task):
        raise HTTPException(409, "本岗位是定位签到，请在「我的报名」里点「签到」")
    return _apply_checkin(db, task, act, g, user, method="scan")


class GeoBody(BaseModel):
    lat: float
    lng: float
    accuracy: float = 0        # 手机报的误差半径（米）；拿不到时传 0


@router.post("/enrollments/{enrollment_id}")
def geo_checkin(enrollment_id: str, body: GeoBody,
                db: OrmSession = Depends(db_session),
                user: User = Depends(current_user)):
    """定位签到：志愿者到场点一下，平台拿他的坐标和锚点比距离。

    为什么不复用 /task/{code}：那个入口认的是「码」，而定位签到恰恰是**没有
    码**的场景。要让学生点一下就签，就得把码发给每个报名的人——动态码防代签
    那套当场作废。所以这条入口不带凭据，改用坐标，锚点只有管理者到现场才能量。

    它比扫码弱（手机定位能伪造），定位精度也看环境，所以：
      · 手机报的误差比半径还大就直接拒——那样的定位证明不了他在场；
      · 只对自己名下的报名记录生效，且必须落在这个场次的岗位上。
    """
    enr = db.get(Enrollment, enrollment_id)
    if enr is None or enr.user_id != user.id:
        raise HTTPException(404, "报名记录不存在")
    if enr.status != "enrolled":
        raise HTTPException(403, "您不是本岗位的正式志愿者")
    g = db.get(Shift, enr.shift_id)
    act = db.get(Activity, enr.activity_id)
    if g is None or act is None:
        raise HTTPException(404, "岗位不存在")

    task = resolve_task(db, g, enr.position_id, user.id)
    if task is None:
        raise HTTPException(409, "本岗位还没有签到任务，请联系负责人")
    geo = geo_anchor(db, task)
    if geo is None:
        # 关键的一道门：扫码签到的场次绝不能从这条入口进来。不挡住的话，
        # 谁都能拿两个坐标把「不用扫码」变成默认选项。
        raise HTTPException(409, "本岗位是扫码签到，请扫描现场的签到二维码")

    if body.accuracy and body.accuracy > geo.radius_m:
        raise HTTPException(
            409, f"手机定位误差约 {round(body.accuracy)} 米，比签到范围"
                 f"（{geo.radius_m} 米）还大，证明不了您在现场。"
                 f"请到空旷处或窗边重试。")

    dist = _distance_m(body.lat, body.lng, geo.lat, geo.lng)
    if dist > geo.radius_m:
        raise HTTPException(
            409, f"您距签到点约 {round(dist)} 米，超出签到范围"
                 f"（{geo.radius_m} 米）。请到岗位上再签。")

    d = _apply_checkin(db, task, act, g, user, method="geo",
                       note=f"（距签到点约 {round(dist)} 米）")
    d["distance_m"] = round(dist)
    return d


@router.get("/qr.svg", response_class=Response)
def qr(request: Request, token: str = "", code: str = "", base: str = "",
       db: OrmSession = Depends(db_session)):
    """签到码二维码。内容是签到落地页的完整网址，手机扫码直达。

    两种码都**必须在册才画**。这个口子不需要登录，收下任意一串字符，就等于
    让任何人拿平台的域名生成一张指向任意路径的码贴出去，扫的人无从分辨。
    所以在册判定用的是和扫码同一个入口：动态码要 Redis 里活着，固定码要
    库里存在。
    """
    value = (code or token).strip().upper()
    task = _task_by_code(db, value)
    # 定位签到的任务不画码：画出来也没人能签（do_checkin 会挡回去），
    # 而一张扫了必定失败的码比没有码更坏事——现场会以为是自己手机的问题
    if task is None or geo_anchor(db, task):
        raise HTTPException(404, "签到码无效")
    return page_qr(request, f"/checkin/{value}", base)
