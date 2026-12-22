"""活动阶段闸门：到了哪一步就不许再动哪些东西。

两条线，各管一段：

  · 活动结束（finished/vb_pending/completed）——安排定死了。时长是按结束那一刻的岗位与
    名单算出来的，事后再改岗位、改名额、改基本信息，改的是一份已经生效的
    记录，跟结出来的账对不上。
  · 时长封账——核准之后一旦提交校青协审核就冻结，锁定之后更不许动。审核期间
    也拦，是因为部长看的必须和最终封的是同一份账。要改就先申请解锁。

发布之后、报名开始前还有一段可以直接改（见 prereg_open）。

分两条而不是一条：活动结束之后、时长锁定之前还有一段，补签到、补招人、补录
时长都在这一段里发生——账还没结完，这些正是结账要用的工具。岗位上决定时长的
那几项（时段、时长认定、可选劳务）和岗位的文字说明也在这一段里能改（见
after_finish_open）：活动当天的安排常和计划不一样，不让改，时长就只能一笔一笔
手动补。名额、组长、确认名单这类只跟报名有关的，结束后照旧不能改。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session as OrmSession

from . import hours as hours_flow
from .models import Activity, Application, Enrollment, now

# 报名开始前这么久起，岗位设置与报名问卷锁定
PREREG_LOCK = timedelta(hours=1)


def prereg_lock_at(act: Activity) -> datetime | None:
    """已发布的活动在这一刻之前可以不进调整状态、直接改岗位和报名问卷。
    不是这种情况（没发布、已经开始报名、没有报名时间）时为 None。"""
    if act.status != "published" or act.reg_start is None:
        return None
    lock = act.reg_start - PREREG_LOCK
    return lock if now() < lock else None


def prereg_open(db: OrmSession, act: Activity) -> bool:
    """已发布、离报名开始还超过 PREREG_LOCK，而且名单上还没有人。

    这时广场上看得到活动，但没人报得上名，直接改不会让谁看到改了一半的岗位，
    也不用给谁发变更通知。名单上有人（补招进来的，或者报名开始后又把报名
    时间往后挪）就不算：改岗位要进调整状态，保存时按人通知；问卷已经有人
    按原题答过，不能再改。
    有人占着调整状态时也不算：他在调整状态里把报名开始往后挪了，别人就会被
    当成「报名前直接改」，改动不经调整状态，对方一点「放弃改动」又一并撤掉。
    这时一律按调整状态的规矩走。
    """
    if act.editing_since is not None:
        return False
    if prereg_lock_at(act) is None:
        return False
    if db.query(Enrollment.id).filter(Enrollment.activity_id == act.id).first():
        return False
    return db.query(Application.id).filter(
        Application.activity_id == act.id).first() is None


def structure_open(db: OrmSession, act: Activity) -> bool:
    """不进调整状态就能改岗位：还没发布，或者在报名开始前那一段（见 prereg_open）。"""
    return act.is_unpublished() or prereg_open(db, act)


def ensure_not_finished(act: Activity) -> None:
    """活动还没结束才让改。"""
    if act.status in ("finished", "vb_pending", "completed"):
        raise HTTPException(
            409, f"活动{act.label_status()}，不能再修改；如确需更正请联系管理员")


FINISHED_STATUSES = ("finished", "vb_pending", "completed")


def is_finished(act: Activity) -> bool:
    return act.status in FINISHED_STATUSES


def after_finish_open(db: OrmSession, act: Activity) -> bool:
    """活动已结束、时长还没提交审核：这时可以直接改岗位的时段、时长认定、
    劳务和文字说明，不用进调整状态（没人报名了，用不着暂停报名）。提交审核
    之后部长看的和最终封的得是同一份账，要改先申请解锁。"""
    return (act.status == "finished" and not act.is_record()
            and not act.hours_locked()
            and hours_flow.pending_lock(db, act.id) is None)


def after_finish_settings_open(db: OrmSession, act: Activity) -> bool:
    """活动已结束、时长还没提交审核：活动信息（含报酬方式）还能改。补记录活动
    审批通过就是「已结束」，同样在这一段里能改。"""
    return (act.status == "finished" and not act.hours_locked()
            and hours_flow.pending_lock(db, act.id) is None)


def ensure_after_finish_open(db: OrmSession, act: Activity) -> None:
    """结束后改岗位的闸门：时长还开着、而且活动停在「已结束」。"""
    ensure_hours_editable(db, act)
    if act.status != "finished":
        ensure_not_finished(act)


def ensure_hours_editable(db: OrmSession, act: Activity) -> None:
    """时长这本账还开着才让改。"""
    if act.hours_locked():
        raise HTTPException(
            409, f"「{act.title}」的时长已于 "
                 f"{act.hours_locked_at:%Y-%m-%d %H:%M} 锁定，"
                 f"如需修改请先申请解锁并由校青协审批")
    if hours_flow.pending_lock(db, act.id) is not None:
        raise HTTPException(
            409, f"「{act.title}」的时长正在等校青协审批锁定，"
                 f"审批期间不能修改；如需改动请让审批人先驳回")
