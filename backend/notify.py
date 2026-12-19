"""按人群批量发通知。

两个调用方：管理端的变更/自定义通知，和定时任务里的签到提醒、编辑态超时解冻。
放在这里而不是路由里，是为了让定时任务不必反向 import 路由模块。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session as OrmSession

from .audit import value_text
from .integrations import msgcenter
from .models import (AFFECTED_FIELD, Activity, Attachment, AuditLog,
                     CheckinRecord, Enrollment, Shift, Position, User)

ENROLLED = ("enrolled", "waitlisted", "pending_confirm")


def rows_by_id(db: OrmSession, model, ids) -> dict:
    """一次取一批行，{id: 实体}。

    群发的每一步都是「一批人」：逐个取就是一人一条 SQL，一场几百人的活动
    发一次变更通知要打几百个来回。
    """
    keys = {i for i in ids if i}
    if not keys:
        return {}
    return {row.id: row for row in
            db.query(model).filter(model.id.in_(keys)).all()}


def _users_of(db: OrmSession, user_ids) -> list[User]:
    """两步查询：先 DISTINCT user_id 再取实体。

    整行去重会把 JSON 列（User.roles）带进相等比较，PostgreSQL 的 json
    类型没有等号运算符，会直接报错。
    """
    found = rows_by_id(db, User, (uid_ for (uid_,) in user_ids))
    return [found[uid_] for (uid_,) in user_ids if uid_ in found]


def notify_enrolled(db: OrmSession, act: Activity, template: str, **kw) -> int:
    """通知该活动所有有效报名者（含候补）。不提交，由调用方决定事务边界。"""
    ids = (db.query(Enrollment.user_id)
           .filter(Enrollment.activity_id == act.id,
                   Enrollment.status.in_(ENROLLED))
           .distinct().all())
    users = _users_of(db, ids)
    for u in users:
        # 带上活动 id：站内和企业微信里点这条通知都直接进活动页
        # （前端按 data.activity_id 跳，外发链接见 msgcenter._link_for）
        msgcenter.send_user(db, u, template, data={"activity_id": act.id}, **kw)
    return len(users)


def notify_finished(db: OrmSession, act: Activity) -> int:
    """活动结束（系统到点结束或管理者手动结束），告诉参加了的人时长随后录入。

    只发正式报上名的人：候补和待确认转正的人没参加，发「感谢您的参与」
    是在谢一个没来的人。不提交，由调用方决定事务边界。
    """
    ids = (db.query(Enrollment.user_id)
           .filter(Enrollment.activity_id == act.id,
                   Enrollment.status == "enrolled")
           .distinct().all())
    users = _users_of(db, ids)
    for u in users:
        msgcenter.send_user(db, u, "activity_finished",
                            data={"activity_id": act.id}, activity=act.title)
    return len(users)


# 哪些改动要发「志愿活动信息变更」：只发影响志愿者去哪、几点到、做什么、
# 怎么签到计时长的那几项（2026-12-15 马霄宇定的清单）。名称、简介、联系人、
# 名额、报名门槛这类改了也不发；活动页上的变更记录照旧全列，只有通知挑着发。
# 按留痕对象分：同一个字段名在不同地方意思不同（岗位的「备注」不发，培训/彩排
# 的「备注」发，它常用来告诉大家具体几点来）
NOTIFY_FIELDS = {
    "activity": {"held_periods", "location", "precautions", "volunteer_benefit"},
    "position": {"name", "location", "periods", "service_task", "training_note",
                 "attire", "attire_note", "hours_mode", "flexible_time",
                 "pay_optional", "pay_note", "leader_task"},
    # 「截止后统一分配」那一批：时间、地点，和岗位上同样影响签到计时的两项
    "batch": {"periods", "location", "hours_mode", "flexible_time"},
    "training": {"periods", "location", "note", "hours_mode"},
}
# 只念给组长听的字段
_LEADER_FIELDS = {"leader_task"}
# 培训/彩排改了参加范围时，留痕上记着新圈进来的人和被移出的人（下划线开头，
# 不进变更明细，见 AuditLog.out）
JOINED_FIELD, LEFT_FIELD = "_joined", "_left"
# 场次一级的留痕只剩统一分配和培训/彩排，它们的名字自己说得清，不加前缀
_WHERE = {"position": "岗位"}
# 一条通知里最多写几项改动。编辑期间改几十处是常事，整摞念完没人看得下去，
# 剩下的让他到活动页的变更记录里看
_MAX_LINES = 8


def notify_changes(changes: list[dict], kind: str) -> list[dict]:
    """一条留痕的变更明细里要念给志愿者的那几项。kind 见 NOTIFY_FIELDS。"""
    keep = NOTIFY_FIELDS.get(kind, set())
    return [c for c in changes or [] if c.get("field") in keep]


def change_text(changes: list[dict]) -> str:
    return "；".join(
        f"{c['label']}：{value_text(c['old']) or '（空）'}"
        f"→{value_text(c['new']) or '（空）'}" for c in changes)


def _where(act: Activity, row: AuditLog) -> str:
    if row.target_type == "activity":
        return "活动信息"
    name = row.target_label.removeprefix(f"{act.title}·")
    return f"{_WHERE.get(row.target_type, '')}「{name}」"


def _ids(row: AuditLog, field: str) -> set[str]:
    return {uid_ for c in row.changes or [] if c.get("field") == field
            for uid_ in str(c.get("new", "")).split(",") if uid_}


def _enrolled(db: OrmSession, col, key, *, leaders: bool = False) -> set[str]:
    q = db.query(Enrollment.user_id).filter(col == key,
                                            Enrollment.status.in_(ENROLLED))
    if leaders:
        q = q.filter(Enrollment.status == "enrolled",
                     Enrollment.is_leader.is_(True))
    return {r[0] for r in q.all()}


def _was_in(rows: list[AuditLog]) -> dict[tuple[str, str], bool]:
    """这次调整开始前，各人在不在各场培训/彩排里：{(场次, 人): 在不在}。

    看他在这段留痕里第一次出现是被圈进来（原来不在）还是被移出去（原来在）。
    """
    out: dict[tuple[str, str], bool] = {}
    for row in rows:
        if row.target_type != "group":
            continue
        for field, was in ((JOINED_FIELD, False), (LEFT_FIELD, True)):
            for uid_ in _ids(row, field):
                out.setdefault((row.target_id, uid_), was)
    return out


def _training_lines(db: OrmSession, act: Activity, g: Shift | None,
                    row: AuditLog,
                    was_in: dict[tuple[str, str], bool]) -> dict[str, str]:
    """培训/彩排改了参加范围：新圈进来的人和被移出的人各一句。

    名单是改范围那一刻记下的，通知要等保存发布才发：中间他可能被调去别的岗位、
    岗位被删、范围又改了回去。所以拿调整前（was_in，见 _was_in）和此刻比：
    原来不在、现在在的才说「需要参加」，原来在、现在不在的才说「不用参加了」，
    兜了一圈回到原样的什么都不说。"""
    if g is None:
        return {}
    now_in = _enrolled(db, Enrollment.shift_id, g.id)
    out = {}
    word, name = g.kind_label(), g.name
    where = g.location or act.location
    detail = "，".join(x for x in (g.span_text(), where) if x)
    for uid_ in _ids(row, JOINED_FIELD) | _ids(row, LEFT_FIELD):
        was = was_in.get((g.id, uid_), uid_ in _ids(row, LEFT_FIELD))
        if not was and uid_ in now_in:
            out[uid_] = f"需要参加{word}「{name}」" + (f"（{detail}）" if detail else "")
        elif was and uid_ not in now_in:
            out[uid_] = f"不用参加{word}「{name}」了"
    return out


def _row_lines(db: OrmSession, act: Activity, row: AuditLog,
               everyone: set[str],
               was_in: dict[tuple[str, str], bool]) -> dict[str, list[str]]:
    """一条留痕在通知里给谁念哪几句：{user_id: [句子]}。

    岗位的改动告诉这个岗位的人，场次的改动告诉这一场的人，活动信息的改动
    告诉全活动的报名者；只念 NOTIFY_FIELDS 里的字段，一项不剩就谁也不告诉。
    岗位、场次删掉之后库里已经找不到它名下的报名，留痕上记着的受影响的人
    （AFFECTED_FIELD）也算进来，不然恰恰是被取消报名的人收不到通知。
    """
    affected = _ids(row, AFFECTED_FIELD)
    out: dict[str, list[str]] = {}

    def add(users, line):
        for uid_ in users:
            out.setdefault(uid_, []).append(line)

    if row.target_type == "activity":
        # 活动一级可见的非修改留痕只有「恢复报名」，报名时间不发
        if row.action != "update":
            return out
        shown = notify_changes(row.changes, "activity")
        if shown:
            add(everyone, _where(act, row) + "：" + change_text(shown))
        return out

    if row.target_type == "material":
        # 岗位学习材料上传的老留痕（材料现在在活动资料库里，新传的由上传时
        # 勾选通知，不再走这里）：告诉还能看到它的岗位上的人
        att = db.get(Attachment, row.target_id)
        if att is not None and att.visibility == "posts":
            people = set()
            for pid in att.visible_posts or []:
                people |= _enrolled(db, Enrollment.position_id, pid)
            add(people | affected, row.summary)
        return out

    if row.target_type == "group":
        col, g = Enrollment.shift_id, db.get(Shift, row.target_id)
        kind = "training" if g is not None and g.is_attached() else "batch"
    elif row.target_type == "position":
        col, g, kind = Enrollment.position_id, None, "position"
    else:
        return out
    people = _enrolled(db, col, row.target_id)
    # 删除另外成句，不用留痕的摘要：那句是给管理者看的，带着「（强制，含 N
    # 条报名记录）」这类对内口径，照原文发给志愿者不合适
    if row.action == "delete":
        add(people | affected, _where(act, row) + "已取消")
        return out
    if row.action != "update":
        # 新建培训/彩排、新建复制岗位：用留痕摘要（新岗位上本来就还没有人）
        add(people | affected, row.summary)
        return out
    shown = notify_changes(row.changes, kind)
    common = [c for c in shown if c["field"] not in _LEADER_FIELDS]
    lead = [c for c in shown if c["field"] in _LEADER_FIELDS]
    # 组长任务全组一份，组长可能站在同组另一个岗位上（记在 affected 里）
    leaders = (_enrolled(db, col, row.target_id, leaders=True) | affected
               if lead else set())
    for uid_ in people | leaders:
        mine = common + (lead if uid_ in leaders else [])
        if mine:
            out.setdefault(uid_, []).append(_where(act, row) + "："
                                            + change_text(mine))
    if kind == "training":
        for uid_, line in _training_lines(db, act, g, row, was_in).items():
            out.setdefault(uid_, []).append(line)
    return out


def notify_edit_changes(db: OrmSession, act: Activity, since: datetime) -> int:
    """编辑态结束（保存并发布、超时自动解冻）时，把这段时间的改动按人汇总，
    每人一条「活动变更提醒」，只写跟他有关的改动，逐项带上前后值。

    编辑期间每改一处就发一条的话，调一次岗位志愿者能收到十几条，内容还
    互相覆盖，看到最后也拼不出现在到底是什么安排。
    依据是 since 之后对志愿者可见的留痕：它本来就是「你报名之后发生了什么
    变化」那张表，通知按 NOTIFY_FIELDS 从里面挑影响志愿者的那几项。
    不提交，由调用方决定事务边界。返回通知了几个人。
    """
    rows = (db.query(AuditLog)
            .filter(AuditLog.activity_id == act.id,
                    AuditLog.created_at >= since,
                    AuditLog.visible.is_(True))
            .order_by(AuditLog.created_at).all())
    everyone = {r[0] for r in db.query(Enrollment.user_id)
                .filter(Enrollment.activity_id == act.id,
                        Enrollment.status.in_(ENROLLED)).distinct().all()}
    lines: dict[str, list[str]] = {}
    was_in = _was_in(rows)
    for row in rows:
        for uid_, said in _row_lines(db, act, row, everyone, was_in).items():
            mine = lines.setdefault(uid_, [])
            for line in said:
                if line not in mine:
                    mine.append(line)
    users = rows_by_id(db, User, lines)
    n = 0
    for uid_, mine in lines.items():
        u = users.get(uid_)
        if u is None or not mine:
            continue
        # 留**最新**的几条：志愿者要知道的是「现在是什么安排」，
        # 留下最早几条的话，最后改成什么样反而看不见了
        shown = mine[-_MAX_LINES:]
        rest = len(mine) - len(shown)
        if rest > 0:
            shown.insert(0, f"……另有更早的 {rest} 项改动，详见活动页的变更记录")
        msgcenter.send_user(db, u, "activity_changed",
                            data={"activity_id": act.id},
                            activity=act.title, change_summary="\n".join(shown))
        n += 1
    return n


def notify_checkin(db: OrmSession, g: Shift, *, period=None,
                   position_ids: list[str] | None = None,
                   signable_only: bool = False,
                   need_ack: bool = False,
                   batch_id: str | None = None,
                   t: datetime | None = None) -> int:
    """给某场次还没签到的正式志愿者发签到提醒，地点按各自岗位给到人。
    返回发了几个人。

    两种用法：
    - 开始前的自动提醒（signable_only=False）：不看签到码，发给这一段所有
      还没签到的人。管理者忘了开码时，志愿者到场会提醒他。
    - 管理者补发（signable_only=True）：只发给此刻能签到的人，口径同本人
      自己签到（checkin.signable_task）：他的岗位此刻有一张开着、且在可签时段
      里的码。码没开、已关或过了截止时，提醒到了他也签不上，只能找管理者补签。
      正文写这张码的签到截止。要给 period。
    period 是这一条提醒说的那一段：多时段的场次按时段各提醒一次，
    只跳过在这一段已经签过到的人，消息里也写清是哪一段。
    position_ids 限定范围：现场催场往往是「东门那三个人没到」，
    整场次群发会打扰到已经在岗的其他岗位。
    need_ack=True 时要求本人点「我已知悉」，管理端按 batch_id 看谁还没回。
    """
    from .models import now
    from .routers.checkin import signable_task

    t = t or now()
    act = db.get(Activity, g.activity_id)
    if signable_only:
        # 时长已锁定（或在锁定流程里）时谁都签不了，口径同 checkin.self_sign
        from . import hours as hours_flow
        if act.hours_locked() or hours_flow.pending_lock(db, act.id) is not None:
            return 0
    q = (db.query(Enrollment)
         .filter(Enrollment.shift_id == g.id,
                 Enrollment.status == "enrolled",
                 # 请了假的人不再催他签到：他已经说过来不了了
                 Enrollment.excused.is_(False)))
    if position_ids:
        q = q.filter(Enrollment.position_id.in_(position_ids))
    rows = q.all()
    qc = db.query(CheckinRecord.user_id).filter(CheckinRecord.shift_id == g.id)
    if period is not None:
        qc = qc.filter(CheckinRecord.period_id == period.id)
    checked = {r[0] for r in qc.all()}
    todo = [e for e in rows if e.user_id not in checked]
    # 同一岗位的人认的是同一张码，按岗位算一次
    tasks: dict = {}
    if signable_only:
        for e in todo:
            if e.position_id not in tasks:
                tasks[e.position_id] = signable_task(db, g, period,
                                                     e.position_id, t)
        todo = [e for e in todo if tasks[e.position_id] is not None]
    users = rows_by_id(db, User, (e.user_id for e in todo))
    positions = rows_by_id(db, Position, (e.position_id for e in todo))
    n = 0
    for enr in todo:
        u = users.get(enr.user_id)
        if u is None:
            continue
        position = positions.get(enr.position_id) if enr.position_id else None
        # 培训/彩排在自己的地点，不在岗位上；服务场次口径同 Position.place
        # （岗位 → 场次 → 活动），和分配、变更通知里写的地点一致
        if g.is_attached() or position is None:
            loc = g.location or act.location or "活动集合点"
        else:
            loc = position.place()
        if g.is_attached():
            label = g.kind_label()          # 「培训」「彩排」，不是「待分配」
        else:
            label = position.name if position else "由负责人安排"
        # 多时段时把这一段写进消息：「· 检录组（10-25（周六）上午）」
        where = (f"{g.volunteer_label()}（{period.text()}）"
                 if period is not None and len(g.periods) > 1 else g.volunteer_label())
        # 普通岗位的场次名就是岗位名，抬头写过就不再单列一行
        pline = msgcenter.position_line(g.volunteer_label(), label)
        # activity_id 是「提醒未签收」判权限的依据，不能省
        data = {"activity_id": act.id}
        if signable_only:
            end = tasks[enr.position_id].window(period)[1]
            # 截止不在今天（码开到第二天）时带上日期，免得看成今天几点
            deadline = (f"{end:%H:%M}" if end.date() == t.date()
                        else f"{end.month}月{end.day}日 {end:%H:%M}")
            msgcenter.send_user(db, u, "checkin_open", activity=act.title,
                                shift=where, position=label, deadline=deadline,
                                position_line=pline, loc=loc, data=data,
                                need_ack=need_ack, batch_id=batch_id)
        else:
            msgcenter.send_user(db, u, "checkin_reminder", activity=act.title,
                                shift=where, position=label,
                                position_line=pline, loc=loc, data=data,
                                need_ack=need_ack, batch_id=batch_id)
        n += 1
    return n


def notify(db: OrmSession, user: User, title: str, content: str, *,
           data: dict | None = None) -> None:
    """给一个人发一条通知。用在没必要做成模板的一次性事务上。"""
    msgcenter.send_user(db, user, "custom", data=data,
                    title=title, content=content)


def notify_managers(db: OrmSession, activity_id: str, title: str,
                    content: str, *, duty: str = "", tab: str = "",
                    skip_user_id: str = "") -> int:
    """通知该活动的管理者。

    duty 指明这条消息属于哪一摊事（见 ActivityManager.DUTIES）：分了工的人
    只收自己那摊，没分工的人什么都收。一场大活动十几个管理者，每条变动都
    群发的结果就是所有人都把通知关掉。
    tab 是点开后直接打开的活动管理页签（见 msgcenter.MANAGE_TABS）。
    skip_user_id：点了这一下的人自己，不用再通知他。
    """
    from .models import ActivityManager

    rows = (db.query(ActivityManager)
            .filter(ActivityManager.activity_id == activity_id).all())
    users = rows_by_id(db, User, (row.user_id for row in rows))
    n = 0
    for row in rows:
        if duty and row.duties and duty not in row.duties:
            continue
        if skip_user_id and row.user_id == skip_user_id:
            continue
        u = users.get(row.user_id)
        if u is not None:
            # 点开进活动管理页：这些消息说的都是管理者要在那儿办的事
            data = {"activity_id": activity_id, "route": "manage"}
            if tab:
                data["tab"] = tab
            msgcenter.send_user(db, u, "custom", data=data,
                            title=title, content=content)
            n += 1
    return n


def notify_locked_dropout(db: OrmSession, enr, user: User) -> None:
    """名单确认后有人退出，立刻告诉管理者。

    只在确认后推：报名期每天几十条变动，逐条推等于让老师关掉通知。正文带当前
    人数和候补人数，最后一句按「暂停没暂停 × 有没有候补」说清空位接下来会怎样，
    老师一眼知道要不要手动转正或补招。

    调用方先递补（promote_all）再调它：候补队首此时已转成待确认，人数和候补
    数都是递补之后的。待确认的人要本人确认才算正式报名，所以还不计入人数，
    但仍在候补队列里（口径同 waitlist_rows）。
    """
    from .enroll_logic import (promotion_blocked, shift_enrolled_count,
                               waitlist_rows)
    from .models import Activity, Position, Shift

    shift = db.get(Shift, enr.shift_id)
    act = db.get(Activity, enr.activity_id)
    position = db.get(Position, enr.position_id) if enr.position_id else None
    # 普通岗位一岗一场，场次名就是岗位名，写一遍；统一分配写「批名·岗位」
    where = (f"{shift.name}·{position.name}"
             if position and shift.needs_assign() and not position.is_placeholder
             else shift.name)
    enrolled = shift_enrolled_count(db, shift.id)
    capacity = shift.total_capacity()
    gap = max(0, capacity - enrolled)
    # 候补队列：统一分配整批一条队（排在占位岗位上），普通岗位按岗位分队；
    # 暂停也按队列所在的那个岗位看，和 promote_all 判能不能顶上是同一个口径
    queue_pos = shift.placeholder() if shift.needs_assign() else position
    queue = waitlist_rows(db, shift.id)
    if not shift.needs_assign() and position is not None:
        queue = [r for r in queue if r.position_id == position.id]
    waiting = len(queue)
    paused = promotion_blocked(shift, queue_pos)
    if not gap:
        tail = f"目前 {enrolled}/{capacity} 人，人数已满。"
    else:
        tail = (f"目前 {enrolled}/{capacity} 人，缺 {gap} 人；"
                + (f"候补 {waiting} 人。" if waiting else "无候补。")
                + LOCKED_DROPOUT_NEXT[(paused, bool(waiting))])
    notify_managers(
        db, act.id,
        LOCKED_DROPOUT_TITLE.format(activity=act.title),
        LOCKED_DROPOUT_BODY.format(name=user.name, student_id=user.student_id,
                                   where=where) + "\n" + tail,
        duty="roster", tab="roster")


LOCKED_DROPOUT_TITLE = "志愿者退出提醒｜{activity}"
LOCKED_DROPOUT_BODY = ("{name}（{student_id}）在名单确认后退出了「{where}」，"
                       "本次退出已记录。")
# 空位接下来会怎样，按 (暂停报名, 有候补) 取
LOCKED_DROPOUT_NEXT = {
    (True, True): "报名已暂停，候补不会自动递补，可在名单里手动转正。",
    (True, False): "报名已暂停，可恢复报名开放给志愿者。",
    (False, True): "空位由候补自动按顺序递补。",
    (False, False): "志愿者可以报名。",
}
