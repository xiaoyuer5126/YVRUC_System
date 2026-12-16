"""学分认定：开放名单、导入、达标判定。接口在 routers/credit.py。

一条记录计入判定要同时满足：
  · 没被管理员排除；
  · 服务日期落在批次的认定时间范围内（负责人 2026-12-09 定：按服务日期判）；
  · 来自志愿北京的，记录状态是 3。实测只见过 3，其他取值含义没验证过，
    先不计入、在管理端标出来。管理员手动加的不看状态。
活动数目按条数计；同一活动日期连着的几条合成一条再数（见 Unit）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy.orm import Session as OrmSession

from . import bv2008
from .models import (BvBinding, CreditBatch, CreditBatchStudent, CreditImport,
                     CreditManager, CreditRecord, User, now, uid)

# 志愿北京记录状态里计入判定的那一个
COUNTED_STATE = "3"
# 截止前多久提醒还没导入的人
REMIND_BEFORE = timedelta(days=3)
# 学号通配：数字字母加 *，* 代表任意一位
PATTERN_RE = re.compile(r"^[0-9A-Za-z*]{1,32}$")


# ======================= 权限 =======================

def can_manage(db: OrmSession, user: User) -> bool:
    """管理员，或管理员指定的学分认定管理人。部门成员只能看的身份不算。"""
    if not user.can_write():
        return False
    if user.is_admin():
        return True
    return db.get(CreditManager, user.id) is not None


# ======================= 批次状态 =======================

def effective_status(batch: CreditBatch) -> str:
    """开放中但过了截止时间的，按已结束算。定时任务会把它真正关掉，这里不等它。"""
    if batch.status == "open" and batch.deadline is not None and now() >= batch.deadline:
        return "closed"
    return batch.status


def close_due_batches(db: OrmSession) -> int:
    rows = (db.query(CreditBatch)
            .filter(CreditBatch.status == "open", CreditBatch.deadline.isnot(None),
                    CreditBatch.deadline <= now()).all())
    for b in rows:
        b.status, b.closed_at = "closed", b.deadline
    if rows:
        db.commit()
    return len(rows)


def student_batch(db: OrmSession, user: User) -> CreditBatch | None:
    """学生此刻该看的批次：名单里有他的、开放过的批次里最近开放的那一个。"""
    return (db.query(CreditBatch)
            .join(CreditBatchStudent, CreditBatchStudent.batch_id == CreditBatch.id)
            .filter(CreditBatchStudent.student_id == user.student_id,
                    CreditBatch.status.in_(("open", "closed")))
            .order_by(CreditBatch.opened_at.desc().nullslast())
            .first())


def in_batch(db: OrmSession, batch: CreditBatch, student_id: str) -> bool:
    return db.query(CreditBatchStudent.id).filter_by(
        batch_id=batch.id, student_id=student_id).first() is not None


# ======================= 开放名单 =======================

def check_pattern(pattern: str) -> str:
    p = (pattern or "").strip()
    if not PATTERN_RE.fullmatch(p):
        raise ValueError("写法不对：只能用数字、字母和 *，* 代表任意一位")
    if set(p) == {"*"}:
        raise ValueError("至少要写出一位学号")
    return p


def _like(pattern: str) -> str:
    # 校验过只有数字字母和 *，没有 LIKE 的特殊字符要转义
    return pattern.replace("*", "_")


def pattern_users(db: OrmSession, pattern: str) -> list[str]:
    """通配写法命中的平台学号（转接过的旧账号不算），按学号排序。"""
    rows = (db.query(User.student_id)
            .filter(User.student_id.like(_like(check_pattern(pattern))),
                    User.merged_into_id.is_(None))
            .order_by(User.student_id).all())
    return [s for (s,) in rows]


def pattern_match(pattern: str, student_id: str) -> bool:
    return len(pattern) == len(student_id) and all(
        p == "*" or p == c for p, c in zip(pattern, student_id))


def fill_auto(db: OrmSession, batch: CreditBatch, actor: User) -> int:
    """把开放范围内、平台上已有的学号加进名单。"""
    sids: list[str] = []
    for p in batch.auto_patterns or []:
        sids += pattern_users(db, p)
    return add_students(db, batch, sids, actor)


def sync_auto(db: OrmSession, user: User) -> None:
    """登录时：此人落在哪个未结束批次的开放范围里、名单里还没有，就加进去。

    陆续注册的同学不用管理员再加一遍。管理员手动移除了范围内的人，他下次登录
    还会被加回来；要排除就把范围改窄。
    """
    sid = user.student_id or ""
    rows = (db.query(CreditBatch)
            .filter(CreditBatch.status.in_(("draft", "open"))).all())
    added = False
    for b in rows:
        if not any(pattern_match(p, sid) for p in (b.auto_patterns or [])):
            continue
        if in_batch(db, b, sid):
            continue
        db.add(CreditBatchStudent(batch_id=b.id, student_id=sid, added_by=None))
        added = True
    if added:
        db.commit()


def add_students(db: OrmSession, batch: CreditBatch, student_ids, actor: User) -> int:
    have = {s for (s,) in db.query(CreditBatchStudent.student_id)
            .filter_by(batch_id=batch.id).all()}
    added = 0
    for sid in dict.fromkeys(s.strip() for s in student_ids):
        if not sid or sid in have:
            continue
        db.add(CreditBatchStudent(batch_id=batch.id, student_id=sid, added_by=actor.id))
        have.add(sid)
        added += 1
    return added


def remove_students(db: OrmSession, batch: CreditBatch, *, student_ids=None,
                    pattern: str = "") -> int:
    q = db.query(CreditBatchStudent).filter(CreditBatchStudent.batch_id == batch.id)
    if pattern:
        q = q.filter(CreditBatchStudent.student_id.like(_like(check_pattern(pattern))))
    else:
        q = q.filter(CreditBatchStudent.student_id.in_(list(student_ids or [])))
    return q.delete(synchronize_session=False)


# ======================= 判定 =======================

def counts(batch: CreditBatch, rec: CreditRecord) -> bool:
    if rec.excluded:
        return False
    if rec.source == "bv" and rec.bv_state != COUNTED_STATE:
        return False
    d = rec.service_date
    return d is not None and batch.range_start <= d <= batch.range_end


def not_counted_reason(batch: CreditBatch, rec: CreditRecord) -> str:
    """不计入的原因，给页面上「是否计入」那一列。计入的返回空串。"""
    if rec.excluded:
        return "已排除"
    d = rec.service_date
    if d is None or not (batch.range_start <= d <= batch.range_end):
        return "不在认定范围"
    if rec.source == "bv" and rec.bv_state != COUNTED_STATE:
        return "待核实"
    return ""


@dataclass
class Verdict:
    counted: int = 0
    hours: float = 0
    single: int = 0
    passed: bool = False
    short: list[str] = field(default_factory=list)   # 还差什么，一项一句
    # 同样的内容拆成数字，前端按界面语言自己拼：[类型, 差几, 单次门槛小时]
    gaps: list[list] = field(default_factory=list)

    def short_text(self) -> str:
        return "、".join(self.short)


def _num(x: float) -> str:
    return f"{x:g}"


@dataclass
class Unit:
    """判定和学生页按「活动」算的一条：同一志愿北京活动、服务日期连着的几条记录合成一条。

    负责人 2026-12-10 定：同一活动 id、日期连续（隔天，或同一天）的合并，连续多天都并进来；
    时长相加，算一个活动，「单次时长」也按合并后的判。计入状态不同的不合并
    （比如一条在认定范围内、下一天在范围外），各自的原因才说得清。
    """
    records: list[CreditRecord]
    reason: str          # 不计入的原因；计入为空

    @property
    def counted(self) -> bool:
        return not self.reason

    @property
    def hours(self) -> float:
        return round(sum(r.hours or 0 for r in self.records), 2)

    @property
    def start(self):
        return self.records[0].service_date

    @property
    def end(self):
        return self.records[-1].service_date


def units(batch: CreditBatch, records: list[CreditRecord]) -> list[Unit]:
    """把记录合成按活动算的条目，按开始日期从新到旧排。"""
    out: list[Unit] = []
    groups: dict[tuple, list[CreditRecord]] = {}
    for r in records:
        reason = not_counted_reason(batch, r)
        if r.source == "bv" and r.bv_activity_id and r.service_date is not None:
            groups.setdefault((r.bv_activity_id, reason), []).append(r)
        else:
            out.append(Unit([r], reason))
    for (_aid, reason), rows in groups.items():
        rows.sort(key=lambda x: (x.service_date, x.created_at or now(), x.id or ""))
        cur = [rows[0]]
        for r in rows[1:]:
            if (r.service_date - cur[-1].service_date).days <= 1:
                cur.append(r)
            else:
                out.append(Unit(cur, reason))
                cur = [r]
        out.append(Unit(cur, reason))
    out.sort(key=lambda u: (u.start is not None, u.start or date.min), reverse=True)
    return out


def judge(batch: CreditBatch, records: list[CreditRecord]) -> Verdict:
    """按批次启用的规则判，按合并后的条目算。三条都没启用时，有导入就算达标。"""
    v = Verdict()
    for u in units(batch, records):
        if u.counted:
            v.counted += 1
            v.hours += u.hours
            if batch.rule_single_on and u.hours >= batch.rule_single_hours:
                v.single += 1
    v.hours = round(v.hours, 2)
    if batch.rule_count_on and v.counted < batch.rule_count:
        n = batch.rule_count - v.counted
        v.short.append(f"{n} 个活动")
        v.gaps.append(["count", n, None])
    if batch.rule_hours_on and v.hours < batch.rule_hours:
        n = round(batch.rule_hours - v.hours, 2)
        v.short.append(f"{_num(n)} 小时")
        v.gaps.append(["hours", n, None])
    if batch.rule_single_on and v.single < batch.rule_single_times:
        n = batch.rule_single_times - v.single
        v.short.append(f"{n} 次单次不少于 {_num(batch.rule_single_hours)} 小时的活动")
        v.gaps.append(["single", n, batch.rule_single_hours])
    v.passed = not v.short
    return v


def short_reasons(db: OrmSession, batch: CreditBatch, user_ids) -> dict[str, str]:
    """一批人各自还差什么（「还差 2 个活动、12 小时」），达标的不在结果里。一次查完明细。"""
    ids = list(user_ids)
    if not ids:
        return {}
    by_user: dict[str, list[CreditRecord]] = {}
    for r in (db.query(CreditRecord)
              .filter(CreditRecord.batch_id == batch.id, CreditRecord.user_id.in_(ids))):
        by_user.setdefault(r.user_id, []).append(r)
    out = {}
    for uid_ in ids:
        v = judge(batch, by_user.get(uid_, []))
        if not v.passed:
            out[uid_] = "还差 " + v.short_text()
    return out


def rules_text(batch: CreditBatch) -> str:
    """这次认定用的规则，一句话：导出表第 1 行用。"""
    parts = []
    if batch.rule_count_on:
        parts.append(f"活动数目不少于 {batch.rule_count} 个")
    if batch.rule_hours_on:
        parts.append(f"总时长不少于 {_num(batch.rule_hours)} 小时")
    if batch.rule_single_on:
        parts.append(f"单次不少于 {_num(batch.rule_single_hours)} 小时的活动"
                     f"不少于 {batch.rule_single_times} 次")
    rule = "；".join(parts) or "未启用任何规则，导入即达标"
    return (f"认定规则：{rule}。认定时间范围：{batch.range_start.isoformat()} 至 "
            f"{batch.range_end.isoformat()}（按服务日期）。同一活动日期连续的记录合并为一个活动。")


def user_records(db: OrmSession, batch: CreditBatch, user_id: str) -> list[CreditRecord]:
    return (db.query(CreditRecord)
            .filter(CreditRecord.batch_id == batch.id, CreditRecord.user_id == user_id)
            .order_by(CreditRecord.service_date.desc().nullslast(),
                      CreditRecord.created_at).all())


def import_row(db: OrmSession, batch: CreditBatch, user_id: str) -> CreditImport:
    row = db.query(CreditImport).filter_by(batch_id=batch.id, user_id=user_id).first()
    if row is None:
        row = CreditImport(id=uid("cri"), batch_id=batch.id, user_id=user_id,
                           import_count=0, counted=0, counted_hours=0, passed=False)
        db.add(row)
    return row


def rejudge(db: OrmSession, batch: CreditBatch, user_id: str, actor: User) -> Verdict:
    db.flush()
    v = judge(batch, user_records(db, batch, user_id))
    row = import_row(db, batch, user_id)
    row.counted, row.counted_hours, row.passed = v.counted, v.hours, v.passed
    row.judged_at, row.judged_by = now(), actor.id
    return v


def rejudge_batch(db: OrmSession, batch: CreditBatch, actor: User) -> int:
    """规则或认定时间范围改了，已导入的人全部重算。"""
    ids = [u for (u,) in db.query(CreditImport.user_id).filter_by(batch_id=batch.id).all()]
    for user_id in ids:
        rejudge(db, batch, user_id, actor)
    return len(ids)


# ======================= 导入 =======================

def replace_bv_records(db: OrmSession, batch: CreditBatch, user: User,
                       records: list[bv2008.Record]) -> None:
    """用志愿北京的明细整批换掉此人在本批次里志愿北京来的行。

    管理员的排除按志愿北京记录 id 带到新行上：重导不该把管理员剔掉的那条又算回来。
    手动加的行不动。
    """
    old = (db.query(CreditRecord)
           .filter(CreditRecord.batch_id == batch.id, CreditRecord.user_id == user.id,
                   CreditRecord.source == "bv").all())
    excluded = {r.bv_record_id: r for r in old if r.excluded}
    for r in old:
        db.delete(r)
    db.flush()
    t = now()
    for rec in records:
        row = CreditRecord(
            id=uid("crr"), batch_id=batch.id, user_id=user.id, source="bv",
            bv_record_id=rec.record_id, bv_activity_id=rec.activity_id,
            activity_name=rec.activity_name[:255], org_name=rec.org_name[:255],
            service_date=rec.service_date, activity_end=rec.activity_end,
            hours=rec.hours, notes=rec.notes, bv_record_type=rec.record_type[:8],
            bv_state=rec.state[:8], bv_publicity=rec.publicity[:8],
            bv_updated_at=rec.updated_at, created_at=t, add_reason="",
            excluded=False, exclude_reason="")
        prev = excluded.get(rec.record_id)
        if prev is not None:
            row.excluded, row.exclude_reason = True, prev.exclude_reason
            row.excluded_by, row.excluded_at = prev.excluded_by, prev.excluded_at
        db.add(row)
    imp = import_row(db, batch, user.id)
    imp.imported_at = t
    imp.import_count = (imp.import_count or 0) + 1


class BindError(ValueError):
    """绑定不了。message 给学生看；reason 记进留痕给管理员看。"""

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


MSG_MISMATCH = ("该账号信息与管理平台的资料不一致，请确认您使用本人账号导入；"
                "如资料有误，请在右上角反馈校青协处理。")
MSG_UNVERIFIED = "该账号未完成实名认证，不能用于学分认定。请在志愿北京上完成实名认证后重试。"
MSG_OTHER_BOUND = ("您已绑定过志愿北京账号，暂不支持绑定新账号；"
                   "如需更换，请在右上角反馈校青协处理。")
MSG_TAKEN = "该志愿北京账号已被其他同学绑定，如有疑问请在右上角反馈校青协处理。"


def ensure_binding(db: OrmSession, user: User, profile: bv2008.Profile,
                   token: str) -> BvBinding:
    """已绑定的核对是不是同一个账号；没绑定的比对身份，通过就绑上。"""
    mine = db.get(BvBinding, user.id)
    if mine is not None:
        if mine.bv_uid != profile.uid:
            raise BindError(MSG_OTHER_BOUND, "扫码账号与已绑定的不是同一个")
        return mine
    taken = db.query(BvBinding).filter_by(bv_uid=profile.uid).first()
    if taken is not None:
        raise BindError(MSG_TAKEN, "志愿北京账号已绑定其他平台账号")
    if not profile.verified:
        raise BindError(MSG_UNVERIFIED, "志愿北京账号未实名认证")
    proof_name = ""
    if user.no_mainland_id and profile.gender == user.gender:
        proof_name = bv2008.fetch_proof_name(token)
    reason = bv2008.match_identity(
        id_card=user.id_card or "", no_mainland_id=user.no_mainland_id,
        gender=user.gender or "", name=user.name or "", profile=profile,
        proof_name=proof_name)
    if reason:
        raise BindError(MSG_MISMATCH, reason)
    row = BvBinding(user_id=user.id, bv_uid=profile.uid, bound_at=now())
    db.add(row)
    db.flush()
    return row


def unimported_users(db: OrmSession, batch: CreditBatch) -> list[User]:
    """名单里有账号、还没从志愿北京导入过的人。"""
    done = (db.query(CreditImport.user_id)
            .filter(CreditImport.batch_id == batch.id, CreditImport.imported_at.isnot(None)))
    listed = (db.query(CreditBatchStudent.student_id)
              .filter(CreditBatchStudent.batch_id == batch.id))
    return (db.query(User)
            .filter(User.student_id.in_(listed), User.merged_into_id.is_(None),
                    User.id.notin_(done))
            .all())


def remind_before_deadline(db: OrmSession) -> int:
    """截止前 REMIND_BEFORE 提醒名单里还没导入的人。每个截止时间只提醒一次。"""
    from .notify import notify

    t = now()
    rows = (db.query(CreditBatch)
            .filter(CreditBatch.status == "open", CreditBatch.deadline.isnot(None),
                    CreditBatch.deadline > t, CreditBatch.deadline <= t + REMIND_BEFORE,
                    (CreditBatch.reminded_for.is_(None))
                    | (CreditBatch.reminded_for != CreditBatch.deadline))
            .all())
    sent = 0
    for b in rows:
        b.reminded_for = b.deadline
        content = (f"学分认定将于 {b.deadline.month} 月 {b.deadline.day} 日截止，"
                   "您还没有导入志愿服务记录，请尽快导入。")
        for u in unimported_users(db, b):
            notify(db, u, "学分认定即将截止", content, data={"route": "credit"})
            sent += 1
        db.commit()
    return sent
