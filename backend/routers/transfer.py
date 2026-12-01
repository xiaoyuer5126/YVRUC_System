"""学号变更后的账号转接：本人自助（核对资料 + 短信验证码）与管理员手动。

并数据的规则在 account_merge.py。这里只管「凭什么认定新旧两个账号是同一个人」：

  · 旧学号只用来**找到**旧账号。学号是半公开的，班级名单、活动名单上都有；
  · 微信号必须与旧账号登记的一致；旧账号填过身份证号的，身份证号也必须一致；
    新账号自己填过身份证号的，也得和旧账号的一致，拿别人的旧账号并不进来；
  · 最后一道是发到旧账号登记手机号的短信验证码：拿着那部手机才收得到，
    旧账号没填身份证号（港澳台、留学生、当年没填）的人也靠它核实。
  · 学号不存在、已转接过、资料对不上都回同一句「信息不符」：转接页不能当成
    探测学号存在与否的工具。按人、按出口 IP 限次。

收不到验证码（旧手机号停用了）的，由管理员手动转接，核对什么材料由双方线下沟通。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session as OrmSession

from .. import account_merge as am
from ..database import db_session
from ..deps import require_admin, current_user
from ..integrations.msgcenter import masked
from ..liaison import session_user
from ..locks import note_rate, rate_count
from ..models import User

router = APIRouter(tags=["transfer"])

MISMATCH = "信息不符，请核对旧学号、微信号和身份证号"


class CheckBody(BaseModel):
    old_student_id: str
    wechat: str
    id_card: str = ""


class ConfirmBody(BaseModel):
    code: str


def _over(key: str, limit: int) -> bool:
    """先记一次再比：两个请求同时进来不会双双看到「还没到上限」。"""
    note_rate(key, am.DAY)
    return rate_count(key) > limit


@router.post("/api/me/transfer/check")
def transfer_check(body: CheckBody, request: Request,
                   db: OrmSession = Depends(db_session),
                   user: User = Depends(current_user)):
    """核对旧账号的资料，对上了就往旧账号的手机号发验证码。

    再点一次就是重发：重新核对、重新发码，按每天的发送次数限。
    """
    ip = request.client.host if request.client else "unknown"
    if _over(f"merge-check:{user.id}", am.CHECKS_PER_DAY) \
            or _over(f"merge-check-ip:{ip}", am.CHECKS_PER_IP_PER_DAY):
        raise HTTPException(429, "今日核对次数已达上限，请明天再试，或联系管理员转接")

    old = db.query(User).filter(
        User.student_id == body.old_student_id.strip()).first()
    if (am.check_pair(old, user) or not (old.wechat or "").strip()
            or not am.same_text(body.wechat, old.wechat)):
        raise HTTPException(400, MISMATCH)
    if (old.id_card or "").strip():
        if not am.same_id_card(body.id_card, old.id_card):
            raise HTTPException(400, MISMATCH)
        if (user.id_card or "").strip() and not am.same_id_card(user.id_card, old.id_card):
            raise HTTPException(400, MISMATCH)
    # 资料已经对上了，再说手机号的事不算泄露
    if not (old.phone or "").strip():
        raise HTTPException(409, "旧账号未登记手机号，无法接收验证码，请联系管理员转接")

    if _over(f"merge-send:{user.id}", am.SENDS_PER_DAY):
        raise HTTPException(429, "今日验证码发送次数已达上限，请明天再试，或联系管理员转接")
    try:
        code = am.store_code(user.id, old.id)
        sent = am.send_code(old.phone, old.student_id, code)
    except am.SmsUnavailable as exc:
        raise HTTPException(409, "短信发送暂不可用，请联系管理员转接") from exc
    if not sent:
        raise HTTPException(502, "验证码发送失败，请稍后重试，或联系管理员转接")
    return {"masked_phone": masked(old.phone), "ttl_minutes": am.CODE_TTL_SECONDS // 60}


@router.post("/api/me/transfer/confirm")
def transfer_confirm(body: ConfirmBody, db: OrmSession = Depends(db_session),
                     user: User = Depends(current_user)):
    old_id, error = am.check_code(user.id, body.code)
    if old_id is None:
        raise HTTPException(400, error)
    return _merge(db, db.get(User, old_id), user, actor=user, how="self")


def _merge(db: OrmSession, old: User | None, new: User, *, actor: User, how: str) -> dict:
    try:
        result = am.merge(db, old, new, actor=actor, how=how)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    db.refresh(new)
    return {"ok": True, **result, "user": session_user(db, new)}


# ======================= 管理员手动转接 =======================

def _pair(db: OrmSession, old_sid: str, new_sid: str) -> tuple[User, User]:
    old = db.query(User).filter(User.student_id == old_sid.strip()).first()
    new = db.query(User).filter(User.student_id == new_sid.strip()).first()
    if new is None:
        raise HTTPException(404, "未找到该新学号，需本人先用新学号登录一次")
    reason = am.check_pair(old, new)
    if reason:
        raise HTTPException(409, reason)
    return old, new


class AdminBody(BaseModel):
    old_student_id: str
    new_student_id: str


@router.get("/api/staff/transfer/preview")
def admin_preview(old_student_id: str, new_student_id: str,
                  db: OrmSession = Depends(db_session),
                  user: User = Depends(require_admin)):
    old, new = _pair(db, old_student_id, new_student_id)
    return am.preview(db, old, new)


@router.post("/api/staff/transfer")
def admin_transfer(body: AdminBody, db: OrmSession = Depends(db_session),
                   user: User = Depends(require_admin)):
    old, new = _pair(db, body.old_student_id, body.new_student_id)
    return _merge(db, old, new, actor=user, how="admin")
