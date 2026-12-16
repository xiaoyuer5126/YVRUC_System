"""前端报错：浏览器里没接住的异常经后端转报到错误监控。

页面上的 JS 异常、没处理的 Promise、Vue 接住的组件错误，由 web/src/errorReport.js
收集，POST 到 `/api/client-errors`（routers/platform.py），这里把它拼成一条监控事件，
走和后端异常同一个 SDK 报出去。

为什么经后端转一道，而不是在浏览器里直接装监控的 SDK：

  · 脱敏只写一份。事件从 SDK 的 `before_send`（monitoring.scrub_event）过，身份证号、
    手机号、令牌的盖法和后端异常完全一样；刷屏时给管理员推站内通知也跟着生效。
  · DSN 不进前端，也不用给监控服务开一个公网上报口；CSP 的 connect-src 只放本站，
    不用为它放行外站。
  · 没配 `YVRUC_SENTRY_DSN` 时接口直接回「没启用」，前端就不再上报。

堆栈还原成源码位置：前端构建出 hidden sourcemap（不在 js 末尾写 sourceMappingURL），
web 镜像构建时把 .map 从站点目录挪走，容器启动时拷进 yvruc_sourcemaps 卷，后端只读
挂着这个卷（`config.SOURCEMAP_DIR`）。所以浏览器拿不到 sourcemap，后端拿得到。
找不到对应的 .map（老版本页面、本机调试）时照原样报压缩后的位置。

首页里还有一段比主程序更早运行的兜底脚本（web/boot/boot.js）：主程序没挂载起来
时，它报一条 kind=boot 的「启动失败」，带上加载了哪些脚本、报了什么错、时间线等
诊断文本（diag）。这类报告不经过「Script error.」过滤：诊断文本本身就是线索。

前端发来的东西一律当不可信输入：字段有长度上限，sourcemap 文件名只认
`/assets/` 下的 `名字.js`，拼不出路径穿越。
"""
from __future__ import annotations

import bisect
import json
import logging
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from . import config, monitoring

logger = logging.getLogger(__name__)

# 大于这个的 .map 不解析：element-plus 那种依赖包的 map 有好几兆，解码一次要几秒，
# 而出错的位置几乎总在我们自己的页面代码里
MAX_MAP_BYTES = 6 * 1024 * 1024
# 每个源码位置前后各带几行源码，监控页面上直接看得到出错的那几行
CONTEXT_LINES = 3
MAX_FRAMES = 40
# 启动诊断文本的上限，以及拆成几段放进事件的 extra：监控 SDK 会把单个字符串截到
# 1024 字、一个字典只留 10 个键，整段放进去后面就看不到了
MAX_DIAG = 9000
DIAG_CHUNK = 1000

_B64 = {c: i for i, c in enumerate(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}

# Chrome / Edge：「    at 函数名 (https://站点/assets/x.js:1:2345)」或不带函数名
_CHROME = re.compile(r"^\s*at (?:(?P<fn>.+?) \()?(?P<url>\S+?):(?P<line>\d+):(?P<col>\d+)\)?\s*$")
# Firefox / Safari：「函数名@https://站点/assets/x.js:1:2345」
_GECKO = re.compile(r"^\s*(?P<fn>[^@]*)@(?P<url>\S+?):(?P<line>\d+):(?P<col>\d+)\s*$")
_ASSET = re.compile(r"^/assets/([A-Za-z0-9_.-]+\.js)$")

# 前端文字里还可能夹着的个人信息，在 monitoring 的通用脱敏之外再盖一道：
#   · 6 位以上的连续数字（学号、工号、手机号的一部分）。堆栈的行列号单独成字段，
#     不经过这里；
#   · 网址的查询串（签到码落地页、下载票据都在里面）。
_DIGITS = re.compile(r"(?<![0-9A-Za-z])\d{6,}(?![0-9A-Za-z])")
_QUERY = re.compile(r"\?[^\s'\")]*")


def mask(text: str) -> str:
    return _QUERY.sub("?[已截掉]", _DIGITS.sub("[数字]", text))


# 构建号是 web/vite.config.js 编进去的 UTC 时间戳「YYYYMMDDHHMMSS」，14 位数字，
# 照 _DIGITS 会被当成学号盖掉，事件里就看不出是哪一版前端。只放过完全符合这个
# 格式、年份 20xx、月日时分秒在范围内的值；别的照 mask 处理（前端发来的不可信）。
_BUILD = re.compile(r"^20\d\d(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])([01]\d|2[0-3])[0-5]\d[0-5]\d$")


def build_tag(build: str) -> str:
    return build if _BUILD.match(build) else mask(build)


# 浏览器对别的源加载的脚本（微信等内置浏览器注入的脚本、浏览器插件）出的错，只给
# 一句「Script error.」，不给文件、行号和堆栈。我们查不了也修不了，报上去只会给
# 全体管理员发一条没法处理的「页面报错」。前端已经不报这种，这里再兜一层：
# 老版本页面、改过的客户端发来的也挡掉。带了堆栈的照报。
_OPAQUE_MESSAGES = {"script error.", "script error"}


def is_opaque_script_error(report: dict) -> bool:
    if report.get("kind") == "boot":
        return False
    message = (report.get("message") or "").strip().lower()
    return message in _OPAQUE_MESSAGES and not (report.get("stack") or "").strip()


# 微信内置浏览器注入的通信脚本自己出的错（页面切到后台时 weixinPostMessageHandlers
# 是 undefined 之类）。文件名会记成页面地址，看着像平台的错，其实修不了。平台代码里
# 不用这两个名字，按名字挡不会误伤。前端已经不报，这里再兜一层，口径和前端一致：
# 消息或堆栈里出现就挡。启动失败报告（boot）照报，同「Script error.」。
_WECHAT_INJECTED = re.compile(r"weixinPostMessageHandlers|WeixinJSBridge")


def is_wechat_injected_error(report: dict) -> bool:
    if report.get("kind") == "boot":
        return False
    return bool(_WECHAT_INJECTED.search(report.get("message") or "")
                or _WECHAT_INJECTED.search(report.get("stack") or ""))


# ======================= sourcemap =======================

def _vlq(segment: str) -> list[int]:
    out, value, shift = [], 0, 0
    for ch in segment:
        digit = _B64[ch]
        value += (digit & 31) << shift
        if digit & 32:
            shift += 5
            continue
        out.append(-(value >> 1) if value & 1 else value >> 1)
        value = shift = 0
    return out


class SourceMap:
    """只做一件事：压缩后的 (行, 列) → (源文件, 行, 列)。"""

    def __init__(self, data: dict):
        root = data.get("sourceRoot") or ""
        self.sources = [root + s if root and not s.startswith(root) else s
                        for s in data.get("sources") or []]
        self.contents = data.get("sourcesContent") or []
        # lines[i] 是第 i 行（0 起）的段：[(列, 源序号, 源行, 源列)]，按列排好
        self.lines: list[list[tuple[int, int, int, int]]] = []
        src = src_line = src_col = 0
        for text in (data.get("mappings") or "").split(";"):
            col, segs = 0, []
            for seg in text.split(",") if text else ():
                v = _vlq(seg)
                if not v:
                    continue
                col += v[0]
                if len(v) >= 4:
                    src += v[1]
                    src_line += v[2]
                    src_col += v[3]
                    segs.append((col, src, src_line, src_col))
            self.lines.append(segs)

    def lookup(self, line: int, col: int) -> tuple[str, int, int, int] | None:
        """line、col 都从 1 起（浏览器堆栈的写法）；返回 (源文件, 行, 列, 源序号)，行列从 1 起。"""
        if not 1 <= line <= len(self.lines):
            return None
        segs = self.lines[line - 1]
        i = bisect.bisect_right(segs, (col - 1, 1 << 30)) - 1
        if i < 0:
            return None
        _, src, src_line, src_col = segs[i]
        if not 0 <= src < len(self.sources):
            return None
        return self.sources[src], src_line + 1, src_col + 1, src

    def context(self, src: int, line: int) -> dict:
        if src >= len(self.contents) or not isinstance(self.contents[src], str):
            return {}
        rows = self.contents[src].split("\n")
        if not 1 <= line <= len(rows):
            return {}
        i = line - 1
        return {"pre_context": rows[max(0, i - CONTEXT_LINES):i],
                "context_line": rows[i],
                "post_context": rows[i + 1:i + 1 + CONTEXT_LINES]}


@lru_cache(maxsize=16)
def _load_map(name: str) -> SourceMap | None:
    path = Path(config.SOURCEMAP_DIR) / f"{name}.map"
    try:
        if not path.is_file() or path.stat().st_size > MAX_MAP_BYTES:
            return None
        return SourceMap(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError):
        logger.warning("sourcemap %s 读不了，按压缩后的位置上报", name)
        return None


def _source_name(source: str) -> str:
    """vite 写的源路径形如 ../../src/views/X.vue，留下 src/ 起的那一截。"""
    i = source.find("src/")
    if i >= 0:
        return source[i:]
    return source.lstrip("./")


# ======================= 堆栈 =======================

def parse_stack(stack: str) -> list[dict]:
    """把浏览器的堆栈文本拆成监控事件的帧，最外层在前（Sentry 的顺序）。"""
    frames = []
    for raw in stack.splitlines():
        m = _CHROME.match(raw) or _GECKO.match(raw)
        if not m:
            continue
        frames.append(_frame(m.group("fn") or "", m.group("url"),
                             int(m.group("line")), int(m.group("col"))))
        if len(frames) >= MAX_FRAMES:
            break
    frames.reverse()
    return frames


def _frame(fn: str, url: str, line: int, col: int) -> dict:
    path = urlparse(url).path
    frame = {"function": mask(fn.strip())[:120] or "?", "abs_path": path,
             "filename": path, "lineno": line, "colno": col, "in_app": False}
    m = _ASSET.match(path)
    sm = _load_map(m.group(1)) if m else None
    hit = sm.lookup(line, col) if sm else None
    if hit:
        source, s_line, s_col, idx = hit
        name = _source_name(source)
        frame.update(filename=name, abs_path=name, lineno=s_line, colno=s_col,
                     in_app=name.startswith("src/"), **sm.context(idx, s_line))
    return frame


# ======================= 拼事件 =======================

def diag_chunks(diag: str) -> dict[str, str]:
    """启动诊断按行拆成不超过 DIAG_CHUNK 字的几段：{"启动诊断1": …, "启动诊断2": …}。"""
    chunks, cur = [], ""
    for line in mask(diag[:MAX_DIAG]).split("\n"):
        while len(line) > DIAG_CHUNK:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:DIAG_CHUNK])
            line = line[DIAG_CHUNK:]
        if cur and len(cur) + 1 + len(line) > DIAG_CHUNK:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return {f"启动诊断{i}": c for i, c in enumerate(chunks[:10], 1)}


# 前端事件的异常类型带这个前缀（见 build_event），频次告警的通知里再去掉
FRONTEND_TYPE_PREFIX = "前端｜"


def build_event(report: dict) -> dict:
    """前端那份报告 → 监控事件。report 的字段见 routers/platform.py 的 ClientError。"""
    kind = report["kind"]
    route = mask(report.get("route") or "") or "/"
    frames = parse_stack(report.get("stack") or "")
    # 类型前面加「前端｜」：监控服务的问题标题就是「类型: 消息」，不加的话列表里
    # 「BootFailure: 页面启动失败」和后端的「HTTPException: …」看不出哪边出的错
    exc = {"type": FRONTEND_TYPE_PREFIX + mask(report.get("type") or "Error")[:100],
           "value": mask(report.get("message") or "")[:1000],
           "mechanism": {"type": f"frontend.{kind}", "handled": False}}
    if frames:
        exc["stacktrace"] = {"frames": frames}
    tags = {"source": "frontend", "kind": kind, "route": route}
    if report.get("build"):
        tags["build"] = build_tag(report["build"])[:100]
    for key in ("info", "component"):
        if report.get(key):
            tags[key] = mask(report[key])[:100]
    crumbs = []
    for c in report.get("clicks") or []:
        crumb = {"category": "ui.click", "message": mask(c.get("text") or "")[:40],
                 "data": {"route": mask(c.get("route") or "")[:200]}}
        if c.get("ts"):
            crumb["timestamp"] = c["ts"]
        crumbs.append(crumb)
    base = config.SITE_URL
    extra = diag_chunks(report["diag"]) if report.get("diag") else {}
    return {
        "extra": extra,
        "platform": "javascript",
        "level": "error",
        "logger": "frontend",
        # 按页面路由归并、区分前后端：后端事件的 transaction 是「方法 接口路径」
        "transaction": f"前端 {route}",
        "exception": {"values": [exc]},
        "tags": tags,
        "request": {"url": base + route,
                    "headers": {"User-Agent": (report.get("ua") or "")[:300]}},
        "breadcrumbs": {"values": crumbs},
    }


def capture(report: dict) -> bool:
    """报一条前端错误，返回是否真的报了（没启用监控时什么都不做）。"""
    if not monitoring.enabled() or is_opaque_script_error(report):
        return False
    import sentry_sdk

    # 直接交给客户端、不带当前请求的作用域：不然 FastAPI 集成会把「POST
    # /api/client-errors」这个上报请求本身当成出错的接口贴进事件。
    # before_send（脱敏、记频次）照样会过。
    sentry_sdk.get_client().capture_event(build_event(report))
    return True
