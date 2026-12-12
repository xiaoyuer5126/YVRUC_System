"""平台设置：青协自己会改的业务规则，管理员在「平台设置」页改，改了立即生效。

每一项的默认值就是 config.py 里的同名常量；库里（platform_settings 表）只存
改过的项，没改过的一律回落到 config。代码里读 `rules.PROMOTE_CONFIRM_HOURS`
这样的属性，拿到的就是当前生效的值。

后端是多进程的（YVRUC_WORKERS），每个进程各有一份缓存。保存设置时往 Redis
写一个新的版本号；各进程至多每 CHECK_SECONDS 秒看一次版本号，变了就从库里
重读——所以改完之后最多这么几秒，四个进程就都换成新值。Redis 连不上时按
同样的间隔直接重读库：慢一点，但不会一直用着旧值。

运维参数（几点发提醒、保留多少天、磁盘阈值）不在这里，在 .env，见 config.py。
"""
from __future__ import annotations

import contextlib
import secrets
import threading
import time
from dataclasses import dataclass

import redis

from . import config

CHECK_SECONDS = 1.0
VERSION_KEY = "yvruc:rules:version"


@dataclass(frozen=True)
class Rule:
    key: str
    group: str
    label: str
    unit: str
    lo: int
    hi: int
    help: str = ""
    # number：填整数；switch：开关，1 开 0 关（lo/hi 固定 0、1）
    kind: str = "number"

    def show(self, value: int) -> str:
        """写进操作日志的样子：开关写「开启 / 关闭」，数值照写。"""
        if self.kind == "switch":
            return "开启" if value else "关闭"
        return str(value)

    def default(self) -> int:
        if self.key in _VIOLATION_KEYS:
            return int(config.VIOLATION_WEIGHTS[_VIOLATION_KEYS[self.key]])
        return int(getattr(config, self.key))


# 违规扣分在 config 里是一个 dict，设置页上拆成四项分别改
_VIOLATION_KEYS = {"VIOLATION_LATE": "late", "VIOLATION_LEAVE": "leave",
                   "VIOLATION_PASSIVE": "passive", "VIOLATION_OTHER": "other"}

GROUPS = ["报名与候补", "签到", "提示分", "其他"]

RULES: list[Rule] = [
    Rule("PROMOTE_CONFIRM_HOURS", "报名与候补", "候补转正确认时间", "小时", 1, 24,
         "有候补名额空出时，志愿者有这些时间确认，夜间不计时；超时视为放弃"),
    Rule("PROMOTE_QUIET_START", "报名与候补", "夜间不计时：开始", "点", 18, 23,
         "从这个整点起到次日结束整点，确认时间暂停计时"),
    Rule("PROMOTE_QUIET_END", "报名与候补", "夜间不计时：结束", "点", 0, 12),
    Rule("LOCK_HOURS_DEFAULT", "报名与候补", "名单自动确认（新岗位默认）", "小时", 0, 168,
         "新建岗位时预填的「开场前 N 小时自动确认名单」，0 为不自动确认；只影响之后新建的岗位"),
    Rule("LOCK_HOURS_MAX", "报名与候补", "名单自动确认最多提前", "小时", 1, 168,
         "管理者为岗位设置自动确认时间时的上限"),
    Rule("REG_REMINDER_MINUTES", "报名与候补", "报名开始提醒提前", "分钟", 1, 60,
         "订阅了报名开始提醒的人，在开始前这么久收到提醒"),
    Rule("EDIT_LOCK_HOURS", "报名与候补", "编辑状态自动解除", "小时", 1, 24,
         "管理者点了「调整岗位」这么久没保存，系统自动解冻并恢复报名"),
    Rule("URGENT_LIMIT", "报名与候补", "急招置顶最多", "个", 1, 20),
    Rule("CHECKIN_WINDOW_PAD_MINUTES", "签到", "签到码可签时段放宽", "分钟", 0, 180,
         "生成签到码时，可签时段在岗位起止时间前后各放宽此值（生成时仍可修改）"),
    Rule("CHECKIN_REMINDER_MINUTES", "签到", "签到提醒提前", "分钟", 5, 240,
         "在岗位时段开始前此时间向志愿者发送签到提醒"),
    Rule("CHECKOUT_REMINDER_MINUTES", "签到", "签退提醒提前时间", "分钟", 1, 120,
         "在岗位时段结束前此时间，向已签到、未签退的志愿者发送签退提醒"),
    Rule("GEO_RADIUS_DEFAULT_M", "签到", "定位签到默认半径", "米", 30, 10000),
    Rule("GEO_RADIUS_MIN_M", "签到", "定位签到最小半径", "米", 10, 1000),
    Rule("GEO_RADIUS_MAX_M", "签到", "定位签到最大半径", "米", 100, 10000),
    Rule("SCORE_BASE", "提示分", "起始分（也是上限）", "分", 10, 1000,
         "提示分每次查看时按全部记录重算，改了分值所有人的历史分一起按新分值算"),
    Rule("SCORE_ALERT_BELOW", "提示分", "低于多少分挂感叹号", "分", 0, 1000),
    Rule("SCORE_PER_ACTIVITY", "提示分", "顺利参与一个活动加", "分", 0, 100,
         "签到过、无违规、无名单确认后退出"),
    Rule("LOCKED_QUIT_WEIGHT", "提示分", "名单确认后退出扣分（每活动）", "分", 0, 100),
    Rule("VIOLATION_LATE", "提示分", "违规扣分：迟到早退", "分", 0, 100),
    Rule("VIOLATION_LEAVE", "提示分", "违规扣分：无故请假", "分", 0, 100),
    Rule("VIOLATION_PASSIVE", "提示分", "违规扣分：消极志愿", "分", 0, 100),
    Rule("VIOLATION_OTHER", "提示分", "违规扣分：其他", "分", 0, 100),
    Rule("RECORD_WARN_HOURS", "其他", "时长补录超过多少提示核对", "小时", 1, 500),
    Rule("CLAIM_ENABLED", "其他", "受理校外时长补登", "", 0, 1,
         "关闭后志愿者看不到补登入口，也不能新提交或重新登记；已提交的补登照常审批、"
         "撤销和导出，已通过的照常计入时长", kind="switch"),
    Rule("CLAIM_HOURS_MAX", "其他", "校外时长补登单条上限", "小时", 1, 200),
    Rule("CLAIM_PER_HOUR", "其他", "校外时长补登每人每小时", "条", 1, 60),
    Rule("FEEDBACK_PER_HOUR", "其他", "意见反馈每人每小时", "条", 1, 60),
]
BY_KEY = {r.key: r for r in RULES}


def check(values: dict[str, int]) -> str | None:
    """几项之间的约束。values 是改完之后的全部生效值；不通过返回一句原因。"""
    v = values
    if v["PROMOTE_QUIET_START"] <= v["PROMOTE_QUIET_END"]:
        return "夜间不计时的开始须晚于结束（跨午夜）"
    if v["LOCK_HOURS_DEFAULT"] > v["LOCK_HOURS_MAX"]:
        return "名单自动确认的默认值不能超过上限"
    if not v["GEO_RADIUS_MIN_M"] <= v["GEO_RADIUS_DEFAULT_M"] <= v["GEO_RADIUS_MAX_M"]:
        return "定位签到默认半径要在最小与最大半径之间"
    if v["SCORE_ALERT_BELOW"] > v["SCORE_BASE"]:
        return "挂感叹号的分数线不能高于起始分"
    return None


# ======================= 读取与缓存 =======================

_lock = threading.Lock()
_stored: dict[str, int] | None = None   # 库里改过的项
_version: str | None = None
_checked_at = 0.0
_redis = redis.Redis.from_url(config.REDIS_URL, decode_responses=True,
                              socket_timeout=1, socket_connect_timeout=1)


def _remote_version() -> str | None:
    """Redis 里的版本号；连不上返回 None，调用方按「可能变了」处理。"""
    try:
        return _redis.get(VERSION_KEY) or ""
    except redis.RedisError:
        return None


def _load() -> dict[str, int]:
    from .database import SessionLocal
    from .models import PlatformSetting
    with SessionLocal() as db:
        return {row.key: row.value for row in db.query(PlatformSetting)
                if row.key in BY_KEY}


def stored() -> dict[str, int]:
    global _stored, _version, _checked_at
    with _lock:
        if _stored is not None and time.monotonic() - _checked_at < CHECK_SECONDS:
            return _stored
        ver = _remote_version()
        if _stored is None or ver is None or ver != _version:
            _stored = _load()
            _version = ver
        _checked_at = time.monotonic()
        return _stored


def changed() -> None:
    """设置保存并提交之后调用：本进程立刻作废，别的进程看版本号。"""
    global _stored
    with _lock:
        _stored = None
    with contextlib.suppress(redis.RedisError):
        _redis.set(VERSION_KEY, secrets.token_hex(8))


def get(key: str) -> int:
    rule = BY_KEY[key]
    value = stored().get(key)
    return rule.default() if value is None else value


def effective() -> dict[str, int]:
    return {r.key: get(r.key) for r in RULES}


def __getattr__(name: str):
    if name in BY_KEY:
        return get(name)
    if name == "VIOLATION_WEIGHTS":
        return {kind: get(key) for key, kind in _VIOLATION_KEYS.items()}
    raise AttributeError(name)
