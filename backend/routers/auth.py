"""认证与基础元数据接口。

登录唯一入口是学校统一身份认证（微人大 SSO），由 integrations/sso.py 适配。

SSO 接通之前，开发小组需要一个能进系统的口子：`/api/auth/demo-login`
选学号登录，但**必须同时满足**两个条件才存在——SSO 尚未接通，且部署时
配置了 YVRUC_DEMO_PASSWORD 共享口令。任一不满足，这个接口连路由都不注册。
学校 SSO 上线后，删掉本文件里 demo 相关的三个接口即可，其余代码不受影响。
"""
from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession

from .. import config, oplog, rules, school_id
from ..audit import log as audit_log
from ..database import db_session
from ..deps import create_session, current_token, current_user, session_key
from ..integrations import sso
from ..liaison import session_user
from ..locks import (clear_failures, failure_count, issue_ticket,
                     note_failure, note_rate, rate_count)
from ..models import (MANAGER_ROLES, ROLE_LABELS, Session, User,
                      ViolationRecord, uid)
from ..session_cookie import (clear_session_cookie, cookie_secure,
                              set_session_cookie)

router = APIRouter(prefix="/api/auth", tags=["auth"])

# 发起登录时下发、回调时核对的 nonce cookie：见 sso_login_url 与 sso_callback
SSO_NONCE_COOKIE = "yvruc_sso_nonce"

# 只数口令错误：一栋楼共用一个出口 IP，按登录次数限流会误伤正常用户
MAX_FAILED_ATTEMPTS = 10
FAIL_WINDOW_SECONDS = 300


def _logged_in(request: Request, db: OrmSession, user: User, body: dict) -> JSONResponse:
    """开会话、把令牌写进 HttpOnly cookie。响应体里没有令牌：页面脚本拿不到它。

    这台浏览器上原来那个会话一并删掉：新 cookie 会盖掉旧的，旧会话没人再用，
    却在库里一直有效到过期；公用电脑上换人登录时，上一位的会话也跟着作废。
    """
    old = current_token(request)
    if old:
        db.query(Session).filter(Session.token == session_key(old)).delete(
            synchronize_session=False)
    resp = JSONResponse({"user": session_user(db, user), **body})
    set_session_cookie(resp, create_session(db, user),
                       secure=cookie_secure(request.url.scheme, request.headers.get("host", "")))
    return resp


def _in_site_path(next_url: str) -> str:
    """登录后去向只认站内路径，别的一律当作没指定（回到首页）。

    「/」开头、第二个字符不是「/」或「\\」：「//evil.com」「/\\evil.com」在浏览器
    里都是别的站点。去向原样回给前端去跳，要是不在这里卡住，别人发一个带
    next 的登录链接，同学登录完就被带到仿冒的站点上。控制字符一并拒掉。
    """
    if (not next_url.startswith("/") or next_url[1:2] in ("/", "\\")
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in next_url)):
        return ""
    return next_url


def demo_login_enabled() -> bool:
    return bool(config.DEMO_LOGIN_PASSWORD) and sso.mode() == "mock"


@router.get("/sso-mode")
def sso_mode():
    """当前登录方式：真实 SSO 时前端显示跳转按钮，演示模式时显示口令表单。

    只回**方式**，不回跳转地址——那个要点击时才取，见下。
    """
    if demo_login_enabled():
        return {"mode": "demo"}
    if sso.mode() == "mock":
        # SSO 没开且未开演示登录：谁也进不来，如实告诉前端
        return {"mode": "unavailable"}
    return {"mode": sso.mode()}


@router.get("/sso-login-url")
def sso_login_url(request: Request, response: Response, next: str = ""):
    """取授权跳转地址。

    在**点击时**才生成：state 一次一用且有有效期，页面一打开就生成的话，
    用户看一会儿再点就已经过期了。顺带把「登录后回哪去」放进 state——
    从二维码落地页被弹到登录页的人（CheckinLanding.vue），登录完该回到
    原来那个页面，而不是活动广场。

    这个口子不需要登录，每调一次就往 Redis 写一个 state，所以先按客户端 IP
    限流、并挡住超长的 next：不然脚本能把 state 灌满 Redis。限流用「先占后
    判」——先自增再比，两个请求同时进来不会双双看到「还没到上限」。
    """
    if len(next) > 512:
        raise HTTPException(400, "登录后去向地址过长")
    ip = request.client.host if request.client else "unknown"
    key = f"sso-login-url:{ip}"
    note_rate(key, 60)
    if rate_count(key) > config.SSO_LOGIN_URL_PER_MINUTE:
        raise HTTPException(429, "操作过于频繁，请稍后再试")
    if sso.mode() == "mock":
        raise HTTPException(409, "统一身份认证尚未接通")
    login_url, nonce = sso.login_url(_in_site_path(next))
    response.set_cookie(SSO_NONCE_COOKIE, nonce,  # noqa: S105
                        max_age=config.SSO_STATE_SECONDS, path="/api/auth",
                        httponly=True, samesite="lax",
                        secure=cookie_secure(request.url.scheme, request.headers.get("host", "")))
    return {"login_url": login_url}


class DemoLoginBody(BaseModel):
    student_id: str
    password: str


@router.post("/demo-login")
def demo_login(body: DemoLoginBody, request: Request,
               db: OrmSession = Depends(db_session)):
    if not demo_login_enabled():
        raise HTTPException(404, "演示登录未启用，请通过学校统一身份认证登录")
    # 先记下填的学号：口令错、查无此人的失败登录也要留痕
    oplog.mark_login(request, student_id=body.student_id.strip())

    source = f"login:{request.client.host if request.client else 'unknown'}"
    if failure_count(source) >= MAX_FAILED_ATTEMPTS:
        raise HTTPException(429, "口令错误次数过多，请 5 分钟后再试")

    # compare_digest：口令比对不能因为长度/前缀不同而提前返回
    if not secrets.compare_digest(body.password, config.DEMO_LOGIN_PASSWORD):
        note_failure(source, FAIL_WINDOW_SECONDS)
        raise HTTPException(401, "演示口令不正确")

    sid = body.student_id.strip()
    user = db.query(User).filter(User.student_id == sid).first()
    if user is None:
        raise HTTPException(404, f"平台中不存在学号为 {sid} 的档案")
    clear_failures(source)
    oplog.mark_login(request, user=user)
    return _logged_in(request, db, user, {"mode": "demo"})


@router.get("/demo-accounts")
def demo_accounts(db: OrmSession = Depends(db_session)):
    """演示登录页的快捷账号列表。不含口令，拿到也登不进去。"""
    if not demo_login_enabled():
        return []
    # 各取前几位就够：用户表只增不减，整表读出来再切片会随办学年份越来越慢
    manager = or_(*[User.roles.contains([r]) for r in MANAGER_ROLES])
    staff = (db.query(User).filter(manager)
             .order_by(User.student_id).limit(4).all())
    students = (db.query(User)
                .filter(User.user_type == "student", ~manager)
                .order_by(User.student_id).limit(8).all())

    def label(u: User) -> str:
        kind = "老师" if u.user_type == "teacher" else "学生"
        return f"{u.name}｜{u.student_id}｜{kind}·{u.active_role_label()}"

    return [{"label": label(u), "student_id": u.student_id,
             "roles": u.roles or [], "user_type": u.user_type}
            for u in [*staff, *students]]


class SsoCallbackBody(BaseModel):
    # code 与 state 走请求体而不是查询串：查询串会原样进 nginx 访问日志和
    # Referer，而授权码就是一张能换身份的凭证。
    code: str
    state: str


@router.post("/sso-callback")
def sso_callback(body: SsoCallbackBody, request: Request,
                 db: OrmSession = Depends(db_session)):
    """统一身份认证回调：用授权码换身份，换到谁就给谁开会话。"""
    oplog.mark_login(request)
    if sso.mode() == "mock":
        raise HTTPException(409, "统一身份认证尚未接通")
    # 回调必须带上发起登录时写下的 nonce cookie，否则这次跳转不是本浏览器
    # 发起的（登录 CSRF），也可能是重放别人的回调地址
    nonce = request.cookies.get(SSO_NONCE_COOKIE, "")
    try:
        info = sso.handle_callback(body.code, body.state, nonce)
    except PermissionError as exc:
        # state 核销不掉或 nonce 对不上：伪造、已用过或过期，这条回调不该被信任
        raise HTTPException(400, str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(502, f"统一身份认证校验失败：{exc}") from exc

    sid = (info.get("student_id") or "").strip()
    if not sid:
        raise HTTPException(502, "统一身份认证未返回学号")
    oplog.mark_login(request, student_id=sid)

    user = db.query(User).filter(User.student_id == sid).first()
    if user is None:
        user = _provision(db, info)
    else:
        _sync_from_school(db, user, info)
    _grant_bootstrap_admin(db, user)
    oplog.mark_login(request, user=user)
    resp = _logged_in(request, db, user,
                      {"mode": sso.mode(), "next": info.get("next") or ""})
    resp.delete_cookie(SSO_NONCE_COOKIE, path="/api/auth")  # noqa: S105
    return resp


# 学校是这几项的权威来源：升学年、转专业、改名都会在下次登录时同步过来。
# 手机号、微信、身份证号、校区**不在此列**——学校侧没有这些数据，是本人
# 自己填的，这里覆盖一下就等于把人填好的东西清空了。
_SCHOOL_FIELDS = ("name", "user_type", "grade", "stage", "college", "gender")


def _sync_from_school(db: OrmSession, user: User, ident: dict) -> None:
    """每次登录都用学校的说法刷新档案。

    只覆盖学校**确实给了值**的字段：返回空值意味着学校那边也没有这项数据，
    不该拿它去清掉本地已有的值。
    """
    changed = [f for f in _SCHOOL_FIELDS
               if ident.get(f) and getattr(user, f) != ident[f]]
    if not changed:
        return
    for f in changed:
        setattr(user, f, ident[f])
    db.commit()


def _grant_bootstrap_admin(db: OrmSession, user: User) -> None:
    """学号列在 YVRUC_BOOTSTRAP_ADMINS 里、还没有管理员身份的，补上管理员。

    空库里没有管理员，没人能进「角色」页给别人授权；不在登录时补，就只能
    手改数据库。只追加 admin、不动其他身份：本人原来是志愿者或发起方，照样是。
    """
    if user.student_id not in config.BOOTSTRAP_ADMINS or "admin" in (user.roles or []):
        return
    before = list(user.roles or [])
    # roles 是 JSON 列，原地 append 不会被识别为改动，要整个换掉
    user.roles = [*before, "admin"]
    audit_log(db, actor=None, action="update", target_type="user",
              target_id=user.id,
              target_label=f"{user.name}（{user.student_id}）",
              summary="启动时按配置授予管理员身份"
                      + ("（原有身份："
                         + ("、".join(ROLE_LABELS.get(r, r) for r in before) or "无")
                         + "）"))
    db.commit()


def _provision(db: OrmSession, ident: dict) -> User:
    """给第一次登录的师生建本地档案。

    平台不对志愿者设准入名单，师生第一次登录就该能用；要是要求先由管理员
    录入，SSO 接通了也没人进得来。年级、学段、学院、性别学校在登录时一并
    给出（见 integrations/sso.py 的 `_identity`），手机号、微信、身份证号、
    校区学校没有，由本人到「个人资料」补全——缺任一项都会拦住报名并弹完善
    表单，这条路径早就有了。

    按身份类型预置角色：学生给 student，老师给 initiator——老师自动是活动
    发起方，能直接发起活动；管理类权限仍由管理员在「角色」页显式授予。
    老师不参与志愿报名，也就不需要补充手机号等个人信息。
    """
    sid = ident["student_id"]
    # _identity 通常已经把学校没给的部分按学号补好了（见 integrations/sso.py）。
    # 这里再兜一次，是为了让残缺的 ident 不至于静默建出一个没有年级学段、
    # 连身份类型都错了的档案——那种错要等到筛选人时才看得出来。
    fallback_type, fallback_grade, fallback_stage = school_id.parse(sid)
    user_type = ident.get("user_type") or fallback_type
    user = User(id=uid("u"), student_id=sid,
                name=ident.get("name") or sid, user_type=user_type,
                grade=ident.get("grade") or fallback_grade,
                stage=ident.get("stage") or fallback_stage,
                college=ident.get("college") or "",
                gender=ident.get("gender") or "",
                roles=["student"] if user_type == "student" else ["initiator"])
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # 同一个人同时点了两下登录：student_id 的唯一索引挡下第二条，
        # 改用已经建好的那条，别把第二次登录变成 500
        db.rollback()
        existing = db.query(User).filter(User.student_id == sid).first()
        if existing is None:
            raise
        return existing
    return user


@router.post("/logout")
def logout(request: Request, token: str = Depends(current_token),
           db: OrmSession = Depends(db_session)):
    """只吊销当前这一个会话，不影响该用户在别的设备上的登录。

    不要求登录有效：会话已经过期的人点退出，也要把浏览器里的 cookie 清掉，
    而不是回一个 401 把人当成「登录过期」再踢一遍。
    """
    row = db.get(Session, session_key(token)) if token else None
    if row is not None:
        user = db.get(User, row.user_id)
        if user is not None:
            oplog.mark_actor(request, user)
        db.delete(row)
        db.commit()
    resp = JSONResponse({"ok": True})
    clear_session_cookie(resp, secure=cookie_secure(request.url.scheme, request.headers.get("host", "")))
    return resp


@router.get("/me")
def me(user: User = Depends(current_user),
       db: OrmSession = Depends(db_session)):
    return {"user": session_user(db, user)}


class TicketBody(BaseModel):
    path: str


@router.post("/download-ticket")
def download_ticket(body: TicketBody, user: User = Depends(current_user)):
    """换一张下载票。

    导出与学习材料是 <a> 直链，带不了 X-Identity 头，直链本身也不凭 cookie
    放行（见 deps.current_user_download）。票绑定这一个网址、一分钟有效，所以
    就算随地址落进日志也换不出任何东西。权限仍由目标接口自己把关，这张票只
    证明「是谁、以哪个身份」。
    """
    path = body.path.strip()
    # 「|」是票据内容的分隔符（见 locks.issue_ticket），合法网址里不会有
    if not path.startswith("/api/") or "|" in path:
        raise HTTPException(400, "下载地址不合法")
    # 票记下换票时的身份视角：下载时按同一个身份判权（见 deps.current_user_download）
    return {"ticket": issue_ticket(user.id, path.split("?")[0],
                                   config.DOWNLOAD_TICKET_SECONDS,
                                   user.view() or "")}


# —— 前端需要的常量 ——

@router.get("/constants")
def constants(user: User = Depends(current_user)):
    from .. import ai
    from .materials import ANSWER_FILE_ORDER, ANSWER_FILE_TYPES
    return {
        "recruit_modes": config.RECRUIT_MODES,
        "violation_kinds": ViolationRecord.KINDS,
        "campuses": config.CAMPUSES,
        "stages": config.STAGES,
        "volunteer_benefit_default": config.DEFAULT_VOLUNTEER_BENEFIT,
        "rules": {
            "lock_hours_default": rules.LOCK_HOURS_DEFAULT,
            "lock_hours_max": rules.LOCK_HOURS_MAX,
            "confirm_hours": rules.PROMOTE_CONFIRM_HOURS,
            # 确认窗夜间不计时的起止整点，[23, 8] 即 23:00–次日 8:00
            "confirm_quiet": [rules.PROMOTE_QUIET_START, rules.PROMOTE_QUIET_END],
            # 定位签到半径：默认值与可填范围（米）
            "geo_radius": [rules.GEO_RADIUS_DEFAULT_M, rules.GEO_RADIUS_MIN_M,
                           rules.GEO_RADIUS_MAX_M],
            "checkin_reminder_minutes": rules.CHECKIN_REMINDER_MINUTES,
            # 生成签到码时可签时段在所选那一项起止前后各放宽几分钟（预填用）
            "checkin_window_pad_minutes": rules.CHECKIN_WINDOW_PAD_MINUTES,
            # 订阅报名开始提醒的提前量（活动概览卡上的说明）
            "reg_reminder_minutes": rules.REG_REMINDER_MINUTES,
            # 校外时长补登单条上限（小时）
            "claim_hours_max": rules.CLAIM_HOURS_MAX,
        },
        # 报名问卷文件题的限制：出题时提示管理者、答题时提示志愿者，与上传接口同源
        "answer_file": {
            "max_mb": config.MAX_MATERIAL_BYTES // (1024 * 1024),
            "max_count": config.MAX_PENDING_ATTACHMENTS,
            "total_mb": config.MAX_PENDING_ATTACHMENT_BYTES // (1024 * 1024),
            # 按固定顺序列（见 ANSWER_FILE_ORDER），漏掉的排在后面
            "exts": ([e for e in ANSWER_FILE_ORDER if e in ANSWER_FILE_TYPES]
                     + sorted(set(ANSWER_FILE_TYPES) - set(ANSWER_FILE_ORDER))),
        },
        # 活动管理里的 智能起草按钮：没配 key 就不出现
        "ai_enabled": ai.enabled(),
    }
