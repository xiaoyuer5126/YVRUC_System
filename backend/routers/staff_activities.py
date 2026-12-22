"""教师/青协端：活动筹备（活动与岗位 CRUD）、报名名单、二次分配。

岗位自带时段：一个普通岗位 = 一个只装它的服务场次（mode=pick、场次名与岗位名
一致、场次的时段就是这个岗位的时段）。管理端只管「岗位」，场次那一层由
`/activities/{id}/posts`、`/posts/{position_id}` 这组接口连带维护。
挂多个岗位的场次只有「截止后统一分配」（mode=assign，含占位岗位「待分配」），
它走 `/activities/{id}/shifts` 与 `/shifts/{id}/positions`；培训/彩排同样走
场次接口。

所有增删改走审计留痕；影响志愿者的时间/地点类修改会推送「活动变更警告」，
附变更前后对比摘要。
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime

from fastapi import (APIRouter, BackgroundTasks, Depends, File, HTTPException,
                     UploadFile)
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import Session as OrmSession

from ..account_merge import resolve_student_id
from .. import enroll_logic as logic
from .. import watch
from .. import (assign, config, copying, downloads, editing, filestore,
                hours as hours_flow, library, rules, scoring, uploads)
from ..stage import (ensure_after_finish_open, ensure_hours_editable,
                     ensure_not_finished, is_finished, prereg_open,
                     structure_open)
from ..audit import diff_changes, log as audit_log
from ..database import db_session
from ..deps import current_user_download, require_council, require_manager
from ..locks import invalidate_gates, shift_lock, urgent_lock, user_lock
from ..notify import (JOINED_FIELD, LEFT_FIELD, change_text,
                      notify_changes, notify_edit_changes, notify_enrolled, notify_finished,
                      notify_managers,
                      rows_by_id)
from ..perm import (activity_manager_ids, add_manager,
                     ensure_activity_manager, is_activity_manager,
                     managed_activity_ids, remove_manager)
from ..integrations import msgcenter
from ..models import (MANAGER_ROLES,
                      Activity, ActivityManager, ActivitySubscription,
                      Application,
                      ApprovalEvent, Attachment, AttireRecord, AttireTask,
                      LibraryFolder,
                      AuditLog, CheckinRecord, CheckinTask, Department,
                      Enrollment, FormQuestion, HoursRecord, HoursSegment,
                      Notification,
                      Position, Shift, ShiftConflict,
                      ShiftPeriod, User, VbConfirm, day_of, day_text, iso,
                      like_pattern, now,
                      join_names, paren, parse_local_dt, uid, where_text)
from ..serializers import (activity_brief, admin_status_of, answer_attachments,
                           applies_text, load_trees, published_hint)
from .checkin import carry_over_checkin
from .screening import answers_out

router = APIRouter(prefix="/api/staff", tags=["staff"])

ACTIVITY_FIELDS = {
    "title": "名称", "recruit_mode": "活动类型", "intro": "简介",
    "location": "地点", "location_point": "地点定位", "organizer": "组织单位",
    "co_organizer": "联合主办方",
    "contacts": "联系人",
    "contact_group_qr": "志愿者联络群二维码",
    "volunteer_requirement": "志愿者要求", "precautions": "注意事项",
    "volunteer_benefit": "志愿者保障",
    "recruit_campuses": "招募校区", "recruit_stages": "招募学段",
    "recruit_colleges": "招募学院",
    "reg_start": "报名开始", "reg_end": "报名截止",
    "held_periods": "活动时间",
    "pay_mode": "报酬方式", "pay_note": "劳务备注",
}
# 活动结束后、时长提交审核前，活动信息仍可修改（不通知志愿者），只有这几项不行：
# 类型、招募范围和报名时间只跟报名有关，活动结束了改它们没有意义，还会让审批、
# 统计里看到的和当时招募的对不上
AFTER_FINISH_LOCKED_FIELDS = ("recruit_mode", "recruit_campuses", "recruit_stages",
                              "recruit_colleges", "reg_start", "reg_end")
# 必填的文字字段：新建时逐个查过，修改时也不能改成空的
REQUIRED_TEXT = {"title": "活动名称", "organizer": "组织单位", "location": "活动地点",
                 "intro": "活动简介", "volunteer_benefit": "志愿者保障"}
# 补记录活动（config.RECORD_MODE）用不上的那些：不公开、不报名，就没有联络群、
# 报名时间与招募范围。编辑时传了也不认，免得前端一个旧表单把它们又写回来
RECORD_UNUSED_FIELDS = ("contact_group_qr", "reg_start", "reg_end", "location_point",
                        "recruit_campuses", "recruit_stages", "recruit_colleges")
# 库里这几列是 String(n)：新建走 Pydantic 的 max_length，修改是 PATCH 任意字段、
# 直接吃 body 里的值，超了要到插入那一刻才报错，管理者看到的是一个 500
_ACTIVITY_MAX = {"title": 128, "location": 128, "organizer": 64}


def _as_int(v, label: str) -> int:
    """整数字段：不是整数就拦在校验层。true/false 不认（bool 是 int 的子类），
    小数、字符串数字、null 也都当填错。"""
    if isinstance(v, bool) or (isinstance(v, float) and not v.is_integer()):
        raise HTTPException(400, f"「{label}」要填整数")
    try:
        return int(v)
    except (TypeError, ValueError):
        raise HTTPException(400, f"「{label}」要填整数")


def _act(db: OrmSession, activity_id: str) -> Activity:
    act = db.get(Activity, activity_id)
    if act is None:
        raise HTTPException(404, "活动不存在")
    return act


def _shift(db: OrmSession, gid: str) -> Shift:
    g = db.get(Shift, gid)
    if g is None:
        raise HTTPException(404, "岗位不存在")
    return g


def _parse_dt(v) -> datetime | None:
    if not v:
        return None
    try:
        return parse_local_dt(v)
    except ValueError:
        raise HTTPException(400, f"时间格式不合法：{v}")


def _notify_assignment_bg(items: list[dict]):
    """后台发送岗位分配通知（apply_plan 收集，路由层调度）。"""
    from ..database import SessionLocal
    db = SessionLocal()
    try:
        for it in items:
            u = db.get(User, it["user_id"])
            st = db.get(Position, it["position_id"])
            g = db.get(Shift, it["shift_id"])
            if not (u and st and g):
                continue
            msgcenter.send_user(db, u, "assignment",
                            activity=db.get(Activity, g.activity_id).title,
                            shift=g.volunteer_label(), position=st.name,
                            position_line=msgcenter.position_line(
                                g.volunteer_label(), st.name),
                            position_time=st.time_text(),
                            position_loc=st.place(),
                            group_line=msgcenter.group_line(st))
        db.commit()
    finally:
        db.close()


# ======================= 活动列表与基本信息 =======================

# 状态筛选的每个值，库里可能落到哪几种 status。展示状态要按当前时刻与场次时间
# 算（见 serializers.admin_status_of），SQL 只能先按这个把候选行砍下来，算完
# 再筛一遍——和广场列表的做法一样。
ADMIN_FILTER_BASIS = {
    "draft": ("draft",), "pending": ("pending",), "approved": ("approved",),
    "upcoming": ("published",), "published": ("published",),
    "ongoing": ("published", "closed"), "closed": ("published", "closed"),
    "finished": ("published", "closed", "finished"),
    "vb_pending": ("vb_pending",), "completed": ("completed",),
}


@router.get("/activities")
def list_all(q: str = "", status: str = "", page: int = 1, size: int = 20,
             db: OrmSession = Depends(db_session),
             user: User = Depends(require_manager)):
    """管理端活动列表。

    状态列与 status 筛选都用与广场同一套展示状态（见 serializers.admin_status_of）：
    「已发布但还没到报名时间」的活动在这里也标「未开始报名」，跟学生在广场上
    看到的那条一致。所以每条返回的 display_status / display_label 是管理端口径
    ——草稿、待审批、待发布分开，别的几天几档与广场相同。

    分页返回：每条都要数场次、报名与候补，只为这一页装场次岗位，条数不随活动
    总数涨。不筛状态时直接在 SQL 里分页；筛状态时展示状态要按场次时间现算，
    得先把候选行的状态都算完、筛过，再切这一页。
    """
    size = max(1, min(size, 100))
    page = max(1, page)
    # created_at 相同的几条再按 id 定序：分页靠 offset，次序不稳的话翻页会重复或漏条
    rows = (db.query(Activity.id, Activity.status, Activity.reg_start,
                     Activity.reg_end)
            .order_by(Activity.created_at.desc(), Activity.id.desc()))
    managed = managed_activity_ids(db, user)
    if managed is not None:
        rows = rows.filter(Activity.id.in_(managed or ['__none__']))
    if q.strip():
        rows = rows.filter(Activity.title.ilike(like_pattern(q.strip()),
                                                escape="\\"))
    if status:
        rows = rows.filter(Activity.status.in_(ADMIN_FILTER_BASIS.get(status, ())))
        rows = rows.all()
    else:
        total = rows.order_by(None).count()
        rows = rows.offset((page - 1) * size).limit(size).all()

    # 服务场次的跨度与最晚开场时刻：算展示状态要用（同 Activity.time_span /
    # last_shift_start，只算服务场次）。只查上面取出来的这些活动
    ids = [r[0] for r in rows]
    spans = {aid: ((first, last), last_start) for aid, first, last, last_start in
             db.query(Shift.activity_id, func.min(Shift.start_time),
                      func.max(Shift.end_time), func.max(Shift.start_time))
             .filter(Shift.kind == "service", Shift.activity_id.in_(ids))
             .group_by(Shift.activity_id).all()} if ids else {}

    if status:
        matched = []
        for aid, st, reg_start, reg_end in rows:
            span, last_start = spans.get(aid, (None, None))
            if admin_status_of(st, reg_start, reg_end, span, last_start)[0] == status:
                matched.append(aid)
        total = len(matched)
        picked = matched[(page - 1) * size: page * size]
    else:
        picked = ids
    acts = (db.query(Activity).filter(Activity.id.in_(picked)).all()
            if picked else [])
    # 场次、岗位、人数各一次查完，条数不随一页多少个活动涨
    load_trees(db, acts)
    counts = logic.shift_counts(db, [a.id for a in acts])
    by_id = {a.id: a for a in acts}
    out = []
    for aid in picked:
        item = activity_brief(db, by_id[aid], counts)
        item["waitlist_count"] = sum(counts.get(g.id, (0, 0, 0))[2]
                                     for g in by_id[aid].shifts)
        # 管理端口径的状态覆盖掉广场那套：草稿 / 待审批 / 待发布在这里分得开
        item["display_status"], item["display_label"] = admin_status_of(
            by_id[aid].status, by_id[aid].reg_start, by_id[aid].reg_end,
            spans.get(aid, (None, None))[0], spans.get(aid, (None, None))[1])
        # 待发布且定了时的，标签写上几点自动发布
        a = by_id[aid]
        item["publish_at"] = (iso(a.publish_at) if a.status == "approved"
                              and a.publish_mode == "scheduled" else None)
        out.append(item)
    return {"items": out, "total": total, "page": page, "size": size}


class PeriodBody(BaseModel):
    """一个服务时段或一段活动时间，精确到分钟。"""
    start_time: str = ""
    end_time: str = ""


class ActivityBody(BaseModel):
    title: str = Field(max_length=128)
    organizer: str = Field(default="", max_length=64)
    # 联合主办方：选填，与别的单位合办时才填。必填校验只认 organizer
    co_organizer: str = Field(default="", max_length=64)
    recruit_mode: str = "instant"
    intro: str = ""
    location: str = ""
    location_point: dict | None = None
    contacts: list[dict] = []
    contact_group_qr: str = ""
    cover_hue: int = 0
    # 整体要求（着装、集合）选填；保障（时长、餐食、纪念品）必填，没传就是默认那句
    volunteer_requirement: str = ""
    precautions: str = ""
    volunteer_benefit: str = config.DEFAULT_VOLUNTEER_BENEFIT
    # 招募范围：限定校区/学段/学院，空 = 不限
    recruit_campuses: list[str] = []
    recruit_stages: list[str] = []
    recruit_colleges: list[str] = []
    reg_start: str | None = None
    reg_end: str | None = None
    # 补记录活动的活动时间（它没有场次，只能直接填），可以有好几段
    held_periods: list[PeriodBody] = []
    # 报酬方式（见 hours.PAY_MODES）与整场统一选择时的劳务标准
    pay_mode: str = "hours"
    pay_note: str = Field(default="", max_length=256)


def _clean_pay_mode(act: Activity, value) -> str:
    """报酬方式：三选一；补记录活动没有岗位，不能按岗位分别选择。"""
    value = str(value or "")
    if value not in hours_flow.PAY_MODES:
        raise HTTPException(400, "报酬方式不合法")
    if act.is_record() and value not in hours_flow.RECORD_PAY_MODES:
        raise HTTPException(400, "补记录活动没有岗位，报酬方式不能按岗位分别选择")
    return value


def _check_pay_note(act: Activity) -> None:
    if act.pay_mode == "whole" and not (act.pay_note or "").strip():
        raise HTTPException(400, "请填写劳务备注")


def _clean_point(raw) -> dict | None:
    """地点定位：{"lat", "lng"}，或空（没定位）。坐标留 6 位小数，约 0.1 米。"""
    if not raw:
        return None
    try:
        lat, lng = float(raw["lat"]), float(raw["lng"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "地点定位坐标无效，请重新在地图上选择")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise HTTPException(400, "地点定位坐标无效，请重新在地图上选择")
    return {"lat": round(lat, 6), "lng": round(lng, 6)}


def _point_text(p: dict | None) -> str:
    """变更记录与通知里怎么写这个点：一串坐标比 {'lat': …} 好认。"""
    return f"{p['lat']:.5f}, {p['lng']:.5f}" if p else "未定位"


def _clean_held_periods(items) -> list[dict]:
    """补记录活动的活动时间：至少一段，每段结束晚于开始，段与段不重叠。
    落库的是紧凑的本地时间串，读的时候再解析回来。"""
    rows = _clean_periods(items, label="活动时段")
    return [{"start_time": iso(r["start_time"]), "end_time": iso(r["end_time"])}
            for r in rows]


def _check_held_periods(raw) -> None:
    """改完活动时间后再校验一遍落库的这一版。"""
    _clean_held_periods([PeriodBody(**p) for p in raw or []])


def _clean_scope(raw: list[str], allowed: list[str], label: str) -> list[str]:
    """校验并去重一组条件值（校区/学段）。

    必须落在允许集合里：这些值是拿去跟志愿者档案里的字段逐字比对的，
    放一个错别字进来，条件永远匹配不上，所有人都被挡在外面且看不出为什么。
    """
    out = []
    for v in raw or []:
        v = str(v).strip()
        if not v:
            continue
        if v not in allowed:
            raise HTTPException(400, f"{label}「{v}」不在可选范围内")
        if v not in out:
            out.append(v)
    return out


COLLEGE_MAX_LEN = 64      # 与 User.college 的列宽一致，更长的不可能匹配上谁
COLLEGE_MAX_COUNT = 100


def _clean_colleges(raw: list[str]) -> list[str]:
    """学院条件：去空白、去重、限长度与个数，但**不**限定在固定清单里。

    学院取值来自统一身份认证（orgName），全校有哪些学院是从已有用户里汇总的
    （见 college_options），不拿任何写死的清单卡人——真实学院名
    一个都选不进来。前端只给汇总出来的选项，打错字的风险在那一层就挡住了。
    """
    out = []
    for v in raw or []:
        v = str(v).strip()
        if not v:
            continue
        if len(v) > COLLEGE_MAX_LEN:
            raise HTTPException(400, f"学院「{v[:20]}…」名称过长")
        if v not in out:
            out.append(v)
    if len(out) > COLLEGE_MAX_COUNT:
        raise HTTPException(400, f"学院最多选 {COLLEGE_MAX_COUNT} 个")
    return out


def college_options(db: OrmSession) -> list[str]:
    """学院可选项：已有用户档案里出现过的学院，排好序。

    条件是拿去跟 User.college 逐字比对的，所以选项**只能**从 User.college 里来
    ——统一身份认证写进来的是什么，这里就是什么，一字不差。

    不并任何写死的清单：写死的学院名档案里未必有，选了筛不出人；档案里真实
    出现的（比如「校团委」）又未必在清单里。
    """
    seen = {c for (c,) in db.query(User.college).distinct() if (c or "").strip()}
    return sorted(seen)


@router.get("/colleges")
def list_colleges(db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    """招募范围与岗位条件里「学院」多选的选项。"""
    return {"colleges": college_options(db)}


# 场次、岗位各管各的条件，和两个表单上能填的一致：校区、学段跟着时段走（哪个
# 校区的人能来这一场），性别、学院跟着分工走。None = 学院，按学院清单校验
# 「截止后统一分配」的场次报名时还没有岗位可选，只能在场次这一层筛人，
# 收校区与学段；普通岗位的条件全在岗位上（岗位自带时段）
SHIFT_TAGS = {"校区": config.CAMPUSES, "学段": config.STAGES}
POSITION_TAGS = {"性别": ["男", "女"], "学院": None,
                 "校区": config.CAMPUSES, "学段": config.STAGES}


def _clean_requirement_tags(raw: dict, level: str) -> dict:
    """场次/岗位（level）的条件要求。只认这一层的标签，值按各自的可选集合校验。"""
    known, other = (SHIFT_TAGS, "岗位") if level == "场次" else (POSITION_TAGS, "场次")
    out = {}
    for tag, value in (raw or {}).items():
        if tag not in known:
            if tag in SHIFT_TAGS or tag in POSITION_TAGS:
                raise HTTPException(400, f"{level}上只能设{'、'.join(known)}条件，"
                                         f"「{tag}」请设在{other}上")
            raise HTTPException(400, f"未知的条件标签「{tag}」")
        vals = value if isinstance(value, list) else [value]
        vals = (_clean_colleges(vals) if known[tag] is None
                else _clean_scope(vals, known[tag], tag))
        if vals:
            out[tag] = vals
    return out


def _clean_contacts(raw: list[dict]) -> list[dict]:
    """清洗联系人名单：至少一位，且每位的姓名与电话均非空。"""
    contacts = []
    for c in raw or []:
        name = str(c.get("name") or "").strip() if isinstance(c, dict) else ""
        phone = str(c.get("phone") or "").strip() if isinstance(c, dict) else ""
        if not name:
            raise HTTPException(400, "请填写每位联系人的姓名")
        if not phone:
            raise HTTPException(400, f"请填写联系人「{name}」的电话/微信")
        contacts.append({"name": name, "phone": phone})
    if not contacts:
        raise HTTPException(400, "请至少添加一位联系人（姓名+电话）")
    return contacts


def ensure_unique_title(db: OrmSession, title: str, *,
                        exclude_id: str = "") -> str:
    """活动名全平台唯一（草稿也算）。

    重名的活动在广场、名单、导出文件名、留痕摘要里全都分不清是哪一场，
    志愿者更是没法判断自己报的是哪个。
    """
    name = title.strip()
    q = db.query(Activity.id).filter(Activity.title == name)
    if exclude_id:
        q = q.filter(Activity.id != exclude_id)
    if q.first():
        raise HTTPException(409, f"已有同名活动「{name}」，请换一个名字")
    return name


def unique_copy_title(db: OrmSession, title: str) -> str:
    """复制用：撞名就往后加序号，不打断操作。"""
    name = title.strip()
    if not db.query(Activity.id).filter(Activity.title == name).first():
        return name
    for i in range(2, 100):
        candidate = f"{name} {i}"
        if not db.query(Activity.id).filter(Activity.title == candidate).first():
            return candidate
    raise HTTPException(409, f"同名活动「{name}」过多，请重新命名")


@router.post("/activities")
def create_activity(body: ActivityBody, db: OrmSession = Depends(db_session),
                    user: User = Depends(require_manager)):
    # 创建活动信息完整性校验：全部必填
    if not body.title.strip():
        raise HTTPException(400, "请填写活动名称")
    ensure_unique_title(db, body.title)
    if not body.organizer.strip():
        raise HTTPException(400, "请填写组织单位")
    if body.recruit_mode not in config.RECRUIT_MODES:
        raise HTTPException(400, "请选择活动类型")
    if not body.location.strip():
        raise HTTPException(400, "请填写活动地点")
    contacts = _clean_contacts(body.contacts)
    if not body.intro.strip():
        raise HTTPException(400, "请填写活动简介")
    record = body.recruit_mode == config.RECORD_MODE
    # 补记录活动不招人、没有招募文案，表单上也没有这一项
    benefit = body.volunteer_benefit.strip() or (
        config.DEFAULT_VOLUNTEER_BENEFIT if record else "")
    if not benefit:
        raise HTTPException(400, "请填写志愿者保障")
    held_periods = []
    if record:
        # 补记录：线下已经办完，不公开、不报名——没有联络群、报名时间与招募
        # 范围，传了也不收；要的是这场活动实际是什么时候办的
        held_periods = _clean_held_periods(body.held_periods)
        body.contact_group_qr = ""
        body.reg_start = body.reg_end = None
        body.recruit_campuses, body.recruit_stages, body.recruit_colleges = [], [], []
    else:
        body.contact_group_qr = claim_qr(db, body.contact_group_qr, user)
    reg_start, reg_end = _parse_dt(body.reg_start), _parse_dt(body.reg_end)
    if not record and (reg_start is None or reg_end is None):
        raise HTTPException(400, "请选择报名开始与截止时间")
    act = Activity(id=uid("act"), title=body.title.strip(),
                   recruit_mode=body.recruit_mode,
                   organizer=body.organizer.strip(),
                   co_organizer=(body.co_organizer or "").strip(),
                   intro=body.intro.strip(), location=body.location.strip(),
                   location_point=None if record else _clean_point(body.location_point),
                   contact_group_qr=body.contact_group_qr,
                   cover_hue=body.cover_hue,
                   volunteer_requirement=body.volunteer_requirement.strip(),
                   precautions=body.precautions.strip(),
                   volunteer_benefit=benefit,
                   recruit_campuses=_clean_scope(body.recruit_campuses,
                                                 config.CAMPUSES, "校区"),
                   recruit_stages=_clean_scope(body.recruit_stages,
                                               config.STAGES, "学段"),
                   recruit_colleges=_clean_colleges(body.recruit_colleges),
                   reg_start=reg_start, reg_end=reg_end,
                   held_periods=held_periods,
                   # 归口部门：青协的人建的活动归自己部门，部长从草稿期就看得到；
                   # 会长团与发起方建的留空，提交审批时再选
                   approval_dept_id=(user.department_id
                                     if user.has_role("qingxie") else None),
                   created_by=user.id, status="draft")
    ensure_reg_times(act)
    act.pay_mode = _clean_pay_mode(act, body.pay_mode)
    act.pay_note = body.pay_note.strip()
    _check_pay_note(act)
    act.contacts = contacts
    db.add(act)
    db.flush()
    # 创建者自动成为本活动管理者（多人共管的基础，见 perm.add_manager 同款逻辑）
    db.add(ActivityManager(id=uid("mgr"), activity_id=act.id,
                           user_id=user.id, added_by=user.id))
    audit_log(db, actor=user, action="create", target_type="activity",
              target_id=act.id, target_label=act.title,
              activity_id=act.id, summary=f"新建活动「{act.title}」")
    db.commit()
    return {"id": act.id}


@router.patch("/activities/{activity_id}")
def update_activity(activity_id: str, body: dict, bg: BackgroundTasks,
                    db: OrmSession = Depends(db_session),
                    user: User = Depends(require_manager)):
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    finished = is_finished(act)
    if finished:
        # 结束后、时长提交审核前仍可改（见 stage.ensure_after_finish_open）。
        # 表单整份发回来：锁住的那几项没动就当没传，动了就拦
        ensure_after_finish_open(db, act)
        locked = [ACTIVITY_FIELDS[k] for k in AFTER_FINISH_LOCKED_FIELDS
                  if k in body and not _same_value(act, k, body[k])]
        if locked:
            raise HTTPException(
                400, f"活动已结束，{'、'.join(locked)}不得修改")
        body = {k: v for k, v in body.items()
                if k not in AFTER_FINISH_LOCKED_FIELDS}
    before = {k: getattr(act, k) for k in ACTIVITY_FIELDS}
    # 类型先改：后面哪些字段算数要看改完之后是不是补记录
    if "recruit_mode" in body:
        _apply_recruit_mode(db, act, body["recruit_mode"])
    for key in ACTIVITY_FIELDS:
        if key not in body or key == "recruit_mode":
            continue
        if act.is_record() and key in RECORD_UNUSED_FIELDS:
            continue
        if not act.is_record() and key == "held_periods":
            continue
        value = body[key]
        if key in REQUIRED_TEXT:
            value = str(value or "").strip()
            if not value and key == "volunteer_benefit" and act.is_record():
                value = config.DEFAULT_VOLUNTEER_BENEFIT
            if not value:
                raise HTTPException(400, f"{REQUIRED_TEXT[key]}不能为空")
            limit = _ACTIVITY_MAX.get(key)
            if limit and len(value) > limit:
                raise HTTPException(400, f"{REQUIRED_TEXT[key]}不能超过 {limit} 个字")
        if key == "title" and str(value).strip() != act.title:
            ensure_unique_title(db, str(value), exclude_id=act.id)
        if key in ("reg_start", "reg_end"):
            setattr(act, key, _parse_dt(value))
        elif key == "held_periods":
            act.held_periods = _clean_held_periods(value)
        elif key == "contacts":
            act.contacts = _clean_contacts(value)
        elif key == "location_point":
            act.location_point = _clean_point(value)
        elif key == "recruit_campuses":
            act.recruit_campuses = _clean_scope(value, config.CAMPUSES, "校区")
        elif key == "recruit_stages":
            act.recruit_stages = _clean_scope(value, config.STAGES, "学段")
        elif key == "recruit_colleges":
            act.recruit_colleges = _clean_colleges(value)
        elif key == "contact_group_qr":
            act.contact_group_qr = claim_qr(db, value, user, act)
        elif key == "pay_mode":
            act.pay_mode = _clean_pay_mode(act, value)
        elif key == "pay_note":
            value = str(value or "").strip()
            if len(value) > 256:
                raise HTTPException(400, "劳务备注不能超过 256 个字")
            act.pay_note = value
        elif key == "co_organizer":
            # 选填：清空就是各自单独主办，不留空白。长度同新建时的上限，超长
            # 直接写库会撞列宽报 500
            value = str(value or "").strip()
            if len(value) > 64:
                raise HTTPException(400, "联合主办方不能超过 64 个字")
            act.co_organizer = value
        else:
            setattr(act, key, value)
    if "reg_start" in body or "reg_end" in body:
        ensure_reg_times(act, future=act.reg_end != before["reg_end"])
    if "reg_end" in body and not act.is_record():
        ensure_reg_end_in_range(act)
    if "reg_start" in body and not act.is_record():
        ensure_publish_before_reg(act)
    if act.is_record() and ("held_periods" in body or "recruit_mode" in body):
        _check_held_periods(act.held_periods)
    if "pay_mode" in body or "pay_note" in body or "recruit_mode" in body:
        if act.is_record() and act.pay_mode not in hours_flow.RECORD_PAY_MODES:
            raise HTTPException(400, "补记录活动没有岗位，报酬方式不能按岗位分别选择")
        _check_pay_note(act)
    if any(k in body for k in ("recruit_campuses", "recruit_stages",
                               "recruit_colleges")) \
            and not body.get("keep_outsiders"):
        _refuse_if_enrolled_outside_scope(db, act)
    def shown(k, v):
        if isinstance(v, datetime):
            return iso(v)
        if k == "held_periods":
            return "、".join(
                f"{_parse_dt(p['start_time']):%Y-%m-%d %H:%M}-"
                f"{_parse_dt(p['end_time']):%H:%M}" for p in v or [])
        if k == "pay_mode":
            return hours_flow.PAY_MODES.get(v, v)
        return _point_text(v) if k == "location_point" else v
    changes = diff_changes({k: shown(k, v) for k, v in before.items()},
                           {k: shown(k, getattr(act, k)) for k in ACTIVITY_FIELDS},
                           ACTIVITY_FIELDS)
    if not changes:
        return {"ok": True, "changes": []}

    # 活动变更警告（带前后对比摘要），对已报名志愿者推送。编辑态下不单发：
    # 保存并发布时和场次、岗位的改动一起按人汇总（见 finish_editing）。
    # 只念影响志愿者的那几项（notify.NOTIFY_FIELDS），一项不剩就不发
    told = notify_changes(changes, "activity")
    extra = _activity_saved_hours(db, act, changes)
    if (told and not finished and not act.is_unpublished()
            and act.editing_since is None):
        summary = change_text(told[:6])
        bg.add_task(_notify_activity_bg, act.id, "activity_changed",
                    activity=act.title, change_summary=summary)
    audit_log(db, actor=user, action="update", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"修改活动信息：{'、'.join(c['label'] for c in changes)}"
                      + ("（原时长核准已撤销）" if extra.get("reapproval_required")
                         else ""),
              changes=changes,
              visible=True)
    db.commit()
    return {"ok": True, "changes": changes, **extra}


def _same_value(act: Activity, key: str, value) -> bool:
    """表单发回来的这一项和活动上现在的一样不一样（结束后锁住的那几项用）。"""
    cur = getattr(act, key)
    if key in ("reg_start", "reg_end"):
        try:
            new = _parse_dt(value)
        except HTTPException:
            return False
        if new is None or cur is None:
            return new is None and cur is None
        return new.replace(second=0, microsecond=0) == cur.replace(second=0,
                                                                   microsecond=0)
    if key in ("recruit_campuses", "recruit_stages", "recruit_colleges"):
        vals = value if isinstance(value, list) else []
        return ({str(v).strip() for v in vals if str(v).strip()}
                == set(cur or []))
    return str(value or "") == str(cur or "")


def _activity_saved_hours(db: OrmSession, act: Activity,
                          changes: list[dict]) -> dict:
    """活动信息改完，落到时长上的那几步，返回要并进接口回包的几项。不提交事务。

    · 报酬方式变了：每个人对着旧方式选的报酬作废，清掉劳务选择与确认，重新
      核准时一定通知到（approved_hours 清空）；核准过的撤销核准。
    · 只改了劳务备注：本人看到的标准变了，撤销核准让他对着新标准再确认一次。
    · 补记录活动改了活动时间：导入的那一段写的是活动时间，服务日期与时段跟着改，
      志愿者看到的明细和导出的备注才对得上。时长数没变，不撤销核准。
    """
    fields = {c["field"] for c in changes}
    out: dict = {}
    if not fields & {"held_periods", "pay_mode", "pay_note"}:
        return out
    # 下面取锁会按库里的值重读活动行（populate_existing），会话不自动 flush：
    # 先把这次的改动写下去，不然刚改的报酬方式、活动时间被读回旧值
    db.flush()
    if "held_periods" in fields and act.is_record():
        rows = act.held_rows()
        for rec in hours_flow.lock_records(db, act.id):
            for seg in rec.live_segments():
                if seg.kind == "import":
                    seg.refill(date=day_of(rows[0].start_time if rows
                                           else act.created_at or now()),
                               time_text=act.held_text() if rows else "")
    if "pay_mode" in fields:
        for rec in hours_flow.lock_records(db, act.id):
            rec.clear_pay()
            rec.confirmed_at = None
            rec.approved_hours = None
        out["reapproval_required"] = hours_flow.revoke_approval(db, act)
    elif "pay_note" in fields and act.pay_mode == "whole":
        out["reapproval_required"] = hours_flow.revoke_approval(db, act)
    if out:
        out["has_hours"] = db.query(HoursRecord.id).filter(
            HoursRecord.activity_id == act.id).first() is not None
    return out


def enrolled_outside_scope(db: OrmSession, act: Activity) -> list[dict]:
    """已报名、候补、待确认或已申请，但落在（新的）招募范围之外的人。"""
    ids = {r[0] for r in db.query(Enrollment.user_id)
           .filter(Enrollment.activity_id == act.id,
                   Enrollment.status.in_(("enrolled", "waitlisted",
                                          "pending_confirm", "applied"))).all()}
    ids |= {r[0] for r in db.query(Application.user_id)
            .filter(Application.activity_id == act.id,
                    Application.status.in_(("applied", "accepted"))).all()}
    out = []
    for u in db.query(User).filter(User.id.in_(ids)).order_by(User.name).all():
        unmet = logic.unmet_recruit_scope(u, act)
        if unmet:
            out.append({"name": u.name, "student_id": u.student_id,
                        "reason": "；".join(unmet)})
    return out


def _refuse_if_enrolled_outside_scope(db: OrmSession, act: Activity) -> None:
    """缩小招募范围时，已经报上名的人不能悄悄变成「不该在名单上的人」。

    不自动退任何人：拦下来把名单交给管理者，要么先去名单页处理，
    要么明确说「这些人保留」再改。
    """
    outsiders = enrolled_outside_scope(db, act)
    if outsiders:
        raise HTTPException(409, {
            "code": "OUTSIDERS_ENROLLED",
            "message": f"有 {len(outsiders)} 位已报名的志愿者不在新的招募范围内",
            "outsiders": outsiders})


def _apply_recruit_mode(db: OrmSession, act: Activity, value: str) -> None:
    """改活动类型。公开之后不给改：即选即得已经有人占了岗位，报名后筛选
    已经有人填了表，两边的账互相对不上。"""
    if value not in config.RECRUIT_MODES:
        raise HTTPException(400, "请选择活动类型")
    if value == act.recruit_mode:
        return
    if act.status not in ("draft", "pending", "approved"):
        raise HTTPException(409, "活动已公开，不能再改活动类型")
    # 补记录与招募活动之间只在草稿里切换：审批人批的是哪一种，就是哪一种
    if config.RECORD_MODE in (value, act.recruit_mode) and act.status != "draft":
        raise HTTPException(409, "活动类型仅可在草稿阶段切换，"
                                 "请待驳回后再修改")
    if value == config.RECORD_MODE:
        if act.shifts:
            raise HTTPException(409, "时长补录活动不设岗位，请先删除已建的岗位")
        if db.query(FormQuestion).filter(FormQuestion.activity_id == act.id).first():
            raise HTTPException(409, "补记录活动不设报名问卷，请先删掉已建的题目")
        # 不公开的活动用不上这些，留着只会在别处被当成真的
        act.contact_group_qr = ""
        act.reg_start = act.reg_end = None
        act.recruit_campuses, act.recruit_stages, act.recruit_colleges = [], [], []
    elif act.recruit_mode == config.RECORD_MODE:
        act.held_periods = []
    act.recruit_mode = value


def _notify_finished_bg(activity_id: str):
    """后台发活动结束通知，见 notify.notify_finished；放后台的理由同下。"""
    from ..database import SessionLocal
    db = SessionLocal()
    try:
        act = db.get(Activity, activity_id)
        if act is not None:
            notify_finished(db, act)
            db.commit()
    finally:
        db.close()


def _notify_activity_bg(activity_id: str, template: str, **kw):
    """后台任务入口：自带数据库会话，避免拖慢接口响应。

    变更通知要遍历全部报名者逐个落库，人多时耗时数秒——放后台，
    接口先返回，前端按钮立刻恢复。
    """
    from ..database import SessionLocal
    db = SessionLocal()
    try:
        act = db.get(Activity, activity_id)
        if act is not None:
            notify_enrolled(db, act, template, **kw)
            db.commit()
    finally:
        db.close()


# ======================= 编辑冻结 =======================

# 「结束编辑并发布改动」那条留痕里最多摘几项改动，见 finish_editing
EDIT_SUMMARY_MAX = 8


@router.post("/activities/{activity_id}/edit-lock")
def start_editing(activity_id: str, db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    """进入编辑态：本活动全部场次暂停报名与退选。

    冻结整个活动而不是单个场次——批量复制岗位、调名额这类改动本来就跨场次，
    而且同一活动里「有的能报有的不能报」学生只会更困惑。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    ensure_not_finished(act)
    if act.is_record():
        raise HTTPException(409, "补记录活动没有场次与岗位可调整")
    if act.is_unpublished():
        raise HTTPException(409, "活动还没有发布，可直接修改，无需暂停报名")
    if prereg_open(db, act):
        raise HTTPException(409, "报名还没有开始，可直接修改，无需进入调整状态")
    if act.editing_since is not None:
        who = db.get(User, act.editing_by)
        raise HTTPException(409, f"{who.name if who else '其他管理者'} "
                                 f"正在编辑本活动，请等对方保存后再试")
    act.editing_since = now()
    act.editing_by = user.id
    act.editing_snapshot = editing.snapshot(db, act)
    audit_log(db, actor=user, action="update", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary="进入编辑态，暂停报名")
    db.commit()
    return {"ok": True, "editing": True,
            "auto_release_hours": rules.EDIT_LOCK_HOURS}


@router.post("/activities/{activity_id}/publish-changes")
def finish_editing(activity_id: str, bg: BackgroundTasks,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """保存并发布：解冻，并把这段时间的改动汇总推给已报名的志愿者。

    改动里常有扩容——加名额、加岗位。名额空出来就该轮到候补，否则队伍
    一直排着、位子一直空着，得等下一个人退选才动。

    活动行加锁：两位管理者同时点发布，或者撞上定时任务的超时解冻，只有一边
    解冻并发出汇总，另一边看到「不在编辑态」，志愿者不会收到两份。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    db.refresh(act, with_for_update=True)
    if act.editing_since is None:
        raise HTTPException(409, "本活动不在编辑态")
    since = act.editing_since
    act.editing_since = None
    act.editing_by = None
    act.editing_snapshot = None
    library.prune_posts(db, act.id)

    rows = (db.query(AuditLog)
            .filter(AuditLog.activity_id == act.id,
                    AuditLog.created_at >= since,
                    AuditLog.visible.is_(True))
            .order_by(AuditLog.created_at).all())
    # 只摘前几条：编辑期间改几十处是常事，整摞拼进来这条留痕会长到没法读，
    # 而且它还要原样回给前端提示。完整的明细本来就一条一条记在上面那些留痕里
    summary = "；".join(r.summary for r in rows[:EDIT_SUMMARY_MAX]) or "无实质改动"
    if len(rows) > EDIT_SUMMARY_MAX:
        summary += f"；等共 {len(rows)} 项"
    audit_log(db, actor=user, action="update", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"结束编辑并发布改动：{summary}")
    db.commit()
    # 编辑态已经解除，这次的汇总只有这一次机会发：先排上，再去补位。
    # 补位要逐场拿场次锁，哪一场排不上会跳过而不是让请求报错（见 _fill_vacancies），
    # 请求报错的话排好的后台任务也会跟着作废
    if rows and not act.is_unpublished():
        bg.add_task(_notify_edit_changes_bg, act.id, since)
    promoted, busy = _fill_vacancies(db, act)
    return {"ok": True, "editing": False, "changes": len(rows),
            "promoted": promoted, "busy": busy, "summary": summary}


@router.post("/activities/{activity_id}/discard-changes")
def discard_editing(activity_id: str, bg: BackgroundTasks,
                    db: OrmSession = Depends(db_session),
                    user: User = Depends(require_manager)):
    """放弃改动：把场次、岗位与活动基本信息还原成进入编辑态时的样子，恢复报名。

    还原不了的（编辑期间删过有人的场次、删过学习材料）整件事都不做，回一句
    说明——按 id 建回来的行填不回连带清掉的名单和文件，半还原比不还原更难
    收拾。还原完和保存并发布一样补候补：恢复报名那一刻空出来的位子该有人顶上。

    活动行加锁，理由同 finish_editing：撞上同时点的保存或超时自动解冻时，
    只有一边生效。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    db.refresh(act, with_for_update=True)
    if act.editing_since is None:
        raise HTTPException(409, "本活动不在编辑态")
    snap = act.editing_snapshot
    if not snap:
        raise HTTPException(
            409, "这次调整没有留下快照（进入编辑态的是旧版本页面），"
                 "无法还原；请照原来的样子改回去，或点「保存并发布」")
    restored = editing.restore(db, act, snap)
    # 还原之后名单没动过，只有候选补位的空位可能来自还原前的删除——名额恢复
    # 了就按候补顺序顶上，和保存并发布一致
    act.editing_since = None
    act.editing_by = None
    act.editing_snapshot = None
    audit_log(db, actor=user, action="update", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"放弃调整，恢复为进入调整时的安排（还原 {restored} 处），恢复报名")
    db.commit()
    # 提交之后这份会话里的对象已经被删改过一轮（撤掉的场次、岗位都删了），
    # 补位要在一个干净的会话状态里读名单
    db.expire_all()
    promoted, busy = _fill_vacancies(db, act)
    return {"ok": True, "editing": False, "restored": restored,
            "promoted": promoted, "busy": busy}


def _notify_edit_changes_bg(activity_id: str, since: datetime):
    """后台把编辑期间的改动按人汇总发出去，见 notify.notify_edit_changes。"""
    from ..database import SessionLocal
    db = SessionLocal()
    try:
        act = db.get(Activity, activity_id)
        if act is not None:
            notify_edit_changes(db, act, since)
            db.commit()
    finally:
        db.close()


def _after_finish_saved(db: OrmSession, act: Activity, changes: list[dict],
                        pay_now: dict[str, bool]) -> dict:
    """活动结束后改了岗位：落到时长上的那几步，返回要并进接口回包的几项。
    不提交事务；没结束的活动、没有实质改动的什么都不做。

    · 撤销核准：时段、时长认定改了，算出来的时长跟着变，志愿者确认的得是
      最后报上去的那个数。
    · pay_now 是这次「可选劳务」变了的岗位或培训彩排（岗位 id / 场次 id →
      现在开没开）。上面的人要重新表态：打开的，重新核准时通知他去选报酬方式
      （数值没变的人重新核准时本来不通知，见 staff_ops.hours_approve，所以清掉
      approved_hours）；关掉的，已经选的劳务退回志愿时长，跟着这一项走的调整段
      一起退回（见 hours.sync_rewards）。
    · 不通知志愿者，也不补候补：活动结束了，没有报名可言。
    """
    if not is_finished(act) or not changes:
        return {}
    if pay_now:
        for rec in hours_flow.lock_records(db, act.id):
            if not any(x.kind == "shift" and (x.position_id in pay_now
                                              or x.shift_id in pay_now)
                       for x in rec.live_segments()):
                continue
            hours_flow.sync_rewards(db, rec, act=act)
            rec.confirmed_at = None
            rec.approved_hours = None
    revoked = hours_flow.revoke_approval(db, act)
    has_hours = db.query(HoursRecord.id).filter(
        HoursRecord.activity_id == act.id).first() is not None
    return {"after_finish": True, "reapproval_required": revoked,
            "has_hours": has_hours}


def _pay_flip(s: Position | Shift, changes: list[dict]) -> dict[str, bool]:
    return ({s.id: bool(s.pay_optional)}
            if any(c["field"] == "pay_optional" for c in changes) else {})


def _fill_vacancies(db: OrmSession, act: Activity) -> tuple[int, list[str]]:
    """活动下所有场次各自补齐名额，返回（通知了多少位候补去确认, 没补成的场次名）。

    调用方都是先提交了「恢复报名」再来补，这时正是抢报的时候：哪一场的锁
    一时排不上就跳过，接着补别的场次。整个请求报 503 的话，报名其实已经恢复，
    管理者却以为没成功，再点一次只会被拒（已经不在编辑态 / 已经在报名中），
    排好的变更汇总也跟着作废。跳过的场次名回给前端，提醒管理者稍后到名单里
    手动转正。
    """
    total = 0
    busy: list[str] = []
    for g in act.shifts:
        if g.is_attached():
            continue      # 培训/彩排跟着主场次走，没有自己的队列
        # 一个场次一个事务：锁随 commit 放掉，下一个场次重新拿
        try:
            with shift_lock(db, g.id):
                logic.reload_shift(db, g)
                total += logic.fill_vacancies(db, g)
                db.commit()
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
            db.rollback()
            busy.append(g.name)
    return total, busy


# ======================= 复制 =======================

class CopyActivityBody(BaseModel):
    title: str = ""
    shift_days: int = 7      # 所有时间整体平移多少天
    contact_group_qr: str = ""   # 新活动新群，复制时就要传新图（上传后拿到的编号）


@router.post("/activities/{activity_id}/copy")
def copy_activity_route(activity_id: str, body: CopyActivityBody,
                        db: OrmSession = Depends(db_session),
                        user: User = Depends(require_manager)):
    """复制一个活动的结构。报名、签到、时长、留痕都不带过来。"""
    ensure_activity_manager(db, user, activity_id)
    src = _act(db, activity_id)
    if body.title.strip():
        title = ensure_unique_title(db, body.title)     # 自己起的名字就得是新的
    else:
        title = unique_copy_title(db, f"{src.title}（副本）")
    if len(title) > 128:
        raise HTTPException(400, "活动名称过长")
    # 补记录活动不公开，没有联络群
    qr = "" if src.is_record() else claim_qr(db, body.contact_group_qr, user)
    act = copying.copy_activity(db, src, user, title=title,
                                shift_days=body.shift_days, contact_group_qr=qr)
    audit_log(db, actor=user, action="copy", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"复制自「{src.title}」（{copying.describe(src)}），"
                      f"时间整体平移 {body.shift_days} 天")
    db.commit()
    return {"id": act.id, "title": act.title}


class CopyPositionsBody(BaseModel):
    position_ids: list[str] = []      # 空 = 该场次下全部岗位
    target_shift_ids: list[str]


@router.post("/shifts/{shift_id}/positions/copy")
def copy_positions_route(shift_id: str, body: CopyPositionsBody,
                         db: OrmSession = Depends(db_session),
                         user: User = Depends(require_manager)):
    """把一个「截止后统一分配」场次的岗位批量复制到本活动别的统一分配场次。

    整周排班的活动（图书整理周）每天一场统一分配，坑位表一模一样，一天一天
    重建既慢又容易漏。普通岗位自带时段，换时段再招一批人用
    POST /posts/{id}/copy。
    """
    src = _shift(db, shift_id)
    ensure_activity_manager(db, user, src.activity_id)
    _ensure_editing(db, src.activity_id)
    if not src.needs_assign():
        raise HTTPException(
            400, "仅「报名后统一分配」的批次可批量复制岗位；普通岗位如需更换时段重新招募，"
                 "请使用岗位复制功能")
    sources = sorted(src.positions, key=lambda p: p.sort)
    if body.position_ids:
        wanted = set(body.position_ids)
        sources = [p for p in sources if p.id in wanted]
    if not sources:
        raise HTTPException(400, "该场次下没有可复制的岗位")

    targets = []
    for tid in body.target_shift_ids:
        target = db.get(Shift, tid)
        if target is None or target.activity_id != src.activity_id:
            raise HTTPException(400, "目标场次不属于本活动")
        if target.id == src.id:
            continue
        if not target.needs_assign():
            raise HTTPException(
                400, f"「{target.name}」不是「截止后统一分配」的场次，一个场次"
                     f"只装一个岗位，复制不进去")
        targets.append(target)
    if not targets:
        raise HTTPException(400, "请选择至少一个目标场次")

    result = copying.copy_positions_to(db, sources, targets, user)
    audit_log(db, actor=user, action="copy", target_type="position",
              target_id=src.id, target_label=src.name,
              activity_id=src.activity_id,
              summary=f"从「{src.name}」复制 {len(sources)} 个岗位到 "
                      f"{len(targets)} 个场次，新建 {result['copied']} 个"
                      + (f"（同名跳过 {len(result['skipped'])} 个）"
                         if result["skipped"] else ""))
    db.commit()
    return result


# ======================= 状态流转 =======================

@router.post("/activities/{activity_id}/publish")
def publish(activity_id: str, bg: BackgroundTasks,
            db: OrmSession = Depends(db_session),
            user: User = Depends(require_manager)):
    """手动发布（「立即发布」）。审批通过后停在「待发布」的活动走这里，
    定了时的也可以提前点。"""
    ensure_activity_manager(db, user, activity_id)
    # 行锁读：和定时任务到点发布撞在同一刻时，只有一边读到 approved
    act = _locked_act(db, activity_id)
    # 所有活动发布前都要过校青协：草稿要先提交审批，通过后才轮到这一步
    if act.is_record():
        raise HTTPException(409, "补记录活动不公开发布，审批通过后直接导入名单")
    if act.status == "draft":
        raise HTTPException(409, "请先提交校青协审批，通过后再发布")
    if act.status != "approved":
        raise HTTPException(409, f"当前状态为「{act.label_status()}」，不能发布")
    alert = publish_approved(db, act, user)
    db.commit()
    watch.queue(bg, act, alert)
    # 发布成功的提示由服务端给：设了将来的报名开始时间就说清是哪一刻开始，
    # 别让页面写死「学生现在可以报名」
    return {"ok": True, "hint": published_hint(act.reg_start)}


def _locked_act(db: OrmSession, activity_id: str) -> Activity:
    act = (db.query(Activity).filter(Activity.id == activity_id)
           .populate_existing().with_for_update().one_or_none())
    if act is None:
        raise HTTPException(404, "活动不存在")
    return act


# 发布方式：通过后立即发布 / 定时发布 / 通过后手动发布（见 Activity.publish_mode）
PUBLISH_MODES = ("auto", "scheduled", "manual")
PUBLISH_MODE_LABELS = {"auto": "通过后立即发布", "scheduled": "定时发布",
                       "manual": "通过后手动发布"}


def publish_at_text(t: datetime) -> str:
    """通知、留痕里的定时发布时刻：「2026-12-08（周二）20:00」。"""
    return f"{day_text(t)} {t:%H:%M}"


def ensure_publish_at(act: Activity, at: datetime) -> None:
    """定时发布的时刻要在将来，并且不晚于报名开始：晚于它就会出现报名
    已经开了、广场上却看不到活动的一段。"""
    if at <= now():
        raise HTTPException(400, "发布时间需晚于当前时间")
    ensure_publish_before_reg(act, at)


def ensure_publish_before_reg(act: Activity, at: datetime | None = None) -> None:
    """发布时间不能晚于报名开始。改报名开始时间时也走这一道：
    定了时、还没发布的活动，新的报名开始不能早于定好的发布时间。"""
    if at is None:
        if act.publish_mode != "scheduled" or act.publish_at is None \
                or act.status not in ("pending", "approved"):
            return
        at = act.publish_at
    if act.reg_start is not None and at > act.reg_start:
        raise HTTPException(
            400, f"发布时间不能晚于报名开始时间（{act.reg_start:%m-%d %H:%M}）")


def set_publish_mode(act: Activity, mode: str, raw_at: str | None) -> None:
    """按提交审批弹窗或活动页顶上的按钮设发布方式。不提交事务。"""
    if mode not in PUBLISH_MODES:
        raise HTTPException(400, "发布方式不合法")
    if mode != "scheduled":
        act.publish_mode, act.publish_at = mode, None
        return
    at = _parse_dt(raw_at)
    if at is None:
        raise HTTPException(400, "请选择发布时间")
    at = at.replace(second=0, microsecond=0)
    ensure_publish_at(act, at)
    act.publish_mode, act.publish_at = "scheduled", at


class PublishModeBody(BaseModel):
    publish_mode: str
    publish_at: str | None = None


@router.post("/activities/{activity_id}/publish-mode")
def change_publish_mode(activity_id: str, body: PublishModeBody,
                        db: OrmSession = Depends(db_session),
                        user: User = Depends(require_manager)):
    """改发布方式：审批中可以改，审批通过、还没发布时定时、改时间、取消定时。"""
    ensure_activity_manager(db, user, activity_id)
    act = _locked_act(db, activity_id)
    if act.is_record():
        raise HTTPException(409, "补记录活动不公开发布")
    if act.status not in ("pending", "approved"):
        raise HTTPException(409, f"当前状态为「{act.label_status()}」，不能修改发布方式")
    set_publish_mode(act, body.publish_mode, body.publish_at)
    summary = f"发布方式改为「{PUBLISH_MODE_LABELS[act.publish_mode]}」" + (
        f"，{publish_at_text(act.publish_at)} 发布" if act.publish_at else "")
    audit_log(db, actor=user, action="update", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=summary)
    db.commit()
    return {"ok": True, "publish_mode": act.publish_mode,
            "publish_at": iso(act.publish_at)}


def publish_approved(db: OrmSession, act: Activity, user: User | None) -> bool:
    """把审批通过的活动放到广场上。审批人拍板时（通过后立即发布）、管理者点
    「立即发布」、定时任务到点（user 为空）都走这里。不提交事务，交给调用方。

    返回要不要发活动上新提醒：True 时调用方提交之后用 watch.queue 交给后台。
    """
    ensure_ready_to_publish(act)
    act.status = "published"
    if act.reg_start is None:
        act.reg_start = now()
    audit_log(db, actor=user, action="publish", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary="发布活动，开始报名" if user is not None
              else f"按设定时间（{publish_at_text(act.publish_at)}）发布活动")
    return watch.claim(act)


def ensure_ready_to_publish(act: Activity) -> None:
    """结构上够不够格公开。提交审批与发布都走这一道——审批期间发起方还能
    继续改，真上线的那一刻不能带着窟窿出去。

    补记录活动不上线，只看基本信息：活动时间得有。"""
    if act.is_record():
        _check_held_periods(act.held_periods)
        return
    if not act.contact_group_qr:
        raise HTTPException(400, "请先在基本信息里上传志愿者联络群二维码")
    if not act.main_shifts():
        raise HTTPException(400, "本活动还没有岗位，请先至少创建一个岗位")
    # 没有岗位就等于没有名额，发出去学生一个都报不了
    empty = [g.name for g in act.main_shifts()
             if not g.needs_assign() and not g.positions]
    if empty:
        raise HTTPException(
            400, f"「{'、'.join(empty)}」还没有岗位，学生无法报名，请先添加岗位")
    ensure_reg_times(act)
    ensure_reg_end_in_range(act)


def unpublishable_reason(act: Activity) -> str:
    """ensure_ready_to_publish 拦下时，给管理者的通知里说原因的半句
    （「因……，未自动发布」）。判断次序与 ensure_ready_to_publish 一致。"""
    if not act.contact_group_qr:
        return "因未上传志愿者联络群二维码"
    if not act.main_shifts():
        return "因活动还没有岗位"
    empty = [g.name for g in act.main_shifts()
             if not g.needs_assign() and not g.positions]
    if empty:
        return f"因「{'、'.join(empty)}」下还没有设置岗位"
    if act.reg_end is not None and act.reg_start is not None \
            and act.reg_end <= act.reg_start:
        return "因报名截止时间早于报名开始时间"
    if act.reg_end is not None and act.reg_end <= now():
        return "因报名截止时间已过"
    if reg_end_after_last_shift(act):
        return "因报名截止时间晚于最后一个岗位的开始时间"
    return "因活动安排不满足发布条件"


def reg_end_after_last_shift(act: Activity) -> bool:
    """报名截止晚于最后一个服务场次的开始时间（培训/彩排不算，见
    last_shift_start）。发布前检查、定时发布的原因、改岗位时间都用这一个判断。"""
    last = act.last_shift_start()
    return bool(act.reg_end and last and act.reg_end > last)


# 审批中、待发布（含定时）、报名中：都已经过了或还要过发布前检查。
# 草稿不拦，发布前检查兜底；报名已截止的没有死窗口可言
_REG_END_GUARDED = ("pending", "approved", "published")


def ensure_reg_end_fits_shifts(db: OrmSession, act: Activity,
                               last_before: datetime | None) -> None:
    """改岗位时间、删岗位之后，报名截止不能晚于最后一个岗位的开始时间。

    last_before 是改之前最后一个岗位的开始时间：只拦这次把它提前、提前到
    报名截止之前的改动。原本就越界的老数据改名额、备注这类不受影响。
    在调用方提交之前调；拦下时整个请求回滚。先 flush 再让活动重读场次：
    刚删掉的场次还留在内存里的 act.shifts 上。"""
    if act.is_record() or act.status not in _REG_END_GUARDED:
        return
    db.flush()
    db.expire(act, ["shifts"])
    if act.reg_end is not None and act.reg_end <= now():
        return
    last = act.last_shift_start()
    if last_before is not None and last is not None and last >= last_before:
        return
    if reg_end_after_last_shift(act):
        raise HTTPException(
            400, "报名截止时间晚于最后一个岗位的开始时间，请先调整报名截止时间")


def ensure_reg_end_in_range(act: Activity) -> None:
    """报名截止不能晚于最后一个场次的开始时间。

    晚于它的那一段是死窗口：每个场次在自己开场时就停止收人，最后一场都开始了，
    活动却还挂着「报名中」，学生点进去每一场都是灰的。
    """
    if reg_end_after_last_shift(act):
        last = act.last_shift_start()
        raise HTTPException(
            400, f"报名截止时间（{act.reg_end:%Y-%m-%d %H:%M}）晚于最后一个场次的"
                 f"开始时间（{last:%Y-%m-%d %H:%M}），请将报名截止时间提前，"
                 f"或将场次时间后移")


def ensure_reg_times(act: Activity, future: bool = True) -> None:
    """报名截止要晚于报名开始；future 时还要晚于此刻。

    截止已过的活动一发布就是「已截止」，没人报得上；截止早于开始则一刻
    都不开放。改报名时间时只有截止时间动了才查「晚于此刻」：活动报名
    截止之后再改别的（比如只改开始时间），不该被已经过去的截止时间拦住。
    """
    if act.is_record() or act.reg_end is None:
        return
    if act.reg_start is not None and act.reg_end <= act.reg_start:
        raise HTTPException(
            400, f"报名截止时间（{act.reg_end:%Y-%m-%d %H:%M}）须晚于报名开始时间"
                 f"（{act.reg_start:%Y-%m-%d %H:%M}）")
    if future and act.reg_end <= now():
        raise HTTPException(
            400, f"报名截止时间（{act.reg_end:%Y-%m-%d %H:%M}）已过，"
                 f"请重新选择报名截止时间")


def _transition(activity_id: str, target: str, action: str, summary: str,
                allowed_from: tuple[str, ...], db: OrmSession, user: User,
                bg: BackgroundTasks):
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    if act.status not in allowed_from:
        raise HTTPException(409,
                            f"当前状态为「{act.label_status()}」，不允许该操作")
    act.status = target
    audit_log(db, actor=user, action=action, target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=summary)
    db.commit()
    if action == "finish":
        bg.add_task(_notify_finished_bg, act.id)
    return {"ok": True}


@router.post("/activities/{activity_id}/close")
def close(activity_id: str, bg: BackgroundTasks,
          db: OrmSession = Depends(db_session),
          user: User = Depends(require_manager)):
    out = _transition(activity_id, "closed", "close", "暂停招募",
                      ("published",), db, user, bg)
    # 手动截止和系统自动截止是同一件事，排岗提醒不能只挂在定时任务上
    from ..scheduled import notify_managers_to_assign
    notify_managers_to_assign(db, _act(db, activity_id))
    db.commit()
    return out


@router.post("/activities/{activity_id}/unpublish")
def unpublish(activity_id: str,
              db: OrmSession = Depends(db_session),
              user: User = Depends(require_manager)):
    """撤回发布：报名中 / 已截止、且没有人占着名额或在流程里时，退回「待发布」。

    从广场下架，急招置顶取消，发布方式改成手动，岗位和设置不动，之后在本页
    「立即发布」重新上架。上新提醒的记录留着：重新发布不再给订阅的人发一遍。

    有人报名就不让撤：他手里的名额会悄悄消失。人数在锁里数——拿着本活动
    全部场次锁（报名在锁里会看活动是不是还在报名中）和活动行锁（筛选申请
    拿共享锁），数完到提交之间不会有新报名、新申请落进来。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    shift_ids = [g.id for g in act.shifts]
    db.commit()          # 还连接再排锁，理由同 enroll
    with shift_lock(db, *shift_ids):
        act = _locked_act(db, activity_id)
        if act.is_record() or act.status not in ("published", "closed"):
            raise HTTPException(409,
                                f"当前状态为「{act.label_status()}」，不允许该操作")
        n = logic.occupying_count(db, act.id)
        if n:
            raise HTTPException(409, f"已有 {n} 人报名或候补，不能撤回发布")
        act.status = "approved"
        act.pinned_at = None
        act.publish_mode, act.publish_at = "manual", None
        audit_log(db, actor=user, action="unpublish", target_type="activity",
                  target_id=act.id, target_label=act.title, activity_id=act.id,
                  summary="撤回发布，活动回到待发布")
        notify_managers(db, act.id, f"活动已撤回发布｜{act.title}",
                        f"「{act.title}」已由 {user.name} 撤回发布，目前为待发布状态，"
                        f"可在活动管理页重新发布。", skip_user_id=user.id)
        db.commit()
    return {"ok": True}


class PinBody(BaseModel):
    pinned: bool


@router.post("/activities/{activity_id}/pin")
def pin(activity_id: str, body: PinBody,
        db: OrmSession = Depends(db_session),
        user: User = Depends(require_council)):
    """置顶（急招）/ 取消置顶。只有会长团和管理员能点：急招是全校层面的
    调度，不是某个活动自己说了算。只对报名中的活动有意义，截止时自动取消
    （见 models._drop_pin_off_published）。

    同时最多 rules.URGENT_LIMIT 个；已经置顶的再点一次不算新占名额，
    置顶时间也不动（广场上急招之间按置顶先后排）。
    """
    act = _act(db, activity_id)
    if body.pinned == (act.pinned_at is not None):
        return {"ok": True, "pinned": body.pinned}
    if body.pinned:
        # 拿到名额锁之后重读：锁里看到的才是别人提交之后的状态与名额
        urgent_lock(db)
        db.refresh(act)
        if act.status != "published":
            raise HTTPException(409, "只有报名中的活动才能置顶为急招")
        if act.pinned_at is None:
            taken = [t for (t,) in (db.query(Activity.title)
                                    .filter(Activity.status == "published",
                                            Activity.pinned_at.isnot(None))
                                    .order_by(Activity.pinned_at))]
            if len(taken) >= rules.URGENT_LIMIT:
                raise HTTPException(
                    409, f"急招最多同时 {rules.URGENT_LIMIT} 个，请先取消其中一个："
                         + "、".join(f"「{t}」" for t in taken))
            act.pinned_at = now()
    else:
        act.pinned_at = None
    audit_log(db, actor=user, action="update", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary="置顶为急招" if body.pinned else "取消急招置顶")
    db.commit()
    return {"ok": True, "pinned": act.pinned_at is not None}


class ReopenBody(BaseModel):
    reg_end: str          # 新的报名截止时间，必须晚于此刻


@router.post("/activities/{activity_id}/reopen")
def reopen(activity_id: str, body: ReopenBody,
           db: OrmSession = Depends(db_session),
           user: User = Depends(require_manager)):
    """已截止 → 重新开放报名。

    必须重设截止时间：定时任务是按 reg_end 判断的，只把状态改回「报名中」
    而不动 reg_end，下一分钟就会被再截止一次，等于白点。
    最后一个场次也开场之后不给恢复——那时每一场都已经各自关闸，恢复出来
    一个人也报不进来。前面几场开过了不要紧，后面还没开的照样可以补人。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    if act.status != "closed":
        raise HTTPException(409, f"当前状态为「{act.label_status()}」，不能恢复招募")
    last = act.last_shift_start()
    t = now()
    if last and t >= last:
        raise HTTPException(409, "所有场次都已开始，无法恢复招募")
    new_end = _parse_dt(body.reg_end)
    if new_end is None:
        raise HTTPException(400, "请选择新的报名截止时间")
    if new_end <= t:
        raise HTTPException(400, "新的报名截止时间必须晚于当前时间")
    if last and new_end > last:
        raise HTTPException(400, f"报名截止时间不能晚于最后一个场次的开始时间"
                                 f"（{last:%Y-%m-%d %H:%M}）")
    old_end = act.reg_end
    act.status = "published"
    act.reg_end = new_end
    audit_log(db, actor=user, action="publish", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=f"恢复招募，报名截止 "
                      f"{old_end:%Y-%m-%d %H:%M} → {new_end:%Y-%m-%d %H:%M}"
                      if old_end else f"恢复招募，报名截止 {new_end:%Y-%m-%d %H:%M}",
              visible=True)
    db.commit()
    # 恢复报名前先把空着的名额按候补顺序补齐，别让新来的人抢在排队的人前面
    promoted, busy = _fill_vacancies(db, act)
    return {"ok": True, "reg_end": iso(act.reg_end), "promoted": promoted,
            "busy": busy}


@router.post("/activities/{activity_id}/finish")
def finish(activity_id: str, bg: BackgroundTasks,
           db: OrmSession = Depends(db_session),
           user: User = Depends(require_manager)):
    # 只能从「已截止」结束：报名还开着就宣布结束，等于让正在报名的人
    # 报进一个已经收摊的活动。先截止，再结束。
    return _transition(activity_id, "finished", "finish", "结束活动",
                       ("closed",), db, user, bg)


@router.delete("/activities/{activity_id}")
def delete_activity(activity_id: str, db: OrmSession = Depends(db_session),
                    user: User = Depends(require_manager)):
    """仅草稿可删——发布过的活动承载着报名记录与留痕，不允许物理删除。

    场次与岗位有 ORM 级联，其余指向本活动的表要自己清：共管名单、审批流水、
    报名问卷、服装台账、签到任务、报名开始提醒的订阅。少清一张表，删除就撞外键报 500——草稿活动
    身上至少永远挂着一条创建者的共管记录。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    if act.status != "draft":
        raise HTTPException(409, "仅「筹备中」的活动可以删除；"
                                 "已发布的活动请使用「结束活动」归档")
    label = act.title
    for model in (ActivityManager, ActivitySubscription, ApprovalEvent,
                  AttireRecord, AttireTask, CheckinTask, Enrollment,
                  FormQuestion, LibraryFolder, ShiftConflict, VbConfirm):
        (db.query(model).filter(model.activity_id == activity_id)
         .delete(synchronize_session=False))
    # 挂在活动上的文件记录（活动资料、立项书、通知附件）没有外键拦着，不清就
    # 一直占着文件；记录删掉，文件交给保留期（见 filestore）
    filestore.drop_attachments(
        db, db.query(Attachment).filter(Attachment.activity_id == activity_id).all())
    db.flush()
    db.delete(act)
    audit_log(db, actor=user, action="delete", target_type="activity",
              target_id=activity_id, target_label=label, activity_id=None,
              summary=f"删除活动草稿「{label}」")
    db.commit()
    return {"ok": True}


# ======================= 场次 =======================

SHIFT_MODES = ("pick", "assign")


SHIFT_KINDS = ("service", "training", "rehearsal")
HOURS_MODES = ("checkin", "fixed", "none")


class ShiftBody(BaseModel):
    name: str = Field(max_length=128)
    periods: list[PeriodBody] = []
    mode: str = "pick"          # pick 报名即选岗位 / assign 截止后统一分配
    # 只有 assign 模式用得上：报名时还没有岗位可选，名额只能记在场次上
    capacity: int = Field(default=0, ge=0)
    note: str = ""
    location: str = Field(default="", max_length=128)
    waitlist_quota: int = Field(default=3, ge=0)   # 候补队列人数上限
    hours_mode: str = "checkin"
    # —— 培训/彩排：挂在整个活动上，applies_to_positions 圈要来的岗位（空 = 全体）——
    kind: str = "service"
    applies_to_positions: list[str] = []
    # 场次级硬性条件：{"校区": [...], "学段": [...]}，空 = 不限
    requirement_tags: dict = {}
    # 开场前多少小时自动锁定名单，0 = 不自动锁定
    # 不传按平台设置里的默认值（见 _clean_lock_hours）
    lock_hours: int | None = None
    # 时间灵活/待定的场次：每张签到码各签一次到、一次退，可以签好几轮
    flexible_time: bool = False
    # 培训/彩排的可选劳务（活动按岗位分别选择报酬方式时生效）
    pay_optional: bool = False
    pay_note: str = Field(default="", max_length=256)


def _clean_lock_hours(v) -> int:
    if v is None:
        return rules.LOCK_HOURS_DEFAULT
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise HTTPException(400, "自动确认时间必须是整数小时") from None
    if not 0 <= n <= rules.LOCK_HOURS_MAX:
        raise HTTPException(400, f"自动确认时间要在 0～{rules.LOCK_HOURS_MAX} 小时之间"
                                 f"（0 = 不自动确认）")
    return n


def _clean_periods(items, *, label: str = "服务时段") -> list[dict]:
    """校验并摊平客户端传来的时段。

    每段都要有起止、结束晚于开始。同一组里的时段不能互相压着——
    那样同一段时间会被签到、时长算两遍。
    """
    if not items:
        raise HTTPException(400, f"请至少填写一个{label}")
    rows = []
    for item in items:
        if isinstance(item, dict):
            raw_start = str(item.get("start_time") or "").strip()
            raw_end = str(item.get("end_time") or "").strip()
        else:
            raw_start = (getattr(item, "start_time", "") or "").strip()
            raw_end = (getattr(item, "end_time", "") or "").strip()
        if not raw_start:
            raise HTTPException(400, f"{label}要填开始时间")
        if not raw_end:
            raise HTTPException(400, f"请填写{label}的结束时间")
        start, end = _parse_dt(raw_start), _parse_dt(raw_end)
        if start is None or end is None:
            raise HTTPException(400, f"{label}的时间格式不正确")
        if end <= start:
            raise HTTPException(400, f"{label}的结束时间必须晚于开始时间")
        rows.append({"start_time": start, "end_time": end})
    rows.sort(key=lambda r: r["start_time"])
    for a, b in zip(rows, rows[1:]):
        if b["start_time"] < a["end_time"]:
            raise HTTPException(400, "同一组里的时段不能重叠")
    return rows


def _set_periods(db: OrmSession, g: Shift, rows: list[dict]) -> None:
    """把这一场的时段设成 rows。

    段数不变时就地改时间，段的 id 不动：签到记录和时长明细都按段的 id 认
    是哪一段，换了 id 它们就成了找不到时段的孤儿。已经生成过签到码的场次
    不允许增减段数，要重组就先停用签到码、删了重建。
    """
    existing = g.sorted_periods()
    if len(existing) == len(rows):
        for i, (p, row) in enumerate(zip(existing, rows)):
            p.start_time, p.end_time, p.sort = (
                row["start_time"], row["end_time"], i)
    else:
        if g.id and db.query(CheckinTask).filter(
                CheckinTask.shift_id == g.id).first():
            raise HTTPException(
                409, "这一场已经生成过签到码，不能再增减时段；"
                     "可以改已有时段的时间，或先停用签到码")
        g.periods.clear()
        for i, row in enumerate(rows):
            g.periods.append(ShiftPeriod(id=uid("sp"), shift_id=g.id,
                                         sort=i, **row))
    db.flush()


def _validate_flexible_hours(g: Shift) -> None:
    """时间灵活的场次一人能签好几轮到，「按场次时长固定计」会把每一轮都算成
    整场，所以只能按签到签退计或不计时长。"""
    if g.flexible_time and g.hours_mode == "fixed":
        raise HTTPException(400, "时间灵活的场次时长只能按签到签退计或不计时长，"
                                 "不能按场次时长固定计")


def _clean_applies(act: Activity, ids: list[str]) -> list[str]:
    """培训/彩排要叫的岗位：本活动服务场次里的岗位，可以跨场次。"""
    known = {p.id for g in act.main_shifts() for p in g.positions}
    if [i for i in ids if i not in known]:
        raise HTTPException(400, "所选岗位不属于本活动")
    return list(dict.fromkeys(ids))


def _apply_attachment(db: OrmSession, g: Shift, body: ShiftBody,
                      act: Activity) -> None:
    """场次类型；培训/彩排再落下它要叫的岗位。

    培训/彩排挂在整个活动上，不设名额与候补：来不来由服务场次的报名决定。
    """
    if body.hours_mode not in HOURS_MODES:
        raise HTTPException(400, "时长认定方式不合法")
    if body.kind not in SHIFT_KINDS:
        raise HTTPException(400, "场次类型不合法")
    g.hours_mode = body.hours_mode
    g.kind = body.kind
    if body.kind == "service":
        g.requirement_tags = _clean_requirement_tags(body.requirement_tags, "场次")
        g.applies_to_positions = []
        return
    g.requirement_tags = {}
    g.applies_to_positions = _clean_applies(act, body.applies_to_positions)
    g.mode = "pick"          # 培训/彩排不选岗位，模式对它没有意义
    g.pay_optional = bool(body.pay_optional)
    g.pay_note = body.pay_note.strip() if body.pay_optional else ""
    _check_training_pay(g)


def _check_training_pay(g: Shift) -> None:
    if g.pay_optional and not (g.pay_note or "").strip():
        raise HTTPException(400, "请填写劳务备注")


def _resync_training(db: OrmSession, act: Activity, s: Shift) -> None:
    """培训/彩排新建或改了要叫的岗位：已经报上名的人按新的范围连带报上或退出，
    否则他们看不到这一场、也签不了到。"""
    db.flush()
    for enr in (db.query(Enrollment)
                .join(Shift, Enrollment.shift_id == Shift.id)
                .filter(Enrollment.activity_id == act.id,
                        Enrollment.status == "enrolled",
                        Shift.kind == "service").all()):
        logic.sync_attached(db, enr, [s], bind_ended=True)


def _training_people(db: OrmSession, g: Shift) -> set[str]:
    """这一场培训/彩排现在要叫的人。"""
    return {r[0] for r in db.query(Enrollment.user_id)
            .filter(Enrollment.shift_id == g.id,
                    Enrollment.status == "enrolled").all()}


def _prune_trainings(db: OrmSession, act: Activity, gone: set[str],
                     successors: list[str] | None = None) -> None:
    """岗位要删了：把它们从培训/彩排的范围里拿掉。拿掉之后范围空了的
    （只叫这几个岗位的培训）不能悄悄变成「全体」，先拦下让人自己处理。

    successors：同 _prune_questions——「待分配」退场时，圈着它的培训改圈这一批
    的真实岗位，叫的还是这一批的人。"""
    for s in act.trainings():
        scope = s.applies_to_positions or []
        left = [i for i in scope if i not in gone]
        if len(left) != len(scope):
            left += [i for i in successors or [] if i not in left]
        if s.applies_to_positions and not left:
            raise HTTPException(
                409, f"{s.kind_label()}「{s.name}」只叫要删的这些岗位，"
                     f"请先删掉它或改一下要参加的岗位")
        # 按内容比：「待分配」退场、这一批只有一个岗位时是删 1 补 1，个数不变，
        # 只比个数会把改写丢掉，培训还圈着已删的「待分配」，谁也叫不到
        if left != list(scope):
            s.applies_to_positions = left


def _sync_placeholder(db: OrmSession, g: Shift, capacity: int,
                      waitlist_quota: int) -> None:
    """「截止后统一分配」的场次自动带一个占位岗位，名额记在它头上。

    这样名额只有一个来源（岗位），报名、候补、签到、服装全都不必再为
    「没有岗位的报名」单开一套账。学生看到的是一个写明「暂不选岗位」的
    选项，不是一个真岗位。
    """
    if g.is_attached() or not g.needs_assign():
        return
    if capacity <= 0:
        raise HTTPException(400, "「截止后统一分配」的场次必须填写人数上限")
    holder = g.placeholder()
    if holder is None:
        holder = Position(id=uid("p"), shift_id=g.id, name=Position.PLACEHOLDER_NAME,
                          is_placeholder=True, sort=-1,
                          service_task="报名截止后由负责人统一分配岗位",
                          training_note="岗位确定后另行通知")
        db.add(holder)
        g.positions.append(holder)
    # 名额按整场数（见 enroll_logic.has_room）：已经分到真实岗位的人也算
    enrolled = logic.shift_enrolled_count(db, g.id) if g.id else 0
    if capacity < enrolled:
        raise HTTPException(400, f"人数上限不能小于已报名的 {enrolled} 人")
    holder.quota = capacity
    holder.waitlist_quota = waitlist_quota


def _prune_questions(db: OrmSession, act_id: str, s: Position,
                     successors: list[str] | None = None) -> None:
    """岗位要删了：把它从报名问卷题目的「适用岗位」里拿掉。

    发布后问卷不能改，不能指望管理者先去改题，所以这里直接修剪。题目还圈着
    别的岗位时只拿掉这一个；它是唯一的一个时原样留着：空范围的意思是「人人
    都答」，清空等于替管理者把范围放大到全体。留下的 id 和谁都对不上，这道题
    对谁都不显示（见 screening.visible_questions），和删掉整个场次时
    圈着那一场岗位的题一样。

    successors：「待分配」占位岗位退场时，这一场的报名改由这些真实岗位接着收，
    圈着「待分配」的题换成圈这些岗位——问的还是报这一场的人。
    """
    for q in (db.query(FormQuestion)
              .filter(FormQuestion.activity_id == act_id).all()):
        scope = q.applies_to_positions or []
        if s.id not in scope:
            continue
        left = [i for i in scope if i != s.id]
        left += [i for i in successors or [] if i not in left]
        if left:
            q.applies_to_positions = left


def is_post_shift(g: Shift) -> bool:
    """这一场是不是「一个普通岗位自带的场次」：服务场次 + 报名即选岗位。

    这种场次恰好挂一个岗位，时段、地点、条件都当作那个岗位自己的，由
    `/posts` 那组接口连带维护。
    """
    return g.kind == "service" and g.mode == "pick"


def _refuse_post_shift(g: Shift) -> None:
    """普通岗位的场次不从场次接口动：时段和岗位要一起改，分两头改会把
    「场次名 = 岗位名、一场一岗」这条对不上。"""
    if is_post_shift(g):
        raise HTTPException(
            400, f"「{g.name}」是一个普通岗位（岗位自带时段），"
                 f"请用岗位接口 /api/staff/posts 修改或删除")


def _ensure_splittable(db: OrmSession, g: Shift) -> None:
    """几个岗位的批次开放选岗要拆成各自的普通岗位，拆之前先看拆得开不拆得开。

    按岗位开的签到码跟着岗位走；整批一张的签到码拆开后只管得到留在原场次的
    那个岗位，别的岗位的人就签不上了，所以先请管理者删掉它。已经有人签到、
    有时长明细的批次不拆：那些记录按场次和时段认人，拆开会对不上。
    """
    if db.query(CheckinRecord).filter(CheckinRecord.shift_id == g.id).count() \
            or db.query(HoursSegment).filter(HoursSegment.shift_id == g.id).count():
        raise HTTPException(409, f"「{g.name}」已经有人签到或记了时长，"
                                 f"不能再拆成各自的岗位开放选岗")
    if db.query(CheckinTask).filter(CheckinTask.shift_id == g.id,
                                    CheckinTask.position_id.is_(None)).count():
        raise HTTPException(409, f"「{g.name}」开过整批的签到码，拆成各自的岗位后"
                                 f"它只管得到其中一个；先在签到里删掉它再开放选岗")


def _split_batch(db: OrmSession, act: Activity, g: Shift,
                 rest: list[Position]) -> list[Shift]:
    """把 rest 里的岗位各自搬进一个新的普通岗位场次（一岗一场）。

    新场次的时段、计时、锁定、暂停、条件、备注都照这一批抄；岗位本身原样
    搬过去，id 不变，所以圈岗位的培训、问卷题、岗位附件不用动。分到这个
    岗位的报名记录和按岗位开的签到码改挂到新场次，签到码的时段换成新场次
    里对应的那一段。
    """
    old_periods = g.sorted_periods()
    made = []
    for p in rest:
        ng = Shift(id=uid("g"), activity_id=act.id, name=p.name, note=g.note,
                   sort=g.sort, location=g.location, mode="pick", kind="service",
                   hours_mode=g.hours_mode,
                   requirement_tags=dict(g.requirement_tags or {}),
                   enroll_paused=g.enroll_paused, lock_hours=g.lock_hours,
                   list_locked=g.list_locked, auto_lock_spent=g.auto_lock_spent,
                   leader_alert_sent=g.leader_alert_sent,
                   flexible_time=g.flexible_time, digest_sent_on=g.digest_sent_on)
        db.add(ng)
        period_map = {}
        for sp in old_periods:
            nsp = ShiftPeriod(id=uid("sp"), shift_id=ng.id, start_time=sp.start_time,
                              end_time=sp.end_time, sort=sp.sort,
                              reminder_sent_at=sp.reminder_sent_at,
                              checkout_reminder_sent_at=sp.checkout_reminder_sent_at)
            ng.periods.append(nsp)
            period_map[sp.id] = nsp.id
        db.flush()
        p.shift = ng            # 换父场次，不是删：岗位 id 不变
        db.flush()
        (db.query(Enrollment).filter(Enrollment.position_id == p.id)
         .update({"shift_id": ng.id}, synchronize_session=False))
        for t in db.query(CheckinTask).filter(CheckinTask.position_id == p.id).all():
            t.shift_id = ng.id
            if t.period_id:
                t.period_id = period_map.get(t.period_id)
        made.append(ng)
    db.flush()
    # 对这一批设的岗位冲突落到拆出来的每个岗位上：原来报这一批就不能报 X，
    # 拆开以后报其中哪一个都不能报 X
    logic.inherit_conflicts(db, g.id, [x.id for x in made], None)
    return made


@router.post("/activities/{activity_id}/shifts")
def create_shift(activity_id: str, body: ShiftBody, bg: BackgroundTasks,
                 db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """新建「截止后统一分配」场次，或培训/彩排。

    普通岗位自带时段，不单独建场次：走 POST /activities/{id}/posts。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _ensure_editing(db, activity_id)
    if act.is_record():
        raise HTTPException(409, "补记录活动不设场次与岗位，时长在审批通过后导入名单")
    if body.kind == "service" and body.mode == "pick":
        raise HTTPException(
            400, "普通岗位自带时段，请用 POST /api/staff/activities/{id}/posts "
                 "新建岗位；场次接口只用来建「截止后统一分配」的场次和培训/彩排")
    periods = _clean_periods(body.periods)
    g = Shift(id=uid("g"), activity_id=act.id, name=body.name.strip(),
                      note=body.note.strip(), sort=len(act.shifts),
                      location=body.location.strip(),
                      lock_hours=_clean_lock_hours(body.lock_hours),
                      flexible_time=bool(body.flexible_time) and body.kind == "service")
    if body.mode not in SHIFT_MODES:
        raise HTTPException(400, "场次模式必须是 pick 或 assign")
    g.mode = body.mode
    _apply_attachment(db, g, body, act)
    _validate_flexible_hours(g)
    db.add(g)
    _set_periods(db, g, periods)
    # 占位岗位要等场次落库拿到 id 之后再建
    _sync_placeholder(db, g, body.capacity, body.waitlist_quota)
    db.flush()
    if g.is_attached():
        summary = (f"新增{g.kind_label()}「{g.name}」"
                   f"（{g.span_text()}，{g.location or '地点待定'}，"
                   f"{applies_text(act, g)}参加，{g.hours_label()}）")
    else:
        # 场次接口只建统一分配和培训/彩排；这条留痕志愿者在变更记录里看得到
        summary = (f"新建统一分配「{g.name}」（{g.span_text()}，"
                   f"上限 {body.capacity} 人）")
    audit_log(db, actor=user, action="create", target_type="group",
              target_id=g.id, target_label=f"{act.title}·{g.name}",
              activity_id=act.id, summary=summary, visible=True)
    if g.is_attached():
        _resync_training(db, act, g)
    db.commit()
    return {"id": g.id}


# 名额与候补不在这张表里：它们记在占位岗位上，由 _sync_placeholder 处理
# 岗位模式不在这张表里：建好之后不从这里切。「截止后统一分配」排完班改成
# 「报名即选岗位」走 POST /shifts/{id}/open-pick（它要求「待分配」里没人，
# 几个岗位时拆成各自一场，场次名对齐到岗位名）
SHIFT_FIELDS = {"name": "名称",
                "note": "备注",
                "location": "地点", "hours_mode": "时长认定",
                "requirement_tags": "条件要求", "lock_hours": "开场前自动确认名单（小时）",
                "flexible_time": "时间灵活（可多次签到）"}
# 培训/彩排才有：服务场次的劳务开在岗位上
TRAINING_PAY_FIELDS = {"pay_optional": "可选劳务", "pay_note": "劳务备注"}
# 库里 name/location 是 String(n)、note 是 String(512)：修改是 PATCH 任意字段，
# 超了直接写库会撞列宽 500
_SHIFT_MAX = {"name": 128, "location": 128, "note": 512}


def _shift_value_text(v):
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, bool):
        return "是" if v else "否"
    return v


def _apply_shift_body(db: OrmSession, g: Shift, body: dict,
                      fields: dict[str, str]) -> list[dict]:
    """把 body 里给到的场次级字段落到 g 上，返回变更明细。

    fields 是这条路径允许改的字段（场次接口给全套；岗位接口只给时段、计时、
    自动锁定这几项——岗位的名称、地点、条件由岗位那一层说了算）。
    """
    before_raw = {k: getattr(g, k) for k in fields}
    before_periods = g.span_text()
    new_periods = (_clean_periods([PeriodBody(**x) for x in body["periods"]])
                   if "periods" in body else None)
    finished = is_finished(g.activity)
    if finished:
        # 活动结束后改时段是为了让时长按实际的时间算：改到现在以后，就成了
        # 一段已经结束的活动里还没开始的岗位
        if new_periods and max(p["end_time"] for p in new_periods) > now():
            raise HTTPException(400, "活动已结束，岗位时段不得晚于当前时间")
        # 结束后确认名单早就没有意义，改了 N 也不该触发锁定
        if ("lock_hours" in body
                and _clean_lock_hours(body["lock_hours"]) != g.lock_hours):
            raise HTTPException(
                400, f"{AFTER_FINISH_ONLY}，无法修改开场前自动确认名单")
    # 锁定时刻跟着 N 和开场时间走，两者真变了才重算：先按改之前的时刻把锁定
    # 状态落实下来，已经锁上的不会因为锁定点往后挪而自己解开；新锁定点已过的
    # 立即锁定（见 logic.set_lock_hours）。只改了名字之类的不碰，不然手动解锁过的
    # 场次一保存又被锁回去
    new_hours = (_clean_lock_hours(body["lock_hours"]) if "lock_hours" in body
                 else g.lock_hours)
    new_start = new_periods[0]["start_time"] if new_periods else g.start_time
    if not finished and (new_hours != g.lock_hours or new_start != g.start_time):
        logic.set_lock_hours(g, new_hours)
    if new_periods is not None:
        _set_periods(db, g, new_periods)
    for key in fields:
        if key not in body or key == "lock_hours":
            continue
        v = body[key]
        if key == "hours_mode":
            if v not in HOURS_MODES:
                raise HTTPException(400, "时长认定方式不合法")
            g.hours_mode = v
        elif key == "requirement_tags":
            g.requirement_tags = _clean_requirement_tags(v, "场次")
        elif key == "flexible_time":
            g.flexible_time = bool(v) and not g.is_attached()
        elif key == "pay_optional":
            g.pay_optional = bool(v)
        elif key == "pay_note":
            v = str(v or "").strip()
            if len(v) > 256:
                raise HTTPException(400, "劳务备注不能超过 256 个字")
            g.pay_note = v
        else:
            if key == "name" and not str(v or "").strip():
                raise HTTPException(400, "场次名不能为空")
            limit = _SHIFT_MAX.get(key)
            if limit and len(str(v or "")) > limit:
                raise HTTPException(400, f"「{fields[key]}」不能超过 {limit} 个字")
            setattr(g, key, str(v or "") if key == "location" else v)
    _validate_flexible_hours(g)
    if "pay_optional" in fields:
        if not g.pay_optional:
            g.pay_note = ""
        _check_training_pay(g)
    fmt = _shift_value_text
    return diff_changes(
        {"periods": before_periods,
         **{k: fmt(v) for k, v in before_raw.items()}},
        {"periods": g.span_text(),
         **{k: fmt(getattr(g, k)) for k in fields}},
        {**fields, "periods": "时间"})


def _ensure_after_finish_shift_body(db: OrmSession, act: Activity, g: Shift,
                                    body: dict) -> None:
    """活动结束后改一批统一分配或培训彩排：人数、候补、培训范围这几项不走
    变更明细（见 update_shift），在动手之前单独看有没有真改。"""
    holder = g.placeholder()
    bad = []
    if "capacity" in body and holder and _as_int(body["capacity"], "人数上限") != holder.quota:
        bad.append("人数上限")
    if ("waitlist_quota" in body and holder
            and _as_int(body["waitlist_quota"], "候补名额") != holder.waitlist_quota):
        bad.append("候补名额")
    if ("applies_to_positions" in body and g.is_attached()
            and set(body["applies_to_positions"] or [])
            != set(g.applies_to_positions or [])):
        bad.append("参加范围")
    if bad:
        raise HTTPException(400, f"{AFTER_FINISH_ONLY}，无法修改{'、'.join(bad)}")


@router.patch("/shifts/{shift_id}")
def update_shift(shift_id: str, body: dict, bg: BackgroundTasks,
                 db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """修改「截止后统一分配」场次或培训/彩排。普通岗位走 PATCH /posts/{id}。"""
    g = _shift(db, shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _ensure_editing(db, g.activity_id, after_finish=True)
    _refuse_post_shift(g)
    if is_finished(act):
        _ensure_after_finish_shift_body(db, act, g, body)
    if str(body.get("mode", g.mode)) != g.mode:
        raise HTTPException(
            400, "场次的岗位模式建好之后不改：排完班要让新来的人自己选岗，"
                 "请用「开放选岗」（POST /api/staff/shifts/{id}/open-pick）；"
                 "要按岗位各自招人，请用 POST /api/staff/activities/{id}/posts")
    last_before = act.last_shift_start()
    changes = _apply_shift_body(
        db, g, body,
        {**SHIFT_FIELDS, **TRAINING_PAY_FIELDS} if g.is_attached() else SHIFT_FIELDS)
    _ensure_after_finish_changes(act, changes)
    moved: list[dict] = []
    if "applies_to_positions" in body and g.is_attached():
        was = _training_people(db, g)
        g.applies_to_positions = _clean_applies(act, body["applies_to_positions"])
        _resync_training(db, act, g)
        db.flush()
        now_in = _training_people(db, g)
        # 圈进来、移出去的人记在留痕上，发布时各收一句（见 notify._training_lines）；
        # 下划线字段不进变更明细
        for field, ids in ((JOINED_FIELD, now_in - was), (LEFT_FIELD, was - now_in)):
            if ids:
                moved.append({"field": field, "label": field, "old": "",
                              "new": ",".join(sorted(ids))})
    # 名额与候补落到占位岗位上；没传就沿用它当前的值。非整数直接 int() 会抛
    # ValueError，管理者看到的是 500，所以先过一道校验
    holder = g.placeholder()
    capacity = (_as_int(body["capacity"], "人数上限") if "capacity" in body
                else (holder.quota if holder else 0))
    waitlist_quota = (_as_int(body["waitlist_quota"], "候补名额")
                      if "waitlist_quota" in body
                      else (holder.waitlist_quota if holder else 3))
    if capacity < 0 or waitlist_quota < 0:
        raise HTTPException(400, "人数上限与候补名额不能是负数")
    _sync_placeholder(db, g, capacity, waitlist_quota)
    ensure_reg_end_fits_shifts(db, act, last_before)
    audit_log(db, actor=user, action="update", target_type="group",
              target_id=g.id, target_label=f"{act.title}·{g.name}",
              activity_id=act.id,
              summary=f"修改{_shift_word(g)}「{g.name}」："
                      f"{'、'.join(c['label'] for c in changes) or '无实质变化'}",
              changes=changes + moved,
              visible=True)
    extra = _after_finish_saved(db, act, changes, _pay_flip(g, changes))
    db.commit()
    return {"ok": True, "changes": changes, **extra}


def _drop_shift(db: OrmSession, act: Activity, g: Shift,
                force: int) -> tuple[int, list[str]]:
    """删掉一个场次连同它的岗位、时段与报名记录。

    返回（有效报名条数, 受影响的人）。不留痕、不提交，由调用方按「删的是场次
    还是岗位」各写各的那句话。
    """
    word = _shift_word(g)   # 普通岗位自带场次，对管理者来说删的是「岗位」
    # 签到记录挂在场次上（checkin_records / checkin_geos 都随签到任务走），
    # 场次没了它们没处安放：生成过签到码的场次一律不删，签到历史不能跟着没
    if db.query(CheckinTask).filter(CheckinTask.shift_id == g.id).first():
        raise HTTPException(
            409, f"该{word}已经生成过签到码，签到记录挂在{word}上，不能删除。"
                 f"如确定这一场不作数，请在签到面板停用签到码，{word}保留即可")
    # 这一场的培训/彩排先查出来再修剪范围：修剪完它们就不再圈这一场的岗位，
    # attached_shifts 查不回来，下面重算时只因这一场才去的那些就退不掉了
    attached = [] if g.is_attached() else logic.attached_shifts(db, g.id)
    if not g.is_attached():
        _prune_trainings(db, act, {p.id for p in g.positions})
    n_active = db.query(Enrollment).filter(
        Enrollment.shift_id == g.id,
        Enrollment.status.in_(logic.ACTIVE)).count()
    if n_active and not force:
        raise HTTPException(409, f"该{word}已有 {n_active} 人有效报名，"
                                 f"删除需强制执行（force=1），全部记录将被取消")
    db.flush()
    # 报名记录挂在场次和它的岗位上，场次删掉它们也留不住（外键），连同已经
    # 退选的一起删。还有效的那些人记进留痕：保存并发布时按人汇总的变更通知
    # 从库里已经查不到他们，只能靠这份名单告诉他们这一场没了。
    # 他们的培训/彩排按剩下的正式报名重新算：只因为这一场才去的培训一起退掉
    rows = db.query(Enrollment).filter(Enrollment.shift_id == g.id).all()
    affected = [e.user_id for e in rows if e.status in logic.ACTIVE]
    for e in rows:
        was_on = e.status == "enrolled"
        e.status = "cancelled"
        if was_on and not g.is_attached():
            logic.sync_attached(db, e, attached)
        db.delete(e)
    db.flush()
    db.delete(g)
    return n_active, affected


@router.delete("/shifts/{shift_id}")
def delete_shift(shift_id: str, force: int = 0, bg: BackgroundTasks = None,
                 db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """删除「截止后统一分配」场次或培训/彩排。普通岗位走 DELETE /posts/{id}。"""
    g = _shift(db, shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _ensure_editing(db, g.activity_id)
    _refuse_post_shift(g)
    label = f"{act.title}·{g.name}"
    name, word = g.name, _shift_word(g)
    last_before = act.last_shift_start()
    n_active, affected = _drop_shift(db, act, g, force)
    ensure_reg_end_fits_shifts(db, act, last_before)
    if act.editing_since is None:
        library.prune_posts(db, act.id)
    audit_log(db, actor=user, action="delete", target_type="group",
              target_id=shift_id, target_label=label, activity_id=act.id,
              summary=f"删除{word}「{name}」" +
                      (f"（含 {n_active} 条报名记录）" if n_active else ""),
              visible=True, affected=affected)
    db.commit()
    return {"ok": True}


# ======================= 岗位 =======================

class PositionFields(BaseModel):
    """岗位自己的字段：名额、候补、条件、组长、服装、劳务，与三段给志愿者看的文字。

    时间不在这里：普通岗位的时段记在它自己那一场上（见 PostBody），
    「截止后统一分配」场次里的岗位用的是整场的时段。
    """
    # 带 max_length 的几项对着库里 String(n) 的长度：不拦下来就是插入时报错，
    # 管理者看到的是一个 500。service_task 这些是 Text，不限
    name: str = Field(max_length=128)
    location: str = Field(default="", max_length=128)
    quota: int = Field(gt=0)
    waitlist_quota: int = Field(default=3, ge=0)
    group_name: str = Field(default="", max_length=64)
    requirement_tags: dict = {}
    service_task: str = ""
    position_requirement: str = ""       # 选填
    training_note: str = ""
    needs_leader: bool = False
    # 需要组长时必填：组长要带队做什么
    leader_task: str = Field(default="", max_length=256)
    # 下面两项勾了「需要组长」时生效，且整组共用一份（见 _sync_group_leader_setup）：
    # 本组要几位组长，以及要不要按报名意愿自动设上
    leader_count: int = Field(default=logic.LEADER_COUNT_MIN,
                              ge=logic.LEADER_COUNT_MIN,
                              le=logic.LEADER_COUNT_MAX)
    leader_auto: bool = False
    attire: str = "none"                 # none / issued / own
    # 统一发放或自备时必填
    attire_note: str = Field(default="", max_length=256)
    pay_optional: bool = False           # 可选劳务
    # 可选劳务时必填：标准与发放方式
    pay_note: str = Field(default="", max_length=256)


class PositionBody(PositionFields):
    """「截止后统一分配」场次里的一个岗位。"""
    copy_from: str = ""                  # 复制自哪个岗位：学习材料跟着带过来


POSITION_FIELDS = {"name": "岗位名", "location": "地点", "quota": "名额",
                   "group_name": "岗位组",
                   "waitlist_quota": "候补名额", "needs_leader": "需要组长",
                   "leader_task": "组长任务", "leader_count": "组长人数",
                   "leader_auto": "按意愿自动设组长",
                   "attire": "志愿服装", "attire_note": "服装备注",
                   "pay_optional": "可选劳务", "pay_note": "劳务备注",
                   "requirement_tags": "条件要求",
                   "service_task": "服务任务", "position_requirement": "岗位要求",
                   "training_note": "培训内容"}


def _ensure_editing(db: OrmSession, activity_id: str, *,
                    after_finish: bool = False) -> Activity:
    """改场次/岗位之前，活动必须处于编辑态。

    没发布的活动（草稿、待审批、待发布）随便改——还没公开，没人报名；
    已发布但离报名开始还远、名单上没人的也一样（见 stage.prereg_open）。
    再往后每一次改动都可能
    让学生看到半成品：名额改到一半、岗位删了又建。所以强制走
    「调整岗位 → 改 → 保存并发布」这条路，改动期间报名暂停，
    保存时把这批改动一次性通知到人。

    after_finish：这条路径在活动结束后、时长提交审核前也能用（改已有岗位），
    这时直接改，不进调整状态：没人报名了，用不着暂停报名、汇总通知。能改
    哪几项见 _ensure_after_finish_changes，改完的善后见 _after_finish_saved。
    """
    act = _act(db, activity_id)
    if after_finish and is_finished(act):
        ensure_after_finish_open(db, act)
        return act
    ensure_not_finished(act)
    if not structure_open(db, act) and act.editing_since is None:
        raise HTTPException(
            409, "请先点击右上角「调整岗位（暂停报名）」，再修改场次与岗位")
    return act


# 活动结束后还能改的：决定时长的几项（时段、时长认定、可选劳务）和文字说明。
# 名额、组长、条件、确认名单只跟报名有关，结束后改了没有意义，照旧不开放
AFTER_FINISH_POSITION_KEYS = {"name", "location", "leader_task", "attire",
                              "attire_note", "pay_optional", "pay_note",
                              "service_task", "position_requirement",
                              "training_note"}
AFTER_FINISH_SHIFT_KEYS = {"name", "note", "location", "hours_mode", "periods",
                           "pay_optional", "pay_note"}
AFTER_FINISH_ONLY = "活动已结束，岗位仅可修改时段、时长认定、可选劳务和说明文字"


def _ensure_after_finish_changes(act: Activity, changes: list[dict]) -> None:
    """活动结束后，这次改动里只能有 AFTER_FINISH_* 列出的那几项。

    在落库之后、提交之前查：表单整份发回来，没动的字段 diff 里不出现，
    只有真改了的才算。拦下时整个请求回滚。"""
    if not is_finished(act):
        return
    allowed = AFTER_FINISH_POSITION_KEYS | AFTER_FINISH_SHIFT_KEYS
    bad = [c["label"] for c in changes if c["field"] not in allowed]
    if bad:
        raise HTTPException(
            400, f"{AFTER_FINISH_ONLY}，无法修改{'、'.join(dict.fromkeys(bad))}")


# 库里这几列是 String(n)：超了要到插入那一刻才报错，管理者看到的是一个 500。
# 新建走 PositionBody 的 max_length，改岗位是 PATCH 任意字段，所以这里再拦一道
_POSITION_MAX = {"name": 128, "location": 128, "group_name": 64,
                 "leader_task": 256, "attire_note": 256, "pay_note": 256}


def _sync_group_leader_task(db: OrmSession, s: Position) -> int:
    """岗位组的组长任务整组一份（几位组长做的是同一件事）：把它对齐到全组。

    这个岗位没写就沿用组里已有的那份，写了就覆盖全组。否则同组各写一份，
    任命通知只念得到其中一个，另几份白写。不分组的岗位自成一组，不用管。
    返回跟着改了几个岗位。
    """
    if not (s.group_name or "").strip():
        return 0
    siblings = [p for p in logic.group_positions(db, s) if p.id != s.id]
    if not siblings:
        return 0
    task = (s.leader_task or "").strip()
    if not task:
        s.leader_task = logic.group_leader_task(siblings)
        return 0
    changed = [p for p in siblings if (p.leader_task or "") != task]
    for p in changed:
        p.leader_task = task
    return len(changed)


# 整组共用一份的组长设置：几位组长、要不要按意愿自动设
_GROUP_LEADER_SETUP = ("leader_count", "leader_auto")


def _sync_group_leader_setup(db: OrmSession, s: Position,
                             given: set[str]) -> None:
    """「本组要几位组长」和「按意愿自动设组长」是整组一份：对齐到全组。

    given 是这次保存点名给到的字段。给了就覆盖全组；没给就反过来沿用组里
    现有的那份——往一个已经要两位组长的组里加岗位时，新岗位带的是默认值
    （一位），覆盖过去会把这个组的设置悄悄抹平。不分组的岗位自成一组，不用管。
    """
    if not (s.group_name or "").strip():
        return
    siblings = [p for p in logic.group_positions(db, s) if p.id != s.id]
    if not siblings:
        return
    for key, read in (("leader_count", logic.group_leader_count),
                      ("leader_auto", logic.group_leader_auto)):
        if key in given:
            for p in siblings:
                setattr(p, key, getattr(s, key))
        else:
            setattr(s, key, read(siblings))


def _require_position_text(s: Position) -> None:
    """服务任务是志愿者到岗前唯一必看的一句话；地点留空用活动地点，
    培训内容可以之后再补。"""
    for key, limit in _POSITION_MAX.items():
        if len(getattr(s, key) or "") > limit:
            raise HTTPException(400, f"「{POSITION_FIELDS[key]}」最多 {limit} 个字")
    if not (s.service_task or "").strip():
        raise HTTPException(400, f"请填写岗位「{s.name}」的服务任务")
    if s.attire not in Position.ATTIRE_LABELS:
        raise HTTPException(400, "志愿服装只能是 无要求 / 统一发放 / 志愿者自备")
    if s.attire != "none" and not (s.attire_note or "").strip():
        raise HTTPException(400, f"请填写岗位「{s.name}」的服装备注"
                                 "（领取与归还方式，或自备的样式要求）")
    if s.pay_optional and not (s.pay_note or "").strip():
        raise HTTPException(400, f"请填写岗位「{s.name}」的劳务备注"
                                 "（标准与发放方式）")
    if s.needs_leader and not (s.leader_task or "").strip():
        raise HTTPException(400, f"请填写岗位「{s.name}」的组长任务"
                                 "（组长要带队做什么，任命时告诉他）")


def _validate_position(db: OrmSession, g: Shift, s: Position):
    """岗位自带名额，不受场次总数约束——场次只管时间。

    「截止后统一分配」场次里的真实岗位也一样：它们是分配用的坑位，名额之和
    可以多于招募人数（有的岗位排不满），也可以少（排不下的留在「待分配」）。
    """
    if s.quota <= 0:
        raise HTTPException(400, "岗位名额必须大于 0")
    if s.waitlist_quota < 0:
        raise HTTPException(400, "候补名额不能是负数")
    if not (logic.LEADER_COUNT_MIN <= s.leader_count <= logic.LEADER_COUNT_MAX):
        raise HTTPException(400, f"本组组长人数只能是 {logic.LEADER_COUNT_MIN}～"
                                 f"{logic.LEADER_COUNT_MAX} 位")
    # 同上：只跟已报名的真人比。空着没填的位子不该挡住与名额无关的修改
    enrolled = logic.position_enrolled_count(db, s.id) if s.id else 0
    if s.quota < enrolled:
        raise HTTPException(400, f"岗位名额不能小于已报名的 {enrolled} 人")
    # 同一批报名后统一分配里岗位名不能重复：导入排班按岗位名对应，重名就认不出是哪一个
    if g.needs_assign() and any(p.name == s.name and p.id != s.id for p in g.positions):
        raise HTTPException(400, f"这一批报名后统一分配里已有「{s.name}」这个岗位，"
                                 "同一批里岗位名不能重复")


def _build_position(db: OrmSession, g: Shift, body: PositionFields) -> Position:
    """按 body 建一个岗位并落库。"""
    if not body.name.strip():
        raise HTTPException(400, "请填写岗位名称")
    s = Position(id=uid("s"), shift_id=g.id, name=body.name.strip(),
                location=body.location.strip(), quota=body.quota,
                waitlist_quota=body.waitlist_quota,
                needs_leader=body.needs_leader,
                leader_task=body.leader_task.strip(),
                leader_count=body.leader_count, leader_auto=body.leader_auto,
                attire=body.attire, attire_note=body.attire_note.strip(),
                pay_optional=body.pay_optional, pay_note=body.pay_note.strip(),
                group_name=body.group_name.strip(),
                requirement_tags=_clean_requirement_tags(body.requirement_tags, "岗位"),
                service_task=body.service_task.strip(),
                position_requirement=body.position_requirement.strip(),
                training_note=body.training_note.strip(),
                sort=len(g.positions))
    _validate_position(db, g, s)
    # 加进已有的岗位组时，没写组长任务就沿用这个组已有的那份；组长人数与
    # 「按意愿自动设组长」只有这次点名给了才覆盖全组
    _sync_group_leader_task(db, s)
    _sync_group_leader_setup(db, s,
                             body.model_fields_set & set(_GROUP_LEADER_SETUP))
    _require_position_text(s)
    db.add(s)
    db.flush()   # 让 group 关系可用，供 time_text() 使用
    return s


def _inherit_trainings(act: Activity, source: Position, s: Position) -> None:
    """复制出来的是同一个岗位的另一个时段：叫原岗位的培训/彩排也叫它。"""
    for t in act.trainings():
        if source.id in (t.applies_to_positions or []):
            t.applies_to_positions = [*t.applies_to_positions, s.id]


@router.post("/shifts/{shift_id}/positions")
def create_position(shift_id: str, body: PositionBody,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """往「截止后统一分配」的场次里加一个分配用的岗位。

    普通岗位自带时段，各占一个场次：走 POST /activities/{id}/posts。
    """
    g = _shift(db, shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _ensure_editing(db, g.activity_id)
    if not g.needs_assign():
        raise HTTPException(
            400, f"「{g.name}」不是「截止后统一分配」的场次，一个场次只装一个岗位；"
                 f"请用 POST /api/staff/activities/{{id}}/posts 新建岗位")
    source = db.get(Position, body.copy_from) if body.copy_from else None
    if source is not None and source.shift.activity_id != g.activity_id:
        raise HTTPException(400, "只能复制本活动的岗位")
    s = _build_position(db, g, body)
    copied = (library.share_posts(db, act.id, source.id, s.id)
              if source else 0)
    if source is not None:
        _inherit_trainings(act, source, s)
    audit_log(db, actor=user, action="create", target_type="position",
              target_id=s.id, target_label=join_names(act.title, g.name, s.name),
              activity_id=act.id,
              summary=f"新建岗位「{s.name}」（{s.time_text()}，"
                      f"{s.location or act.location or '地点待定'}，"
                      f"{s.quota} 人）"
                      + (f"（复制自「{source.name}」"
                         + (f"，含 {copied} 份学习材料" if copied else "")
                         + "）"
                         if source else ""),
              visible=True)
    db.commit()
    # 一个人只站一个时段：同组岗位的时段不完全相同时提醒一句，岗位照常保存
    return {"id": s.id, "warning": logic.group_time_warning(db, s)}


def _position_value_text(k, v):
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if k == "attire":
        return Position.ATTIRE_LABELS.get(v, v)
    return v


def _apply_position_body(db: OrmSession, g: Shift, s: Position,
                         body: dict) -> tuple[list[dict], int, tuple[int, int]]:
    """把 body 里给到的岗位级字段落到 s 上。

    返回（变更明细, 组长任务同步到了几个兄弟岗位, 改之前的名额与候补名额）。
    """
    before_raw = {k: getattr(s, k) for k in POSITION_FIELDS}
    if (is_finished(g.activity) and "needs_leader" in body
            and bool(body["needs_leader"]) != s.needs_leader):
        # 开关组长会当场改名单、发组长空缺提醒，等不到最后统一校验，先拦
        raise HTTPException(400, f"{AFTER_FINISH_ONLY}，无法修改需要组长")
    for key in POSITION_FIELDS:
        if key not in body:
            continue
        if key == "requirement_tags":
            s.requirement_tags = _clean_requirement_tags(body[key], "岗位")
        elif key in ("quota", "waitlist_quota", "leader_count"):
            # 名额、组长人数填错（小数、文字、布尔）直接写库或比较时，要么报 500
            # 要么悄悄算出个怪结果，统一在这里换成 400
            setattr(s, key, _as_int(body[key], POSITION_FIELDS[key]))
        else:
            value = body[key]
            if key == "name":
                # 普通岗位的场次名跟着岗位名走：前后空白会连带进签到面板、导出表
                value = str(value or "").strip()
                if not value:
                    raise HTTPException(400, "岗位名称不能为空")
            limit = _POSITION_MAX.get(key)
            if limit and len(str(value or "")) > limit:
                raise HTTPException(400, f"「{POSITION_FIELDS[key]}」最多 {limit} 个字")
            setattr(s, key, value)
    _validate_position(db, g, s)
    synced = _sync_group_leader_task(db, s)
    _sync_group_leader_setup(db, s, set(body) & set(_GROUP_LEADER_SETUP))
    _require_position_text(s)

    # 组长开关变化要落到人身上：关掉了还留着组长标记，导出表和大屏就会
    # 显示一个「不存在的岗位角色」。打开了不马上提醒：名单锁定时统一提醒
    # 组长不够数的组；名单已经锁定的才立即提醒（见 logic.on_leader_vacated）。
    if s.needs_leader != before_raw["needs_leader"]:
        if s.needs_leader:
            db.flush()
            logic.on_leader_vacated(db, s.id)
        else:
            (db.query(Enrollment)
             .filter(Enrollment.position_id == s.id,
                     Enrollment.is_leader.is_(True))
             .update({"is_leader": False}, synchronize_session=False))

    fmt = _position_value_text
    changes = diff_changes({k: fmt(k, v) for k, v in before_raw.items()},
                           {k: fmt(k, getattr(s, k)) for k in POSITION_FIELDS},
                           POSITION_FIELDS)
    return changes, synced, (before_raw["quota"], before_raw["waitlist_quota"])


def _position(db: OrmSession, position_id: str) -> Position:
    s = db.get(Position, position_id)
    if s is None:
        raise HTTPException(404, "岗位不存在")
    return s


@router.patch("/positions/{position_id}")
def update_position(position_id: str, body: dict, bg: BackgroundTasks,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """修改「截止后统一分配」场次里的一个岗位。普通岗位走 PATCH /posts/{id}。"""
    s = _position(db, position_id)
    g = _shift(db, s.shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _ensure_editing(db, g.activity_id, after_finish=True)
    _refuse_post_shift(g)
    changes, synced, before_quota = _apply_position_body(db, g, s, body)
    _ensure_after_finish_changes(act, changes)
    audit_log(db, actor=user, action="update", target_type="position",
              target_id=s.id, target_label=join_names(act.title, g.name, s.name),
              activity_id=act.id,
              summary=f"修改岗位「{s.name}」："
                      f"{'、'.join(c['label'] for c in changes) or '无实质变化'}"
                      + (f"（组长任务已同步到同组另 {synced} 个岗位）"
                         if synced else ""),
              changes=changes,
              # 组长任务改的是「这一组」的事，留痕却挂在被编辑的那个岗位上
              # （兄弟岗位是静默同步的）。组长可能正好站在兄弟岗位上，按岗位发
              # 他就收不到，把几位组长的 id 都记进 affected，通知那一层照发
              affected=([x.user_id for x in logic.group_leaders(db, s)]
                        if synced else None),
              visible=True)
    extra = _after_finish_saved(db, act, changes, _pay_flip(s, changes))
    db.commit()
    if (s.quota, s.waitlist_quota) != before_quota:
        # 名额在闸门之外变了：作废计数器，下一个报名按数据库重新对齐。
        # 不作废的话，加了名额之后要等核库限流窗口过去才报得上
        invalidate_gates(g.id, s.id)
    # 口径同 create_position：同组时段不一致只提醒，不拦保存
    return {"ok": True, "changes": changes,
            "warning": logic.group_time_warning(db, s), **extra}


class PauseBody(BaseModel):
    paused: bool


class LockBody(BaseModel):
    locked: bool


def _pause_target_check(act: Activity) -> None:
    """暂停、锁定不用进编辑态：它们只管收不收新报名、候补顶不顶上，不改任何人的安排。"""
    ensure_not_finished(act)
    if act.is_record():
        raise HTTPException(409, "补记录活动不接受报名")


def _toggle_target(db: OrmSession, user: User, shift_id: str | None = None,
                   position_id: str | None = None) -> tuple[Activity, Shift, Position | None]:
    """暂停、锁定接口共用的取对象与校验。岗位接口传 position_id。"""
    s = None
    if position_id is not None:
        s = db.get(Position, position_id)
        if s is None:
            raise HTTPException(404, "岗位不存在")
        shift_id = s.shift_id
    g = _shift(db, shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _act(db, g.activity_id)
    _pause_target_check(act)
    if g.is_attached():
        raise HTTPException(400, "培训/彩排跟着服务场次走，没有单独的报名")
    # 「截止后统一分配」的场次报名、候补都是整场一条队（排在「待分配」上），
    # 真实岗位上只有分过去的人：单停一个岗位，整场那条队照样往里补人
    if s is not None and g.needs_assign():
        raise HTTPException(400, "「截止后统一分配」的场次报名和候补都是整场一条队，"
                                 "请对这一批岗位暂停报名或确认名单")
    return act, g, s


def _reopened(db: OrmSession, g: Shift, s: Position | None) -> dict:
    """恢复报名之后：场次和岗位都不在暂停中就按候补顺序补齐空位；还有一层
    在暂停，候补就不动，有人在排队时提醒管理者为什么没人顶上。

    调用方持有场次锁，补位和状态变化在同一个事务里提交。
    """
    if not logic.promotion_blocked(g, s):
        return {"promoted": logic.fill_vacancies(db, g), "hint": ""}
    queue = logic.waitlist_rows(db, g.id)
    if s is not None:
        queue = [e for e in queue if e.position_id == s.id]
    if not any(e.status == "waitlisted" for e in queue):
        return {"promoted": 0, "hint": ""}
    why = ("这一场仍在暂停中" if g.enroll_paused
           else f"岗位「{s.name}」仍在暂停中")
    return {"promoted": 0, "hint": f"{why}，恢复报名后候补才会补位。"}


def _shift_word(g: Shift) -> str:
    """留痕里怎么称呼这一场：普通岗位自带场次，它就是「岗位」；其余只有统一
    分配和培训/彩排。变更记录志愿者也看得到，「场次」这个词他们不认识。"""
    if is_post_shift(g):
        return "岗位"
    return g.kind_label() if g.is_attached() else "统一分配"


def _toggle_done(db: OrmSession, user: User, act: Activity, g: Shift,
                 s: Position | None, reopened: bool, summary: str) -> dict:
    """留痕、补位、提交、作废闸门计数。场次锁随 commit 放掉。"""
    if s is None:
        audit_log(db, actor=user, action="update", target_type="group",
                  target_id=g.id, target_label=f"{act.title}·{g.name}",
                  activity_id=act.id, summary=summary)
    else:
        audit_log(db, actor=user, action="update", target_type="position",
                  target_id=s.id, target_label=join_names(act.title, g.name, s.name),
                  activity_id=act.id, summary=summary)
    db.flush()
    out = _reopened(db, g, s) if reopened else {"promoted": 0, "hint": ""}
    db.commit()
    for p in ([s] if s is not None else g.positions):
        invalidate_gates(g.id, p.id)
    return out


@router.post("/shifts/{shift_id}/pause")
def pause_shift(shift_id: str, body: PauseBody,
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """暂停 / 恢复一个场次的报名（含它下面所有岗位）。

    暂停用来调整岗位：不收新报名、新候补，候补也不自动顶上，期间名单不动；
    已报的人可以退出，不记录。恢复时按候补顺序把空位补齐。
    """
    act, g, _ = _toggle_target(db, user, shift_id=shift_id)
    db.commit()          # 还连接再排锁，理由同 enroll
    with shift_lock(db, g.id):
        logic.reload_shift(db, g)
        g.enroll_paused = body.paused
        out = _toggle_done(db, user, act, g, None, not body.paused,
                           f"{'暂停' if body.paused else '恢复'}"
                           f"{_shift_word(g)}「{g.name}」的报名")
    return {"ok": True, "paused": g.enroll_paused, **out}


@router.post("/positions/{position_id}/pause")
def pause_position(position_id: str, body: PauseBody,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """暂停 / 恢复一个岗位的报名，口径同 pause_shift。"""
    act, g, s = _toggle_target(db, user, position_id=position_id)
    db.commit()
    with shift_lock(db, g.id):
        logic.reload_shift(db, g)
        s.enroll_paused = body.paused
        out = _toggle_done(db, user, act, g, s, not body.paused,
                           f"{'暂停' if body.paused else '恢复'}岗位「{s.name}」的报名")
    return {"ok": True, "paused": s.enroll_paused, **out}


# 名单确认开关的动作词：留痕里写「确认」「取消确认」
LOCK_VERB = {True: "确认", False: "取消确认"}


@router.post("/shifts/{shift_id}/lock")
def lock_shift(shift_id: str, body: LockBody,
               db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    """手动确认 / 取消确认一个场次的名单。

    确认后报名和候补递补照常，正式报名的人此时退出记一次「确认后退出」。
    不进编辑态，不通知志愿者；确认时还缺组长的组提醒管理者一次（见
    logic.notify_shift_leader_vacancies）。
    """
    act, g, _ = _toggle_target(db, user, shift_id=shift_id)
    db.commit()
    with shift_lock(db, g.id):
        logic.reload_shift(db, g)
        was_locked = logic.shift_locked(g)
        logic.set_shift_locked(g, body.locked)
        if body.locked and not was_locked:
            logic.notify_shift_leader_vacancies(db, g)
        out = _toggle_done(db, user, act, g, None, False,
                           f"{LOCK_VERB[body.locked]}"
                           f"{_shift_word(g)}「{g.name}」的名单")
    return {"ok": True, "locked": logic.shift_locked(g), **out}


@router.post("/positions/{position_id}/lock")
def lock_position(position_id: str, body: LockBody,
                  db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    """手动确认 / 取消确认一个岗位的名单，口径同 lock_shift。岗位没有自动确认。"""
    act, g, s = _toggle_target(db, user, position_id=position_id)
    db.commit()
    with shift_lock(db, g.id):
        logic.reload_shift(db, g)
        s.list_locked = body.locked
        out = _toggle_done(db, user, act, g, s, False,
                           f"{LOCK_VERB[body.locked]}岗位「{s.name}」的名单")
    return {"ok": True, "locked": s.list_locked, **out}


@router.post("/posts/{position_id}/pause")
def pause_post(position_id: str, body: PauseBody,
               db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    """暂停 / 恢复一个岗位的报名。

    普通岗位自带场次，暂停就落在那一场上：自动锁定、候补补位本来就按场次算，
    分两层各记一个开关只会出现「岗位开着、场次关着」这种自己拦自己的状态。
    """
    s = _position(db, position_id)
    g = _shift(db, s.shift_id)
    _require_post_shift(g)
    return pause_shift(shift_id=g.id, body=body, db=db, user=user)


@router.post("/posts/{position_id}/lock")
def lock_post(position_id: str, body: LockBody,
              db: OrmSession = Depends(db_session),
              user: User = Depends(require_manager)):
    """手动锁定 / 解锁一个岗位的名单，落在它自己那一场上，口径同 lock_shift。"""
    s = _position(db, position_id)
    g = _shift(db, s.shift_id)
    _require_post_shift(g)
    return lock_shift(shift_id=g.id, body=body, db=db, user=user)


class PauseBatchBody(BaseModel):
    paused: bool
    shift_ids: list[str]


class LockBatchBody(BaseModel):
    locked: bool
    shift_ids: list[str]


def _toggle_batch_target(db: OrmSession, user: User, activity_id: str,
                         shift_ids: list[str]) -> tuple[Activity, list[Shift]]:
    """批量暂停 / 批量确认共用的取对象与校验：勾选的那几个服务场次。

    普通岗位自带一场，统一分配是整批一场，前端勾的行都落到场次上，口径同
    单个的 pause_shift / lock_shift。培训/彩排跟着服务场次的报名走，自己不
    招人，不在可选之列。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    _pause_target_check(act)
    if not shift_ids:
        raise HTTPException(400, "请先勾选岗位")
    main = {g.id: g for g in act.main_shifts()}
    if any(x not in main for x in shift_ids):
        raise HTTPException(400, "勾选的岗位不属于本活动，请刷新页面后重试")
    shifts = sorted({main[x] for x in shift_ids}, key=lambda g: g.sort)
    return act, shifts


# 留痕里列出的岗位名最多几个：全选七十多个岗位时，一条留痕不该占满一屏
BATCH_NAMES_SHOWN = 10


def _batch_names(shifts: list[Shift]) -> str:
    names = [g.name for g in shifts]
    shown = "、".join(names[:BATCH_NAMES_SHOWN])
    return shown + (f" 等 {len(names)} 个" if len(names) > BATCH_NAMES_SHOWN else "")


def _toggle_batch_done(db: OrmSession, user: User, act: Activity,
                       shifts: list[Shift], summary: str,
                       promoted: int, hints: list[str]) -> dict:
    """一条汇总留痕、提交、作废闸门计数。场次锁随 commit 一起放掉。"""
    audit_log(db, actor=user, action="update", target_type="activity",
              target_id=act.id, target_label=act.title, activity_id=act.id,
              summary=summary + (f"，递补 {promoted} 人" if promoted else ""))
    db.commit()
    for g in shifts:
        for p in g.positions:
            invalidate_gates(g.id, p.id)
    return {"ok": True, "shifts": len(shifts), "promoted": promoted,
            "hint": "；".join(hints)}


@router.post("/activities/{activity_id}/pause-batch")
def pause_batch(activity_id: str, body: PauseBatchBody,
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """一次暂停 / 恢复勾选的几个岗位的报名，规则同 pause_shift。

    恢复时逐场按候补顺序补齐空位；一次操作汇总成一条留痕。already 是本来
    就处在目标状态的个数，前端汇总提示里要说「其中几个原本就在暂停」。
    """
    act, shifts = _toggle_batch_target(db, user, activity_id, body.shift_ids)
    db.commit()          # 还连接再排锁，理由同 enroll
    promoted, hints, already = 0, [], 0
    with shift_lock(db, *[g.id for g in shifts]):
        for g in shifts:
            logic.reload_shift(db, g)
            already += g.enroll_paused == body.paused
            g.enroll_paused = body.paused
        db.flush()
        if not body.paused:
            for g in shifts:
                out = _reopened(db, g, None)
                promoted += out["promoted"]
                if out["hint"]:
                    hints.append(f"「{g.name}」：{out['hint']}")
        items = [{"id": g.id, "paused": g.enroll_paused} for g in shifts]
        out = _toggle_batch_done(
            db, user, act, shifts,
            f"批量{'暂停' if body.paused else '恢复'} {len(shifts)} 个岗位的报名："
            f"{_batch_names(shifts)}", promoted, hints)
    return {"paused": body.paused, "already": already, "items": items, **out}


@router.post("/activities/{activity_id}/lock-batch")
def lock_batch(activity_id: str, body: LockBatchBody,
               db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    """一次确认 / 取消确认勾选的几个岗位的名单，规则同 lock_shift。

    缺组长的组合成一条提醒管理者（发给管理者的活动通知一律一个活动一条），
    汇总成一条留痕。already 同 pause_batch；到了自动确认时刻的也算已确认。
    """
    act, shifts = _toggle_batch_target(db, user, activity_id, body.shift_ids)
    db.commit()
    labels, already = [], 0
    with shift_lock(db, *[g.id for g in shifts]):
        for g in shifts:
            logic.reload_shift(db, g)
            was_locked = logic.shift_locked(g)
            already += was_locked == body.locked
            logic.set_shift_locked(g, body.locked)
            if body.locked and not was_locked:
                labels += logic.shift_leader_vacancy_labels(db, g)
        db.flush()
        if labels:
            logic.send_leader_vacancy(db, act.id, labels)
        items = [{"id": g.id, "locked": logic.shift_locked(g),
                  "list_locked": g.list_locked} for g in shifts]
        out = _toggle_batch_done(
            db, user, act, shifts,
            f"批量{LOCK_VERB[body.locked]} {len(shifts)} 个岗位的名单："
            f"{_batch_names(shifts)}", 0, [])
    return {"locked": body.locked, "already": already, "items": items, **out}


def _holder_occupants(db: OrmSession, holder: Position) -> str:
    """「待分配」上还挂着的人，拼成一句提示；没人返回空串。

    口径同报名是否算「在册」：ACTIVE。候补、待确认、
    待筛选在 assign 场次里都排在占位岗位上，一键分配只挪正式报名的人，
    他们得先由负责人处理掉，所以单独点出来。
    """
    on_holder = db.query(Enrollment).filter(Enrollment.position_id == holder.id)
    counts = dict(on_holder.filter(Enrollment.status.in_(logic.ACTIVE))
                  .with_entities(Enrollment.status, func.count())
                  .group_by(Enrollment.status).all())
    parts = []
    if counts.get("enrolled"):
        parts.append(f"{counts['enrolled']} 人还没分到岗位，先一键分配或手动调岗")
    waiting = counts.get("waitlisted", 0) + counts.get("pending_confirm", 0)
    if waiting:
        parts.append(f"{waiting} 人在候补（含待确认转正），先手动转正、调岗或等候补处理完")
    if counts.get("applied"):
        parts.append(f"{counts['applied']} 人待筛选，先录取或不录取")
    return "；".join(parts)


@router.post("/shifts/{shift_id}/open-pick")
def open_pick(shift_id: str, db: OrmSession = Depends(db_session),
              user: User = Depends(require_manager)):
    """「截止后统一分配」的场次开放选岗：每个真实岗位转成一个普通岗位，
    按各自的名额自行报名。

    条件：建了真实岗位，且「待分配」里一个人都不挂（正式、候补、待确认、
    待筛选都算）。这时这一场的每个人都已经站在某个岗位上，转过去他们各自
    占着那个岗位的名额，账一笔不乱；剩下的空位就是「名额 − 已占」，新来的人
    自己报。一岗一场：第一个岗位留在这一场，其余的各自拆成一场，时段、计时、
    锁定照抄这一批（见 _split_batch），候补从此各排各的。

    和暂停报名一样不用进编辑态：它不改任何已报名的人的安排，只改新来的人
    从哪个口子进。判定和改动都在场次锁里做，锁外读到的状态只用来早拒——
    不在锁里再核一遍的话，判完「待分配没人」到删掉占位之间，可能正好有人
    报进了「待分配」。
    """
    g = _shift(db, shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _act(db, g.activity_id)
    _pause_target_check(act)
    if g.is_attached():
        raise HTTPException(409, "培训/彩排跟着服务场次走，没有岗位模式")
    db.commit()          # 还连接再排锁，理由同 enroll
    with shift_lock(db, g.id):
        db.refresh(g)
        db.expire(g, ["positions"])
        if not g.needs_assign():
            raise HTTPException(409, f"「{g.name}」已经是「报名即选岗位」，不用再开放选岗")
        real = g.real_positions()
        if not real:
            raise HTTPException(409, f"「{g.name}」还没建岗位：先在这一场下建好岗位，"
                                     f"再开放选岗")
        if len(real) > 1:
            _ensure_splittable(db, g)
        holder = g.placeholder()
        if holder is not None:
            busy = _holder_occupants(db, holder)
            if busy:
                raise HTTPException(409, f"「待分配」里还有人：{busy}")
            if db.query(CheckinTask).filter(
                    CheckinTask.position_id == holder.id).count():
                raise HTTPException(409, "「待分配」上开过分岗位签到码，"
                                         "先在签到里删掉它再开放选岗")
            _prune_questions(db, act.id, holder, [p.id for p in real])
            _prune_trainings(db, act, {holder.id}, [p.id for p in real])
            # 报过「待分配」又退掉（或落选）的历史记录还指着它，外键挡着删不掉。
            # 这些人本来就没分到岗位，岗位一栏该是空的：把 position_id 置空，
            # 记录本身（谁、何时报、何时退、怎么退）原样留着。
            # 只动已经结束的那些：问卷申请那条路不拿场次锁，上面判完「待分配没人」
            # 到这里之间可能正好有人报进来，不加状态条件就会把一条待筛选的报名
            # 静默清掉。清完再核一遍，多出来的人宁可让他重试
            (db.query(Enrollment)
             .filter(Enrollment.position_id == holder.id,
                     Enrollment.status.notin_(logic.ACTIVE))
             .update({"position_id": None}, synchronize_session=False))
            if db.query(Enrollment).filter(
                    Enrollment.position_id == holder.id).count():
                raise HTTPException(409, "「待分配」里刚有人报了名，请稍后重试")
            g.positions.remove(holder)
            db.delete(holder)
        g.mode = "pick"
        # 转过去就是普通岗位（岗位自带时段），一岗一场：第一个岗位留在这一场，
        # 其余的各自拆成一场，时段沿用这一批。场次名跟岗位名对齐
        was = g.name
        made = _split_batch(db, act, g, real[1:])
        g.name = real[0].name
        posts = "、".join(f"「{p.name}」（{p.quota} 人）" for p in real)
        summary = (f"场次「{was}」开放选岗：改为岗位{posts}自行报名"
                   if len(real) == 1 else
                   f"场次「{was}」开放选岗：拆成 {len(real)} 个普通岗位{posts}，"
                   f"时段沿用这一批，已分到的人跟着各自的岗位，各自报名")
        audit_log(db, actor=user, action="update", target_type="group",
                  target_id=g.id, target_label=f"{act.title}·{g.name}",
                  activity_id=act.id,
                  summary=summary,
                  changes=[{"field": "mode", "label": "岗位模式",
                            "old": Shift.MODE_LABELS["assign"],
                            "new": Shift.MODE_LABELS["pick"]}],
                  visible=True)
        db.commit()
    # 名额闸门按（场次, 岗位）计数：assign 时闸门挂在占位岗位上，转成 pick
    # 后每个真实岗位各开一个。全部作废，下一个报名按数据库重新对齐
    if holder is not None:
        invalidate_gates(g.id, holder.id)
    for p in real:
        invalidate_gates(p.shift_id, p.id)
    return {"ok": True, "mode": g.mode,
            "shift_ids": [g.id] + [x.id for x in made]}


# ======================= 岗位冲突 =======================
#
# 同一活动里手动设「不能同时报」的一对岗位（见 models.ShiftConflict）。一个
# 弹窗设整个活动的，所以一次读、一次整份保存。冲突落在场次上：普通岗位一岗
# 一场，统一分配的一批按整批算。


def _conflict_view(db: OrmSession, act: Activity) -> dict:
    shifts = sorted(act.main_shifts(),
                    key=lambda g: (g.start_time or datetime.max, g.sort))
    labels = logic.shift_labels(shifts)
    pairs = [p for p in logic.conflict_pairs(db, act.id)
             if p[0] in labels and p[1] in labels]
    both = logic.both_enrolled_counts(db, act.id, pairs)
    manual = set(pairs)
    return {
        "options": [{"shift_id": g.id, "label": labels[g.id],
                     "time_text": g.span_text(),
                     "needs_assign": g.needs_assign()} for g in shifts],
        "pairs": [{"a": a, "b": b, "both_count": both.get((a, b), 0)}
                  for a, b in pairs],
        # 时段重叠的那几对本来就不能同时报：弹窗里灰着列出来，不能删
        "auto": [{"a": a, "b": b}
                 for a, b in sorted(logic.overlap_pairs(shifts) - manual,
                                    key=lambda k: (labels[k[0]], labels[k[1]]))],
    }


@router.get("/activities/{activity_id}/shift-conflicts")
def get_shift_conflicts(activity_id: str, db: OrmSession = Depends(db_session),
                        user: User = Depends(require_manager)):
    ensure_activity_manager(db, user, activity_id)
    return _conflict_view(db, _act(db, activity_id))


class ConflictPairsBody(BaseModel):
    # 整个活动的冲突对，每项两个场次 id；前后顺序不论
    pairs: list[list[str]] = Field(default_factory=list, max_length=500)


@router.put("/activities/{activity_id}/shift-conflicts")
def save_shift_conflicts(activity_id: str, body: ConflictPairsBody,
                         db: OrmSession = Depends(db_session),
                         user: User = Depends(require_manager)):
    """整份保存本活动的岗位冲突。和改岗位一样要先进编辑态。

    只管以后的报名：已经同时报了两个的人不动，弹窗里提示人数，由管理者
    自己决定怎么处理。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _ensure_editing(db, activity_id)
    shifts = {g.id: g for g in act.main_shifts()}
    wanted: set[tuple[str, str]] = set()
    for row in body.pairs:
        if len(row) != 2 or row[0] not in shifts or row[1] not in shifts:
            raise HTTPException(400, "冲突里有不属于本活动的岗位，请刷新后重试")
        if row[0] == row[1]:
            raise HTTPException(400, "同一个岗位不能和自己冲突")
        wanted.add(logic.pair_key(row[0], row[1]))
    labels = logic.shift_labels(list(shifts.values()))
    before = set(logic.conflict_pairs(db, act.id))
    added, removed = wanted - before, before - wanted
    if added or removed:
        logic.set_conflict_pairs(db, act.id, wanted, user.id)

        def names(keys):
            return "、".join(f"「{labels.get(a, a)}」⇄「{labels.get(b, b)}」"
                            for a, b in sorted(keys))
        parts = ([f"新增 {names(added)}"] if added else []) + \
                ([f"取消 {names(removed)}"] if removed else [])
        audit_log(db, actor=user, action="update", target_type="activity",
                  target_id=act.id, target_label=act.title, activity_id=act.id,
                  summary=f"修改岗位冲突：{'；'.join(parts)}")
    db.commit()
    return _conflict_view(db, act)


@router.delete("/positions/{position_id}")
def delete_position(position_id: str,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """删除「截止后统一分配」场次里的一个岗位。普通岗位走 DELETE /posts/{id}。"""
    s = _position(db, position_id)
    g = _shift(db, s.shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _ensure_editing(db, g.activity_id)
    _refuse_post_shift(g)
    if s.is_placeholder:
        raise HTTPException(409, "「待分配」是这一场报名的入口，不能删；"
                                 "名额改在场次的「人数上限」里")
    # 报名和签到记录都挂在这个岗位上（enrollments.position_id、
    # checkin_tasks.position_id 都是外键）：删了它们没处安放。
    # 有人已报名先让他把人调走；退选、未录取这类历史记录也照样挡着——
    # 岗位就只能保留，不再用的话暂停报名即可
    n_enrolled = db.query(Enrollment).filter(
        Enrollment.position_id == s.id,
        Enrollment.status == "enrolled").count()
    if n_enrolled:
        raise HTTPException(409, f"该岗位仍有 {n_enrolled} 人已报名，"
                                 "请先在分配面板调整")
    n_ref = db.query(Enrollment).filter(Enrollment.position_id == s.id).count()
    n_task = db.query(CheckinTask).filter(CheckinTask.position_id == s.id).count()
    if n_ref or n_task:
        parts = []
        if n_ref:
            parts.append(f"{n_ref} 条报名历史（含已退选/未录取的）")
        if n_task:
            parts.append(f"{n_task} 个签到码")
        raise HTTPException(409, f"该岗位还挂着{'、'.join(parts)}，"
                                 "删除会把这些记录一起弄丢，不能删；"
                                 "不再用的话暂停报名即可")
    _prune_questions(db, act.id, s)
    _prune_trainings(db, act, {s.id})
    label = f"{act.title}·{g.name}·{s.name}"
    db.delete(s)
    if act.editing_since is None:
        library.prune_posts(db, act.id)
    audit_log(db, actor=user, action="delete", target_type="position",
              target_id=s.id, target_label=label, activity_id=act.id,
              summary=f"删除岗位「{s.name}」",
              visible=True)
    db.commit()
    return {"ok": True}


# ======================= 岗位（自带时段） =======================
#
# 一个普通岗位 = 一个只装它的服务场次（mode=pick），场次名与岗位名一致，
# 场次的时段就是这个岗位的时段。下面这组接口一次请求把两层一起处理，
# 管理端只需要「岗位」这一个概念。

# 岗位接口里落在场次那一层的字段。地点与条件只认岗位上的那份（见 Position），
# 名额与候补在岗位上，场次名跟着岗位名走，所以这三样都不在这里
POST_SHIFT_FIELDS = {"note": "备注", "hours_mode": "时长认定",
                     "lock_hours": "开场前自动确认名单（小时）",
                     "flexible_time": "时间灵活（可多次签到）"}


class PostBody(PositionFields):
    """一个岗位：岗位自己的字段，加上它那一场的时段与计时方式。"""
    periods: list[PeriodBody] = []
    # 开场前多少小时自动锁定名单，0 = 不自动锁定
    # 不传按平台设置里的默认值（见 _clean_lock_hours）
    lock_hours: int | None = None
    hours_mode: str = "checkin"
    # 时间灵活/待定的岗位：每张签到码各签一次到、一次退，可以签好几轮
    flexible_time: bool = False
    note: str = Field(default="", max_length=512)


def _require_post_shift(g: Shift) -> None:
    """岗位接口只管普通岗位。"""
    if g.is_attached():
        raise HTTPException(400, f"「{g.name}」是{g.kind_label()}，跟着服务场次走，"
                                 f"请用场次接口 /api/staff/shifts 修改")
    if not is_post_shift(g):
        raise HTTPException(
            400, f"「{g.name}」是「{g.mode_label()}」的场次，岗位是分配用的坑位、"
                 f"没有自己的时段，请用 /api/staff/positions 接口修改")


def _new_post_shift(db: OrmSession, act: Activity, *, name: str, note: str,
                    lock_hours: int, hours_mode: str, flexible_time: bool,
                    periods: list[dict]) -> Shift:
    """给一个岗位建它自己的那一场。"""
    if hours_mode not in HOURS_MODES:
        raise HTTPException(400, "时长认定方式不合法")
    g = Shift(id=uid("g"), activity_id=act.id, name=name, note=note,
              sort=len(act.shifts), mode="pick", kind="service",
              lock_hours=_clean_lock_hours(lock_hours), hours_mode=hours_mode,
              flexible_time=bool(flexible_time))
    _validate_flexible_hours(g)
    db.add(g)
    _set_periods(db, g, periods)
    return g


def _post_summary(act: Activity, s: Position, g: Shift) -> str:
    # 岗位还没挂上时段时 time_text 是空的，别拼出「（，中关村，……）」
    return paren("", "，".join(x for x in (
        s.time_text(), s.location or act.location or "地点待定",
        f"{s.quota} 人", g.hours_label()) if x))


@router.post("/activities/{activity_id}/posts")
def create_post(activity_id: str, body: PostBody,
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """新建一个岗位：同一个事务里建好它自己的那一场和岗位本身。

    返回岗位 id、场次 id，以及同组岗位时段不一致时的那句 warning
    （一个人只站一个时段，照常保存）。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _ensure_editing(db, activity_id)
    if act.is_record():
        raise HTTPException(409, "补记录活动不设场次与岗位，时长在审批通过后导入名单")
    periods = _clean_periods(body.periods)
    g = _new_post_shift(db, act, name=body.name.strip(), note=body.note.strip(),
                        lock_hours=body.lock_hours, hours_mode=body.hours_mode,
                        flexible_time=body.flexible_time, periods=periods)
    s = _build_position(db, g, body)
    audit_log(db, actor=user, action="create", target_type="position",
              target_id=s.id, target_label=f"{act.title}·{s.name}",
              activity_id=act.id,
              summary=f"新建岗位「{s.name}」{_post_summary(act, s, g)}",
              visible=True)
    db.commit()
    return {"id": s.id, "shift_id": g.id,
            "warning": logic.group_time_warning(db, s)}


@router.patch("/posts/{position_id}")
def update_post(position_id: str, body: dict, bg: BackgroundTasks,
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """改一个岗位的任意字段：场次级的落到那一场，岗位级的落到岗位。

    改名时场次名跟着改；改时段连带重算自动锁定时刻（见 logic.set_lock_hours），
    这一次改了什么写成一条留痕，保存并发布时按人汇总发给志愿者。
    """
    s = _position(db, position_id)
    g = _shift(db, s.shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _ensure_editing(db, g.activity_id, after_finish=True)
    _require_post_shift(g)
    last_before = act.last_shift_start()
    shift_changes = _apply_shift_body(db, g, body, POST_SHIFT_FIELDS)
    changes, synced, before_quota = _apply_position_body(db, g, s, body)
    _ensure_after_finish_changes(act, changes + shift_changes)
    # 场次名与岗位名一致：这一场就是这个岗位，签到面板、导出表都按场次名找它
    g.name = s.name
    changes = changes + shift_changes
    ensure_reg_end_fits_shifts(db, act, last_before)
    audit_log(db, actor=user, action="update", target_type="position",
              target_id=s.id, target_label=f"{act.title}·{s.name}",
              activity_id=act.id,
              summary=f"修改岗位「{s.name}」："
                      f"{'、'.join(c['label'] for c in changes) or '无实质变化'}"
                      + (f"（组长任务已同步到同组另 {synced} 个岗位）"
                         if synced else ""),
              changes=changes,
              # 组长任务改的是「这一组」的事，留痕却挂在被编辑的那个岗位上
              # （兄弟岗位是静默同步的）。组长可能正好站在兄弟岗位上，按岗位发
              # 他就收不到，把几位组长的 id 都记进 affected，通知那一层照发
              affected=([x.user_id for x in logic.group_leaders(db, s)]
                        if synced else None),
              visible=True)
    extra = _after_finish_saved(db, act, changes, _pay_flip(s, changes))
    db.commit()
    if (s.quota, s.waitlist_quota) != before_quota:
        # 名额在闸门之外变了：作废计数器，下一个报名按数据库重新对齐
        invalidate_gates(g.id, s.id)
    return {"ok": True, "changes": changes,
            "warning": logic.group_time_warning(db, s), **extra}


# ======================= 批量修改岗位 =======================

# 批量能改的岗位级字段：名额各岗位各不一样，逐个改
BATCH_POSITION_KEYS = [k for k in POSITION_FIELDS if k != "quota"]
# 挂在场次上的那几项。普通岗位的场次就是它自己；统一分配里分好的岗位，这几项
# 是整批共用的，改一个岗位等于改整批
BATCH_SHIFT_KEYS = {"note": "备注", "hours_mode": "时长认定",
                    "lock_hours": "开场前自动确认名单（小时）"}


class BatchItem(BaseModel):
    id: str
    fields: dict


class BatchBody(BaseModel):
    items: list[BatchItem] = Field(min_length=1, max_length=300)


def _batch_label(s: Position) -> str:
    return paren(f"「{s.name}」", s.time_text())


@router.post("/activities/{activity_id}/positions/batch")
def batch_update_positions(activity_id: str, body: BatchBody,
                           db: OrmSession = Depends(db_session),
                           user: User = Depends(require_manager)):
    """一次改几个岗位：同一个事务，任何一个被拦下就一个都不改。

    每项各给各的字段：批量弹窗给每个岗位同一份值，「让 AI 改」每个岗位可以不同。
    名额、时段不在这里改。统一分配里分好的岗位，备注、计时、自动锁定落到它
    那一批上；同一批里选中的几个岗位给了不同的值，就分不清该听哪个，直接拦下。
    逐个改要是中途失败，前面几个已经落库，安排就停在改了一半的样子。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _ensure_editing(db, activity_id, after_finish=True)
    ids = [it.id for it in body.items]
    if len(set(ids)) != len(ids):
        raise HTTPException(400, "同一个岗位在这次修改里出现了两次")
    plans = []
    batch_shift: dict[str, tuple[Shift, dict]] = {}
    for it in body.items:
        s = db.get(Position, it.id)
        if s is None or s.is_placeholder or s.shift.activity_id != act.id:
            raise HTTPException(404, "要改的岗位不存在，请刷新后重试")
        g = s.shift
        if not g.needs_assign() and not is_post_shift(g):
            raise HTTPException(400, f"{_batch_label(s)}不能批量修改")
        unknown = [k for k in it.fields
                   if k not in BATCH_POSITION_KEYS and k not in BATCH_SHIFT_KEYS]
        if unknown:
            raise HTTPException(400, "名额、时段等请逐个岗位修改，批量修改不改："
                                     + "、".join(POSITION_FIELDS.get(k, k) for k in unknown))
        pos_part = {k: v for k, v in it.fields.items() if k in BATCH_POSITION_KEYS}
        shift_part = {k: v for k, v in it.fields.items() if k in BATCH_SHIFT_KEYS}
        if g.needs_assign() and shift_part:
            _, prev = batch_shift.setdefault(g.id, (g, {}))
            for k, v in shift_part.items():
                if k in prev and prev[k] != v:
                    raise HTTPException(
                        400, f"「{g.name}」这一批的{BATCH_SHIFT_KEYS[k]}是整批共用的，"
                             "选中的几个岗位给了不同的值")
                prev[k] = v
            shift_part = {}
        plans.append((s, g, pos_part, shift_part))

    all_changes: list[dict] = []
    pay_now: dict[str, bool] = {}
    for g, vals in batch_shift.values():
        try:
            changes = _apply_shift_body(db, g, vals,
                                        {k: BATCH_SHIFT_KEYS[k] for k in vals})
        except HTTPException as e:
            raise HTTPException(e.status_code, f"「{g.name}」：{e.detail}")
        all_changes += changes
        if changes:
            audit_log(db, actor=user, action="update", target_type="group",
                      target_id=g.id, target_label=f"{act.title}·{g.name}",
                      activity_id=act.id,
                      summary=f"批量修改{_shift_word(g)}「{g.name}」："
                              f"{'、'.join(c['label'] for c in changes)}",
                      changes=changes, visible=True)

    touched, warnings = [], []
    for s, g, pos_part, shift_part in plans:
        try:
            shift_changes = (_apply_shift_body(db, g, shift_part,
                                               {k: BATCH_SHIFT_KEYS[k] for k in shift_part})
                             if shift_part else [])
            changes, synced, before_quota = _apply_position_body(db, g, s, pos_part)
        except HTTPException as e:
            detail = str(e.detail)
            raise HTTPException(e.status_code, detail if s.name in detail
                                else f"{_batch_label(s)}：{detail}")
        if not g.needs_assign():
            g.name = s.name     # 场次名跟着岗位名：签到面板、导出表按场次名找它
        changes = changes + shift_changes
        try:
            _ensure_after_finish_changes(act, changes)
        except HTTPException as e:
            raise HTTPException(e.status_code, f"{_batch_label(s)}：{e.detail}")
        all_changes += changes
        pay_now.update(_pay_flip(s, changes))
        if changes:
            audit_log(db, actor=user, action="update", target_type="position",
                      target_id=s.id, target_label=f"{act.title}·{g.name}·{s.name}"
                      if g.needs_assign() else f"{act.title}·{s.name}",
                      activity_id=act.id,
                      summary=f"批量修改岗位「{s.name}」："
                              f"{'、'.join(c['label'] for c in changes)}"
                              + (f"（组长任务已同步到同组另 {synced} 个岗位）"
                                 if synced else ""),
                      changes=changes,
                      # 口径同 update_post：组长可能站在兄弟岗位上，记进 affected 才收得到
                      affected=([x.user_id for x in logic.group_leaders(db, s)]
                                if synced else None),
                      visible=True)
        touched.append((g, s, before_quota))
    db.flush()
    for _g, s, _q in touched:
        w = logic.group_time_warning(db, s)
        if w and w not in warnings:
            warnings.append(w)
    extra = _after_finish_saved(db, act, all_changes, pay_now)
    db.commit()
    for g, s, before_quota in touched:
        if (s.quota, s.waitlist_quota) != before_quota:
            invalidate_gates(g.id, s.id)
    return {"ok": True, "updated": len(touched), "warnings": warnings, **extra}


@router.delete("/posts/{position_id}")
def delete_post(position_id: str, force: int = 0,
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """删一个岗位，连同它自己的那一场。

    有人有效报名时要 force=1，那些报名一起取消，受影响的人记进留痕，
    保存并发布时通知到他们。
    """
    s = _position(db, position_id)
    g = _shift(db, s.shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _ensure_editing(db, g.activity_id)
    _require_post_shift(g)
    name, label = s.name, f"{act.title}·{s.name}"
    _prune_questions(db, act.id, s)
    last_before = act.last_shift_start()
    n_active, affected = _drop_shift(db, act, g, force)
    ensure_reg_end_fits_shifts(db, act, last_before)
    if act.editing_since is None:
        library.prune_posts(db, act.id)
    audit_log(db, actor=user, action="delete", target_type="position",
              target_id=position_id, target_label=label, activity_id=act.id,
              summary=f"删除岗位「{name}」" +
                      (f"（含 {n_active} 条报名记录）" if n_active else ""),
              visible=True, affected=affected)
    db.commit()
    return {"ok": True}


class CopyPostBody(BaseModel):
    periods: list[PeriodBody] = []   # 空 = 沿用原岗位的时段
    name: str = Field(default="", max_length=128)   # 空 = 沿用原岗位的名字


@router.post("/posts/{position_id}/copy")
def copy_post(position_id: str, body: CopyPostBody,
              db: OrmSession = Depends(db_session),
              user: User = Depends(require_manager)):
    """复制一个岗位到新的时段：同一份安排换个时间、可以换一批人。

    全部字段与学习材料都带过来，报名、签到、时长不带；叫原岗位的培训/彩排
    也叫它。一条岗位的几个时段是「同一批人全部要来」，要换人就复制成另一条
    岗位，这就是那条快捷方式。
    """
    s = _position(db, position_id)
    g = _shift(db, s.shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _ensure_editing(db, g.activity_id)
    _require_post_shift(g)
    periods = (_clean_periods(body.periods) if body.periods
               else [{"start_time": p.start_time, "end_time": p.end_time}
                     for p in g.sorted_periods()])
    name = body.name.strip() or s.name
    n_materials = library.position_material_count(db, s.id, act.id)
    new_g = _new_post_shift(db, act, name=name, note=g.note,
                            lock_hours=g.lock_hours, hours_mode=g.hours_mode,
                            flexible_time=g.flexible_time, periods=periods)
    new_s = copying.copy_position(db, s, new_g, user, sort=0)
    new_s.name = name
    _inherit_trainings(act, s, new_s)
    db.flush()
    # 原岗位跟谁设了冲突，复制出来的也跟谁冲突
    logic.inherit_conflicts(db, g.id, [new_g.id], user.id)
    audit_log(db, actor=user, action="copy", target_type="position",
              target_id=new_s.id, target_label=f"{act.title}·{name}",
              activity_id=act.id,
              summary=f"新建岗位「{name}」{_post_summary(act, new_s, new_g)}"
                      f"（复制自「{s.name}」"
                      + (f"，含 {n_materials} 份学习材料" if n_materials else "")
                      + "）",
              visible=True)
    db.commit()
    return {"id": new_s.id, "shift_id": new_g.id,
            "warning": logic.group_time_warning(db, new_s)}


# ======================= 活动管理者 =======================

@router.get("/activities/{activity_id}/managers")
def list_managers(activity_id: str, db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    rows = (db.query(ActivityManager)
            .filter(ActivityManager.activity_id == activity_id).all())
    duties = {r.user_id: r.duties or [] for r in rows}
    users = [db.get(User, i) for i in activity_manager_ids(db, activity_id)]
    return {"duties": ActivityManager.DUTIES, "items": [{
        "id": u.id, "name": u.name, "student_id": u.student_id,
        "college": u.college, "roles": u.roles or [],
        "role_label": u.active_role_label(),
        # 名单上的人（可能含当前用户本人）按真实身份标
        "post_label": u.post_label() if u.post(real=True) else "",
        # 部门成员在名单里只能看：界面上要标出来，别让人以为多了个能干活的
        "is_trainee": u.is_trainee(real=True),
        "is_creator": u.id == act.created_by,
        # 管理员天然是管理者，名单里没有他那一行，也就没有分工可言
        "duties": duties.get(u.id, []),
    } for u in users if u]}


@router.get("/activities/{activity_id}/manager-candidates")
def manager_candidates(activity_id: str, q: str = "",
                       db: OrmSession = Depends(db_session),
                       user: User = Depends(require_manager)):
    """能被加进共管名单的人，按层级分组；给了 q 就按姓名或学号模糊搜。

    共管名单十有八九加的是同一批人：会长团、各部门部长、活动归口部门的骨干、
    自己手下的骨干与成员。
    每次都去问学工号再手输一遍太笨。名单只列**已经有 活动发起方/青协 身份**
    的人——列出来点了才被后端拒，等于白列。

    搜索也只在这批有资格的人里找：姓名会重名，结果里带上学号，选中仍按学号加。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    already = set(activity_manager_ids(db, activity_id))
    groups: list[dict] = []

    def brief(u: User) -> dict:
        return {"id": u.id, "name": u.name, "student_id": u.student_id,
                "college": u.college,
                "post_label": u.post_label() if u.post(real=True) else ""}

    def eligible(rows: list[User]) -> list[User]:
        return [u for u in rows
                if u.id not in already and u.is_manager_identity(real=True)]

    if q.strip():
        # 按姓名或学号模糊搜，只在有资格的人里找。roles 是 JSONB，用包含运算符
        # 走 GIN 索引：把 roles 转成文本再 LIKE 的话要扫完整张用户表。
        # 名单里已经有的人在这里就排掉，免得占满 limit 那 50 个名额。
        holds = or_(*[User.roles.contains([r]) for r in (*MANAGER_ROLES, "admin")])
        like = like_pattern(q.strip())
        rows = (db.query(User)
                .filter(holds, User.id.notin_(list(already)),
                        (User.name.ilike(like, escape="\\"))
                        | (User.student_id.ilike(like, escape="\\")))
                .order_by(User.student_id).limit(50).all())
        # 姓名会重名，结果必须带学号；选中仍按学号加
        return {"groups": ([{"label": "搜索结果", "users": [brief(u) for u in rows]}]
                           if rows else [])}

    def add(label: str, rows: list[User]) -> None:
        picked = eligible(rows)
        if picked:
            groups.append({"label": label,
                           "users": [brief(u) for u in
                                     sorted(picked, key=lambda x: x.student_id)]})

    # 候选人按真实身份；「我是部长还是骨干」（下面的 user.post()）跟当前身份。
    # 只查持青协身份的人：用户表只增不减，整表读出来再筛会随办学年份越来越慢
    qingxie = (db.query(User)
               .filter(User.roles.contains(["qingxie"])).all())
    add("会长团", [u for u in qingxie if u.qingxie_post == "council"])
    add("各部门部长", [u for u in qingxie if u.qingxie_post == "head"])
    # 活动归口部门的骨干：谁来管这个活动都看得到。归口没定（草稿还没提交
    # 审批）时按操作人自己的部门；两样都没有就不出这一组
    own_dept = user.department_id if user.post() else None
    dept_id = act.approval_dept_id or own_dept
    act_dept = db.get(Department, dept_id) if dept_id else None
    if act_dept is not None:
        add(f"{act_dept.name}骨干",
            [u for u in qingxie if u.department_id == act_dept.id
             and u.qingxie_post == "core"])
    # 下面几组按操作人自己的部门
    if user.post() in ("head", "core") and own_dept:
        same = [u for u in qingxie if u.department_id == own_dept]
        if user.post() == "head":
            # 归口就是本部门时，这批骨干上面已经列过
            if dept_id != own_dept:
                add("本部门骨干", [u for u in same if u.qingxie_post == "core"])
            add("本部门成员", [u for u in same if u.qingxie_post == "member"])
        else:
            add("我管理的成员", [u for u in same
                                if u.qingxie_post == "member"
                                and u.supervisor_id == user.id])
    return {"groups": groups}


class ManagerBody(BaseModel):
    student_id: str


class DutiesBody(BaseModel):
    duties: list[str]


@router.post("/activities/{activity_id}/managers")
def add_activity_manager(activity_id: str, body: ManagerBody,
                         db: OrmSession = Depends(db_session),
                         user: User = Depends(require_manager)):
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    target = resolve_student_id(db, body.student_id.strip())
    if target is None:
        raise HTTPException(404, f"学号 {body.student_id} 不存在")
    row = add_manager(db, activity_id, target, user)
    audit_log(db, actor=user, action="update", target_type="activity",
              target_id=activity_id, target_label=act.title,
              activity_id=activity_id,
              summary=f"添加活动管理者：{target.name}（{target.student_id}）")
    db.commit()
    return {"ok": True, "id": row.id}


@router.patch("/activities/{activity_id}/managers/{user_id}/duties")
def set_manager_duties(activity_id: str, user_id: str, body: DutiesBody,
                       db: OrmSession = Depends(db_session),
                       user: User = Depends(require_manager)):
    """给某位管理者分工。只影响通知发给谁，不限制他能做什么。"""
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    row = (db.query(ActivityManager)
           .filter(ActivityManager.activity_id == activity_id,
                   ActivityManager.user_id == user_id).first())
    if row is None:
        raise HTTPException(404, "该用户不在本活动的管理者名单中")
    unknown = [d for d in body.duties if d not in ActivityManager.DUTIES]
    if unknown:
        raise HTTPException(400, f"未知的分工：{'、'.join(unknown)}")
    row.duties = list(dict.fromkeys(body.duties))
    target = db.get(User, user_id)
    labels = "、".join(ActivityManager.DUTIES[d] for d in row.duties)
    audit_log(db, actor=user, action="update", target_type="activity",
              target_id=activity_id, target_label=act.title,
              activity_id=activity_id,
              summary=f"{target.name if target else user_id} 的分工改为"
                      f"{labels or '全部通知'}")
    db.commit()
    return {"ok": True, "duties": row.duties}


@router.delete("/activities/{activity_id}/managers/{user_id}")
def remove_activity_manager(activity_id: str, user_id: str,
                            db: OrmSession = Depends(db_session),
                            user: User = Depends(require_manager)):
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    if user_id == user.id:
        raise HTTPException(400, "不能移除自己的管理权限；"
                                 "如需退出管理，请由其他管理者操作")
    target = db.get(User, user_id)
    remove_manager(db, activity_id, user_id, act.created_by)
    audit_log(db, actor=user, action="update", target_type="activity",
              target_id=activity_id, target_label=act.title,
              activity_id=activity_id,
              summary=f"移除活动管理者：{target.name if target else user_id}")
    db.commit()
    return {"ok": True}


# ======================= 志愿者通知 =======================

class NotifyLink(BaseModel):
    name: str = ""
    url: str = ""


class NotifyBody(BaseModel):
    # all 全部志愿者 / positions 指定岗位 / not_checked_in 指定岗位里还没到岗的
    scope: str = "all"
    position_ids: list[str] = Field(default_factory=list)
    title: str = Field(max_length=128)
    content: str
    need_ack: bool = False  # 要求志愿者点「我已知悉」
    file_ids: list[str] = Field(default_factory=list, max_length=5)  # 先经 notify-files 上传
    links: list[NotifyLink] = Field(default_factory=list)


NOTIFY_LINK_MAX = 5
NOTIFY_LINK_NAME_MAX = 20
NOTIFY_LINK_URL_MAX = 500
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I)
_HTTP_URL = re.compile(r"^https?://\S+$", re.I)


def _notify_links(links: list[NotifyLink]) -> list[dict]:
    """发通知带的链接：名称选填（不填叫「链接 N」），网址只收 http/https。

    没写开头的补 https://：管理者常直接贴「wj.qq.com/…」。别的协议一律不收：
    javascript: 之类在志愿者那边点开就是在他的浏览器里执行脚本。
    """
    if len(links) > NOTIFY_LINK_MAX:
        raise HTTPException(400, f"链接最多 {NOTIFY_LINK_MAX} 个")
    out = []
    for i, link in enumerate(links, 1):
        url, name = link.url.strip(), link.name.strip()
        if not url:
            raise HTTPException(400, f"请填写第 {i} 个链接的网址")
        if not _SCHEME.match(url):
            url = "https://" + url
        if not _HTTP_URL.match(url) or len(url) > NOTIFY_LINK_URL_MAX:
            raise HTTPException(400, f"第 {i} 个链接的网址需以 http:// 或 https:// 开头")
        if len(name) > NOTIFY_LINK_NAME_MAX:
            raise HTTPException(400, f"第 {i} 个链接的名称最多 {NOTIFY_LINK_NAME_MAX} 字")
        out.append({"name": name or f"链接 {i}", "url": url})
    return out


def _notify_files(db: OrmSession, act: Activity, ids: list[str]) -> list[dict]:
    """发通知带的附件：只认本活动经 notify-files 传上来的文件。

    传上来时 owner_id 是活动 id，随通知发出后改成这次发送的编号；定时任务
    按这个区分哪些传了没发（见 scheduled.purge_unsent_notify_files）。
    """
    send_id = uid("snd")
    out = []
    for i in dict.fromkeys(ids):
        a = db.get(Attachment, i)
        if a is None or a.owner_type != "notify" or a.activity_id != act.id:
            raise HTTPException(400, "附件不存在，请重新上传")
        # 已随别的通知发出的附件不再认：owner_id 一改，定时任务就不清它了
        if a.owner_id != act.id:
            raise HTTPException(400, "附件已随之前的通知发出，请重新上传")
        a.owner_id = send_id
        out.append({"id": a.id, "title": a.title, "size": a.size})
    return out


@router.post("/activities/{activity_id}/notify")
def notify_volunteers(activity_id: str, body: NotifyBody,
                      db: OrmSession = Depends(db_session),
                      user: User = Depends(require_manager)):
    """向该活动 status=enrolled 的报名者发送自定义通知。

    scope=positions：只发选中的那几个岗位上的人；scope=not_checked_in：同样
    按岗位选人，再去掉已经在那个岗位所属场次签过到的。普通岗位各自带一个
    场次，所以「按岗位」就够了：管理者想通知的是「东门引导那几个人」，
    不是「某一场的所有人」。Mock 模式下消息落 notifications 表。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    title, content = body.title.strip(), body.content.strip()
    if not title:
        raise HTTPException(400, "请填写通知标题")
    if not content:
        raise HTTPException(400, "请填写通知内容")
    if body.scope not in ("all", "positions", "not_checked_in"):
        raise HTTPException(400, "通知范围不合法")
    links = _notify_links(body.links)
    rows = (db.query(Enrollment)
            .filter(Enrollment.activity_id == act.id,
                    Enrollment.status == "enrolled"))
    if body.scope != "all":
        if not body.position_ids:
            raise HTTPException(400, "请选择岗位")
        known = {p.id for g in act.main_shifts() for p in g.positions}
        if not set(body.position_ids) <= known:
            raise HTTPException(400, "所选岗位不属于该活动")
        rows = rows.filter(Enrollment.position_id.in_(body.position_ids))
    rows = rows.all()
    if body.scope == "not_checked_in":
        # 一个人报了两个岗位、只到了一个的话，没到的那个照样催他
        checked = {(r[0], r[1]) for r in
                   db.query(CheckinRecord.shift_id, CheckinRecord.user_id)
                   .filter(CheckinRecord.activity_id == act.id).all()}
        rows = [e for e in rows if (e.shift_id, e.user_id) not in checked]
    users = rows_by_id(db, User, (e.user_id for e in rows))
    users = list(users.values())
    # 没人可发时不动附件：标成已发送的附件定时任务不再清，会一直留在磁盘上
    if not users:
        raise HTTPException(400, "所选范围内没有可通知的志愿者")
    files = _notify_files(db, act, body.file_ids)
    if files:
        # 企业微信推送带不了文件，正文里说一声去平台下载
        content += (f"\n\n附件：{'、'.join(f['title'] for f in files)}"
                    "（请在平台「消息通知」里下载）")
    # 企业微信卡片里的字点不了也选不中，推送只列链接名称，点开卡片进「消息通知」
    # 去点（见 msgcenter._link_for）；站内消息卡片上每个链接一个按钮，不必再写一遍
    push_suffix = (f"\n\n链接：{'、'.join(x['name'] for x in links)}"
                   "（请点开本消息，在平台「消息通知」里打开）") if links else ""
    batch_id = uid("bat") if body.need_ack else None
    for u in users:
        msgcenter.send_user(db, u, "custom", title=title, content=content,
                        data={"activity_id": act.id, "files": files, "links": links,
                              # 正文是管理者自己写的，里面的网址站内可点（见 msgcenter.LINKIFY）
                              msgcenter.LINKIFY: True},
                        need_ack=body.need_ack, batch_id=batch_id,
                        push_suffix=push_suffix)
    n = len(users)
    audit_log(db, actor=user, action="update", target_type="notify",
              target_id=act.id, target_label=act.title,
              activity_id=act.id,
              summary=f"向 {n} 位志愿者发送通知：{title}"
                      + (f"（附件 {len(files)} 个）" if files else "")
                      + (f"（链接 {len(links)} 个）" if links else "")
                      + ("（要求签收）" if body.need_ack else ""))
    db.commit()
    return {"ok": True, "count": n, "batch_id": batch_id}


@router.get("/activities/{activity_id}/notify-batches")
def notify_batches(activity_id: str, db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """需要签收的群发批次及其签收情况。

    催签收的通知（ack_reminder）不进人数口径，只累计催办次数——
    催一次就多一条待签收的话，5 个人的批次催一轮会显示成 10 条。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    # 该活动报名者收到的、要求签收的通知，按批次聚合
    member_ids = [r[0] for r in db.query(Enrollment.user_id)
                  .filter(Enrollment.activity_id == act.id).distinct().all()]
    if not member_ids:
        return []
    rows = (db.query(Notification)
            .filter(Notification.batch_id.isnot(None),
                    (Notification.need_ack.is_(True))
                    | (Notification.template_key == "ack_reminder"),
                    Notification.user_id.in_(member_ids))
            .order_by(Notification.created_at.desc()).all())
    batches: dict[str, dict] = {}
    for n in rows:
        # 志愿者往往同时报了好几个活动，只认属于本活动的那些批次，
        # 否则这里会把别的活动的未签收名单（姓名+学号）摊给本活动管理者
        if str((n.data or {}).get("activity_id") or "") != act.id:
            continue
        b = batches.setdefault(n.batch_id, {
            "batch_id": n.batch_id, "title": n.title,
            "created_at": iso(n.created_at), "total": 0, "acked": 0,
            "reminded": 0, "last_remind_at": None, "pending": [],
            "_rounds": set()})
        if n.template_key == "ack_reminder":
            # 一轮催办给几个人就有几条，按轮次去重才是「催了几次」
            b["_rounds"].add(str((n.data or {}).get("remind_round") or n.id))
            b["reminded"] = len(b["_rounds"])
            b["last_remind_at"] = max(b["last_remind_at"] or "",
                                      iso(n.created_at))
            continue
        b["title"] = n.title          # 以原通知的标题为准
        b["created_at"] = iso(n.created_at)
        b["total"] += 1
        if n.acked_at:
            b["acked"] += 1
        else:
            u = db.get(User, n.user_id)
            if u is not None:
                b["pending"].append({"name": u.name, "student_id": u.student_id})
    for b in batches.values():
        b.pop("_rounds", None)
    return list(batches.values())


@router.post("/notify-batches/{batch_id}/remind")
def remind_batch(batch_id: str, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """一键提醒未签收的志愿者：催他们回去把原通知签掉。

    催办本身**不是**待签收通知——原来那条才是。否则催一次就多一条待办，
    5 个人的批次催一轮变成 10 条，谁也说不清还剩几个人没回。
    """
    pending = (db.query(Notification)
               .filter(Notification.batch_id == batch_id,
                       Notification.need_ack.is_(True),
                       Notification.acked_at.is_(None)).all())
    if not pending:
        raise HTTPException(400, "该批通知已全部签收，无需提醒")
    first = pending[0]
    activity_id = str((first.data or {}).get("activity_id") or "")
    if activity_id:
        ensure_activity_manager(db, user, activity_id)
    elif not user.is_admin():
        raise HTTPException(403, "无法确认该批通知所属活动，请由管理员操作")
    round_id = uid("rnd")
    users = rows_by_id(db, User, (n.user_id for n in pending))
    for n in pending:
        u = users.get(n.user_id)
        if u is None:
            continue
        msgcenter.send_user(db, u, "ack_reminder", title=n.title,
                        data={"activity_id": activity_id,
                              "remind_round": round_id,
                              "ack_of": n.id},
                        batch_id=batch_id)
    audit_log(db, actor=user, action="update", target_type="notify",
              target_id=batch_id, target_label=first.title,
              activity_id=activity_id or None,
              summary=f"提醒 {len(pending)} 位未签收志愿者：{first.title}")
    db.commit()
    return {"ok": True, "count": len(pending)}


# ======================= 报名名单 =======================

def _shift_days(g: Shift) -> list[str]:
    """这一场有时段的那几天（YYYY-MM-DD，去重按先后）。

    名单按日期筛的就是它：选了 10-17，看到的是那天有时段的岗位上的人。
    """
    return sorted({p.start_time.date().isoformat() for p in g.periods})


def _roster_payload(db: OrmSession, act: Activity, shifts: list[Shift],
                    occ: logic.Occupancy) -> dict:
    """这几个服务场次的名单：三组人 + 问卷题目 + 岗位清单 + 人员变动流水。

    给一场就是那一场，给全部服务场次就是整个活动一张名单，字段口径相同。
    每行都带所属场次与时段：整张名单混着十几个岗位，光有岗位名认不出
    「上午那个引导岗」和「下午那个引导岗」。

    三组名单先都取出来，再一次性取用户、评分与人数。一行一条 SQL 的话，
    29 个人的名单就是 88 条（实测），而这里只需要个位数——名单端点是
    这一页最重的请求。
    """
    shift_ids = [g.id for g in shifts]
    by_shift = {g.id: g for g in shifts}
    # (场次, 人) 两级：一个人报了两个岗位，到了一个没到另一个，名单上
    # 要分别显示
    checked = {(r[0], r[1]) for r in
               db.query(CheckinRecord.shift_id, CheckinRecord.user_id)
               .filter(CheckinRecord.shift_id.in_(shift_ids or [""])).all()}
    # 即选即得的报名问卷答案挂在报名记录上；筛选活动的在「报名申请」那张表里看
    questions = [] if act.is_screened() else (
        db.query(FormQuestion).filter(FormQuestion.activity_id == act.id)
        .order_by(FormQuestion.sort).all())

    def rows_of(status):
        return (db.query(Enrollment)
                .filter(Enrollment.shift_id.in_(shift_ids or [""]),
                        Enrollment.status == status)
                .order_by(Enrollment.joined_at).all())

    groups = {
        "enrolled": rows_of("enrolled"),
        # 退选记录只看最近退出的 20 条：整个活动一张名单，全列出来会把页面撑满。
        # 按退出时间排，不按报名时间：报名早、刚退出的人要排在最前。
        # 没记退出时间的老记录放最后，彼此之间按报名时间倒序
        "cancelled": (db.query(Enrollment)
                      .filter(Enrollment.shift_id.in_(shift_ids or [""]),
                              Enrollment.status == "cancelled")
                      .order_by(Enrollment.cancelled_at.desc().nulls_last(),
                                Enrollment.joined_at.desc())
                      .limit(20).all()),
        "waitlist": (db.query(Enrollment)
                     .filter(Enrollment.shift_id.in_(shift_ids or [""]),
                             Enrollment.status.in_(("waitlisted",
                                                    "pending_confirm")))
                     .order_by(Enrollment.joined_at).all()),
    }
    everyone = [e for rows_ in groups.values() for e in rows_]
    users = {u.id: u for u in db.query(User).filter(
        User.id.in_({e.user_id for e in everyone})).all()}
    pos_by_id = {p.id: p for g in shifts for p in g.positions}
    days_by_shift = {g.id: _shift_days(g) for g in shifts}
    scores = scoring.briefs(db, [e.user_id for e in everyone])
    attachments = answer_attachments(db, act.id) if questions else {}

    def user_row(e: Enrollment) -> dict:
        u = users[e.user_id]
        st = pos_by_id.get(e.position_id) if e.position_id else None
        g = by_shift[e.shift_id]
        return {
            "enrollment_id": e.id,
            "answers": (answers_out(questions, e.answers, attachments)
                        if questions else []),
            "user": {"id": u.id, "name": u.name, "student_id": u.student_id,
                     "college": u.college, "gender": u.gender, "phone": u.phone,
                     "wechat": u.wechat, "grade": u.grade, **scores.get(u.id, {})},
            "position_id": e.position_id,
            "position_name": st.name if st else "",
            "position_group": st.group_name if st else "",
            "shift_id": g.id,
            "shift_name": g.name,
            "needs_assign": g.needs_assign(),
            "time_text": g.span_text(),
            "days": days_by_shift[g.id],
            "is_leader": e.is_leader,
            "leader_willing": e.leader_willing,
            "assign_forced": e.assign_forced,
            "allow_reassign": e.allow_reassign,
            "source": e.source,
            "joined_at": iso(e.joined_at),
            "checked_in": (g.id, u.id) in checked,
            "confirm_deadline": iso(e.confirm_deadline),
            "status": e.status,
            "cancel_type": e.cancel_type,
            "cancelled_at": iso(e.cancelled_at),
        }

    waitlist, seen = [], defaultdict(int)
    for e in groups["waitlist"]:
        row = user_row(e)
        # 队列按岗位分，名次也要按岗位算（口径同 logic.waitlist_position）：
        # 排在「引导岗」第一位的人不该因为「检录岗」前面有两个人被告知第 3 位
        key = (e.shift_id, e.position_id or "")
        seen[key] += 1
        row["queue_position"] = seen[key]
        waitlist.append(row)
    # 从候补里退出的人，报名记录上和正常退选一样记 cancel_type=normal，
    # 只有人员变动流水分得开（quit_queue）。口径照流水，老记录也认得出来
    cancelled_ids = [e.id for e in groups["cancelled"]]
    quit_queue = {tid for (tid,) in (
        db.query(AuditLog.target_id)
        .filter(AuditLog.activity_id == act.id,
                AuditLog.action == "quit_queue",
                AuditLog.target_type == "enrollment",
                AuditLog.target_id.in_(cancelled_ids)).all())} if cancelled_ids else set()
    # 人员变动流水：活动前一天少了几个人，得看得见是谁、什么时候退的
    changes = (db.query(AuditLog)
               .filter(AuditLog.activity_id == act.id,
                       AuditLog.action.in_(tuple(logic.ROSTER_ACTIONS)))
               .order_by(AuditLog.created_at.desc()).limit(30).all())
    return {
        "questions": [q.out() for q in questions],
        "roster_changes": [{
            "action": c.action,
            "action_label": logic.ROSTER_ACTIONS.get(c.action, c.action),
            "who": c.actor_name, "summary": c.summary,
            "created_at": iso(c.created_at),
        } for c in changes],
        "positions": [_roster_position(p, by_shift[p.shift_id], occ,
                                       days_by_shift[p.shift_id])
                      for g in shifts for p in sorted(g.positions,
                                                      key=lambda s: s.sort)],
        "enrolled": [user_row(e) for e in groups["enrolled"]],
        "waitlist": waitlist,
        "cancelled": [{**user_row(e), "quit_queue": e.id in quit_queue}
                      for e in groups["cancelled"]],
        "checked_in_count": len(checked),
    }


def _roster_position(p: Position, g: Shift, occ: logic.Occupancy,
                     days: list[str]) -> dict:
    """名单上的一个岗位：筛选、调岗、补招、发通知、导出问卷都从这一份里挑。

    普通岗位一岗一场，时段就是它自己的；统一分配的几个岗位共用一场的时段。
    所以每一项都带上所属场次与「是不是统一分配」，按岗位选人时不必再回到
    场次那一层对。占位岗位的已报名按整场数（同 Shift.placeholder）。
    """
    return {
        "id": p.id, "name": p.name, "quota": p.quota,
        "location": p.location,
        "needs_leader": p.needs_leader,
        # 组长人数与「按意愿自动设组长」整组一份，保存时就对齐到全组了
        # （见 _sync_group_leader_setup），这里照岗位上记的发
        "leader_count": p.leader_count,
        "leader_auto": p.leader_auto,
        "group_name": p.group_name,
        "is_placeholder": p.is_placeholder,
        "requirement_desc": p.requirement_desc() or "不限",
        "enrolled": (occ.shift_enrolled(g.id) if p.is_placeholder
                     else occ.position_enrolled(p.id)),
        "shift_id": g.id,
        "shift_name": g.name,
        "needs_assign": g.needs_assign(),
        "time_text": g.span_text(),
        "days": days,
    }


def _roster_shift(act: Activity, g: Shift, occ: logic.Occupancy,
                  queued: set[str]) -> dict:
    """名单上这一场的概况：名额、此刻的候补状态。

    queued 是此刻队列里还有人（含待确认转正）的场次。队列里没人就不说「候补为什么
    不顶上」：没人排过的岗位会列出一长串「已开始，候补已自动结束」；开场时候补
    已自动结束的，队列已经空了，去向在退选记录里记成「未能递补」，不必再挂一条。
    """
    return {"id": g.id, "name": g.name, "time_text": g.span_text(),
            "capacity": g.total_capacity(), "needs_assign": g.needs_assign(),
            "mode": g.mode, "mode_label": g.mode_label(),
            "occupied": occ.shift_occupied(g.id),
            "activity_id": act.id, "activity_title": act.title,
            "start_time": iso(g.start_time),
            "days": _shift_days(g),
            # 候补为什么此刻不会自动顶上；空串 = 照常递补
            "auto_promote_stop": (_promote_stop_reason(g)
                                  if g.id in queued else "")}


def _queued_shifts(db: OrmSession, shift_ids: list[str]) -> set[str]:
    """这几场里此刻有人在排候补的（含待确认转正）。"""
    if not shift_ids:
        return set()
    rows = (db.query(Enrollment.shift_id)
            .filter(Enrollment.shift_id.in_(shift_ids),
                    Enrollment.status.in_(("waitlisted", "pending_confirm")))
            .distinct().all())
    return {r[0] for r in rows}


@router.get("/activities/{activity_id}/roster")
def activity_roster(activity_id: str, db: OrmSession = Depends(db_session),
                    user: User = Depends(require_manager)):
    """整个活动一张名单：全部服务场次的已报名、候补与退选记录。

    管理者看的是「这个活动有哪些人」，而不是「这一场有哪些人」：一个活动
    十几个岗位，按岗位各取一次就是十几个请求，页面要等最慢的那一个，想
    按日期或岗位看还得自己在几张表之间对。筛选（岗位、日期、状态）在前端
    做——人都在这一份里了，再按条件回后端等于让人多等一趟。
    """
    ensure_activity_manager(db, user, activity_id)
    act = _act(db, activity_id)
    # Activity.shifts 的关系就按（时段开始, sort）排好了：岗位清单与各场次
    # 因此是按时间先后排的，前端不必再排一遍
    shifts = act.main_shifts()
    occ = logic.Occupancy(db, act.id)
    out = _roster_payload(db, act, shifts, occ)
    queued = _queued_shifts(db, [g.id for g in shifts])
    out["shifts"] = [_roster_shift(act, g, occ, queued) for g in shifts]
    out["excused"] = _excused_rows(db, act)
    return out


def _excused_rows(db: OrmSession, act: Activity) -> list[dict]:
    """此刻还请着假的培训/彩排报名：一人一场一行，按培训时间、请假时间排。

    销了假的人不在这里（请假、销假的经过在人员变动里）。岗位是本人报的服务
    岗位：名单按岗位筛时，管理者要看的是「这个组里谁不来培训」，所以每行带上
    这些岗位的 id；日期按培训那天算。
    """
    trainings = {g.id: g for g in act.trainings()}
    rows = (db.query(Enrollment, User)
            .join(User, Enrollment.user_id == User.id)
            .filter(Enrollment.shift_id.in_(list(trainings) or [""]),
                    Enrollment.status == "enrolled",
                    Enrollment.excused.is_(True))
            .all())
    rows.sort(key=lambda x: (trainings[x[0].shift_id].start_time or datetime.max,
                             x[0].excused_at or datetime.max))
    posts = logic.service_posts(db, act.id, [u.id for _, u in rows])
    out = []
    for e, u in rows:
        g = trainings[e.shift_id]
        mine = posts.get(u.id, [])
        out.append({
            "enrollment_id": e.id,
            "user": {"id": u.id, "name": u.name, "student_id": u.student_id},
            "shift_id": g.id, "shift_name": g.name,
            "kind_label": g.kind_label(), "time_text": g.span_text(),
            "days": _shift_days(g),
            "position_ids": [pid for pid, _ in mine if pid],
            "position_name": logic.service_posts_text(mine),
            "excused_at": iso(e.excused_at),
            "excuse_reason": e.excuse_reason,
        })
    return out


@router.get("/shifts/{shift_id}/roster")
def roster(shift_id: str, db: OrmSession = Depends(db_session),
           user: User = Depends(require_manager)):
    """一个场次的名单。统一分配那一场的分配面板按它看人。"""
    g = _shift(db, shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = db.get(Activity, g.activity_id)
    occ = logic.Occupancy(db, act.id)
    out = _roster_payload(db, act, [g], occ)
    out["shift"] = _roster_shift(act, g, occ, _queued_shifts(db, [g.id]))
    out["auto_promote_stop"] = out["shift"]["auto_promote_stop"]
    return out


def _promote_stop_reason(g: Shift) -> str:
    """名单页上告诉管理者：这一场的候补此刻为什么不会自动顶上。空串 = 照常递补。

    普通岗位自带场次，对管理者来说它就是一个岗位，所以话里不提「场次」。
    """
    word = _shift_word(g)
    if now() >= g.start_time:
        return f"{word}已开始，候补已自动结束，需要补人请用补招"
    if g.enroll_paused:
        return "报名暂停中，候补暂不顶上，恢复报名时按顺序补齐空位"
    paused = [p.name for p in g.positions if p.enroll_paused]
    if paused:
        return f"岗位{'、'.join(paused)}暂停中，恢复时按顺序补齐"
    return ""


def _status_label(enr: Enrollment) -> str:
    return {"enrolled": "已报名", "waitlisted": "候补中",
            "pending_confirm": "待确认转正", "cancelled": "已取消",
            "applied": "申请中"}.get(enr.status, enr.status)


@router.post("/enrollments/{enrollment_id}/promote")
def promote_manually(enrollment_id: str, db: OrmSession = Depends(db_session),
                     user: User = Depends(require_manager)):
    """管理者手动为候补开确认窗。

    暂停报名时候补不会自动顶上（见 enroll_logic.promotion_blocked），
    要不要补人由负责人判断，但来不来仍由本人定：和自动递补一样开确认窗
    （2 小时、夜间不计时，不晚于场次开始，见 enroll_logic.promote_confirm_deadline）。
    只在开场前可用。
    """
    enr = db.get(Enrollment, enrollment_id)
    if enr is None:
        raise HTTPException(404, "报名记录不存在")
    ensure_activity_manager(db, user, enr.activity_id)
    ensure_not_finished(_act(db, enr.activity_id))
    if enr.status != "waitlisted":
        raise HTTPException(409, "该记录不在候补队列中")
    g = _shift(db, enr.shift_id)
    # 开场后不再转正候补：开场后才接到通知的人多半赶不上，要补人用补招
    if now() >= g.start_time:
        raise HTTPException(409, "场次已开始，不能再转正候补；需要补人请用补招")
    position = db.get(Position, enr.position_id) if enr.position_id else None
    db.commit()          # 还连接再排锁，理由同 enroll
    with shift_lock(db, g.id):
        # 锁外看到的「候补中」可能已经旧了：另一位管理者刚转正过，或者本人
        # 刚退出了队列。不重读的话会给一个已经不在队里的人再开一次确认窗
        db.refresh(enr)
        if enr.status != "waitlisted":
            raise HTTPException(409, f"该记录已被处理（当前状态：{_status_label(enr)}），请刷新")
        if not logic.has_room(db, g, position):
            where = f"岗位「{position.name}」" if position else f"场次「{g.name}」"
            raise HTTPException(409, f"{where}没有空余名额，"
                                     f"如确需增加请先调整名额")
        target = db.get(User, enr.user_id)
        logic.start_confirm(db, enr, g)
        audit_log(db, actor=user, action="update", target_type="enrollment",
                  target_id=enr.id, target_label=target.name,
                  activity_id=enr.activity_id,
                  summary=f"手动为 {target.name} 开候补转正确认窗"
                          f"（{position.name if position else g.name}）")
        db.commit()
    return {"ok": True, "status": enr.status,
            "confirm_deadline": iso(enr.confirm_deadline),
            "confirm_hours": rules.PROMOTE_CONFIRM_HOURS,
            "confirm_quiet": [rules.PROMOTE_QUIET_START, rules.PROMOTE_QUIET_END]}


class LeaderBody(BaseModel):
    is_leader: bool = True


@router.post("/enrollments/{enrollment_id}/leader")
def set_leader(enrollment_id: str, body: LeaderBody,
               db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    """指定或取消组长。一键分配会在方案里建议几位（愿任组长、报名最早的），
    也要管理者发布时经这里设上。

    一个组要几位组长由岗位上的「组长人数」定（见 logic.group_leader_count）：
    还没满就直接加；只要一位时再指定新人就是换人，原组长当场卸任——这是
    管理者点下去的本意，再让他先取消一次是多一步。要好几位时满了就拦下来，
    否则「换掉谁」只有系统知道，导出表和大屏上会冒出一个管理者没选的人。

    取消时记一笔 leader_unset：自动设组长的组里，不记的话刚撤掉的人下一秒
    就被按意愿补回去。手动取消也不触发补位，只照旧提醒空缺。
    """
    enr = db.get(Enrollment, enrollment_id)
    if enr is None:
        raise HTTPException(404, "报名记录不存在")
    ensure_activity_manager(db, user, enr.activity_id)
    ensure_not_finished(_act(db, enr.activity_id))
    if enr.status != "enrolled":
        raise HTTPException(409, "只有正式报名的志愿者才能担任组长")
    if not enr.position_id:
        raise HTTPException(409, "该志愿者还没有岗位，请先分配岗位")
    position = db.get(Position, enr.position_id)
    siblings = logic.group_positions(db, position)
    if not logic.group_needs_leader(siblings):
        raise HTTPException(409, f"岗位「{position.name}」所在的组未设置组长，"
                                 f"请先在岗位设置中勾选「需要组长」")
    target = db.get(User, enr.user_id)

    want = logic.group_leader_count(siblings)
    if body.is_leader:
        others = [x for x in logic.group_leaders(db, position) if x.id != enr.id]
        previous = []
        if len(others) >= want:
            if want > 1:
                raise HTTPException(409, f"本组已有 {want} 位组长，"
                                         f"请先取消一位组长的设置。")
            previous = others
        for row in previous:
            row.is_leader = False
        enr.is_leader = True
        # 管理者亲手指定的人，之后的自动补位不该再跳过他
        enr.leader_unset = False
        was = "、".join(db.get(User, r.user_id).name for r in previous)
        scope = logic.leader_scope_label(siblings, position)
        summary = (f"指定 {target.name} 为「{scope}」组长"
                   + (f"（原组长 {was} 卸任）" if was else ""))
        msgcenter.send_user(db, target, "leader_appointed",
                        activity=db.get(Activity, enr.activity_id).title,
                        position=scope,
                        position_time=position.time_text(),
                        position_loc=position.place(),
                        leader_task=(logic.group_leader_task(siblings)
                                     or "请与负责人确认"))
    else:
        enr.is_leader = False
        enr.leader_unset = True
        summary = f"取消 {target.name} 的岗位「{position.name}」组长身份"

    audit_log(db, actor=user, action="update", target_type="enrollment",
              target_id=enr.id, target_label=target.name,
              activity_id=enr.activity_id, summary=summary)
    db.commit()
    # 管理者刚撤掉一位，这时补位会把他的决定在下一秒顶回去：只提醒还缺人
    if not body.is_leader:
        logic.on_leader_vacated(db, position.id, refill=False)
        db.commit()
    return {"ok": True, "is_leader": enr.is_leader}


# ======================= 一键分配 =======================

class PreviewBody(BaseModel):
    # 跨场次连续性：本活动其它场次已排过同名岗位的人，优先还待在那个岗位
    continuity: bool = True


@router.post("/shifts/{shift_id}/assign/preview")
def assign_preview(shift_id: str, body: PreviewBody,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    g = _shift(db, shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    try:
        return assign.preview(db, g, continuity=body.continuity)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


IMPORT_MAX_BYTES = 5 * 1024 * 1024


@router.post("/shifts/{shift_id}/assign/import")
async def assign_import(shift_id: str, file: UploadFile = File(...),
                        db: OrmSession = Depends(db_session),
                        user: User = Depends(require_manager)):
    """导入排班：把改好的排班表读成一份方案，不落库（见 assign.plan_from_workbook）。"""
    g = _shift(db, shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    ensure_not_finished(_act(db, g.activity_id))
    data = await file.read(IMPORT_MAX_BYTES + 1)
    if len(data) > IMPORT_MAX_BYTES:
        raise HTTPException(413, "文件过大（排班表一般不超过 5 MB）")
    try:
        return assign.plan_from_workbook(db, g, data)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


class ApplyPlanBody(BaseModel):
    plan: list[dict]
    source: str = "assign"


@router.post("/shifts/{shift_id}/assign/apply")
def assign_apply(shift_id: str, body: ApplyPlanBody, bg: BackgroundTasks,
                 db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    g = _shift(db, shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    ensure_not_finished(_act(db, g.activity_id))
    if not body.plan:
        raise HTTPException(400, "空方案")
    notify_items: list[dict] = []
    db.commit()          # 还连接再排锁，理由同 enroll
    # 名额校验、落库、递补在同一把场次锁、同一个事务里：调岗把人从甲岗调走，
    # 甲岗的候补队首要马上顶上；分开提交的话，中间那一瞬放出来的位子会被
    # 新报名的人抢走，排着队的人反倒轮不上
    with shift_lock(db, g.id):
        logic.reload_shift(db, g)
        # 分岗位会连带同步各人的培训/彩排，那几场不在这把场次锁里：同一个人
        # 这时在别的岗位报名，两边都可能去插同一场培训。按人 id 排序拿用户锁，
        # 和批量录取的顺序一致
        ids = [it.get("enrollment_id") for it in body.plan
               if isinstance(it, dict) and it.get("enrollment_id")]
        for who in sorted({u for (u,) in db.query(Enrollment.user_id)
                           .filter(Enrollment.id.in_(ids or [""])).all()}):
            user_lock(db, who)
        try:
            result = assign.apply_plan(db, g, user, body.plan,
                                       source=body.source,
                                       notify_out=notify_items)
        except ValueError as exc:
            db.rollback()
            raise HTTPException(409, str(exc))
        result["promoted"] = logic.fill_vacancies(db, g)
        db.commit()
    # 各岗位的空位在闸门之外变了：作废计数器，下一个报名按数据库重新对齐
    for p in g.positions:
        invalidate_gates(g.id, p.id)
    if notify_items:
        bg.add_task(_notify_assignment_bg, notify_items)
    return result


# ======================= 跨岗位调岗 =======================

class MoveBody(BaseModel):
    position_id: str                 # 调到哪个岗位（可以在别的场次里）
    force: bool = False              # 名额、硬性条件这类提示仍要照调
    confirm_conflict: bool = False   # 时段冲突已经看过，照调


def _move_where(g: Shift, p: Position) -> str:
    """调岗的提示与留痕里怎么称呼落点：统一分配要说清是哪一场的哪个岗位。"""
    return f"{g.name}·{p.name}" if g.needs_assign() else p.name


@router.post("/enrollments/{enrollment_id}/move")
def move_enrollment(enrollment_id: str, body: MoveBody, bg: BackgroundTasks,
                    db: OrmSession = Depends(db_session),
                    user: User = Depends(require_manager)):
    """把一条正式报名调到另一个岗位上，可以跨场次。

    普通岗位各自带一个场次，所以「换岗位」就是换场次：名额、名单锁、候补
    队列、时段冲突都按场次算，两边都要动。统一分配场次内部换岗位不换场次，
    走的仍是一键分配那条路（assign.apply_plan）。

    管理者什么都能做，只是会收到提示：乙岗位名额不够、本人不满足硬性条件，
    都先回 409，勾「强制」再发就照调并记进留痕；与本人其它报名（含本活动
    别的岗位）时段重叠回 409（code=time_conflict），带 confirm_conflict 重发。
    调走之后甲岗位空出的位子按候补顺序递补。

    他在甲岗位签了到还没签退的，按调岗那一刻签退甲、签到乙，之后在乙的码上
    签退（见 checkin.carry_over_checkin）。
    """
    enr = db.get(Enrollment, enrollment_id)
    if enr is None:
        raise HTTPException(404, "报名记录不存在")
    ensure_activity_manager(db, user, enr.activity_id)
    act = _act(db, enr.activity_id)
    ensure_not_finished(act)
    if enr.status != "enrolled":
        raise HTTPException(409, f"只有正式报名的志愿者才能调岗"
                                 f"（当前状态：{_status_label(enr)}）")
    position = db.get(Position, body.position_id)
    if position is None:
        raise HTTPException(404, "岗位不存在")
    dst = _shift(db, position.shift_id)
    if dst.activity_id != act.id:
        raise HTTPException(400, "所选岗位不属于该活动")
    if position.id == enr.position_id:
        raise HTTPException(400, f"他已经在「{_move_where(dst, position)}」上了")
    src = _shift(db, enr.shift_id)
    u = db.get(User, enr.user_id)

    notify_items: list[dict] = []
    db.commit()          # 还连接再排锁，理由同 enroll
    if dst.id == src.id:
        # 同一场次内换岗位（统一分配）：名额、冲突都在这一场里算，一键分配
        # 那条路已经把校验、留痕、递补做齐了
        # 用户锁理由同一键分配：换岗会重新同步他的培训/彩排
        with shift_lock(db, src.id, user_id=enr.user_id):
            logic.reload_shift(db, src)
            try:
                result = assign.apply_plan(
                    db, src, user,
                    [{"enrollment_id": enr.id, "position_id": position.id,
                      "force": body.force}],
                    source="manual", notify_out=notify_items)
            except ValueError as exc:
                db.rollback()
                raise HTTPException(409, str(exc))
            moved_at = carry_over_checkin(db, enr.user_id, src, src, position, user)
            result["promoted"] = logic.fill_vacancies(db, src)
            db.commit()
        for p in src.positions:
            invalidate_gates(src.id, p.id)
        if notify_items:
            bg.add_task(_notify_assignment_bg, notify_items)
        result["checkin_moved_at"] = moved_at.strftime("%H:%M") if moved_at else ""
        return result

    # 跨场次：两把场次锁按 id 排序一起拿（shift_lock 自己排序，两个请求锁
    # 同一对场次时顺序一致，不会互相等成死锁），再加本人的用户锁——下面
    # 要判时段冲突，这个人可能正同时在别处报名
    reasons: list[str] = []
    with shift_lock(db, src.id, dst.id, user_id=enr.user_id):
        # 锁外看到的可能已经旧了：他刚自己退了选，或者别的管理者刚调过他
        db.refresh(enr)
        if enr.status != "enrolled" or enr.shift_id != src.id:
            raise HTTPException(409, "该记录已被处理，请刷新名单后重试")
        logic.reload_shift(db, src)
        logic.reload_shift(db, dst)
        live = (db.query(Enrollment)
                .filter(Enrollment.shift_id == dst.id,
                        Enrollment.user_id == enr.user_id,
                        Enrollment.id != enr.id,
                        Enrollment.status.in_(logic.ACTIVE)).first())
        if live is not None:
            raise HTTPException(409, f"{u.name} 在「{dst.name}」已有记录"
                                     f"（{_status_label(live)}），不能调过去")
        holder = dst.placeholder()
        if not logic.has_room(db, dst, position):
            reasons.append(f"「{position.name}」名额已满（上限{position.quota}人）")
        elif (holder is not None and position is not holder
                and not logic.has_room(db, dst, holder)):
            # 统一分配的名额记在占位岗位上，按整场数人：从别的场次调进来
            # 等于多占这一场一个位子
            reasons.append(f"「{dst.name}」名额已满（上限{holder.quota}人）")
        unmet = logic.unmet_requirements(u, position)
        if unmet:
            reasons.append(f"不满足「{position.name}」的条件：{'；'.join(unmet)}")
        if reasons and not body.force:
            raise HTTPException(409, f"{u.name}：{'；'.join(reasons)}。"
                                     f"确认调岗请勾选强制")
        # 时段冲突：要挪走的这条自己不算——甲、乙两个岗位时段压在一起时，
        # 他正是因为要离开甲才调过去的
        rows = [r for r in logic.active_rows(db, u) if r[0].id != enr.id]
        clashes = logic.dedupe_conflicts(logic.conflicts_among(
            rows, dst, logic.manual_partners(db, dst.id)))
        if clashes and not body.confirm_conflict:
            raise logic.conflict_error(
                f"{u.name} 调到「{_move_where(dst, position)}」后，"
                f"{logic.clash_phrase(clashes, act.id)}",
                clashes)
        if clashes:
            reasons.append(logic.clash_phrase(clashes, act.id))

        old = db.get(Position, enr.position_id) if enr.position_id else None
        from_label = _move_where(src, old) if old else src.name
        unwilling = not enr.allow_reassign
        # 前后在同一个岗位组里（组长管的是整组）：组长身份、撤过组长的标记都不动，
        # 也不按空缺处理。不然组长在组内调个岗，会先卸任再按意愿设回去（本人收到
        # 一条重复的「您已成为组长」），或者组长被换成组里别人
        same_group = (old is not None and position.id in
                      {p.id for p in logic.group_positions(db, old)})
        enr.shift_id = dst.id
        enr.position_id = position.id
        enr.assigned_at = now()
        enr.assigned_by = user.id
        enr.assign_forced = bool(reasons)
        if not same_group:
            # 组长跟着组：调到别的组就卸任，新组要不要他带队由负责人再指定。
            # 在原来那组被撤过组长不带到新组：新组照常可以按意愿自动设他
            enr.is_leader = False
            enr.leader_unset = False
        db.flush()
        moved_at = carry_over_checkin(db, enr.user_id, src, dst, position, user)
        if old is not None and not same_group:
            logic.on_leader_vacated(db, old.id)
        # 只对某些岗位生效的培训/彩排跟着人走（口径同 assign.apply_plan）：
        # 调去检录组之后，东门组那场彩排不该再叫他，检录组那场得叫上他。
        # 两边的培训/彩排并在一起传进去，不必查两遍
        attached = {s.id: s for s in logic.attached_shifts(db, src.id)}
        attached.update({s.id: s for s in logic.attached_shifts(db, dst.id)})
        logic.sync_attached(db, enr, list(attached.values()))
        # 调进一个按意愿自动设组长、又缺组长的组：他报名时愿意带队就当场设上
        if not same_group:
            logic.auto_leader_on_join(db, enr)
        to_label = _move_where(dst, position)
        audit_log(db, actor=user,
                  action="force_assign" if reasons else "assign_manual",
                  target_type="enrollment", target_id=enr.id,
                  target_label=u.name, activity_id=act.id,
                  summary=f"调岗 {u.name}（{u.student_id}）："
                          f"「{from_label}」→「{to_label}」"
                          + ("（本人不接受调剂）" if unwilling else "")
                          + (f"（强制：{'；'.join(reasons)}）" if reasons else ""),
                  changes=[{"field": "enrollment", "label": u.name,
                            "old": from_label, "new": to_label}])
        db.flush()
        # 甲岗位空出来的位子按候补顺序递补：和退选一样，位子不能悬着
        promoted = logic.fill_vacancies(db, src)
        # 调岗是管理者单方面定的，本人那边一点动静都没有：时间地点都可能
        # 换了，不告诉他等于让他照原来的安排去
        msgcenter.send_user(db, u, "position_moved", {"activity_id": act.id},
                            activity=act.title, position=position.name,
                            position_time=position.time_text(),
                            position_loc=position.place(),
                            old_position=from_label,
                            arrive_line=(MOVED_ARRIVE_LINE if moved_at
                                         else ARRIVE_LINE),
                            group_line=msgcenter.group_line(position))
        db.commit()
    # 两边各岗位的空位在闸门之外变了：作废计数器，下一个报名按数据库重新对齐
    for g in (src, dst):
        for p in g.positions:
            invalidate_gates(g.id, p.id)
    return {"ok": True, "enrollment_id": enr.id, "shift_id": dst.id,
            "position_id": position.id, "position_name": position.name,
            "promoted": promoted, "forced_reasons": reasons,
            "checkin_moved_at": moved_at.strftime("%H:%M") if moved_at else "",
            "summary": f"已把 {u.name} 调到「{to_label}」"
                       + (f"，原岗位递补 {promoted} 人" if promoted else "")
                       + (MOVED_SUMMARY.format(time=f"{moved_at:%H:%M}")
                          if moved_at else "")}


# 调岗通知里「怎么到岗」那一句：他在原岗位签着到时，系统已经替他接到新岗位上
ARRIVE_LINE = "请按新的时间地点到岗签到；"
MOVED_ARRIVE_LINE = "系统已按调岗时间为您签退原岗位、签到新岗位，服务结束时请扫新岗位的签到码签退；"
MOVED_SUMMARY = "；已于 {time} 签退原岗位、签到新岗位"


def _walkin_target(db: OrmSession, shift_id: str, user: User, body: dict):
    """补招前对整个场次的检查与解析，单个补招和批量补招共用。

    返回 (活动, 场次, 落点岗位, 占位岗位)。名额要按落点算：pick 模式下名额在
    岗位上，不传岗位一律判「满」，补招任何按岗位报名的场次都会被要求勾强制。
    截止后统一分配的场次没指定岗位就进「待分配」，名额按整场数。
    """
    g = _shift(db, shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _act(db, g.activity_id)
    # 还没上广场的活动一个人都报不进来，补招就等于绕过审批把名单先定下来：
    # 草稿、待审批、审批通过待发布的都不给补
    if act.is_unpublished():
        raise HTTPException(409, "活动还没有发布，不能现场补招；请先发布活动")
    # 培训/彩排跟着服务场次的报名走，自己不招人；要加人请加到服务场次、
    # 在那一场补招时勾上它（见 body 的 attached_ids）
    if g.is_attached():
        raise HTTPException(409, f"「{g.name}」是本活动的{g.kind_label()}，"
                                 f"不单独招人；请到服务场次补招，并勾选这一场")
    # 补招卡在「时长封账」而不是「活动结束」：现场漏登记的人事后才补进来，
    # 补进来才好给他记时长
    ensure_hours_editable(db, act)
    holder = g.placeholder()
    position = holder
    if body.get("position_id"):
        position = db.get(Position, body["position_id"])
        if position is None or position.shift_id != g.id:
            raise HTTPException(400, f"岗位不属于「{g.name}」")
    wanted = list(dict.fromkeys(body.get("attached_ids") or []))
    allowed = {s.id: s for s in logic.attached_shifts(
        db, g.id, position.id if position else None)}
    if any(aid not in allowed for aid in wanted):
        raise HTTPException(400, "所选培训/彩排不属于这个活动，或对这个岗位不生效")
    # 已经结束的不连带报上，口径同 sync_attached。页面上不给勾，这里兜住
    # 打开对话框之后才结束的那一场
    return act, g, position, holder, logic.bindable([allowed[aid] for aid in wanted])


def _walkin_plan(db: OrmSession, g: Shift, u: User, position, holder,
                 attached: list[Shift], *, confirm: bool, force: bool) -> dict:
    """在场次锁和这个人的用户锁里判断能不能把他补进来，不改库。

    结果四种之一：
    - {"block": 原因}：已在这一场里，怎么都加不了；
    - {"clash": [冲突说明], "clashes": [...]}：时段冲突，没确认；
    - {"full": [超额说明]}：名额已满，没勾强制；
    - {"extra": [要连带报上的培训/彩排], "reasons": [越过的提示]}：可以加。
    名额按库里当前的人数算：批量补招每加一个人就 flush 一次，后面的人看得见。
    """
    live = (db.query(Enrollment)
            .filter(Enrollment.shift_id == g.id, Enrollment.user_id == u.id)
            .filter(Enrollment.status.in_(logic.ACTIVE)).first())
    if live is not None:
        return {"block": f"在「{g.name}」已有记录（{_status_label(live)}）"}
    clashes: list[dict] = []
    clash_notes: list[str] = []
    # 本人全部有效报名查一次，这一场和勾上的培训/彩排都拿它比
    rows = logic.active_rows(db, u)
    hit = logic.conflicts_among(rows, g, logic.manual_partners(db, g.id))
    if hit:
        clashes += hit
        clash_notes.append(logic.clash_phrase(hit, g.activity_id))
    extra: list[Shift] = []
    for s in attached:
        if (db.query(Enrollment)
                .filter(Enrollment.shift_id == s.id, Enrollment.user_id == u.id)
                .first()) is not None:
            continue            # 已经在那场里了（比如之前连带报过），不重复加
        hit = logic.conflicts_among(rows, s)
        if hit:
            clashes += hit
            clash_notes.append(f"{s.kind_label()}「{s.name}」时段与"
                               f"{logic.conflict_message(hit, g.activity_id)}冲突")
        extra.append(s)
    if clashes and not confirm:
        return {"clash": clash_notes, "clashes": logic.dedupe_conflicts(clashes)}
    reasons: list[str] = []
    if not logic.has_room(db, g, position):
        reasons.append(f"「{position.name}」名额已满（上限{position.quota}人）"
                       if position is not None and position is not holder else
                       f"场次名额已满（上限{g.total_capacity()}人）")
    elif holder is not None and position is not holder \
            and not logic.has_room(db, g, holder):
        reasons.append(f"场次名额已满（上限{holder.quota}人）")
    if reasons and not force:
        return {"full": reasons}
    # 留痕与名单上的「强制」标记两样都算：都是管理者越过了一道提示
    return {"extra": extra, "reasons": reasons + clash_notes}


def _walkin_add(db: OrmSession, g: Shift, u: User, position, holder,
                extra: list[Shift], reasons: list[str], body: dict) -> Enrollment:
    """把这个人加进名单（连同勾上的培训/彩排），只改库、不留痕不通知。"""
    # 党校同学只能这样加进来：时长带「党校」标签，不进导出表、不计入本人累计
    source = hours_flow.PARTY_SCHOOL if body.get("party_school") else "admin"
    enr = Enrollment(id=uid("enr"), activity_id=g.activity_id, shift_id=g.id,
                     user_id=u.id, source=source, joined_at=now(),
                     status="enrolled",
                     allow_reassign=bool(body.get("allow_reassign", True)))
    if position is not None:
        enr.position_id = position.id
        enr.assigned_at = now()
        enr.assign_forced = bool(reasons)
    db.add(enr)
    for s in extra:
        # 与 sync_attached 连带报上的行同形：附属场次不设岗位
        db.add(Enrollment(id=uid("enr"), activity_id=g.activity_id,
                          shift_id=s.id, user_id=u.id, source=source,
                          status="enrolled", joined_at=now()))
    return enr


def _walkin_record(db: OrmSession, user: User, act: Activity, g: Shift, u: User,
                   sid: str, enr: Enrollment, position, holder,
                   extra: list[Shift], reasons: list[str]) -> None:
    """补招加进来之后的留痕和给本人的通知。"""
    also = "、".join(f"{s.kind_label()}「{s.name}」" for s in extra)
    audit_log(db, actor=user, action="force_assign" if reasons else "create",
              target_type="enrollment", target_id=enr.id,
              target_label=f"{u.name}", activity_id=g.activity_id,
              summary=f"补招 {u.name}（{sid}）至场次「{g.name}」"
                      + ("（党校同学）" if enr.source == hours_flow.PARTY_SCHOOL else "")
                      + (f"（连带报上{also}）" if extra else "")
                      + (f"（强制：{'；'.join(reasons)}）" if reasons else ""))
    # 补招是管理者单方面加进来的：不通知的话，本人那边一点动静都没有——
    # 不知道自己报了名，更不知道哪天要去哪儿。跟候补转正一样得告诉他。
    # 场次已经结束的是事后补登记，只告诉他补记上了，不叫他来
    data = {"activity_id": g.activity_id}
    if g.end_time <= now():
        msgcenter.send_user(db, u, "walkin_recorded", data, activity=act.title,
                            shift=g.volunteer_label(), time=g.span_text())
    else:
        msgcenter.send_user(
            db, u, "walkin_added", data, activity=act.title, shift=g.volunteer_label(),
            time=g.span_text(), loc=g.location or act.location or "待定",
            position_line=msgcenter.position_line(
                g.volunteer_label(),
                position.name if position is not holder
                else "待分配，岗位确定后另行通知"),
            attached="".join(f"{s.kind_label()}：{s.span_text()}"
                             f"（{s.location or act.location or '地点待定'}）\n"
                             for s in extra))


def _walkin_person(db: OrmSession, sid: str) -> tuple[User | None, str]:
    """按学号找补招对象，找不到或是老师时给出加不了的原因。"""
    u = resolve_student_id(db, sid)
    if u is None:
        return None, f"学号 {sid} 不存在"
    if u.user_type == "teacher":
        return None, "教师用户不参与志愿报名，无法补招"
    return u, ""


@router.post("/shifts/{shift_id}/add-walkin")
def add_walkin(shift_id: str, body: dict,
               db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    """管理员直接添加一名志愿者（现场补招）。

    名额超出拦一道，勾选强制才放行——补招是常规操作，不该顺手把场次搞超员；
    真要超也得是明确按下去的，且留痕。时段冲突先提示（code=time_conflict），
    管理者确认后带 confirm_conflict 重发，同样留痕。本活动另一个服务场次
    压在这一场上也一样只提示：志愿者自己报名时这种重叠硬拦，管理者知道
    现场怎么安排（上下半场轮换之类），确认了就照加。

    attached_ids：一并报上的培训/彩排（本场次下、对这个岗位生效的）。
    补招**不自动**连带：现场临时加进来的人，赶不赶得上培训、要不要去彩排，
    得负责人自己判断，所以只报勾上的那几场。它们的时段冲突一并提示。
    """
    act, g, position, holder, attached = _walkin_target(db, shift_id, user, body)
    sid = (body.get("student_id") or "").strip()
    u = resolve_student_id(db, sid)
    if u is None:
        raise HTTPException(404, f"学号 {sid} 不存在")
    if u.user_type == "teacher":
        raise HTTPException(400, "教师用户不参与志愿报名，无法补招")
    db.commit()          # 还连接再抢锁，理由同 enroll（routers/activities.py）
    # 连同这个人的用户锁：下面要判时段冲突，本人可能正同时在别的场次报名
    # （见 locks 的「用户锁」；先场次后用户，不会死锁）
    with shift_lock(db, g.id, user_id=u.id):
        plan = _walkin_plan(db, g, u, position, holder, attached,
                            confirm=bool(body.get("confirm_conflict")),
                            force=bool(body.get("force")))
        if "block" in plan:
            raise HTTPException(409, f"{u.name} {plan['block']}")
        if "clash" in plan:
            raise logic.conflict_error(f"{u.name}：{'；'.join(plan['clash'])}",
                                       plan["clashes"])
        if "full" in plan:
            raise HTTPException(409, f"{u.name}：{'；'.join(plan['full'])}。"
                                     f"确认添加请勾选强制")
        extra, reasons = plan["extra"], plan["reasons"]
        enr = _walkin_add(db, g, u, position, holder, extra, reasons, body)
        _walkin_record(db, user, act, g, u, sid, enr, position, holder, extra, reasons)
        db.commit()
    return {"ok": True, "enrollment_id": enr.id, "forced_reasons": reasons,
            "attached": [s.id for s in extra]}


# 一次最多补招多少人：一批里的每个人都要在场次锁里拿一把用户锁、查一遍冲突，
# 人太多会让同场次的报名排很久
WALKIN_BATCH_MAX = 200
_SID_SPLIT = re.compile(r"[\s,，、;；]+")


@router.post("/shifts/{shift_id}/add-walkins")
def add_walkins(shift_id: str, body: dict,
                db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    """批量补招：一批学号补进同一个场次（岗位），弹窗里一个学号也走这里。

    student_ids：学号列表，每项里再按空白、逗号、顿号、分号拆开，去重保序。
    岗位、接受调剂、培训/彩排、党校同学、强制、确认冲突对整批统一生效，
    每个人的判断与单个补招（add_walkin）一样。

    preview=true 只预演：在同一把锁里照样逐个判断、逐个加进去（后面的人
    算名额时看得见前面的人），最后整个回滚，不留痕不通知。管理者看过
    逐个的结果再不带 preview 发一次，才真加；两次之间名单可能变了，
    所以真加的结果也逐个返回。

    逐个结果的 status：added（预演里是「能加」）、clash（时段冲突，没确认）、
    full（超名额，没勾强制）、error（加不了）。clash、full 的人不加，也不占名额。
    招募范围外的人不拦，在 message 里提示一句。
    """
    sids = list(dict.fromkeys(
        s for item in (body.get("student_ids") or []) if isinstance(item, str)
        for s in _SID_SPLIT.split(item) if s))
    if not sids:
        raise HTTPException(400, "请填写要补招的学号")
    if len(sids) > WALKIN_BATCH_MAX:
        raise HTTPException(400, f"一次最多补招 {WALKIN_BATCH_MAX} 人，请分批添加")
    act, g, position, holder, attached = _walkin_target(db, shift_id, user, body)
    preview = bool(body.get("preview"))
    confirm, force = bool(body.get("confirm_conflict")), bool(body.get("force"))

    items: list[dict] = []
    people: dict[str, User] = {}         # 学号 → 账号，只放找得到的
    seen: dict[str, str] = {}            # 账号 → 第一次出现的学号
    for sid in sids:
        u, why = _walkin_person(db, sid)
        item = {"student_id": sid, "name": u.name if u else "", "status": "error",
                "message": why}
        if u is not None:
            if u.id in seen:
                # 旧学号转接到新账号时，两个学号会落到同一个人身上
                item["message"] = f"与学号 {seen[u.id]} 是同一人"
            else:
                seen[u.id] = sid
                people[sid] = u
        items.append(item)

    added: list[str] = []
    db.commit()          # 还连接再抢锁，理由同 enroll（routers/activities.py）
    with shift_lock(db, g.id):
        # 用户锁按账号 id 排序依次拿：两批补招各拿一串人时顺序一致，
        # 不会互相等成环（场次锁在前，见 locks 的「用户锁」）
        for user_id in sorted(seen):
            user_lock(db, user_id)
        for item in items:
            u = people.get(item["student_id"])
            if u is None:
                continue
            plan = _walkin_plan(db, g, u, position, holder, attached,
                                confirm=confirm, force=force)
            if "block" in plan:
                item["message"] = plan["block"]
            elif "clash" in plan:
                item.update(status="clash", message="；".join(plan["clash"]))
            elif "full" in plan:
                item.update(status="full", message="；".join(plan["full"]))
            else:
                extra, reasons = plan["extra"], plan["reasons"]
                enr = _walkin_add(db, g, u, position, holder, extra, reasons, body)
                db.flush()       # 后面的人数名额时要数到他
                item.update(status="added", message="；".join(reasons))
                added.append(u.name)
                if not preview:
                    _walkin_record(db, user, act, g, u, item["student_id"], enr,
                                   position, holder, extra, reasons)
            # 招募范围外的人只提示不拦：补招是管理者的决定，和单个补招一样
            scope = logic.unmet_recruit_scope(u, act)
            if scope and item["status"] != "error":
                item["message"] = "；".join(
                    x for x in (item["message"], f"不在招募范围（{'，'.join(scope)}）") if x)
        if preview:
            db.rollback()
        else:
            db.commit()
    if added and not preview:
        for p in g.positions:
            invalidate_gates(g.id, p.id)
    counts = {k: sum(1 for i in items if i["status"] == k)
              for k in ("added", "clash", "full", "error")}
    return {"preview": preview, "items": items, "counts": counts}


# ======================= 联络群二维码 =======================

# 二维码是用户上传的文件，和材料走同一条路：落在 config.MATERIAL_DIR（挂载卷）、
# 写一条 Attachment、读的时候判权限。别为了 <img src> 好写另开一条匿名直链——
# 2026-10-13 那次丢文件就出在这条自成一体的路上（目录自己拼，还错了一层）。
#
# 活动的 contact_group_qr 里存的是这条 Attachment 的编号，不是地址：前端拿编号
# 自己拼出 /api/staff/contact-qr/<编号> 去取。存地址的话，抓包改成外站网址，
# 前端取图时会把鉴权头一并发过去（2026-11-12 学校渗透测试报的就是这个）。
QR_OWNER = "activity_qr"
MAX_IMAGE_BYTES = 2 * 1024 * 1024


def qr_activity(db: OrmSession, attachment_id: str) -> Activity | None:
    """这张二维码挂在哪个活动上。

    上传发生在活动存在之前（表单里先传图、后保存），所以归属不看
    Attachment.owner_id，认的是活动里存着的编号——上传后没保存的，
    这里就是 None。
    """
    return (db.query(Activity)
            .filter(Activity.contact_group_qr == attachment_id).first())


def qr_position(db: OrmSession, attachment_id: str) -> Position | None:
    """这张二维码是哪个岗位的岗位群码。口径同 qr_activity，认岗位里存着的编号。"""
    if not attachment_id:
        return None
    return db.query(Position).filter(Position.group_qr == attachment_id).first()


def qr_in_use(db: OrmSession, attachment_id: str) -> bool:
    """二维码挂没挂在任何地方：活动的联络群，或某个岗位的岗位群。

    每日清理（scheduled.purge_orphan_attachments）靠它判断能不能删；
    再有地方存二维码编号，也要加进这里，不然图会被当成没人要的删掉。
    """
    return (qr_activity(db, attachment_id) is not None
            or qr_position(db, attachment_id) is not None)


def claim_qr(db: OrmSession, value, user: User, act: Activity | None = None,
             *, current: str | None = None, label: str = "志愿者联络群二维码") -> str:
    """把表单传来的二维码编号认领给活动（或岗位），返回要存的编号。

    没改（还是现在挂着的那张：活动的联络群码，或 current 给出的岗位群码）
    直接放行；换图只认本人刚传、还没挂到任何活动和岗位上的二维码。别人的图、
    别处的图、外站地址一律当无效——不然改个请求就能把别人的图挂过来，或者
    让前端去取一个外站地址。
    """
    value = str(value or "").strip()
    if not value:
        raise HTTPException(400, f"请上传{label}")
    if act is not None and value == act.contact_group_qr:
        return value
    if current is not None and value == current:
        return value
    row = db.get(Attachment, value)
    if (row is None or row.owner_type != QR_OWNER or row.uploaded_by != user.id
            or qr_in_use(db, value)):
        raise HTTPException(400, f"{label}无效，请重新上传")
    return value


@router.post("/upload-image")
async def upload_image(file: UploadFile = File(...),
                       db: OrmSession = Depends(db_session),
                       user: User = Depends(require_manager)):
    """上传志愿者联络群二维码（png/jpg/jpeg/webp，≤2MB），返回文件编号。"""
    files = await uploads.read_files([file], label="二维码",
                                     exts=uploads.IMAGE_TYPES, max_count=1,
                                     max_bytes=MAX_IMAGE_BYTES)
    row = uploads.save_files(db, files, owner_type=QR_OWNER, owner_id="",
                             uploaded_by=user.id)[0]
    db.commit()
    return {"id": row.id}


@router.get("/contact-qr/{attachment_id}")
def contact_qr(attachment_id: str, db: OrmSession = Depends(db_session),
               user: User = Depends(current_user_download)):
    """读二维码：活动管理者、已报上名的志愿者本人，以及刚传完还没保存的那位
    （表单里的预览）。别人一律 404，不透露这张图存不存在。

    <img src> 带不了 X-YVRUC、X-Identity 头，直链不凭 cookie 放行（见
    deps.current_user_download），所以前端是带头 fetch 把图取回来再显示
    （见 web/src/composables/authedImage.js），不能只靠文件名难猜。
    """
    row = db.get(Attachment, attachment_id)
    if row is None or row.owner_type != QR_OWNER:
        raise HTTPException(404, "文件不存在")
    act = qr_activity(db, row.id)
    pos = qr_position(db, row.id) if act is None else None
    allowed = act is None and pos is None and row.uploaded_by == user.id
    if act is not None:
        allowed = (is_activity_manager(db, user, act.id)
                   or db.query(Enrollment)
                   .filter(Enrollment.activity_id == act.id,
                           Enrollment.user_id == user.id,
                           Enrollment.status == "enrolled").first() is not None)
    elif pos is not None:
        # 岗位群码只给这个岗位上报上名的人：调走了、候补着、还在待分配的都看不到
        allowed = (is_activity_manager(db, user, pos.shift.activity_id)
                   or db.query(Enrollment)
                   .filter(Enrollment.position_id == pos.id,
                           Enrollment.user_id == user.id,
                           Enrollment.status == "enrolled").first() is not None)
    if not allowed:
        raise HTTPException(404, "文件不存在")
    path = config.MATERIAL_DIR / row.stored_name
    if not path.is_file():
        raise HTTPException(404, "文件已丢失，请重新上传")
    ext = row.stored_name.rsplit(".", 1)[-1]
    return downloads.file_response(
        path, row.title, kind="inline",
        media_type=uploads.IMAGE_TYPES.get(ext, "application/octet-stream"))


# ======================= 岗位群二维码 =======================

# 岗位群是活动联络群之外、某个岗位的人还要进的小群。码和联络群码同一种文件
# （上传走 /upload-image），取图走同一条 /contact-qr/<编号>，只是看得到的人
# 收窄到这个岗位上报上名的人。
#
# 它单独一个接口、不进 POSITION_FIELDS：那张表里的改动会写进「保存并发布」
# 时发给志愿者的变更汇总，一串文件编号对他们没有意义；要不要告诉岗位上的人，
# 由管理者保存后在弹窗里选（POST .../group-qr/notify）。它也不进编辑态快照：
# 通知可能已经发出去了，「放弃改动」把码换回旧的，收到通知的人看到的就对不上。

class GroupQrBody(BaseModel):
    group_qr: str = ""                   # 上传后拿到的编号；空 = 移除


def _group_qr_position(db: OrmSession, position_id: str, user: User):
    """岗位群码接口的公共检查，返回（活动, 场次, 岗位）。占位岗位不设岗位群。"""
    s = _position(db, position_id)
    if s.is_placeholder:
        raise HTTPException(404, "岗位不存在")
    g = _shift(db, s.shift_id)
    ensure_activity_manager(db, user, g.activity_id)
    act = _act(db, g.activity_id)
    ensure_not_finished(act)
    return act, g, s


def _position_enrolled(db: OrmSession, position_id: str) -> list[Enrollment]:
    return (db.query(Enrollment)
            .filter(Enrollment.position_id == position_id,
                    Enrollment.status == "enrolled").all())


@router.put("/positions/{position_id}/group-qr")
def set_group_qr(position_id: str, body: GroupQrBody,
                 db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """设置、更换或移除岗位群二维码。普通岗位和统一分配里的岗位都走这里。

    返回 changed（码有没有变）和 enrolled：设了新码时这个岗位已报上名的人数，
    前端据此问一句要不要通知他们；移除或没变时为 0。
    """
    act, g, s = _group_qr_position(db, position_id, user)
    old = s.group_qr or ""
    value = str(body.group_qr or "").strip()
    if value:
        value = claim_qr(db, value, user, current=old, label="岗位群二维码")
    if value == old:
        return {"ok": True, "changed": False, "enrolled": 0}
    s.group_qr = value
    verb = "移除" if not value else ("更换" if old else "设置")
    audit_log(db, actor=user, action="update", target_type="position",
              target_id=s.id, target_label=join_names(act.title, g.name, s.name),
              activity_id=act.id, summary=f"{verb}岗位群二维码")
    db.commit()
    return {"ok": True, "changed": True,
            "enrolled": len(_position_enrolled(db, s.id)) if value else 0}


@router.post("/positions/{position_id}/group-qr/notify")
def notify_group_qr(position_id: str, db: OrmSession = Depends(db_session),
                    user: User = Depends(require_manager)):
    """通知这个岗位上已报上名的人加入岗位群（站内 + 消息中心，点开去「我的报名」）。

    候补、待确认转正的人不发：他们还看不到码，转正时弹窗里会给。
    """
    act, g, s = _group_qr_position(db, position_id, user)
    if not s.group_qr:
        return {"ok": True, "sent": 0}
    rows = _position_enrolled(db, s.id)
    label = where_text(g, s, volunteer=True)
    users = {u.id: u for u in db.query(User)
             .filter(User.id.in_([r.user_id for r in rows] or [""])).all()}
    for r in rows:
        u = users.get(r.user_id)
        if u is not None:
            msgcenter.send_user(db, u, "position_group_qr", {"activity_id": act.id},
                                activity=act.title, position=label)
    audit_log(db, actor=user, action="update", target_type="position",
              target_id=s.id, target_label=join_names(act.title, g.name, s.name),
              activity_id=act.id,
              summary=f"通知岗位「{label}」已报名的 {len(rows)} 人加入岗位群")
    db.commit()
    return {"ok": True, "sent": len(rows)}
