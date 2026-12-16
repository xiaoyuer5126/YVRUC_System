"""学分认定（志愿北京导入）的接口。业务规则在 credit.py，志愿北京客户端在 bv2008.py。

学生：看本批次、扫码登录志愿北京、导入明细、看判定结果。
管理端：管理员和管理员指定的管理人。建批次、设规则和认定时间范围、开放与结束、
管开放名单、处理特殊情况（手动绑定、加条目、排除条目）、导出认定结果。
指定管理人只有管理员能做。

志愿北京的 accessToken 不出一次请求：扫码确认的那个请求里当场取资料、比对、
拉明细，用完即弃。Redis 里只放二维码编号。
"""
from __future__ import annotations

from datetime import date, datetime
from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException
from openpyxl import Workbook
from openpyxl.styles import Alignment
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session as OrmSession

from .. import bv2008, credit, downloads, locks
from ..audit import log as audit_log
from ..database import db_session
from ..deps import current_user, current_user_download
from ..exporter import disarm_formulas
from ..models import (BvBinding, CreditBatch, CreditBatchStudent, CreditImport,
                      CreditManager, CreditRecord, User, iso, now, parse_local_dt, uid)
from ..notify import notify
from ..qrcodes import qr_svg

router = APIRouter(prefix="/api/credit", tags=["credit"])

QR_TTL = 300            # 志愿北京的登录码几分钟就失效，Redis 里的编号跟着过期
PREVIEW_SAMPLE = 20
PAGE_SIZE = 50


def _qr_key(user_id: str) -> str:
    return f"yvruc:credit-qr:{user_id}"


def require_manager(db: OrmSession = Depends(db_session),
                    user: User = Depends(current_user)) -> User:
    if not credit.can_manage(db, user):
        raise HTTPException(403, "需要学分认定的管理权限")
    return user


def require_manager_download(db: OrmSession = Depends(db_session),
                             user: User = Depends(current_user_download)) -> User:
    if not credit.can_manage(db, user):
        raise HTTPException(403, "需要学分认定的管理权限")
    return user


def _batch(db: OrmSession, batch_id: str) -> CreditBatch:
    b = db.get(CreditBatch, batch_id)
    if b is None:
        raise HTTPException(404, "批次不存在")
    return b


def _batch_out(b: CreditBatch, **extra) -> dict:
    st = credit.effective_status(b)
    return {
        "id": b.id, "name": b.name, "status": st,
        "status_label": CreditBatch.STATUS_LABELS[st],
        "deadline": iso(b.deadline), "opened_at": iso(b.opened_at),
        "closed_at": iso(b.closed_at),
        "range_start": b.range_start.isoformat(), "range_end": b.range_end.isoformat(),
        "auto_patterns": list(b.auto_patterns or []),
        "rules": {
            "count": {"on": b.rule_count_on, "value": b.rule_count},
            "hours": {"on": b.rule_hours_on, "value": b.rule_hours},
            "single": {"on": b.rule_single_on, "hours": b.rule_single_hours,
                       "times": b.rule_single_times},
        },
        **extra,
    }


def _record_out(b: CreditBatch, r: CreditRecord, *, admin: bool = False) -> dict:
    reason = credit.not_counted_reason(b, r)
    d = {"id": r.id, "source": r.source, "activity_name": r.activity_name,
         "org_name": r.org_name,
         "service_date": r.service_date.isoformat() if r.service_date else None,
         "hours": r.hours, "notes": r.notes, "counted": not reason,
         "not_counted": reason}
    if admin:
        d.update(bv_record_id=r.bv_record_id, bv_activity_id=r.bv_activity_id,
                 activity_end=r.activity_end.isoformat() if r.activity_end else None,
                 bv_state=r.bv_state, bv_updated_at=iso(r.bv_updated_at),
                 add_reason=r.add_reason, added_by=r.added_by,
                 excluded=r.excluded, exclude_reason=r.exclude_reason,
                 excluded_at=iso(r.excluded_at))
    return d


def _unit_out(u: credit.Unit) -> dict:
    """学生页的一行：合并后的条目。名称、主办组织取第一条，备注去重后拼起来。"""
    first = u.records[0]
    notes = list(dict.fromkeys(r.notes for r in u.records if r.notes))
    return {"id": first.id, "source": first.source, "activity_name": first.activity_name,
            "org_name": first.org_name,
            "service_date": u.start.isoformat() if u.start else None,
            "service_end": u.end.isoformat() if u.end and u.end != u.start else None,
            "hours": u.hours, "notes": "；".join(notes), "merged": len(u.records),
            "counted": u.counted, "not_counted": u.reason}


def _admin_records(b: CreditBatch, records: list[CreditRecord]) -> list[dict]:
    """管理端列原始记录（排除落在单条上），合在一起的几条标同一个组号。"""
    group: dict[str, int] = {}
    n = 0
    for u in credit.units(b, records):
        if len(u.records) > 1:
            n += 1
            for r in u.records:
                group[r.id] = n
    out = []
    for r in records:
        d = _record_out(b, r, admin=True)
        d["merge_group"] = group.get(r.id)
        out.append(d)
    return out


def _verdict_out(v: credit.Verdict) -> dict:
    return {"counted": v.counted, "hours": v.hours, "single": v.single,
            "passed": v.passed, "short": v.short_text(), "gaps": v.gaps}


# ======================= 学生 =======================

def _me(db: OrmSession, user: User) -> dict:
    b = credit.student_batch(db, user)
    if b is None:
        any_open = db.query(CreditBatch.id).filter(CreditBatch.status == "open").first()
        return {"state": "not_listed" if any_open else "not_open"}
    st = credit.effective_status(b)
    imp = db.query(CreditImport).filter_by(batch_id=b.id, user_id=user.id).first()
    records = credit.user_records(db, b, user.id)
    return {
        "state": "open" if st == "open" else "ended",
        "batch": _batch_out(b),
        "bound": db.get(BvBinding, user.id) is not None,
        "imported_at": iso(imp.imported_at) if imp else None,
        "import_count": imp.import_count if imp else 0,
        "records": [_unit_out(u) for u in credit.units(b, records)],
        "verdict": _verdict_out(credit.judge(b, records)) if imp else None,
    }


@router.get("/me")
def my_credit(db: OrmSession = Depends(db_session), user: User = Depends(current_user)):
    """学生看自己的学分认定：本批次、有没有绑定、导入的明细和判定结果。

    state：not_open 暂未开放；not_listed 有开放的批次但名单里没有他；
    open 开放中；ended 本批次已结束（只读）。
    """
    return _me(db, user)


def _open_batch_for(db: OrmSession, user: User) -> CreditBatch:
    b = credit.student_batch(db, user)
    if b is None:
        raise HTTPException(403, "您不在本次学分认定范围内")
    if credit.effective_status(b) != "open":
        raise HTTPException(409, "本次学分认定已结束")
    return b


@router.post("/qr")
def create_qr(db: OrmSession = Depends(db_session), user: User = Depends(current_user)):
    """出一张志愿北京登录二维码。返回 SVG 和码里的网址（手机上直接点开用）。"""
    _open_batch_for(db, user)
    try:
        qr = bv2008.create_login_qr()
    except bv2008.BVError as exc:
        raise HTTPException(502, str(exc)) from exc
    locks.redis_set(_qr_key(user.id), QR_TTL, qr.code_id)
    return {"svg": qr_svg(qr.content), "url": qr.content, "ttl": QR_TTL}


@router.post("/qr/check")
def check_qr(db: OrmSession = Depends(db_session), user: User = Depends(current_user)):
    """轮询扫码状态。确认了就当场比对身份、导入明细，返回导入后的情况。

    status：pending 还没扫；expired 二维码失效，要重新生成；done 导入完成。
    """
    b = _open_batch_for(db, user)
    code_id = locks.redis_get(_qr_key(user.id))
    if not code_id:
        return {"status": "expired"}
    try:
        state, token = bv2008.check_login(code_id)
    except bv2008.BVError as exc:
        raise HTTPException(502, str(exc)) from exc
    if state != "confirmed":
        if state == "expired":
            locks.redis_delete(_qr_key(user.id))
        return {"status": state}
    # 前端轮询可能两个请求同时看到「已确认」，只让第一个导入
    if not locks.claim_once(f"credit-import:{code_id}", QR_TTL):
        return {"status": "pending"}
    locks.redis_delete(_qr_key(user.id))
    try:
        total, in_range = _import(db, b, user, token)
    finally:
        del token
    out = _me(db, user)
    out.update(status="done", total=total, in_range=in_range)
    return out


def _import(db: OrmSession, b: CreditBatch, user: User, token: str) -> tuple[int, int]:
    try:
        profile = bv2008.fetch_profile(token)
        try:
            credit.ensure_binding(db, user, profile, token)
        except credit.BindError as exc:
            db.rollback()
            audit_log(db, actor=user, action="credit_bind_fail", target_type="user",
                      target_id=user.id, target_label=user.name,
                      summary=f"学分认定：志愿北京账号比对不通过（{exc.reason}）")
            db.commit()
            raise HTTPException(400, str(exc)) from exc
        records = bv2008.fetch_records(token)
    except bv2008.BVError as exc:
        db.rollback()
        raise HTTPException(502, str(exc)) from exc
    credit.replace_bv_records(db, b, user, records)
    credit.rejudge(db, b, user.id, user)
    audit_log(db, actor=user, action="credit_import", target_type="credit_batch",
              target_id=b.id, target_label=b.name,
              summary=f"学分认定：从志愿北京导入 {len(records)} 条记录")
    db.commit()
    in_range = sum(1 for r in records if r.service_date is not None
                   and b.range_start <= r.service_date <= b.range_end)
    return len(records), in_range


# ======================= 管理端：批次 =======================

@router.get("/access")
def access(db: OrmSession = Depends(db_session), user: User = Depends(current_user)):
    """侧栏要不要显示「学分认定」管理入口、能不能指定管理人。"""
    return {"manage": credit.can_manage(db, user),
            "assign_managers": user.is_admin() and user.can_write()}


class RulesIn(BaseModel):
    count_on: bool = False
    count: int = Field(0, ge=0, le=1000)
    hours_on: bool = False
    hours: float = Field(0, ge=0, le=10000)
    single_on: bool = False
    single_hours: float = Field(0, ge=0, le=1000)
    single_times: int = Field(0, ge=0, le=1000)


class BatchIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    auto_patterns: list[str] = Field(default_factory=list, max_length=20)
    range_start: date
    range_end: date
    deadline: str = ""
    rules: RulesIn = RulesIn()


def _apply(b: CreditBatch, body: BatchIn) -> None:
    if body.range_start > body.range_end:
        raise HTTPException(400, "认定时间范围的开始日期不能晚于结束日期")
    try:
        deadline = parse_local_dt(body.deadline) if body.deadline.strip() else None
    except ValueError as exc:
        raise HTTPException(400, "截止时间格式不正确") from exc
    r = body.rules
    if r.single_on and (r.single_hours <= 0 or r.single_times <= 0):
        raise HTTPException(400, "单次时长规则要填写小时数和次数")
    b.name, b.range_start, b.range_end, b.deadline = (
        body.name.strip(), body.range_start, body.range_end, deadline)
    b.rule_count_on, b.rule_count = r.count_on, r.count
    b.rule_hours_on, b.rule_hours = r.hours_on, r.hours
    b.rule_single_on, b.rule_single_hours, b.rule_single_times = (
        r.single_on, r.single_hours, r.single_times)
    b.auto_patterns = list(dict.fromkeys(_pattern(p) for p in body.auto_patterns if p.strip()))


def _counts(db: OrmSession, ids: list[str]) -> dict[str, dict]:
    out = {i: {"listed": 0, "imported": 0, "passed": 0} for i in ids}
    if not ids:
        return out
    for bid, n in (db.query(CreditBatchStudent.batch_id, func.count())
                   .filter(CreditBatchStudent.batch_id.in_(ids))
                   .group_by(CreditBatchStudent.batch_id)):
        out[bid]["listed"] = n
    for bid, n, p in (db.query(CreditImport.batch_id, func.count(),
                               func.count().filter(CreditImport.passed.is_(True)))
                      .filter(CreditImport.batch_id.in_(ids),
                              CreditImport.imported_at.isnot(None))
                      .group_by(CreditImport.batch_id)):
        out[bid]["imported"], out[bid]["passed"] = n, p
    return out


@router.get("/admin/batches")
def list_batches(db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    rows = db.query(CreditBatch).order_by(CreditBatch.created_at.desc()).all()
    counts = _counts(db, [b.id for b in rows])
    return [_batch_out(b, **counts[b.id]) for b in rows]


@router.post("/admin/batches")
def create_batch(body: BatchIn, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    b = CreditBatch(id=uid("crb"), status="draft", created_by=user.id, created_at=now())
    _apply(b, body)
    db.add(b)
    db.flush()
    credit.fill_auto(db, b, user)
    audit_log(db, actor=user, action="credit_batch_create", target_type="credit_batch",
              target_id=b.id, target_label=b.name, summary="新建学分认定批次")
    db.commit()
    return _batch_out(b, **_counts(db, [b.id])[b.id])


@router.get("/admin/batches/{batch_id}")
def get_batch(batch_id: str, db: OrmSession = Depends(db_session),
              user: User = Depends(require_manager)):
    b = _batch(db, batch_id)
    return _batch_out(b, **_counts(db, [b.id])[b.id])


@router.put("/admin/batches/{batch_id}")
def update_batch(batch_id: str, body: BatchIn, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """改名称、认定时间范围、截止时间、规则。已导入的人按新规则重算。"""
    b = _batch(db, batch_id)
    _apply(b, body)
    credit.fill_auto(db, b, user)
    n = credit.rejudge_batch(db, b, user)
    audit_log(db, actor=user, action="credit_batch_update", target_type="credit_batch",
              target_id=b.id, target_label=b.name,
              summary=f"修改学分认定批次设置，重算 {n} 人")
    db.commit()
    return _batch_out(b, **_counts(db, [b.id])[b.id])


def _date_text(dt: datetime) -> str:
    return f"{dt.month} 月 {dt.day} 日"


@router.post("/admin/batches/{batch_id}/open")
def open_batch(batch_id: str, db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    """开放批次，给名单里已有账号的同学发通知。"""
    b = _batch(db, batch_id)
    if credit.effective_status(b) == "open":
        raise HTTPException(409, "批次已经在开放中")
    if b.deadline is not None and b.deadline <= now():
        raise HTTPException(400, "截止时间已过，请先修改截止时间")
    b.status, b.opened_at, b.closed_at = "open", now(), None
    audit_log(db, actor=user, action="credit_batch_open", target_type="credit_batch",
              target_id=b.id, target_label=b.name, summary="开放学分认定批次")
    db.commit()
    content = (f"学分认定已开放，截止 {_date_text(b.deadline)}，请在平台上完成志愿服务记录导入。"
               if b.deadline else "学分认定已开放，请在平台上完成志愿服务记录导入。")
    for u in credit.unimported_users(db, b):
        notify(db, u, "学分认定已开放", content, data={"route": "credit"})
    db.commit()
    return _batch_out(b, **_counts(db, [b.id])[b.id])


@router.post("/admin/batches/{batch_id}/close")
def close_batch(batch_id: str, db: OrmSession = Depends(db_session),
                user: User = Depends(require_manager)):
    b = _batch(db, batch_id)
    if credit.effective_status(b) != "open":
        raise HTTPException(409, "批次不在开放中")
    b.status, b.closed_at = "closed", now()
    audit_log(db, actor=user, action="credit_batch_close", target_type="credit_batch",
              target_id=b.id, target_label=b.name, summary="结束学分认定批次")
    db.commit()
    return _batch_out(b, **_counts(db, [b.id])[b.id])


@router.post("/admin/batches/{batch_id}/copy")
def copy_batch(batch_id: str, db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    """复制规则和认定时间范围建一个未开放的新批次。名单和导入记录不复制。"""
    src = _batch(db, batch_id)
    b = CreditBatch(
        id=uid("crb"), name=(src.name + "（副本）")[:64], status="draft",
        range_start=src.range_start, range_end=src.range_end,
        rule_count_on=src.rule_count_on, rule_count=src.rule_count,
        rule_hours_on=src.rule_hours_on, rule_hours=src.rule_hours,
        rule_single_on=src.rule_single_on, rule_single_hours=src.rule_single_hours,
        rule_single_times=src.rule_single_times, auto_patterns=list(src.auto_patterns or []),
        created_by=user.id, created_at=now())
    db.add(b)
    audit_log(db, actor=user, action="credit_batch_create", target_type="credit_batch",
              target_id=b.id, target_label=b.name, summary=f"复制学分认定批次「{src.name}」")
    db.commit()
    return _batch_out(b, **_counts(db, [b.id])[b.id])


@router.delete("/admin/batches/{batch_id}")
def delete_batch(batch_id: str, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """只能删没开放过的批次：开放过的有学生的导入记录，要留着。"""
    b = _batch(db, batch_id)
    if b.status != "draft":
        raise HTTPException(409, "开放过的批次不能删除")
    audit_log(db, actor=user, action="credit_batch_delete", target_type="credit_batch",
              target_id=b.id, target_label=b.name, summary="删除学分认定批次")
    db.delete(b)
    db.commit()
    return {"ok": True}


# ======================= 管理端：开放名单 =======================

@router.get("/admin/batches/{batch_id}/students")
def list_students(batch_id: str, q: str = "", page: int = 1,
                  db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    """名单里的人：学号、姓名、是否绑定、导入时间、计入条数、总时长、是否达标。"""
    b = _batch(db, batch_id)
    base = db.query(CreditBatchStudent).filter(CreditBatchStudent.batch_id == b.id)
    text = q.strip()
    if text:
        names = db.query(User.student_id).filter(User.name.contains(text))
        base = base.filter(CreditBatchStudent.student_id.contains(text)
                           | CreditBatchStudent.student_id.in_(names))
    total = base.count()
    page = max(page, 1)
    rows = (base.order_by(CreditBatchStudent.student_id)
            .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE).all())
    sids = [r.student_id for r in rows]
    users = {u.student_id: u for u in db.query(User).filter(
        User.student_id.in_(sids or [""]), User.merged_into_id.is_(None))}
    uids = [u.id for u in users.values()]
    imports = {i.user_id: i for i in db.query(CreditImport).filter(
        CreditImport.batch_id == b.id, CreditImport.user_id.in_(uids or [""]))}
    bound = {u for (u,) in db.query(BvBinding.user_id).filter(
        BvBinding.user_id.in_(uids or [""]))}
    reasons = credit.short_reasons(db, b, [i for i in imports])
    items = []
    for sid in sids:
        u = users.get(sid)
        imp = imports.get(u.id) if u else None
        items.append({
            "student_id": sid, "name": u.name if u else "",
            "has_account": u is not None, "bound": bool(u and u.id in bound),
            "imported_at": iso(imp.imported_at) if imp else None,
            "counted": imp.counted if imp else 0,
            "hours": imp.counted_hours if imp else 0,
            "passed": imp.passed if imp else None,
            "reason": reasons.get(u.id, "") if imp else "",
        })
    return {"total": total, "page": page, "page_size": PAGE_SIZE, "items": items}


class StudentsIn(BaseModel):
    student_ids: list[str] = Field(default_factory=list, max_length=5000)


class PatternIn(BaseModel):
    pattern: str
    mode: str = "add"      # add 添加 / remove 移除


def _pattern(raw: str) -> str:
    try:
        return credit.check_pattern(raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _pattern_hits(db: OrmSession, b: CreditBatch, body: PatternIn) -> list[str]:
    p = _pattern(body.pattern)
    if body.mode == "remove":
        rows = (db.query(CreditBatchStudent.student_id)
                .filter(CreditBatchStudent.batch_id == b.id,
                        CreditBatchStudent.student_id.like(p.replace("*", "_")))
                .order_by(CreditBatchStudent.student_id).all())
        return [s for (s,) in rows]
    return credit.pattern_users(db, p)


@router.post("/admin/batches/{batch_id}/students/preview")
def preview_pattern(batch_id: str, body: PatternIn, db: OrmSession = Depends(db_session),
                    user: User = Depends(require_manager)):
    """通配写法命中多少人、前 20 个学号。添加按平台上的学号算，移除按名单算。"""
    hits = _pattern_hits(db, _batch(db, batch_id), body)
    return {"count": len(hits), "sample": hits[:PREVIEW_SAMPLE]}


@router.post("/admin/batches/{batch_id}/students/pattern")
def apply_pattern(batch_id: str, body: PatternIn, db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    b = _batch(db, batch_id)
    p = _pattern(body.pattern)
    if body.mode == "remove":
        n = credit.remove_students(db, b, pattern=p)
        summary = f"按「{p}」从学分认定名单移除 {n} 人"
    else:
        n = credit.add_students(db, b, credit.pattern_users(db, p), user)
        summary = f"按「{p}」向学分认定名单添加 {n} 人"
    audit_log(db, actor=user, action="credit_students", target_type="credit_batch",
              target_id=b.id, target_label=b.name, summary=summary)
    db.commit()
    return {"changed": n}


@router.post("/admin/batches/{batch_id}/students")
def add_students(batch_id: str, body: StudentsIn, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager)):
    """手动添加学号。还没登录过平台的学号也收：名单可以先于本人登录建好。"""
    b = _batch(db, batch_id)
    bad = [s for s in body.student_ids if s.strip() and not s.strip().isalnum()]
    if bad:
        raise HTTPException(400, f"学号格式不对：{bad[0]}")
    n = credit.add_students(db, b, body.student_ids, user)
    audit_log(db, actor=user, action="credit_students", target_type="credit_batch",
              target_id=b.id, target_label=b.name, summary=f"向学分认定名单添加 {n} 人")
    db.commit()
    return {"changed": n}


@router.post("/admin/batches/{batch_id}/students/remove")
def remove_students(batch_id: str, body: StudentsIn, db: OrmSession = Depends(db_session),
                    user: User = Depends(require_manager)):
    """从名单移除。已导入的明细留着，重新加回名单时还在。"""
    b = _batch(db, batch_id)
    n = credit.remove_students(db, b, student_ids=[s.strip() for s in body.student_ids])
    audit_log(db, actor=user, action="credit_students", target_type="credit_batch",
              target_id=b.id, target_label=b.name, summary=f"从学分认定名单移除 {n} 人")
    db.commit()
    return {"changed": n}


# ======================= 管理端：个人与特殊情况 =======================

def _student(db: OrmSession, student_id: str) -> User:
    u = (db.query(User).filter(User.student_id == student_id.strip(),
                               User.merged_into_id.is_(None)).first())
    if u is None:
        raise HTTPException(404, "平台上没有这个学号的账号")
    return u


def _person_out(db: OrmSession, b: CreditBatch, u: User) -> dict:
    bind = db.get(BvBinding, u.id)
    imp = db.query(CreditImport).filter_by(batch_id=b.id, user_id=u.id).first()
    records = credit.user_records(db, b, u.id)
    return {
        "user": {"id": u.id, "name": u.name, "student_id": u.student_id,
                 "college": u.college or "", "no_mainland_id": u.no_mainland_id},
        "listed": credit.in_batch(db, b, u.student_id),
        "binding": ({"bv_uid": bind.bv_uid, "bound_at": iso(bind.bound_at),
                     "manual": bind.bound_by is not None} if bind else None),
        "imported_at": iso(imp.imported_at) if imp else None,
        "import_count": imp.import_count if imp else 0,
        "judged_at": iso(imp.judged_at) if imp else None,
        "records": _admin_records(b, records),
        "verdict": _verdict_out(credit.judge(b, records)),
    }


@router.get("/admin/batches/{batch_id}/people/{student_id}")
def get_person(batch_id: str, student_id: str, db: OrmSession = Depends(db_session),
               user: User = Depends(require_manager)):
    b = _batch(db, batch_id)
    return _person_out(db, b, _student(db, student_id))


class ManualRecordIn(BaseModel):
    activity_name: str = Field(..., min_length=1, max_length=255)
    org_name: str = Field("", max_length=255)
    service_date: date
    hours: float = Field(..., gt=0, le=1000)
    notes: str = Field("", max_length=500)
    reason: str = Field(..., min_length=1, max_length=500)


@router.post("/admin/batches/{batch_id}/people/{student_id}/records")
def add_record(batch_id: str, student_id: str, body: ManualRecordIn,
               db: OrmSession = Depends(db_session), user: User = Depends(require_manager)):
    """手动添加一条记录：平台内活动还没录进志愿北京、志愿北京漏了的情况。"""
    b = _batch(db, batch_id)
    u = _student(db, student_id)
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(400, "请填写添加原因")
    db.add(CreditRecord(
        id=uid("crr"), batch_id=b.id, user_id=u.id, source="manual",
        activity_name=body.activity_name.strip(), org_name=body.org_name.strip(),
        service_date=body.service_date, hours=round(body.hours, 2),
        notes=body.notes.strip(), created_at=now(), added_by=user.id,
        add_reason=reason, excluded=False, exclude_reason=""))
    credit.rejudge(db, b, u.id, user)
    audit_log(db, actor=user, action="credit_record_add", target_type="user",
              target_id=u.id, target_label=u.name,
              summary=f"学分认定「{b.name}」手动添加记录「{body.activity_name.strip()}」"
                      f" {body.hours:g} 小时：{reason}")
    db.commit()
    return _person_out(db, b, u)


def _record(db: OrmSession, record_id: str) -> tuple[CreditRecord, CreditBatch, User]:
    r = db.get(CreditRecord, record_id)
    if r is None:
        raise HTTPException(404, "记录不存在")
    return r, db.get(CreditBatch, r.batch_id), db.get(User, r.user_id)


class ReasonIn(BaseModel):
    reason: str = Field("", max_length=500)


@router.post("/admin/records/{record_id}/exclude")
def exclude_record(record_id: str, body: ReasonIn, db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    """排除一条记录：不计入判定，留痕。重导后同一条志愿北京记录仍是排除的。"""
    r, b, u = _record(db, record_id)
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(400, "请填写排除原因")
    r.excluded, r.exclude_reason, r.excluded_by, r.excluded_at = True, reason, user.id, now()
    credit.rejudge(db, b, u.id, user)
    audit_log(db, actor=user, action="credit_record_exclude", target_type="user",
              target_id=u.id, target_label=u.name,
              summary=f"学分认定「{b.name}」排除记录「{r.activity_name or r.notes[:20]}」：{reason}")
    db.commit()
    return _person_out(db, b, u)


@router.post("/admin/records/{record_id}/include")
def include_record(record_id: str, db: OrmSession = Depends(db_session),
                   user: User = Depends(require_manager)):
    r, b, u = _record(db, record_id)
    r.excluded, r.exclude_reason, r.excluded_by, r.excluded_at = False, "", None, None
    credit.rejudge(db, b, u.id, user)
    audit_log(db, actor=user, action="credit_record_include", target_type="user",
              target_id=u.id, target_label=u.name,
              summary=f"学分认定「{b.name}」恢复计入记录「{r.activity_name or r.notes[:20]}」")
    db.commit()
    return _person_out(db, b, u)


@router.delete("/admin/records/{record_id}")
def delete_record(record_id: str, db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    """只能删手动添加的记录；志愿北京来的用排除。"""
    r, b, u = _record(db, record_id)
    if r.source != "manual":
        raise HTTPException(409, "志愿北京导入的记录不能删除，请使用排除")
    label = r.activity_name
    db.delete(r)
    credit.rejudge(db, b, u.id, user)
    audit_log(db, actor=user, action="credit_record_delete", target_type="user",
              target_id=u.id, target_label=u.name,
              summary=f"学分认定「{b.name}」删除手动添加的记录「{label}」")
    db.commit()
    return _person_out(db, b, u)


class BindIn(BaseModel):
    bv_uid: str = Field(..., min_length=1, max_length=32)
    reason: str = Field(..., min_length=1, max_length=500)


@router.put("/admin/bindings/{student_id}")
def bind_manually(student_id: str, body: BindIn, db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    """手动绑定：比对不通过但核实是本人的（如两边姓名写法不同）。之后本人扫码即可导入。"""
    u = _student(db, student_id)
    bv_uid, reason = body.bv_uid.strip(), body.reason.strip()
    if not bv_uid.isdigit():
        raise HTTPException(400, "志愿北京账号 uid 应为数字")
    if not reason:
        raise HTTPException(400, "请填写绑定原因")
    taken = db.query(BvBinding).filter_by(bv_uid=bv_uid).first()
    if taken is not None and taken.user_id != u.id:
        other = db.get(User, taken.user_id)
        raise HTTPException(409, f"这个志愿北京账号已绑定 {other.name if other else '其他人'}")
    row = db.get(BvBinding, u.id)
    if row is None:
        row = BvBinding(user_id=u.id)
        db.add(row)
    row.bv_uid, row.bound_at, row.bound_by = bv_uid, now(), user.id
    audit_log(db, actor=user, action="credit_bind", target_type="user",
              target_id=u.id, target_label=u.name,
              summary=f"学分认定：手动绑定志愿北京账号 {bv_uid}：{reason}")
    db.commit()
    return {"ok": True}


@router.delete("/admin/bindings/{student_id}")
def unbind(student_id: str, db: OrmSession = Depends(db_session),
           user: User = Depends(require_manager)):
    """解除绑定：本人下次扫码重新比对。已导入的明细不动。"""
    u = _student(db, student_id)
    row = db.get(BvBinding, u.id)
    if row is None:
        raise HTTPException(404, "该同学没有绑定志愿北京账号")
    audit_log(db, actor=user, action="credit_unbind", target_type="user",
              target_id=u.id, target_label=u.name,
              summary=f"学分认定：解除志愿北京账号 {row.bv_uid} 的绑定")
    db.delete(row)
    db.commit()
    return {"ok": True}


# ======================= 管理端：导出 =======================

@router.get("/admin/batches/{batch_id}/export")
def export_batch(batch_id: str, db: OrmSession = Depends(db_session),
                 user: User = Depends(require_manager_download)):
    """导出认定结果：第 1 行是这次的认定规则，之后名单里每人一行。不含身份证号。

    没导入的也列出来，达标一栏写「未导入」；未达标的写还差什么。
    """
    b = _batch(db, batch_id)
    sids = [s for (s,) in db.query(CreditBatchStudent.student_id)
            .filter_by(batch_id=b.id).order_by(CreditBatchStudent.student_id)]
    users = {u.student_id: u for u in db.query(User).filter(
        User.student_id.in_(sids or [""]), User.merged_into_id.is_(None))}
    imports = {i.user_id: i for i in db.query(CreditImport).filter_by(batch_id=b.id)}
    judges = {u.id: u.name for u in db.query(User).filter(
        User.id.in_({i.judged_by for i in imports.values() if i.judged_by} or {""}))}
    wb = Workbook()
    ws = wb.active
    ws.title = "认定结果"
    # 第 1 行写这次认定用的规则：表格单独转给教务时，打开就知道按什么判的
    ws.append([credit.rules_text(b)])
    ws.merge_cells("A1:H1")
    ws.append(["学号", "姓名", "活动数", "总时长", "是否达标", "未达标原因", "认定人", "认定时间"])
    reasons = credit.short_reasons(db, b, list(imports))
    for sid in sids:
        u = users.get(sid)
        imp = imports.get(u.id) if u else None
        if imp is None or (imp.imported_at is None and not imp.judged_at):
            ws.append([sid, u.name if u else "", "", "", "未导入", "", "", ""])
            continue
        ws.append([sid, u.name, imp.counted, imp.counted_hours,
                   "达标" if imp.passed else "未达标", reasons.get(u.id, ""),
                   judges.get(imp.judged_by, ""),
                   imp.judged_at.strftime("%Y-%m-%d %H:%M") if imp.judged_at else ""])
    for col, w in zip("ABCDEFGH", (14, 10, 8, 8, 10, 36, 10, 18)):
        ws.column_dimensions[col].width = w
    ws.row_dimensions[1].height = 32
    ws["A1"].alignment = Alignment(wrap_text=True, vertical="center")
    ws.freeze_panes = "A3"
    disarm_formulas(wb)
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    audit_log(db, actor=user, action="credit_export", target_type="credit_batch",
              target_id=b.id, target_label=b.name, summary="导出学分认定结果")
    db.commit()
    return downloads.stream_response(
        buf, f"学分认定结果-{b.name}.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ======================= 管理人 =======================

def require_assigner(user: User = Depends(current_user)) -> User:
    if not (user.is_admin() and user.can_write()):
        raise HTTPException(403, "需要管理员身份")
    return user


@router.get("/admin/managers")
def list_managers(db: OrmSession = Depends(db_session),
                  user: User = Depends(require_manager)):
    rows = (db.query(User, CreditManager)
            .join(CreditManager, CreditManager.user_id == User.id)
            .order_by(CreditManager.added_at).all())
    return [{"user_id": u.id, "name": u.name, "student_id": u.student_id,
             "added_at": iso(m.added_at)} for u, m in rows]


class ManagerIn(BaseModel):
    student_id: str = Field(..., min_length=1, max_length=32)


@router.post("/admin/managers")
def add_manager(body: ManagerIn, db: OrmSession = Depends(db_session),
                user: User = Depends(require_assigner)):
    u = _student(db, body.student_id)
    if db.get(CreditManager, u.id) is not None:
        raise HTTPException(409, f"{u.name} 已是学分认定管理人")
    db.add(CreditManager(user_id=u.id, added_by=user.id, added_at=now()))
    audit_log(db, actor=user, action="credit_manager_add", target_type="user",
              target_id=u.id, target_label=u.name, summary="指定为学分认定管理人")
    db.commit()
    return {"ok": True}


@router.delete("/admin/managers/{user_id}")
def remove_manager(user_id: str, db: OrmSession = Depends(db_session),
                   user: User = Depends(require_assigner)):
    row = db.get(CreditManager, user_id)
    if row is None:
        raise HTTPException(404, "该用户不是学分认定管理人")
    u = db.get(User, user_id)
    audit_log(db, actor=user, action="credit_manager_remove", target_type="user",
              target_id=user_id, target_label=u.name if u else "",
              summary="取消学分认定管理人")
    db.delete(row)
    db.commit()
    return {"ok": True}
