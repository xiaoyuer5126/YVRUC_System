"""消息中心适配：模板消息推送。

模板库覆盖以下场景：
  报名成功 / 候补转正 / 岗位分配 / 活动变更警告 / 活动结束

Mock 模式：把消息落库（notifications 表），前端「消息中心」即收件箱。
真实模式（YVRUC_MSGCENTER_ENABLED=1）：落库之外，再经学校开放平台的消息中心
（opengw）下发。

点开一条通知去哪一页，只有 page_for 这一份规则：站内消息中心按它跳，企业微信
卡片的点击链接也由它拼出来（_link_for，走 extras 的 im_linkUrl）。

**通知只发企业微信通道（channels=4）**。短信按条计费，学校只同意用在一处：
学号变更后转接旧账号时的短信验证码（send_sms）。通知的 YVRUC_MSGCENTER_CHANNELS
里出现 1，启动时 integrations.check() 就拒绝启动。
"""
from __future__ import annotations

import logging
import re

from sqlalchemy import event, update
from sqlalchemy.orm import Session as OrmSession

from .. import config, locks, oplog, rules, sudy_sign
from ..database import SessionLocal
from ..models import Notification, User, uid

log = logging.getLogger(__name__)

# 开放网关下的接口路径（域名为 config.OPENPLATFORM_GATEWAY）
SEND_PATH = "com.sudytech.msgcenter/ucp/_web/_apps/ucpmsg/api/v3/sendMessage.rst"

# 模板库：key → (标题模板, 正文模板)。{xx} 为占位符。
TEMPLATES: dict[str, tuple[str, str]] = {
    "signup_success": (
        "志愿活动报名成功｜{activity}",
        "您已成功报名「{activity}」· {shift}。\n时间：{time}\n{detail}"
        "\n\n如无法参加，请尽早退选；名单确认后退出将被记录。"),
    "waitlist_queued": (
        "已加入候补｜{activity}",
        "「{activity}」· {shift} 名额已满，您已报名候补，当前队列第 {pos} 位。"
        "\n有名额时将通知您，须在转正通知发出后 {confirm_hours} 小时内确认。"),
    # 措辞同未录取：只是没排上，不留任何记录
    "waitlist_closed": (
        "候补未能递补｜{activity}",
        "「{activity}」· {shift} 已开始，本次候补未能递补，感谢您的关注。"
        "\n让有爱者有力，让奉献者发光，期待与同学一起参与更多丰富多彩的志愿活动。"),
    "hours_approved": (
        "请确认志愿时长｜{activity}",
        "「{activity}」的志愿时长已核准：您本次记 {hours} 小时。"
        "\n请于 {deadline} 前至「志愿时长」页面确认或提出申诉，超时未确认的，"
        "视为时长无误，之后修改需报审批。{pay_line}"),
    # 管理者在截止前手动催一次：只发给还没确认、也没在申诉的人
    "hours_remind": (
        "请尽快确认志愿时长｜{activity}",
        "您尚未确认「{activity}」的志愿时长（本次记 {hours} 小时）。"
        "\n请于 {deadline} 前至「志愿时长」页面确认或提出申诉，超时未确认的，"
        "视为时长无误。{pay_line}"),
    # 核准之后管理者改了确认截止时间：只发给还没确认、也没在申诉的人
    "hours_deadline_changed": (
        "志愿时长确认截止时间调整｜{activity}",
        "「{activity}」的志愿时长确认截止时间调整为 {deadline}。"
        "\n您本次记 {hours} 小时，请在此之前至「志愿时长」页面确认或提出申诉，"
        "超时未确认的，视为时长无误。{pay_line}"),
    # 内部叫「锁定」，对志愿者说「已确认」。vb_line 见 hours.lock_hours：
    # 有志愿时长、又不是党校同学的，才提一句要录入志愿北京
    "hours_locked": (
        "志愿时长已确认｜{activity}",
        "「{activity}」的志愿时长已确认，{result}。{vb_line}"
        "\n感谢您的参与！"),
    "application_accepted": (
        "志愿活动录取通知｜{activity}",
        "恭喜您被「{activity}」录取，安排如下：\n{arrangement}"
        "\n请到「我的报名」查看志愿者联络群二维码，"
        "入群后请将群昵称改为「姓名+手机号」。"),
    # 措辞留余地：这一次没排上不代表什么，也不留任何记录
    "application_rejected": (
        "志愿活动未被录取｜{activity}",
        "感谢您报名「{activity}」。本次名额有限，暂未能安排您参加。"
        "\n让有爱者有力，让奉献者发光，期待与同学一起参与更多丰富多彩的志愿活动。"),
    "waitlist_promoted": (
        "候补转正待确认｜{activity}",
        "「{activity}」· {shift} 有名额释放，您已按候补顺序转正！\n"
        "请在 {deadline} 前确认；逾期未确认，名额将顺延至下一位。"),
    # 本人点了「确认转正」：岗位在候补时就定了（一岗一场），所以不叫「分配」，
    # 正文照报名成功写——对他来说这就是报上名了
    "waitlist_confirmed": (
        "候补转正成功｜{activity}",
        "您已确认候补转正，成功报名「{activity}」· {shift}。\n时间：{time}\n{detail}"
        "\n\n如无法参加，请尽早退选；名单确认后退出将被记录。"),
    "assignment": (
        "岗位分配通知｜{activity}",
        "您在「{activity}」· {shift} 的岗位已确定：\n"
        "{position_line}时间：{position_time}\n地点：{position_loc}\n"
        "请查看培训、小组长等信息，活动时按要求到岗签到。{group_line}"),
    # 调岗：管理者把人从一个岗位挪到另一个岗位，时间地点都可能跟着变
    "position_moved": (
        "岗位调整通知｜{activity}",
        "负责人已将您在「{activity}」中的岗位由「{old_position}」调整为：\n"
        "岗位：{position}\n时间：{position_time}\n地点：{position_loc}\n"
        "{arrive_line}如无法参加，请尽快联系负责人。{group_line}"),
    # 岗位设了（或换了）岗位群码，管理者选择通知岗位上已报上名的人
    "position_group_qr": (
        "请加入岗位群｜{activity}",
        "你在「{activity}」的岗位「{position}」设有岗位群，"
        "请在「我的报名」中查看二维码并加入。"),
    "activity_changed": (
        "志愿活动信息变更｜{activity}",
        "「{activity}」有以下改动：\n{change_summary}\n\n请留意最新安排。"),
    "activity_finished": (
        "志愿活动已结束｜{activity}",
        "「{activity}」已结束，感谢您的参与！志愿时长将陆续录入。"),
    "leader_appointed": (
        "您已成为岗位组长｜{activity}",
        "您在「{activity}」已被负责人选为岗位「{position}」组长。\n"
        "时间：{position_time}\n地点：{position_loc}\n"
        "组长任务：{leader_task}\n"
        "请提前与负责人对接现场安排。"),
    # 组开了「按意愿自动设组长」时自动设上的（见 enroll_logic.auto_leader_on_join）：
    # 没有人点过按钮，所以第一句要说清为什么是他
    "leader_auto": (
        "您已成为岗位组长｜{activity}",
        "您报名时表示愿意担任组长，现已成为「{activity}」·「{position}」的组长。\n"
        "时间：{position_time}\n地点：{position_loc}\n"
        "组长任务：{leader_task}\n"
        "请提前与负责人对接现场安排。"),
    # 补招：管理者把人直接加进岗位。还没结束是叫他来，结束了是事后补登记
    "walkin_added": (
        "志愿活动报名成功｜{activity}",
        "负责人已将您加入「{activity}」· {shift}。\n"
        "时间：{time}\n地点：{loc}\n{position_line}{attached}"
        "如无法参加，请尽快联系负责人。"),
    "walkin_recorded": (
        "已补录为志愿者｜{activity}",
        "负责人已将您补录为「{activity}」· {shift} 的志愿者。\n"
        "时间：{time}\n时长以负责人登记为准，录入后可在「我的志愿时长」查看。"),
    "reg_open_reminder": (
        "志愿活动报名提醒｜{activity}",
        "您订阅的「{activity}」即将开始报名。报名先后顺序是重要依据，"
        "可提前打开活动页面准备。\n"
        "活动时间：{time}\n地点：{loc}"),
    # 活动上新提醒（见 watch.py）：reason 说明为什么发给他，reg_line 是报名开始那一行
    "new_activity": (
        "志愿活动上新提醒｜{activity}",
        "「{activity}」已上线，{reason}。\n"
        "组织单位：{organizer}\n活动时间：{time}\n{reg_line}"),
    # 开始前自动发的那条：不看签到码，管理者忘了开码时志愿者到场会提醒他
    "checkin_reminder": (
        "志愿活动签到提醒｜{activity}",
        "您报名的「{activity}」· {shift} 即将开始。\n"
        "{position_line}地点：{loc}\n"
        "请按要求到岗签到，服务结束后及时签退。"),
    # 管理者点「补发签到提醒」：只发给此刻能签的人，deadline 是那张码的可签截止
    "checkin_open": (
        "志愿活动签到提醒｜{activity}",
        "您报名的「{activity}」· {shift} 现在可以签到，签到截止 {deadline}。\n"
        "{position_line}地点：{loc}\n"
        "请尽快到岗签到，服务结束后及时签退。"),
    # 签退提醒：这一段快结束了，签了到的人别忘了签退。end 是「将于/已于 HH:MM
    # 结束」，deadline_line 说几点前能自己签，没有开着的码时改说找管理者
    "checkout_reminder": (
        "志愿活动签退提醒｜{activity}",
        "您在「{activity}」·「{shift}」的服务{end}。\n"
        "{deadline_line}"),
    # 催签收：本身不要签收，否则催一次就多一条待办，5 个人的批次会变成 10 条
    "ack_reminder": (
        "志愿通知待签收提醒｜{title}",
        "您有一条通知未签收：\n「{title}」\n"
        "请到消息通知点击「我已知悉」，以便统计签收情况。"),
    # 管理者传活动资料时勾了「通知能看到的人」
    "library_new": (
        "「{activity}」新增活动资料：{name}",
        "「{activity}」新增活动资料：{name}\n请到活动详情页的「活动资料」中查看。"),
    # 个人信息页的「发送测试通知」：本人点了给自己发一条，查能不能收到
    "test_notify": (
        "测试通知｜中国人民大学志愿服务管理平台",
        "这是一条测试通知，您于 {time} 点击了「发送测试通知」。"
        "收到这条消息，说明平台的通知可以送达您，无需回复。"),
    "custom": (
        "{title}",
        "{content}"),
}

# 模板 key → 中文名。管理端「通知记录」按它显示类型；未知 key 直接显示原 key。
# custom 是审批待办、提醒、群发这类一次性通知共用的模板，具体是什么看标题。
TEMPLATE_LABELS: dict[str, str] = {
    "signup_success": "报名成功",
    "waitlist_queued": "已加入候补",
    "waitlist_closed": "候补未能递补",
    "hours_approved": "请确认志愿时长",
    "hours_remind": "确认时长提醒",
    "hours_deadline_changed": "确认截止调整",
    "hours_locked": "志愿时长已确认",
    "application_accepted": "录取通知",
    "application_rejected": "未录取",
    "waitlist_promoted": "候补转正待确认",
    "waitlist_confirmed": "候补转正成功",
    "assignment": "岗位分配",
    "position_moved": "岗位调整",
    "position_group_qr": "岗位群",
    "activity_changed": "活动变更",
    "activity_finished": "活动结束",
    "leader_appointed": "组长任命",
    "leader_auto": "组长自动任命",
    "walkin_added": "补招",
    "walkin_recorded": "补录志愿者",
    "reg_open_reminder": "报名提醒",
    "new_activity": "上新提醒",
    "checkin_reminder": "签到提醒",
    "checkin_open": "签到提醒",
    "checkout_reminder": "签退提醒",
    "ack_reminder": "签收催办",
    "library_new": "活动资料",
    "test_notify": "测试通知",
    "custom": "其他",
}


# 各模板点开后落在哪一页（站内路径），配了就以它为准：报名/录取
# 去「我的报名」看自己的状态和联络群，时长去「我的志愿时长」——确认与申诉的
# 按钮只在那儿，带去活动页等于让人自己再找一遍。
TEMPLATE_PAGE: dict[str, str] = {
    "signup_success": "/my",
    "waitlist_queued": "/my",
    "waitlist_closed": "/my",
    "waitlist_promoted": "/my",
    "waitlist_confirmed": "/my",
    "application_accepted": "/my",
    "application_rejected": "/my",
    "assignment": "/my",
    "position_moved": "/my",
    "position_group_qr": "/my",
    "walkin_added": "/my",
    "walkin_recorded": "/my",
    "leader_appointed": "/my",
    "leader_auto": "/my",
    "hours_approved": "/hours",
    "hours_remind": "/hours",
    "hours_deadline_changed": "/hours",
    "hours_locked": "/hours",
    # 提醒签到是叫人去现场、看自己去哪一场，活动详情页反而要再点一层
    "checkin_reminder": "/my",
    "checkin_open": "/my",
    "checkout_reminder": "/my",
    "test_notify": "/messages",
}

# data.route 能直接当页面路径的取值。名单外的不猜，认错页面比不跳更糟。
ROUTE_PAGES = ("hours", "approvals", "feedback")
# 不能直接当路径的落点。反馈回复是弹窗不是页面：去消息中心，前端读到这个
# 查询串再把「我的反馈」弹窗打开。少了它，这条通知点开只是标已读。
# 志愿反馈的处理端是「意见反馈」页的「志愿活动反馈」页签。
ROUTE_QUERY_PAGES = {"feedback_mine": "/messages?feedback=mine",
                     "vb_feedback": "/feedback?tab=volunteer",
                     # 磁盘与备份告警：平台设置的「存储与备份」页签
                     "storage": "/settings?tab=storage"}
# route="manage"：发给活动管理者的，进活动管理页；data.tab 指定直接打开哪个页签
MANAGE_TABS = ("tree", "roster", "hours", "review")


def page_for(template_key: str, data: dict | None) -> str:
    """点开这条通知该去哪一页（站内路由路径）；没有合适的页返回空串。

    站内消息中心（/api/me/notifications 里的 page）和企业微信卡片（_link_for）
    都按它跳。依次看：
    1. 模板配了落点（TEMPLATE_PAGE）；
    2. data.route 指的页，能直接当路径的用 ROUTE_PAGES，带查询串的用
       ROUTE_QUERY_PAGES。它排在活动 id 前面：待办的审批也带着活动 id，
       可审批人在活动详情页看不到通过/驳回的按钮；发给活动管理者的
       （route="manage"）进活动管理页，学生看的那个详情页上没有他要办的事；
    3. data.activity_id：进活动页；
    4. 都没有：不跳。
    """
    data = data or {}
    activity_id = data.get("activity_id")
    # 新增活动资料：进活动页并直接打开「活动资料」弹窗
    if template_key == "library_new" and activity_id:
        return f"/activity/{activity_id}?library=1"
    if template_key in TEMPLATE_PAGE:
        return TEMPLATE_PAGE[template_key]
    # 早先的志愿反馈通知记的是「活动审批」页签，那个页签已挪进「意见反馈」
    if data.get("route") == "approvals" and data.get("tab") == "feedback":
        return ROUTE_QUERY_PAGES["vb_feedback"]
    if data.get("route") in ROUTE_PAGES:
        return "/" + data["route"]
    if data.get("route") in ROUTE_QUERY_PAGES:
        return ROUTE_QUERY_PAGES[data["route"]]
    if data.get("route") == "manage" and activity_id:
        tab = data.get("tab")
        return f"/manage/{activity_id}" + (f"?tab={tab}" if tab in MANAGE_TABS else "")
    if activity_id:
        return f"/activity/{activity_id}"
    return ""


_URL_IN_TEXT = re.compile(r"https?://", re.I)

# 通知 data 里的这个标记表示「正文全是管理者自己写的」：只有带着它的通知，站内
# 正文里的网址才变成可点链接、企业微信卡片才因正文有网址改落消息通知。别的
# 通知正文里会拼进志愿者写的字（时长申诉理由、反馈内容……），那里的网址不能
# 变成可点链接，也不能左右卡片点开去哪。
LINKIFY = "linkify"


def _link_for(template_key: str, data: dict | None, need_ack: bool,
              content: str = "") -> str:
    """企业微信卡片点开的完整网址；没有合适的页、或站点根没配，返回空串。

    要签收的和催签收的一律落在消息中心：「我已知悉」按钮只在那儿，带去别的
    页就签不了；签完再点这条，照样去 page_for 那一页。站内不必这样——签收
    按钮就在消息卡片上。
    带链接（data.links）或管理者自己写的正文（data 带 LINKIFY）里有网址的也落在
    消息中心：卡片里的字点不了也选不中，那些链接只有在站内消息卡片上才点得开、
    复制得了。正文里混着志愿者写的字的，有网址也照常去 page_for 那一页。
    站点根（config.SITE_URL）不配就不发链接：带半截路径的 im_linkUrl
    打开是白屏，不如不点。
    """
    data = data or {}
    if (need_ack or template_key == "ack_reminder" or data.get("links")
            or (data.get(LINKIFY) and _URL_IN_TEXT.search(content))):
        page = "/messages"
    else:
        page = page_for(template_key, data)
    if not page or not config.SITE_URL:
        return ""
    return config.SITE_URL + page


def position_line(shift_label: str, position: str) -> str:
    """模板里「岗位：…」那一行。普通岗位一岗一场，抬头「· {shift}」已经是岗位名，
    再写一行就成了重复；统一分配的批名和岗位名不同，照写。没有岗位也不写。"""
    position = (position or "").strip()
    if not position or position == (shift_label or "").strip():
        return ""
    return f"岗位：{position}\n"


def group_line(position) -> str:
    """分配、调岗通知末尾那一句：落到的岗位设了岗位群码才写。"""
    if position is None or not getattr(position, "group_qr", ""):
        return ""
    return "\n新岗位设有岗位群，请在「我的报名」中查看二维码并加入。"


def render(template_key: str, extra: str = "", **kw) -> tuple[str, str]:
    """按模板库渲染标题与正文；缺占位符时保留原样，不让通知发不出去。"""
    title_tpl, body_tpl = TEMPLATES.get(template_key, ("平台通知", "{extra}"))
    kw = {**kw, "extra": extra}
    # 候补转正确认时长是可改的设置，通知里要跟着走，不能写死。
    kw.setdefault("confirm_hours", rules.PROMOTE_CONFIRM_HOURS)

    missing: set[str] = set()

    class _Safe(dict):
        def __missing__(self, k):
            # 缺参时保留占位并记一笔：静默留一串 {shift} 发给志愿者，
            # 没人会发现——真发生过。
            missing.add(k)
            return "{" + k + "}"

    title = title_tpl.format_map(_Safe(kw))
    body = body_tpl.format_map(_Safe(kw))
    if missing:
        log.error("消息模板 %s 缺少占位符 %s，发出去的正文里会留下花括号",
                  template_key, "、".join(sorted(missing)))
    return title, body


def real_mode() -> bool:
    """是否走真实推送。开关打开时 appid、secret、网关已在启动时核对齐全。"""
    return config.MSGCENTER_ENABLED


def send_user(db: OrmSession, user: User, template_key: str,
              data: dict | None = None, *, need_ack: bool = False,
              batch_id: str | None = None, push_suffix: str = "",
              **fields) -> None:
    """向单个用户发模板消息，并把送达记录写进调用方的事务。

    消息与触发它的业务变更同生共死：业务回滚了，通知也不该留下。
    真实推送失败只标记 delivered=False，不打断业务。
    need_ack=True 的消息要志愿者点一次「我已知悉」才算到人，用在管理者要逐人
    看签收情况的群发上（活动管理页「签收情况」）。审批待办不要签收：办没办，
    审批页上的状态就说明了，再要一次签收只是多一条要点的待办。
    push_suffix 只接在企业微信推送的正文后面，站内那条不带（站内另有地方显示）。
    """
    title, content = render(template_key, **fields)
    real = real_mode()
    url = _link_for(template_key, data, need_ack, content)
    row = Notification(id=uid("ntf"), user_id=user.id,
                       template_key=template_key, title=title,
                       content=content, data=data or {},
                       # 演示模式没有外部推送，通道记 "site"（仅站内）；
                       # 真实模式走企业微信，记 "wecom"
                       channel="wecom" if real else "site",
                       # 请求里发出的通知记下触发人；定时任务没有请求上下文，留空。
                       # 匿名志愿反馈的通知（data.anon_trigger）不记：触发人就是提交人
                       triggered_by=(None if (data or {}).get("anon_trigger")
                                     else oplog.current_actor_id()),
                       # 真实推送先记未送达，推成功了再改；进程在中间死掉的话，
                       # 库里说的「没送到」至少不是假话
                       delivered=not real,
                       need_ack=need_ack, batch_id=batch_id)
    db.add(row)
    if real:
        # 真正的推送等**这个事务提交之后**、而且**场次锁的 with 块结束之后**再做：
        # 业务回滚了就不该发出去；锁里做外呼会占着进程名额干等（见 locks.after_unlock）
        db.info.setdefault(_OUTBOX, []).append(
            (row.id, user.student_id, title, content + push_suffix, url))


from concurrent.futures import Future, ThreadPoolExecutor, wait

_OUTBOX = "msgcenter_outbox"
_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="msgcenter")
_PENDING: set[Future] = set()


def _submit_push(items: list) -> None:
    fut = _EXECUTOR.submit(_push, items)
    _PENDING.add(fut)
    fut.add_done_callback(_PENDING.discard)


def flush() -> None:
    """等待后台已派发的推送任务全部完成。"""
    while _PENDING:
        wait(list(_PENDING), timeout=5)


@event.listens_for(SessionLocal, "after_commit")
def _push_after_commit(session) -> None:
    items = session.info.pop(_OUTBOX, None)
    if items:
        locks.after_unlock(lambda: _submit_push(items))


@event.listens_for(SessionLocal, "after_rollback")
def _drop_after_rollback(session) -> None:
    session.info.pop(_OUTBOX, None)


def _push(items: list[tuple[str, str, str, str, str]]) -> None:
    """把已提交的通知真正推出去，推成功的回写 delivered。

    推送失败只留着 delivered=False，不打断业务。
    """
    ok: list[str] = []
    for ntf_id, student_id, title, content, url in items:
        try:
            if _send(student_id, title, content, url):
                ok.append(ntf_id)
        except Exception:  # noqa: BLE001  外部接口不可用不能拖垮业务
            log.warning("消息中心推送失败：%s → %s", student_id, title,
                        exc_info=True)
    if not ok:
        return
    db = SessionLocal()
    try:
        db.execute(update(Notification).where(Notification.id.in_(ok))
                   .values(delivered=True))
        db.commit()
    finally:
        db.close()


def _send(student_id: str, title: str, content: str, url: str = "") -> bool:
    """经开放平台消息中心下发一条消息，返回是否真的送达。

    收件人用 `uc_ux` + `(学号)`：由消息中心按学号去查这个人的企业微信地址。
    我们不需要、也不该知道他的手机号。
    """
    payload = _payload(student_id, title, content, url)
    return _delivered(sudy_sign.post_json(SEND_PATH, payload), student_id, title)


TEST_COOLDOWN_MINUTES = 10      # 测试通知每人每 10 分钟一次（2026-12-18 负责人定）
TEST_WAIT_SECONDS = 10          # 等消息中心回话最多这么久，过了按推送失败说


def send_test(db: OrmSession, user: User) -> str:
    """个人信息页的「发送测试通知」：给本人发一条，当场告诉他企业微信送到没有。

    普通通知在事务提交后由后台推、不等结果；这一条要把结果说给本人听，所以
    站内那条先提交，再在这里等消息中心回话（最多 TEST_WAIT_SECONDS 秒）。
    返回 sent 送达 / no_account 消息中心找不到这个人 / failed 通道报错或超时 /
    site_only 平台没开企业微信推送、只发了站内。
    """
    from ..models import now
    title, content = render("test_notify", time=f"{now():%m-%d %H:%M}")
    real = real_mode()
    row = Notification(id=uid("ntf"), user_id=user.id, template_key="test_notify",
                       title=title, content=content, data={},
                       channel="wecom" if real else "site",
                       triggered_by=user.id, delivered=not real)
    db.add(row)
    db.commit()
    if not real:
        return "site_only"
    url = _link_for("test_notify", None, False, content)
    fut = _EXECUTOR.submit(_send_outcome, user.student_id, title, content, url)
    try:
        outcome = fut.result(timeout=TEST_WAIT_SECONDS)
    except Exception:  # noqa: BLE001  超时、网关报错都按推送失败说
        log.warning("测试通知推送失败：%s", user.student_id, exc_info=True)
        return "failed"
    if outcome == "sent":
        row.delivered = True
        db.commit()
    return outcome


def _send_outcome(student_id: str, title: str, content: str, url: str) -> str:
    """和 _send 发同样的报文，但把没送到的原因分开：找不到人 / 通道失败。"""
    data = sudy_sign.post_json(SEND_PATH, _payload(student_id, title, content, url))
    if data.get("wrongAddress"):
        _delivered(data, student_id, title)       # 照常记一行日志
        return "no_account"
    return "sent" if _delivered(data, student_id, title) else "failed"


def _payload(student_id: str, title: str, content: str, url: str = "") -> dict:
    """发给一个人的消息中心报文；_send 与测试通知共用。"""
    return {
        "title": title,
        "content": content,
        # receivers 用请求示例里的**真数组**。参数表把它标成 string 是文档笔误：
        # 换成 json.dumps 的字符串，网关会回 code=11「参数格式有误」。
        "receivers": [{"type": "uc_ux", "address": f"({student_id})"}],
        "channels": config.MSGCENTER_CHANNELS,
        "plannedTime": "",     # 空串 = 立即发送（文档示例即如此）
        # extras 是消息中心的「扩展属性」。im_linkUrl = 消息外链，卡片点击后
        # 打开它；写进正文是行不通的——链接词在卡片里看不出来可点，正文里
        # 放多个 <a> 也只认第一个。没有链接的模板给空对象，跟请求示例一致。
        "extras": {"im_linkUrl": url} if url else {},
    }


def send_sms(phone: str, content: str) -> bool:
    """给一个手机号发一条短信，返回是否送达。只在真实模式下可用。

    全平台只有一处用短信：学号变更后转接旧账号时，给旧账号登记的手机号发
    验证码（见 account_merge.py）。学校同意的只是这一处；其他通知一律走
    企业微信，通道配置里的 1 照样被启动检查拒绝（见 integrations.check）。
    收件人类型 sms 只能配通道 1，这一条单独指定，不看 MSGCENTER_CHANNELS。
    不进 notifications 表：验证码不该留在任何人的收件箱或库里。
    """
    if not real_mode():
        raise RuntimeError("消息中心未接通，发不了短信")
    payload = {
        "title": "账号转接验证码",
        "content": content,
        "receivers": [{"type": "sms", "address": phone}],
        "channels": "1",
        "plannedTime": "",
        "extras": {},
    }
    return _delivered(sudy_sign.post_json(SEND_PATH, payload), masked(phone),
                      "账号转接验证码")


def masked(phone: str) -> str:
    p = (phone or "").strip()
    return f"{p[:3]}****{p[-4:]}" if len(p) >= 7 else "****"


def _delivered(data: dict, student_id: str, title: str) -> bool:
    """从返回里判断「这个人到底收到没有」。

    `successed=true` 只说明请求被受理了：收件人写错时它在 wrongAddress 里，
    某个通道失败时在 channelErrorInfos 里，这两种都不算送达。我们每次只发
    一个人，所以这两个列表非空就等于没送到——不能因为 successed=true
    就记 delivered，那会让「推送失败」在库里看起来是成功的。
    """
    wrong = data.get("wrongAddress") or []
    failed = data.get("channelErrorInfos") or []
    if wrong or failed:
        log.warning("消息未送达 %s（%s）：wrongAddress=%s channelErrorInfos=%s",
                    student_id, title, wrong, failed)
        return False
    return True
