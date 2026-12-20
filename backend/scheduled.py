"""定时任务：候补清扫、定时发布、活动状态自动流转、报名开始提醒、签到提醒、组长空缺提醒、人员变动日报、编辑解冻、
值班日报、审批与志愿反馈超时催办、志愿北京外联确认催办与重提提醒。

由 main.py 的协程每分钟驱动一次。几件事互不依赖，一件出错不影响其余——
任何一件长期不跑都没有外部表现，直到有人发现名额空转或提醒没发出去。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from . import config, rules
from .audit import log as audit_log
from .enroll_logic import close_waitlists_at_start, expire_stale_promotions
from .integrations import msgcenter
from .models import (Activity, ActivitySubscription, ApprovalEvent, AuditLog,
                     Department, DutyHandover, Feedback,
                     Enrollment, HoursClaim, HoursRequest, Position, Shift,
                     ShiftPeriod,
                     User, VbConfirm, now)
from .notify import (notify_checkin, notify_edit_changes, notify_finished,
                     notify_managers)
from .perm import activity_manager_ids

logger = logging.getLogger(__name__)


def run_once(db: OrmSession) -> dict[str, int]:
    """跑一轮。每件事单独兜异常，返回各自处理的条数。"""
    result = {}
    for name, job in (("promotions", expire_stale_promotions),
                      ("waitlists", close_waitlists_at_start),
                      # 排在状态流转之前：停机再起来时，先给没处理的申请收口
                      ("undecided", expire_undecided_applications),
                      ("scheduled_publish", publish_due_activities),
                      ("advanced", auto_advance_activities),
                      ("reminders", send_checkin_reminders),
                      ("checkout_reminders", send_checkout_reminders),
                      ("reg_reminders", send_reg_open_reminders),
                      ("leader_vacancies", send_leader_vacancy_alerts),
                      ("digests", send_roster_digests),
                      ("approvals", remind_stale_approvals),
                      ("volunteer_feedback", remind_stale_feedback),
                      ("hours_approvals", remind_stale_hours_requests),
                      ("hours_claims", remind_stale_claims),
                      ("vb_confirms", remind_stale_vb_confirms),
                      ("vb_resubmit", remind_vb_resubmit),
                      ("duty_digests", send_duty_digests),
                      ("duty_handover_reminders", send_duty_handover_reminders),
                      ("hours_lock_requests", submit_lock_when_due),
                      ("unlocked", release_stale_edit_locks),
                      ("sessions", purge_expired_sessions),
                      ("orphan_files", purge_orphan_attachments),
                      ("unsent_notify_files", purge_unsent_notify_files),
                      ("stored_files", purge_unused_files),
                      ("oplogs", purge_oplogs),
                      ("error_alerts", alert_frequent_errors),
                      ("storage", check_storage)):
        try:
            result[name] = job(db)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("定时任务 %s 出错", name)
            result[name] = 0
    return result


# ======================= 报名后筛选：开场自动落选 =======================

def expire_undecided_applications(db: OrmSession) -> int:
    """意向场次开始时仍没处理的申请自动落选，逻辑见 screening.expire_undecided。"""
    from .routers.screening import expire_undecided
    return expire_undecided(db)


# ======================= 定时发布 =======================

def publish_due_activities(db: OrmSession) -> int:
    """定时发布的时刻到了：

    · 审批已通过的，走和「立即发布」同一条路（staff_activities.publish_approved：
      上广场、留痕、发上新提醒），再通知活动管理者已按时发布。正在调整中也照发。
    · 还在审批中的，改成「通过后立即发布」，通知活动管理者。
    · 审批通过后结构不够格公开（比如报名截止已过），不发，改成「通过后手动
      发布」、留痕并通知活动管理者，免得每分钟重试一遍。

    每个活动先抢行锁再复核状态：「立即发布」或审批同时到时，只有一边做成，
    提醒只发一轮。
    """
    from fastapi import HTTPException

    from . import watch
    from .routers.staff_activities import (publish_approved, publish_at_text,
                                           unpublishable_reason)

    t = now()
    ids = [r[0] for r in db.query(Activity.id).filter(
        Activity.publish_mode == "scheduled", Activity.publish_at.isnot(None),
        Activity.publish_at <= t,
        Activity.status.in_(("pending", "approved"))).all()]
    db.rollback()
    done = 0
    for aid in ids:
        act = (db.query(Activity).filter(Activity.id == aid)
               .populate_existing().with_for_update(skip_locked=True)
               .one_or_none())
        if act is None or act.publish_mode != "scheduled" \
                or act.publish_at is None or act.publish_at > t \
                or act.status not in ("pending", "approved"):
            db.rollback()
            continue
        at_text = publish_at_text(act.publish_at)
        if act.status == "pending":
            act.publish_mode, act.publish_at = "auto", None
            audit_log(db, actor=None, action="update", target_type="activity",
                      target_id=act.id, target_label=act.title, activity_id=act.id,
                      summary=f"定时发布时间（{at_text}）已到，活动仍在审批中，"
                              f"发布方式改为「通过后立即发布」")
            notify_managers(db, act.id, f"定时发布未执行｜{act.title}",
                            f"「{act.title}」原定于 {at_text} 发布，目前仍在审批中，"
                            f"已改为审批通过后立即发布，可到管理页修改发布方式。",
                            tab="review")
            db.commit()
            done += 1
            continue
        try:
            alert = publish_approved(db, act, None)
        except HTTPException as e:
            act.publish_mode, act.publish_at = "manual", None
            audit_log(db, actor=None, action="update", target_type="activity",
                      target_id=act.id, target_label=act.title, activity_id=act.id,
                      summary=f"定时发布时间（{at_text}）已到，未能发布：{e.detail}；"
                              f"发布方式改为「通过后手动发布」")
            notify_managers(db, act.id, f"定时发布未执行｜{act.title}",
                            f"「{act.title}」原定于 {at_text} 发布，"
                            f"{unpublishable_reason(act)}，未自动发布，"
                            f"已改为通过后手动发布。请到管理页检查活动安排后再发布。")
            db.commit()
            done += 1
            continue
        reg = act.reg_start
        reg_text = (f"报名将于 {publish_at_text(reg)} 开始" if reg > t
                    else f"报名已于 {publish_at_text(reg)} 开始")
        notify_managers(db, act.id, f"活动已按时发布｜{act.title}",
                        f"「{act.title}」已于 {at_text} 按设定时间在活动广场发布，"
                        f"{reg_text}。")
        db.commit()
        done += 1
        if alert:
            watch.send_bg(act.id)
    return done


# ======================= 活动状态自动流转 =======================

def _advance(db: OrmSession, act: Activity, target: str, action: str,
             summary: str) -> None:
    act.status = target
    audit_log(db, actor=None, action=action, target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=summary)


def finish_at(db: OrmSession, act: Activity, span) -> datetime | None:
    """活动该自动结束的时刻：最后一段结束，和开着的签到码里最晚的截止，取晚的。

    活动一结束，签到码就不能再改时段、重新开启。码还开着时就结束的话，现场
    拖堂要延长签退时间，管理者已经改不了，没签退的人只能等手动补签退。
    """
    from .models import CheckinTask

    end = span[1] if span else None
    for task in (db.query(CheckinTask)
                 .filter(CheckinTask.activity_id == act.id,
                         CheckinTask.active.is_(True)).all()):
        period = db.get(ShiftPeriod, task.period_id) if task.period_id else None
        if period is None:
            continue
        close = task.window(period)[1]
        end = close if end is None else max(end, close)
    return end


def auto_advance_activities(db: OrmSession) -> int:
    """报名截止 → 已截止；全部场次结束、开着的签到码也都过了截止 → 已结束
    （见 finish_at）。

    没有这一步的话，活动会永远停在「报名中」，广场上靠展示层按时间猜状态，
    而报名接口只认数据库里的状态——于是页面显示「已结束」却还能报名。
    筹备中的活动不自动流转：它还没公开，进度由老师自己掌握。
    """
    t = now()
    changed = 0
    rows = (db.query(Activity)
            .filter(Activity.status.in_(("published", "closed"))).all())
    for act in rows:
        span = act.time_span()
        if act.status == "published":
            deadline = act.reg_end or (span[0] if span else None)
            if deadline and t > deadline:
                _advance(db, act, "closed", "close",
                         f"报名截止时间（{deadline:%Y-%m-%d %H:%M}）已到，系统自动停止报名")
                notify_managers_to_assign(db, act)
                changed += 1
        # 同一轮里接着判：截止后场次也已结束的，一次到位，不用等下一分钟
        end = finish_at(db, act, span)
        if act.status == "closed" and end and t > end:
            _advance(db, act, "finished", "finish",
                     f"全部岗位已结束、签到码已截止（{end:%Y-%m-%d %H:%M}），系统自动结束活动。")
            notify_finished(db, act)
            changed += 1
    if changed:
        db.commit()
    return changed


def submit_lock_when_due(db: OrmSession) -> int:
    """申诉截止时间到了、又没人申诉的活动，自动提交时长锁定审批。

    锁不锁由校青协拍板，系统只负责把账送上去。有人正在申诉就先放着——
    管理者收到过通知了，处理完再核准一次。
    被驳回的不会再自动送一次：重新核准（hours_approved_at 往后走）之后才算
    新一轮，否则驳回的下一分钟又提交，等于没驳。
    二级团体活动缺盖章立项书或盖章结项书的不送，提醒管理者一次；补传之后下一轮照常送。
    还没填志愿北京活动名称的也不送（锁定后要推给外联核对，没有名称就推不出去），
    同样每轮提醒管理者一次；填上之后下一轮照常送。
    """
    from . import liaison
    from .hours import submit_lock
    from .models import HoursAppeal, HoursRequest
    from .routers.staff_ops import _notify_lock_approvers

    t = now()
    rows = (db.query(Activity)
            .filter(Activity.hours_locked_at.is_(None),
                    Activity.appeal_deadline.isnot(None),
                    Activity.appeal_deadline < t).all())
    sent = reminded = 0
    for row in rows:
        # 与补记录名单写入、人工核准和人工报批串行；排锁后重读，
        # 名单刚变更并撤销核准的活动不能再按旧截止时间自动报批。
        act = (db.query(Activity).filter(Activity.id == row.id)
               .populate_existing().with_for_update().one())
        if (act.hours_locked_at is not None or act.hours_approved_at is None
                or act.appeal_deadline is None or act.appeal_deadline >= t
                or act.status != "finished"):
            continue
        # 正在调整岗位：时段、劳务可能马上要变，保存时会撤销核准，等它保存完
        if act.editing_since is not None:
            continue
        pending = (db.query(HoursAppeal)
                   .filter(HoursAppeal.activity_id == act.id,
                           HoursAppeal.status == "pending").count())
        if pending:
            continue
        since = act.hours_approved_at or act.appeal_deadline
        if (db.query(HoursRequest)
                .filter(HoursRequest.activity_id == act.id,
                        HoursRequest.kind == "lock",
                        HoursRequest.created_at >= since).first()):
            continue
        missing = liaison.missing_stamped(db, act)
        if missing:
            # 每一轮自动报批提醒一次：时长每核准一次算新的一轮（since 往后走）。
            # 定时任务每分钟一趟，不记下来就是每分钟一条
            if act.stamped_reminded_at is None or act.stamped_reminded_at < since:
                act.stamped_reminded_at = t
                notify_managers(
                    db, act.id, f"请上传活动材料｜{act.title}",
                    f"「{act.title}」的时长确认已结束，本该自动提交时长审核，"
                    f"但这是二级团体活动，还没有上传{'、'.join(missing)}。\n"
                    f"请到活动管理 →「审核」页签上传。上传后系统将在一分钟内自动"
                    f"提交，也可直接点击「提交时长审核」。",
                    duty="hours", tab="review")
                reminded += 1
            continue
        if not act.vb_names:
            if act.vb_names_reminded_at is None or act.vb_names_reminded_at < since:
                act.vb_names_reminded_at = t
                notify_managers(
                    db, act.id, f"请填写志愿北京活动名称｜{act.title}",
                    f"「{act.title}」的时长确认已结束，本该自动提交时长审核，"
                    f"但还没有填写志愿北京上的活动名称。\n"
                    f"请到活动管理 →「审核」页签填写（可填多个），保存后系统将在一分钟内"
                    f"自动提交；也可在「时长管理」直接点击「提交时长审核」。",
                    duty="hours", tab="review")
                reminded += 1
            continue
        reason = (f"确认/申诉截止（{act.appeal_deadline:%Y-%m-%d %H:%M}）无人申诉，"
                  f"系统自动提交；未确认的按志愿时长记")
        if submit_lock(db, act, None, reason) is None:
            continue
        _notify_lock_approvers(db, act, "系统", reason)
        sent += 1
    # 即使这一轮没有报批，也要释放上面拿到的活动行锁。
    db.commit()
    return sent


def staffing_gaps(db: OrmSession, act: Activity) -> list[str]:
    """报名截止时还没排好的场次，各写一句人话。

    两种缺口：真岗位一个都没建，和岗位建了但还有人没分到。
    只看前者的话，「建了 3 个岗位、报了 40 个人」这种最常见的漏排会漏掉。
    「截止后统一分配」的场次自带占位岗位，报名的人全落在它上面——
    占位不算岗位，待在里面的人也不算分到了（口径同管理端的「待分配」人数）。
    """
    from .serializers import _unassigned_count

    out = []
    for s in act.main_shifts():          # 培训/彩排不排岗位
        n = _unassigned_count(db, s)
        if not s.real_positions():
            if s.needs_assign():
                # 没人报就没什么可排的，不打扰
                if n:
                    out.append(f"「{s.name}」还没有岗位，{n} 人等待分配"
                               "（在本场次下建好岗位，再一键分配或导入排班）")
            else:
                out.append(f"「{s.name}」还没有岗位（报名期间学生无法报名该场次）")
            continue
        if n:
            out.append(f"「{s.name}」还有 {n} 人没分到岗位")
    return out


def notify_managers_to_assign(db: OrmSession, act: Activity) -> None:
    """报名一截止就提醒管理者去排岗。

    报名截止才是「截止后统一分配」真正开始干活的时候；没人盯着的话，
    这批人会一直挂在「待分配」，直到活动当天才发现没人排班。
    """
    gaps = staffing_gaps(db, act)
    if not gaps:
        return
    lines = "\n".join(f"· {g}" for g in gaps)
    notify_managers(db, act.id, f"报名已截止，请排岗｜{act.title}",
                    f"「{act.title}」报名已截止，仍有岗位未完成排班：\n"
                    f"{lines}\n"
                    f"请到活动管理 →「岗位设置」补全岗位，"
                    f"再到「志愿者管理」分配岗位。", duty="roster", tab="tree")
    logger.info("活动「%s」已截止，提醒管理者排岗：%s", act.title, "；".join(gaps))


# ======================= 审批超时提醒 =======================

def remind_stale_approvals(db: OrmSession) -> int:
    """待审批放太久就催一次，抄送会长。**永不自动通过**。

    审批是关口，没人看就该一直等着；能自动放行的关口等于没有关口。
    催过一次就记下时间，别每分钟催一遍。
    """
    from .models import ApprovalEvent, Department  # noqa: F401
    from .integrations import msgcenter as _msgcenter

    deadline = now() - timedelta(hours=config.APPROVAL_REMIND_HOURS)
    rows = (db.query(Activity)
            .filter(Activity.status == "pending",
                    Activity.submitted_at.isnot(None),
                    Activity.submitted_at < deadline,
                    Activity.approval_reminded_at.is_(None)).all())
    from . import liaison
    from .routers.staff_ops import council_members, dept_council
    for act in rows:
        who = (db.get(User, act.approval_assignee_id)
               if act.approval_assignee_id else None)
        dept = db.get(Department, act.approval_dept_id) if act.approval_dept_id else None
        # 挂在部长名下的：催值班人（没人值班催本部门全体部长）；转给个人的催本人
        if who is not None and (
            liaison.is_dept_handler(db, who, act.approval_dept_id)
            or (dept is not None and who.department_id == dept.id and who.qingxie_post == "head")
        ):
            contacts = liaison.approval_contacts(db, act.approval_dept_id) or [who]
        else:
            contacts = [who] if who is not None else []
        waited = int((now() - act.submitted_at).total_seconds() // 3600)
        text = (f"「{act.title}」（{act.organizer_text()}）已提交 {waited} 小时仍未处理。\n"
                f"请到「活动审批」通过或驳回；如不应由您审批，可转交他人。")
        copied = {u.id for u in contacts if u is not None}
        if who is None and dept is None:
            # 归口会长团的审批：待办只找会长；没标会长（换届空档）才发全体会长团
            council = council_members(db)
            targets = [u for u in council if u.is_president] or council
        else:
            targets = contacts + [
                p for p in dept_council(db, act.approval_dept_id)
                if p is not None and p.id not in copied
            ]
        for t in targets:
            if t is None:
                continue
            _msgcenter.send_user(db, t, "custom",
                             data={"activity_id": act.id, "route": "approvals"},
                             title=f"志愿活动审批已等待 {waited} 小时｜{act.title}",
                             content=text)
        act.approval_reminded_at = now()
        logger.info("活动「%s」审批超时未处理，已提醒", act.title)
    if rows:
        db.commit()
    return len(rows)


def remind_stale_feedback(db: OrmSession) -> int:
    """志愿反馈放太久没回复就催一次，同活动审批（remind_stale_approvals）：
    催对外联络部值班人（没人值班催全体部长），抄送分管会长；每条只催一次。
    匿名的不写提交人。
    """
    from . import liaison
    from .routers.feedback import vb_feedback_contacts
    from .routers.staff_ops import dept_council

    deadline = now() - timedelta(hours=config.APPROVAL_REMIND_HOURS)
    rows = (db.query(Feedback)
            .filter(Feedback.category == "volunteer",
                    Feedback.status == "open",
                    Feedback.created_at < deadline,
                    Feedback.reminded_at.is_(None)).all())
    if not rows:
        return 0
    dept = liaison.vb_dept(db)
    contacts = vb_feedback_contacts(db)
    seen = {u.id for u in contacts}
    targets = contacts + [p for p in dept_council(db, dept.id if dept else None)
                          if p.id not in seen]
    for fb in rows:
        waited = int((now() - fb.created_at).total_seconds() // 3600)
        brief = fb.content if len(fb.content) <= 60 else fb.content[:60] + "…"
        data = {"feedback_id": fb.id, "route": "vb_feedback"}
        for t in targets:
            if t.id == fb.user_id:
                continue
            msgcenter.send_user(
                db, t, "custom", data=data,
                title=f"志愿活动反馈已等待 {waited} 小时｜{fb.kind_label()}",
                content=(f"一条志愿活动反馈【{fb.kind_label()}】已提交 {waited} 小时未回复："
                         f"「{brief}」\n请到「意见反馈 → 志愿活动反馈」回复。"))
        fb.reminded_at = now()
    db.commit()
    logger.info("志愿反馈超时未回复，已提醒 %d 条", len(rows))
    return len(rows)


def remind_stale_claims(db: OrmSession) -> int:
    """时长补登放着没人审批：催志愿北京对接部门的对接人，抄送分管会长。

    时限与别处的催办同源（config.APPROVAL_REMIND_HOURS）。每条只催一次，
    先用条件更新把 reminded_at 占下来再发，多进程也只发一遍。
    """
    from sqlalchemy import update

    from . import liaison
    from .routers.staff_ops import dept_council

    t = now()
    deadline = t - timedelta(hours=config.APPROVAL_REMIND_HOURS)
    rows = (db.query(HoursClaim)
            .filter(HoursClaim.status == "pending",
                    HoursClaim.submitted_at < deadline,
                    HoursClaim.reminded_at.is_(None)).all())
    sent = 0
    for claim in rows:
        claimed = db.execute(
            update(HoursClaim)
            .where(HoursClaim.id == claim.id,
                   HoursClaim.status == "pending",
                   HoursClaim.reminded_at.is_(None))
            .values(reminded_at=t)).rowcount
        db.commit()
        if not claimed:
            continue
        waited = int((t - claim.submitted_at).total_seconds() // 3600)
        # 提交人自己批不了自己的，催他没用，抄送也跳过他
        submitter = db.get(User, claim.user_id)
        dept = liaison.vb_dept(db)
        contacts = (liaison.claim_contacts(db, submitter) if submitter
                    else liaison.vb_contacts(db))
        copied = {u.id for u in contacts} | {claim.user_id}
        for u in contacts + [p for p in dept_council(db, dept.id if dept else None)
                             if p.id not in copied]:
            msgcenter.send_user(
                db, u, "custom", data={"route": "approvals"},
                title=f"时长补登已等待 {waited} 小时｜{claim.title}",
                content=(f"「{claim.title}」的校外时长补登已提交 {waited} 小时"
                         f"未审批。\n请到「活动审批」核对证明材料后通过或驳回。"))
        db.commit()
        sent += 1
        logger.info("时长补登「%s」超时未审批，已提醒", claim.title)
    return sent


def remind_stale_hours_requests(db: OrmSession) -> int:
    """时长锁定/解锁审批放太久没人处理：催归口部门的对接人，抄送分管会长。

    每条只催一次，**永不自动通过**。

    时长审批平时只通知对接人（见 staff_ops._hours_notify_targets），会长团
    不逐条收；催办这一下才把会长团带上——没人处理的那几条才值得他们看。
    先用条件更新把 reminded_at 占下来再发：清扫每分钟一轮，换了主或多进程
    也只发一遍。
    """
    from sqlalchemy import update
    from . import liaison
    from .routers.staff_ops import dept_council

    t = now()
    deadline = t - timedelta(hours=config.APPROVAL_REMIND_HOURS)
    rows = (db.query(HoursRequest)
            .filter(HoursRequest.status == "pending",
                    HoursRequest.created_at < deadline,
                    HoursRequest.reminded_at.is_(None)).all())
    sent = 0
    for req in rows:
        claimed = db.execute(
            update(HoursRequest)
            .where(HoursRequest.id == req.id,
                   HoursRequest.status == "pending",
                   HoursRequest.reminded_at.is_(None))
            .values(reminded_at=t)).rowcount
        db.commit()
        if not claimed:
            continue
        act = db.get(Activity, req.activity_id)
        if act is None:
            continue
        contacts = liaison.approval_contacts(db, act.approval_dept_id)
        copied = {u.id for u in contacts}
        targets = contacts + [
            p for p in dept_council(db, act.approval_dept_id)
            if p.id not in copied]
        waited = int((t - req.created_at).total_seconds() // 3600)
        # 通知里说的是审批事项，不是申请的「锁定/解锁」：那两个字单看不知道在批什么
        what = "志愿活动结项" if req.kind == "lock" else "志愿时长解锁"
        text = (f"「{act.title}」的{what}申请已提交 {waited} 小时未处理。\n"
                f"说明：{req.reason}\n请到「活动审批」通过或驳回。")
        for u in targets:
            msgcenter.send_user(db, u, "custom",
                                data={"activity_id": act.id, "route": "approvals"},
                                title=f"{what}审批已等待 {waited} 小时｜{act.title}",
                                content=text)
        db.commit()
        sent += 1
        logger.info("活动「%s」时长%s审批超时未处理，已提醒",
                    act.title, req.kind_label())
    return sent


# ======================= 志愿北京外联确认 =======================

def remind_stale_vb_confirms(db: OrmSession) -> int:
    """志愿北京名称推给外联超过 APPROVAL_REMIND_HOURS 小时还没确认：催一次
    志愿北京对接部门的对接人（值班人，没人值班是部长），每条只催这一次，同时长审批。

    只催一次而不是每天催：外联的待确认列表就挂在「活动审批」页上，第一条
    通知要了回执，催一次是兜「通知被淹了」的底；每天催会让人把通知关掉。
    先用条件更新把 reminded_at 占下来再发，多进程也只发一遍。
    """
    from sqlalchemy import update
    from . import liaison

    t = now()
    deadline = t - timedelta(hours=config.APPROVAL_REMIND_HOURS)
    rows = (db.query(VbConfirm)
            .filter(VbConfirm.status == "pending",
                    VbConfirm.submitted_at < deadline,
                    VbConfirm.reminded_at.is_(None)).all())
    sent = 0
    for r in rows:
        claimed = db.execute(
            update(VbConfirm)
            .where(VbConfirm.id == r.id, VbConfirm.status == "pending",
                   VbConfirm.reminded_at.is_(None))
            .values(reminded_at=t)).rowcount
        db.commit()
        if not claimed:
            continue
        act = db.get(Activity, r.activity_id)
        if act is None:
            continue
        waited = int((t - r.submitted_at).total_seconds() // 3600)
        for u in liaison.vb_contacts(db):
            msgcenter.send_user(
                db, u, "custom", data={"activity_id": act.id, "route": "approvals"},
                title=f"志愿北京立项待确认已等待 {waited} 小时｜{act.title}",
                content=(f"「{act.title}」的志愿北京活动名称{liaison.names_text(r.names)}"
                         f"已推送 {waited} 小时未确认。\n"
                         f"请到志愿北京核对后，在「活动审批」确认或退回。"))
        db.commit()
        sent += 1
        logger.info("活动「%s」志愿北京外联确认超时，已提醒", act.title)
    return sent


def remind_vb_resubmit(db: OrmSession) -> int:
    """志愿北京名称被外联退回满 VB_REMIND_DAYS 天，管理者还没重提：每天
    VB_REMIND_HOUR 点起提醒一次本活动的管理者。

    按天去重：先用条件更新把「今天提醒过了」（vb_reminded_on）占下来，
    占到了才发——清扫每分钟一轮，进程重启或多进程也不会一天发两遍。
    重提（push_vb_confirm）会把 vb_reminded_on 清掉，下次退回从头算。
    """
    from sqlalchemy import or_, update
    from . import liaison

    t = now()
    if t.hour < config.VB_REMIND_HOUR:
        return 0
    today = t.date()
    cutoff = t - timedelta(days=config.VB_REMIND_DAYS)
    rows = (db.query(Activity)
            .filter(Activity.status == "vb_pending",
                    or_(Activity.vb_reminded_on.is_(None),
                        Activity.vb_reminded_on < today)).all())
    sent = 0
    for act in rows:
        last = liaison.latest_vb_confirm(db, act.id)
        if last is None or last.status != "returned" \
                or last.handled_at is None or last.handled_at > cutoff:
            continue
        claimed = db.execute(
            update(Activity)
            .where(Activity.id == act.id,
                   Activity.status == "vb_pending",
                   or_(Activity.vb_reminded_on.is_(None),
                       Activity.vb_reminded_on < today))
            .values(vb_reminded_on=today)).rowcount
        db.commit()
        if not claimed:
            continue
        days = (t - last.handled_at).days
        notify_managers(
            db, act.id, f"志愿北京立项待重提｜{act.title}",
            f"「{act.title}」的志愿北京活动名称已被"
            f"{liaison.vb_dept_name(db)}退回 {days} 天，还没有重新提交。\n"
            f"退回理由：{last.reply}\n"
            f"请到活动管理 →「审核」页签修改名称后重新提交，活动才会标记为已完成。",
            duty="hours", tab="review")
        db.commit()
        sent += 1
        logger.info("活动「%s」志愿北京名称退回 %d 天未重提，已提醒管理者", act.title, days)
    return sent


# ======================= 值班日报 =======================

def send_duty_digests(db: OrmSession) -> int:
    """每晚 DUTY_DIGEST_HOUR 点给启用值班的部门的部长发一份当天的审批日报。

    值班之后部长不再收逐条的审批通知，但部门的事还是他的事：一天一条，
    今天进来了什么、谁处理了什么、还压着什么。三样都是空的就不发。
    一天只发一次：先用一条条件更新把「今天发过了」占下来，占到了才发——
    清扫每分钟一轮，进程重启或换了主也不会发第二遍。
    """
    from sqlalchemy import or_, update
    from . import liaison

    t = now()
    if t.hour < config.DUTY_DIGEST_HOUR:
        return 0
    today = t.date()
    day_start = t.replace(hour=0, minute=0, second=0, microsecond=0)
    sent = 0
    for dept in (db.query(Department)
                 .filter(Department.duty_enabled.is_(True)).all()):
        heads = liaison.dept_heads(db, dept.id)
        if not heads:
            continue
        claimed = db.execute(
            update(Department)
            .where(Department.id == dept.id,
                   or_(Department.duty_digest_on.is_(None),
                       Department.duty_digest_on < today))
            .values(duty_digest_on=today)).rowcount
        db.commit()
        if not claimed:
            continue
        new, done, waiting = _duty_digest_lines(db, dept, day_start)
        if not (new or done or waiting):
            continue          # 今天什么都没发生，不打扰
        duty = liaison.on_duty(db, dept)

        def block(title: str, lines: list[str]) -> str:
            return f"【{title}】{_digest_counts(lines)}"

        for head in heads:
            msgcenter.send_user(
                db, head, "custom", data={"route": "approvals"},
                title=f"值班日报｜{dept.name} {t:%Y-%m-%d}",
                content=(f"今日值班：{duty.name if duty else '无人值班（本条通知已发送给您）'}\n"
                         + "\n".join((block("今日新增", new), block("今日处理", done),
                                      block("尚未处理", waiting)))))
        db.commit()
        sent += len(heads)
        logger.info("值班日报已发给 %s（%s）", "、".join(h.name for h in heads), dept.name)
    return sent


def send_duty_handover_reminders(db: OrmSession) -> int:
    """DUTY_DIGEST_HOUR（21:00）提醒当前值班人处理未完成的任务并交接班。

    值班不一定从周一开始，周期按接班那天算：接班是周几，之后每周那天的
    21:00 提醒一次，第一次落在接班后的第 8 天。"""
    from sqlalchemy import or_, update
    from . import liaison

    t = now()
    if t.hour < config.DUTY_DIGEST_HOUR:
        return 0
    today = t.date()
    day_start = t.replace(hour=0, minute=0, second=0, microsecond=0)
    sent = 0
    for dept in (db.query(Department)
                 .filter(Department.duty_enabled.is_(True)).all()):
        duty = liaison.on_duty(db, dept)
        if duty is None or not _duty_reminder_due(db, dept, duty, t):
            continue
        claimed = db.execute(
            update(Department)
            .where(Department.id == dept.id,
                   or_(Department.duty_remind_on.is_(None),
                       Department.duty_remind_on < today))
            .values(duty_remind_on=today)).rowcount
        db.commit()
        if not claimed:
            continue
        _new, _done, waiting = _duty_digest_lines(db, dept, day_start)
        if waiting:
            pending_part = (
                "一周值班即将结束。\n\n"
                f"当前仍有 {len(waiting)} 条待办事项未处理：{_digest_counts(waiting)}。\n"
                "请尽快处理未完成任务，处理完毕后到「活动审批」页面办理值班交接。"
            )
        else:
            pending_part = (
                "一周值班即将结束。\n\n"
                "恭喜您，待办事项已全部处理完毕，请到「活动审批」页面办理值班交接。")
        msgcenter.send_user(
            db, duty, "custom", data={"route": "approvals"},
            title=f"值班交接提醒｜{dept.name}",
            content=pending_part)
        db.commit()
        sent += 1
        logger.info("值班交接提醒已发给 %s（%s）", duty.name, dept.name)
    return sent


def _duty_reminder_due(db: OrmSession, dept: Department, duty: User, t
                       ) -> bool:
    """这一轮值班今天该不该提醒。

    接班那天是周几，之后就在每周那天的 DUTY_DIGEST_HOUR 点提醒：接班是周三，
    第一次提醒落在下周三（接班后的第 8 天）。找不到交接记录可查的部门退回
    按周日提醒。"""
    last = (db.query(DutyHandover)
            .filter(DutyHandover.dept_id == dept.id,
                    DutyHandover.to_user_id == duty.id)
            .order_by(DutyHandover.created_at.desc()).first())
    if last is None:
        return t.weekday() == 6
    return (t.weekday() == last.created_at.weekday()
            and t.date() > last.created_at.date())


# 日报与交接提醒只写类别计数，不逐条列。前缀是 _duty_digest_lines 里每条
# 人话的开头（见那里的 what = ...），类别名用审批人认得的事：进了「活动审批」
# 页签办的事，只在这里叫得不一样（锁定/解锁写成人话里的结项/解锁申请）。
_DIGEST_CATEGORIES = (
    ("活动审批「", "活动审批"),
    ("时长锁定「", "结项审批"),
    ("时长解锁「", "解锁申请"),
    ("时长补登「", "时长补登"),
    ("志愿北京确认「", "志愿北京立项确认"),
    ("志愿者反馈【", "志愿活动反馈"),
)


def _digest_counts(lines: list[str]) -> str:
    """一串日报条目按类别计数：「活动审批 3 条、时长补登 2 条」。

    0 条的类别不写；一条都没有写「无」——日报那一组和交接提醒都用它。
    """
    parts = [f"{label} {sum(1 for x in lines if x.startswith(prefix))} 条"
             for prefix, label in _DIGEST_CATEGORIES
             if any(x.startswith(prefix) for x in lines)]
    return "、".join(parts) if parts else "无"


def _duty_digest_lines(db: OrmSession, dept: Department, since
                       ) -> tuple[list[str], list[str], list[str]]:
    """日报的三栏：今日新增 / 今日处理 / 尚未处理，各是一串人话。

    这个部门的审批 = 归口它的活动审批与时长锁定/解锁；志愿北京对接部门另加
    志愿北京外联确认（不分活动归口哪个部门，都由对接部门确认）、志愿者反馈和
    校外时长补登。
    """
    from . import liaison

    def name(uid_: str | None) -> str:
        u = db.get(User, uid_) if uid_ else None
        return u.name if u else "系统"

    new: list[str] = []
    done: list[str] = []
    waiting: list[str] = []
    acts = {a.id: a for a in db.query(Activity)
            .filter(Activity.approval_dept_id == dept.id).all()}

    # 活动审批：提交与转入算新增，通过/驳回算处理
    for e in (db.query(ApprovalEvent)
              .filter(ApprovalEvent.activity_id.in_(list(acts)),
                      ApprovalEvent.created_at >= since)
              .order_by(ApprovalEvent.created_at).all()):
        title = acts[e.activity_id].title
        if e.kind in ("submit", "transfer") and e.dept_id == dept.id:
            new.append(f"活动审批「{title}」（{name(e.actor_id)} {e.kind_label()}）")
        elif e.kind in ("approve", "reject"):
            done.append(f"活动审批「{title}」{e.kind_label()}（{name(e.actor_id)}）")
    for a in acts.values():
        if a.status == "pending":
            waiting.append(f"活动审批「{a.title}」（{a.submitted_at:%Y-%m-%d %H:%M} 提交）"
                           if a.submitted_at else f"活动审批「{a.title}」")

    # 时长锁定/解锁
    for r in (db.query(HoursRequest)
              .filter(HoursRequest.activity_id.in_(list(acts)))
              .filter((HoursRequest.created_at >= since)
                      | (HoursRequest.handled_at >= since)
                      | (HoursRequest.status == "pending"))
              .order_by(HoursRequest.created_at).all()):
        what = f"时长{r.kind_label()}「{acts[r.activity_id].title}」"
        if r.created_at >= since:
            new.append(f"{what}（{name(r.requested_by)} 提交）")
        if r.handled_at and r.handled_at >= since:
            done.append(f"{what}{r.status_label()}（{name(r.handled_by)}）")
        if r.status == "pending":
            waiting.append(f"{what}（{r.created_at:%Y-%m-%d %H:%M} 提交）")

    # 志愿北京外联确认：只算在志愿北京对接部门头上
    if not dept.vb_liaison:
        return new, done, waiting
    for v in (db.query(VbConfirm)
              .filter((VbConfirm.submitted_at >= since)
                      | (VbConfirm.handled_at >= since)
                      | (VbConfirm.status == "pending"))
              .order_by(VbConfirm.submitted_at).all()):
        act = db.get(Activity, v.activity_id)
        what = f"志愿北京确认「{act.title if act else '?'}」"
        if v.submitted_at >= since:
            new.append(f"{what}（{v.kind_label()}）")
        if v.handled_at and v.handled_at >= since \
                and v.status in ("confirmed", "returned"):
            done.append(f"{what}{v.status_label()}（{name(v.handled_by)}）")
        if v.status == "pending":
            waiting.append(f"{what}（{v.submitted_at:%Y-%m-%d %H:%M} 推送）")

    # 志愿者反馈：匿名的不写提交人
    for f in (db.query(Feedback)
              .filter(Feedback.category == "volunteer")
              .filter((Feedback.created_at >= since)
                      | (Feedback.handled_at >= since)
                      | (Feedback.status == "open"))
              .order_by(Feedback.created_at).all()):
        what = f"志愿者反馈【{f.kind_label()}】"
        if f.created_at >= since:
            new.append(f"{what}（{'匿名志愿者' if f.anonymous else name(f.user_id)} 提交）")
        if f.handled_at and f.handled_at >= since:
            done.append(f"{what}已回复（{name(f.handled_by)}）")
        if f.status == "open":
            waiting.append(f"{what}（{f.created_at:%Y-%m-%d %H:%M} 提交）")

    # 校外时长补登：值班人提交的自己那条，部长在这里也看得到谁批的
    for c in (db.query(HoursClaim)
              .filter((HoursClaim.submitted_at >= since)
                      | (HoursClaim.handled_at >= since)
                      | (HoursClaim.status == "pending"))
              .order_by(HoursClaim.submitted_at).all()):
        what = f"时长补登「{c.title}」"
        if c.submitted_at >= since:
            new.append(f"{what}（{name(c.user_id)} 提交）")
        if c.handled_at and c.handled_at >= since:
            done.append(f"{what}{c.status_label()}（{name(c.handled_by)}）")
        if c.status == "pending":
            waiting.append(f"{what}（{c.submitted_at:%Y-%m-%d %H:%M} 提交）")
    return new, done, waiting


# ======================= 编辑冻结兜底 =======================

def release_stale_edit_locks(db: OrmSession) -> int:
    """超时没点「保存并发布」就自动解冻。

    管理者点了「调整岗位」转头去开会，学生一下午都报不了名，而这件事
    没有任何外部表现——除了学生以为活动黄了。
    """
    from .library import prune_posts

    deadline = now() - timedelta(hours=rules.EDIT_LOCK_HOURS)
    # 行锁同「保存并发布」（staff_activities.finish_editing）：管理者恰好这时
    # 点了发布就让给他，跳过这一行，志愿者不会收到两份汇总
    rows = (db.query(Activity)
            .filter(Activity.editing_since.isnot(None),
                    Activity.editing_since < deadline)
            .with_for_update(skip_locked=True).all())
    from .routers.staff_activities import settle_after_finish_edit
    from .stage import is_finished

    published: list[str] = []    # 本轮解冻、且已发布的活动：解冻后要补位
    for act in rows:
        who = db.get(User, act.editing_by) if act.editing_by else None
        since = act.editing_since
        snap = act.editing_snapshot
        act.editing_since = None
        act.editing_by = None
        act.editing_snapshot = None
        prune_posts(db, act.id)
        if is_finished(act):
            _release_after_finish_edit(db, act, who, since, snap,
                                       settle_after_finish_edit)
            continue
        # 改到一半的东西也已经生效了：和「保存并发布」一样按人告诉志愿者
        if not act.is_unpublished():
            notify_edit_changes(db, act, since)
            published.append(act.id)
        audit_log(db, actor=None, action="update", target_type="activity",
                  target_id=act.id, target_label=act.title, activity_id=act.id,
                  summary=f"编辑态超过 {rules.EDIT_LOCK_HOURS} 小时未保存，"
                          f"系统自动解冻并恢复报名")
        if who is not None:
            # 落点进活动管理页的「岗位设置」页签：「调整岗位」按钮就在那儿，
            # 正文叫他重新点的也是它
            msgcenter.send_user(db, who, "custom",
                            title=f"报名已自动恢复｜{act.title}",
                            content=f"您对「{act.title}」的编辑态已超过 "
                                    f"{rules.EDIT_LOCK_HOURS} 小时，"
                                    f"系统已结束编辑态并恢复报名。\n"
                                    f"期间的修改已生效；如仍需调整，"
                                    f"请重新点击「调整岗位」。",
                            data={"activity_id": act.id, "route": "manage",
                                  "tab": "tree"})
        logger.info("活动「%s」编辑态超时，已自动解冻", act.title)
    if rows:
        db.commit()
    # 编辑期间常有扩容（加名额、加岗位），解冻后名额空出来就该轮到候补——
    # 和「保存并发布」做的是同一件事，否则位子空着队伍排着，要等下一个人退选。
    # 放在提交之后：补位要给每个场次拿场次锁、自己提交，不能卷进上面那个事务。
    # 函数内导入避免与 staff_activities 循环引用
    if published:
        from .routers.staff_activities import _fill_vacancies
        for aid in published:
            act = db.get(Activity, aid)
            if act is not None:
                _fill_vacancies(db, act)
    return len(rows)


def _release_after_finish_edit(db: OrmSession, act: Activity, who: User | None,
                               since, snap, settle) -> None:
    """活动结束后的岗位调整超时：改动已经生效，按保存处理。没有报名可恢复，
    也不通知志愿者；核准过的时长撤销，告诉调整的人要重新核准。"""
    changed = (db.query(AuditLog.id)
               .filter(AuditLog.activity_id == act.id,
                       AuditLog.created_at >= since,
                       AuditLog.visible.is_(True)).first() is not None)
    revoked = settle(db, act, snap, changed)
    audit_log(db, actor=None, action="update", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"活动结束后的岗位调整超过 {rules.EDIT_LOCK_HOURS} 小时"
                      f"未保存，系统自动保存"
                      + ("；原时长核准已撤销，请重新核准" if revoked else ""))
    if who is not None:
        msgcenter.send_user(db, who, "custom",
                            title=f"岗位调整已自动保存｜{act.title}",
                            content=f"您对「{act.title}」的岗位调整已超过 "
                                    f"{rules.EDIT_LOCK_HOURS} 小时未保存，"
                                    f"系统已自动保存。"
                                    + ("原时长核准已撤销，请重新核准时长。"
                                       if revoked else ""),
                            data={"activity_id": act.id, "route": "manage",
                                  "tab": "tree"})
    logger.info("活动「%s」结束后的岗位调整超时，已自动保存", act.title)


# ======================= 签到提醒 =======================

def send_checkin_reminders(db: OrmSession) -> int:
    """每一段开始前 CHECKIN_REMINDER_MINUTES 分钟推一次签到提醒。

    按段提醒：一个场次有几个时段就提醒几次，上午的提醒不该在下午再用一次。
    每段只推一次（ShiftPeriod.reminder_sent_at 落库），且只推还没开始的段——
    服务停过一段时间再起来，不该把早就结束的段的提醒补发出去。
    """
    t = now()
    rows = (db.query(ShiftPeriod, Shift)
            .join(Shift, ShiftPeriod.shift_id == Shift.id)
            .join(Activity, Shift.activity_id == Activity.id)
            .filter(ShiftPeriod.reminder_sent_at.is_(None),
                    ShiftPeriod.start_time > t,
                    ShiftPeriod.start_time <= t + timedelta(
                        minutes=rules.CHECKIN_REMINDER_MINUTES),
                    Activity.status.in_(("published", "closed"))).all())
    sent = 0
    for period, g in rows:
        n = notify_checkin(db, g, period=period)
        period.reminder_sent_at = t
        sent += n
        logger.info("场次「%s」%s 签到提醒已发送 %d 人",
                    g.name, period.text(), n)
    if rows:
        db.commit()
    return sent


# ======================= 签退提醒 =======================

CHECKOUT_DEADLINE_LINE = ("可在 {deadline} 前{how}签退；如服务时间有变，"
                          "请联系活动管理者调整可签时段。")
CHECKOUT_NO_CODE_LINE = "目前没有可用的签退码，请联系活动管理者为您签退。"


def remind_checkout(db: OrmSession, act: Activity, g: Shift,
                    period: ShiftPeriod, rec, task, t: datetime) -> bool:
    """给一条签了到、没签退的记录发签退提醒。task 是他此刻该扫的那张码，没有
    开着的码时为 None。这一段已经结束（管理者事后补发）时说「已于几点结束」。"""
    from .models import CheckinGeo

    u = db.get(User, rec.user_id)
    if u is None:
        return False
    end = task.window(period)[1] if task is not None else None
    if end is not None and end > t:
        geo = db.query(CheckinGeo).filter(CheckinGeo.task_id == task.id).first()
        line = CHECKOUT_DEADLINE_LINE.format(
            deadline=f"{end:%H:%M}", how="定位" if geo else "扫码")
    else:
        line = CHECKOUT_NO_CODE_LINE
    where = (f"{g.volunteer_label()}（{period.text()}）"
             if len(g.periods) > 1 else g.volunteer_label())
    tense = "将于" if period.end_time > t else "已于"
    msgcenter.send_user(db, u, "checkout_reminder",
                        data={"activity_id": act.id},
                        activity=act.title, shift=where,
                        end=f"{tense} {period.end_time:%H:%M} 结束",
                        deadline_line=line)
    return True


def send_checkout_reminders(db: OrmSession) -> int:
    """每一段结束前 CHECKOUT_REMINDER_MINUTES 分钟，提醒这一段签了到、还没签退的人。

    「几点前」取他此刻该扫的那张码（本岗位的码优先，再退到整场统一码）的截止：
    过了它就只能按这一段结束兜底、标待核了。同一段同一个岗位只会开着一张码
    （见 staff_ops.live_task_conflict），所以签退方式也就是那张码的方式，扫码
    或定位只写一种。没有开着的码就让他找管理者补签退。
    只提醒按签到签退计时的场次：固定时长、不计时长的签不签退时长都一样；
    时间待定/长期的场次按码一轮一轮签，没有「快结束了」这个时刻，也不提醒。
    每段只发一次（ShiftPeriod.checkout_reminder_sent_at），已经结束的段不补发。
    """
    from .models import CheckinRecord, CheckinTask

    t = now()
    rows = (db.query(ShiftPeriod, Shift)
            .join(Shift, ShiftPeriod.shift_id == Shift.id)
            .join(Activity, Shift.activity_id == Activity.id)
            .filter(ShiftPeriod.checkout_reminder_sent_at.is_(None),
                    ShiftPeriod.end_time > t,
                    ShiftPeriod.end_time <= t + timedelta(
                        minutes=rules.CHECKOUT_REMINDER_MINUTES),
                    Shift.flexible_time.is_(False),
                    Shift.hours_mode == "checkin",
                    Activity.status.in_(("published", "closed"))).all())
    sent = 0
    for period, g in rows:
        period.checkout_reminder_sent_at = t
        act = db.get(Activity, g.activity_id)
        tasks = (db.query(CheckinTask)
                 .filter(CheckinTask.shift_id == g.id,
                         CheckinTask.period_id == period.id,
                         CheckinTask.active.is_(True)).all())
        recs = (db.query(CheckinRecord)
                .filter(CheckinRecord.shift_id == g.id,
                        CheckinRecord.period_id == period.id,
                        CheckinRecord.checkout_at.is_(None)).all())
        for rec in recs:
            task = (next((x for x in tasks if x.position_id == rec.position_id
                          and rec.position_id), None)
                    or next((x for x in tasks if x.position_id is None), None))
            sent += remind_checkout(db, act, g, period, rec, task, t)
        logger.info("场次「%s」%s 签退提醒已发送 %d 人", g.name, period.text(),
                    len(recs))
    if rows:
        db.commit()
    return sent


# ======================= 组长空缺提醒 =======================

def send_leader_vacancy_alerts(db: OrmSession) -> int:
    """名单锁定时，提醒管理者还有哪些组没有组长，**一个活动一条**。

    自动锁定不落库、按时刻算（见 enroll_logic.shift_locked），所以「锁上了」
    这件事要靠这里每分钟看一眼；手动锁定在锁定接口里当场提醒（那是一次独立的
    事件，一场一条）。不自动锁定（N = 0）又没人手动锁的场次，报名截止时兜底
    提醒一次。一个活动的几个场次常常同时到点（同一个锁定小时数），按场次各发
    一条就是几条标题一样的通知，所以这一轮里到点的场次合成一条发：同一个组在
    几场里都有岗位时只说一次（组跨场次，见 enroll_logic.group_positions）。
    每场的统一提醒只发一次，记在 Shift.leader_alert_sent 上；已开场的不再
    提醒。返回发出的条数。
    """
    from .enroll_logic import (enroll_deadline, send_leader_vacancy,
                               shift_leader_vacancy_labels, shift_locked)

    t = now()
    has_leader_post = (select(Position.id)
                       .where(Position.shift_id == Shift.id,
                              Position.needs_leader.is_(True)).exists())
    rows = (db.query(Shift, Activity)
            .join(Activity, Shift.activity_id == Activity.id)
            .filter(Shift.leader_alert_sent.is_(False),
                    Shift.kind == "service",
                    Shift.start_time > t,
                    has_leader_post,
                    Activity.status.in_(("published", "closed")))
            .order_by(Shift.start_time).all())
    labels: dict[str, list[str]] = {}
    names: dict[str, list[str]] = {}
    for g, act in rows:
        due = shift_locked(g, t) or (not g.lock_hours
                                     and t >= enroll_deadline(act, g))
        if not due:
            continue
        hit = shift_leader_vacancy_labels(db, g)
        if hit:
            labels.setdefault(act.id, []).extend(hit)
            names.setdefault(act.id, []).append(g.name)
    sent = 0
    for activity_id, rows_labels in labels.items():
        send_leader_vacancy(db, activity_id, rows_labels)
        sent += 1
        logger.info("活动 %s 的场次「%s」组长空缺提醒已发送",
                    activity_id, "、".join(names[activity_id]))
    db.commit()
    return sent


# ======================= 报名开始提醒 =======================

def send_reg_open_reminders(db: OrmSession) -> int:
    """报名开始前 REG_REMINDER_MINUTES 分钟，给订阅了的志愿者推一条提醒。

    只推还没开始报名的：服务停过一段再起来，报名已经开了，「即将开始」的
    提醒就是错的。按 reminded_for 判断发没发过，开始时间改了就按新时间再
    发一次。活动撤回、开始时间被清空（立即开放）、本人已不在招募范围内的，
    都不发。
    """
    from .enroll_logic import unmet_recruit_scope

    t = now()
    rows = (db.query(ActivitySubscription, Activity)
            .join(Activity, ActivitySubscription.activity_id == Activity.id)
            .filter(Activity.status == "published",
                    Activity.reg_start.isnot(None),
                    Activity.reg_start > t,
                    Activity.reg_start <= t + timedelta(
                        minutes=rules.REG_REMINDER_MINUTES),
                    (ActivitySubscription.reminded_for.is_(None))
                    | (ActivitySubscription.reminded_for != Activity.reg_start))
            .all())
    if not rows:
        return 0
    users = {u.id: u for u in db.query(User).filter(
        User.id.in_({sub.user_id for sub, _act in rows}))}
    sent = 0
    for sub, act in rows:
        sub.reminded_for = act.reg_start
        u = users.get(sub.user_id)
        if u is None or unmet_recruit_scope(u, act):
            continue
        msgcenter.send_user(db, u, "reg_open_reminder", activity=act.title,
                            time=act.headline_time() or "待定",
                            loc=act.location or "待定",
                            data={"activity_id": act.id})
        sent += 1
    db.commit()
    logger.info("报名开始提醒已发送 %d 人", sent)
    return sent


# ======================= 人员变动日报 =======================

def send_roster_digests(db: OrmSession) -> int:
    """活动前几天，每天给管理者**每个活动**一条人员变动摘要，正文按场次分段。

    逐条推变动会被无视（报名期一天几十条），完全不推又会让老师在现场
    才发现少人。折中：临近时每天一条「昨日 +2 −1，当前 18/20」，
    真正紧急的（名单锁定后的服务场次减员）另有即时提醒。
    培训/彩排的请假也只进这里：逐条即时推，彩排前一天几个人请假就是几条通知。

    发给管理者的活动通知一律活动级：一个活动连着办三天，按场次各发一条就是
    三条标题几乎一样的通知，谁也分不清哪条该看。所以几个场次的数字分段写进
    同一条，每段以场次名开头。发没发过仍记在各个场次上（digest_sent_on），
    同一活动里第二天才临近的那几场进第二天那一条。

    临近按**日期**算：到点那一次把开始日期不晚于「今天 + ROSTER_DIGEST_DAYS」
    的场次一起放进当天这一条。按「现在 + N 天」滑动的话，下午开始的场次要到
    下午才进窗口，同一活动当天就会多出几条只有一场的日报。当天已经发过日报
    （有场次记了今天的 digest_sent_on）的活动，之后才进窗口的场次（比如当天
    新建的岗位）不单发，留到第二天那一条。
    """
    t = now()
    # 每天固定时间推一条：扫描是每分钟一跑的，不定点的话零点整就发出去了
    cutoff = t.replace(hour=config.ROSTER_DIGEST_HOUR, minute=0,
                       second=0, microsecond=0)
    if t < cutoff:
        return 0
    # 窗口的右端是「今天 + N 天」那一天结束，不是「现在 + N 天」
    window_end = (t.replace(hour=0, minute=0, second=0, microsecond=0)
                  + timedelta(days=config.ROSTER_DIGEST_DAYS + 1))
    shifts = (db.query(Shift)
              .join(Activity, Shift.activity_id == Activity.id)
              .filter(Shift.start_time > t,
                      Shift.start_time < window_end,
                      Activity.status.in_(("published", "closed")))
              .order_by(Shift.start_time)
              .all())
    done_today = {r[0] for r in db.query(Shift.activity_id).filter(
        Shift.activity_id.in_({g.activity_id for g in shifts}),
        Shift.digest_sent_on >= cutoff).distinct()} if shifts else set()
    since = t - timedelta(days=1)
    due: dict[str, list[Shift]] = {}
    for g in shifts:
        if g.activity_id in done_today:
            continue          # 今天这个活动已经发过，后进窗口的留到明天
        g.digest_sent_on = t
        due.setdefault(g.activity_id, []).append(g)
    sent = 0
    for activity_id, rows in due.items():
        blocks = [b for b in (_digest_block(db, g, since) for g in rows) if b]
        if not blocks:
            continue          # 这个活动一点变动都没有，不打扰
        act = db.get(Activity, activity_id)
        notify_managers(db, act.id, f"志愿活动人员变动日报｜{act.title}",
                        "\n\n".join(blocks), duty="roster", tab="roster")
        sent += 1
    if shifts:
        db.commit()
    return sent


def _digest_block(db: OrmSession, g: Shift, since: datetime) -> str:
    """一个场次在日报里的那一段，以场次名开头；这一场没有变动就是空串。

    变动按这一场算：流水挂在报名记录上，报名记录不会换场次。整个活动合起来
    数的话，看不出是哪一场少了人。
    """
    from .enroll_logic import shift_enrolled_count

    rows = (db.query(AuditLog)
            .join(Enrollment, AuditLog.target_id == Enrollment.id)
            .filter(AuditLog.activity_id == g.activity_id,
                    AuditLog.target_type == "enrollment",
                    Enrollment.shift_id == g.id,
                    AuditLog.action.in_(_DIGEST_JOIN + _DIGEST_LEAVE
                                        + _DIGEST_ABANDON + _DIGEST_EXPIRE
                                        + _DIGEST_EXCUSE),
                    AuditLog.created_at >= since)
            .order_by(AuditLog.created_at).all())
    if not rows:
        return ""
    joined = sum(1 for r in rows if r.action in _DIGEST_JOIN)
    left = sum(1 for r in rows if r.action in _DIGEST_LEAVE)
    lines = [f"{g.name}（{g.span_text()}）"]
    if joined or left:
        lines.append(f"过去 24 小时：新增 {joined} 人，退出 {left} 人。")
    abandoned = sum(1 for r in rows if r.action in _DIGEST_ABANDON)
    if abandoned:
        lines.append(f"放弃候补转正：{abandoned} 人。")
    expired = sum(1 for r in rows if r.action in _DIGEST_EXPIRE)
    if expired:
        lines.append(f"候补转正超时未确认：{expired} 人。")
    excuses = [r.summary for r in rows if r.action in _DIGEST_EXCUSE]
    if excuses:
        lines.append("请假/销假：")
        lines += [f"· {x}" for x in excuses]
    enrolled = shift_enrolled_count(db, g.id)
    if g.is_attached():
        # 培训/彩排不设名额，报上服务场次就连带在册；要看的是会少几个人
        excused = (db.query(Enrollment)
                   .filter(Enrollment.shift_id == g.id,
                           Enrollment.status == "enrolled",
                           Enrollment.excused.is_(True)).count())
        lines.append(f"当前在册 {enrolled} 人"
                     + (f"，其中请假 {excused} 人。" if excused else "。"))
    else:
        capacity = g.total_capacity()
        gap = max(0, capacity - enrolled)
        lines.append(f"当前 {enrolled}/{capacity} 人"
                     + (f"，缺 {gap} 人。" if gap else "，人数已满。"))
    return "\n".join(lines)


# 进日报的动作。候补的进出不改变到场人数，只进管理页的人员变动流水；
# 「放弃候补转正」和「转正超时」不是退出——那两个人从来没进过名单，各占一行
_DIGEST_JOIN = ("enroll", "promote")
_DIGEST_LEAVE = ("cancel",)
_DIGEST_ABANDON = ("abandon",)
_DIGEST_EXPIRE = ("expire",)
_DIGEST_EXCUSE = ("excuse", "unexcuse")


# ======================= 清理 =======================

def purge_expired_sessions(db: OrmSession) -> int:
    """删掉过期会话。

    到期的令牌本来就用不了（deps._authorize 会拒），但记录留在库里只增不减，
    一年下来就是一张没人看、越查越慢的表。
    """
    from .models import Session

    n = (db.query(Session).filter(Session.expires_at <= now())
         .delete(synchronize_session=False))
    if n:
        db.commit()
    return n


def purge_orphan_attachments(db: OrmSession) -> int:
    """清掉没人引用的问卷附件与联络群二维码的记录，文件交给保留期（见 filestore）。

    报名问卷的文件题是先传文件、再提交答案。填到一半关掉页面，文件就留在
    磁盘上，没有任何申请或报名指向它。提交与撤回时会当场清一遍，这里管的是
    「传了就再也没回来」的那些，留够重来的时间再删。

    联络群、岗位群二维码同样是先传图、后保存：传完就没再回来（关掉表单、活动
    或岗位删掉了）的那些，这里一并清掉。
    """
    from . import filestore
    from .models import Application, Attachment, Enrollment
    from .routers.staff_activities import QR_OWNER, qr_in_use

    cutoff = now() - timedelta(days=config.ORPHAN_ATTACHMENT_DAYS)
    rows = (db.query(Attachment)
            .filter(Attachment.owner_type.in_(("application", QR_OWNER)),
                    Attachment.created_at <= cutoff).all())
    if not rows:
        return 0
    # 还被某份申请或某条报名（即选即得的问卷答案记在报名上）引用着的，一律
    # 不动。报名不论状态都算：一个文件可能被同一个人好几条报名沿用，退掉其中
    # 一条不能把另外几条的附件带走；退掉的那条，管理端名单里也还看得到答案
    used: set[str] = set()
    acts = {r.activity_id for r in rows}
    for (answers,) in (
            db.query(Application.answers)
            .filter(Application.activity_id.in_(acts)).all()
            + db.query(Enrollment.answers)
            .filter(Enrollment.activity_id.in_(acts)).all()):
        used |= {str(v) for v in (answers or {}).values()
                 if isinstance(v, str)}
    n = 0
    for att in rows:
        if att.id in used:
            continue
        # 还挂在某个活动（联络群）或岗位（岗位群）上的二维码也不动：上传和
        # 保存之间隔着人的操作，只看有没有归属就会把管理者刚传好还没保存的那张删掉
        if att.owner_type == QR_OWNER and qr_in_use(db, att.id):
            continue
        filestore.release(db, att.stored_name)
        db.delete(att)
        n += 1
    if n:
        db.commit()
        logger.info("清理无人引用的附件 %d 个", n)
    return n


def purge_unsent_notify_files(db: OrmSession) -> int:
    """删掉传上来超过 config.NOTIFY_FILE_KEEP_HOURS 还没随通知发出去的附件。

    管理者在发通知弹窗里选了文件就先传上来，之后移除或干脆没发，文件就没挂到
    任何通知上。没发出去的 owner_id 还是活动 id（发出后改成发送编号）。
    """
    from . import filestore
    from .models import Attachment

    cutoff = now() - timedelta(hours=config.NOTIFY_FILE_KEEP_HOURS)
    rows = (db.query(Attachment)
            .filter(Attachment.owner_type == "notify",
                    Attachment.owner_id == Attachment.activity_id,
                    Attachment.created_at <= cutoff).all())
    for att in rows:
        filestore.release(db, att.stored_name)
        db.delete(att)
    if rows:
        db.commit()
        logger.info("清理没发出去的通知附件 %d 个", len(rows))
    return len(rows)


def purge_unused_files(db: OrmSession) -> int:
    """删掉没有任何记录再用、过了保留期的上传文件（见 filestore.sweep）。

    排在两个附件清理后面：它们这一轮删掉的记录只是开始计保留期，不会当场删文件。
    """
    from . import filestore

    return filestore.sweep(db)


def purge_oplogs(db: OrmSession) -> int:
    """删掉超过保留期（config.OPLOG_RETAIN_DAYS）的操作日志文件。

    按文件名里的日期判断，一个文件就是一个进程一天的日志。每轮都查一遍，
    只是列一下目录；到了日子当天就删，不必等到某个钟点。
    """
    from . import oplog

    n = oplog.purge(now().date())
    if n:
        logger.info("清理过期操作日志 %d 个文件", n)
    return n


def alert_frequent_errors(db: OrmSession) -> int:
    """同一个错误短时间内刷屏时，给管理员推一条站内通知（见 monitoring.alert_frequent）。

    放在定时任务里而不是上报的那一刻：错误风暴多半是数据库或 Redis 出了问题，
    那时候每条错误都去查一遍管理员名单只会把事情弄得更糟。
    """
    from . import monitoring

    return monitoring.alert_frequent(db)


def check_storage(db: OrmSession) -> int:
    """磁盘不足、每日备份失败或没按时进行时通知管理员（见 storage.check），各自每天一次。"""
    from . import storage

    return storage.check(db)
