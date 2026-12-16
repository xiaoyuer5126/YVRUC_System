"""前端报错的转报：没配监控就不收、堆栈按 sourcemap 还原、个人信息不出站、按 IP 限频。

浏览器那一侧（web/src/errorReport.js）在 CI 的点击测试里跑得到；这里从接口
断言后端怎么处理一份报告。
"""
from __future__ import annotations

import json
import uuid

import pytest

from conftest import ADMIN, inbox

from backend import client_errors, config, locks, monitoring

身份证 = "110101199003071234"
学号 = "2021204567"

_B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


def _vlq(n: int) -> str:
    v = (-n << 1) | 1 if n < 0 else n << 1
    out = ""
    while True:
        digit = v & 31
        v >>= 5
        out += _B64[digit | (32 if v else 0)]
        if not v:
            return out


def _mappings(lines: list[list[tuple[int, int, int, int]]]) -> str:
    """[(生成列, 源序号, 源行, 源列)]（都从 0 起）编成 mappings 串。"""
    src = s_line = s_col = 0
    rows = []
    for segs in lines:
        col, parts = 0, []
        for c, s, ln, sc in segs:
            parts.append(_vlq(c - col) + _vlq(s - src) + _vlq(ln - s_line) + _vlq(sc - s_col))
            col, src, s_line, s_col = c, s, ln, sc
        rows.append(",".join(parts))
    return ";".join(rows)


源码 = "\n".join([
    "<script setup>",
    "import { ref } from 'vue'",
    "const answers = ref({})",
    "function doEnroll() {",
    "  const copy = structuredClone(answers.value)",
    "  open(copy)",
    "}",
    "</script>",
])


@pytest.fixture
def maps(tmp_path, monkeypatch):
    """一份假的构建产物 sourcemap：index-abc.js 第 1 行第 41 列 → X.vue 第 5 行第 16 列。"""
    data = {
        "version": 3,
        "sources": ["../../src/views/ActivityDetailView.vue"],
        "sourcesContent": [源码],
        "names": [],
        "mappings": _mappings([[(0, 0, 0, 0), (40, 0, 4, 15), (90, 0, 5, 2)],
                               [(0, 0, 6, 0)]]),
    }
    (tmp_path / "index-abc.js.map").write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(config, "SOURCEMAP_DIR", tmp_path)
    client_errors._load_map.cache_clear()
    yield tmp_path
    client_errors._load_map.cache_clear()


CHROME_STACK = (
    "DataCloneError: Failed to execute 'structuredClone' on 'Window': #<Object> could not be cloned.\n"
    "    at doEnroll (https://v.ruc.edu.cn/assets/index-abc.js:1:45)\n"
    "    at https://v.ruc.edu.cn/assets/vue-xyz.js:2:300\n"
    "    at callWithErrorHandling (https://v.ruc.edu.cn/assets/vue-xyz.js:9:10)")


def test_Chrome堆栈按sourcemap还原到源码行(maps):
    frames = client_errors.parse_stack(CHROME_STACK)
    # Sentry 的顺序：最外层在前，出错的那一帧在最后
    出错 = frames[-1]
    assert 出错["filename"] == "src/views/ActivityDetailView.vue"
    assert (出错["lineno"], 出错["colno"]) == (5, 16)
    assert 出错["in_app"] is True
    assert 出错["context_line"] == "  const copy = structuredClone(answers.value)"
    assert 出错["pre_context"][-1] == "function doEnroll() {"
    assert 出错["function"] == "doEnroll"
    # 没有对应 sourcemap 的帧照原样留着压缩后的位置
    assert frames[0]["filename"] == "/assets/vue-xyz.js"
    assert frames[0]["lineno"] == 9


def test_Firefox堆栈也认得(maps):
    frames = client_errors.parse_stack(
        "doEnroll@https://v.ruc.edu.cn/assets/index-abc.js:1:45\n"
        "@https://v.ruc.edu.cn/assets/index-abc.js:2:3\n")
    assert [f["lineno"] for f in frames] == [7, 5]


def test_sourcemap文件名拼不出目录穿越(maps, tmp_path):
    (tmp_path.parent / "secret.js.map").write_text("{}", encoding="utf-8")
    frames = client_errors.parse_stack("    at x (https://h/assets/../secret.js:1:1)\n"
                                       "    at y (https://h/etc/passwd.js:1:1)")
    assert all(not f["in_app"] for f in frames)
    assert client_errors._load_map.cache_info().currsize == 0


def test_没配监控时不收并让前端别再报(client):
    assert not monitoring.enabled()
    r = client.post("/api/client-errors", json={"kind": "error", "message": "x"})
    assert r.status_code == 200
    assert r.json() == {"enabled": False}


def test_字段超长或类型不对就拒收(client):
    assert client.post("/api/client-errors", json={"kind": "boom"}).status_code == 422
    assert client.post("/api/client-errors",
                       json={"kind": "error", "message": "x" * 3000}).status_code == 422


@pytest.fixture
def sdk(monkeypatch):
    """真初始化一次 SDK，发送通道换成列表；接口按「监控已启用」走。"""
    sentry_sdk = pytest.importorskip("sentry_sdk")
    收到: list = []
    sentry_sdk.init(**{**monitoring.options(), "dsn": "http://testkey@127.0.0.1:1/1",
                       "transport": 收到.append})
    monkeypatch.setattr(monitoring, "_enabled", True)
    locks._client.delete("yvruc:rate:client-error:testclient")
    try:
        yield 收到
    finally:
        sentry_sdk.init(dsn="")
        locks._client.delete("yvruc:rate:client-error:testclient")


def _report(**kw) -> dict:
    return {"kind": "vue", "type": "DataCloneError",
            "message": f"学号 {学号} 身份证 {身份证} 打不开",
            "stack": CHROME_STACK,
            "route": "/activity/:id",
            "build": "20261201080000",
            "info": "component event handler",
            "component": "ActivityDetailView",
            "clicks": [{"text": "选中", "route": "/activity/:id", "ts": 1764547200.0},
                       {"text": f"/checkin/GALA01?ticket=abc{学号}", "route": "/checkin/:token"}],
            **kw}


def test_上报的事件带页面和源码位置且不带个人信息(client, maps, sdk):
    import sentry_sdk

    r = client.post("/api/client-errors", json=_report(),
                    headers={"User-Agent": "Mozilla/5.0 (e2e)"})
    assert r.json() == {"enabled": True, "accepted": True}
    sentry_sdk.flush()
    assert len(sdk) == 1
    event = sdk[0]
    text = json.dumps(event, ensure_ascii=False, default=str)
    for 不该出现 in (学号, 身份证, "ticket=abc"):
        assert 不该出现 not in text, f"{不该出现} 被报了出去"
    assert event["platform"] == "javascript"
    assert event["transaction"] == "前端 /activity/:id"
    assert event["tags"]["source"] == "frontend"
    assert event["tags"]["component"] == "ActivityDetailView"
    exc = event["exception"]["values"][0]
    assert exc["type"] == "前端｜DataCloneError"
    assert exc["stacktrace"]["frames"][-1]["filename"] == "src/views/ActivityDetailView.vue"
    # 是浏览器里的错，不是「POST /api/client-errors」这个上报接口的错
    assert "/api/client-errors" not in text
    assert event["request"]["headers"] == {"User-Agent": "Mozilla/5.0 (e2e)"}
    assert event["breadcrumbs"]["values"][0]["message"] == "选中"


def test_同一个IP报太多就不再转报(client, sdk):
    import sentry_sdk

    for _ in range(config.CLIENT_ERROR_PER_10MIN):
        assert client.post("/api/client-errors",
                           json={"kind": "error", "message": "x"}).json()["accepted"]
    r = client.post("/api/client-errors", json={"kind": "error", "message": "x"})
    assert r.json() == {"enabled": True, "accepted": False}
    sentry_sdk.flush()
    assert len(sdk) == config.CLIENT_ERROR_PER_10MIN


def test_转报不记操作日志():
    from backend import oplog

    assert "report_client_error" in oplog.SKIP_HANDLERS


def test_页面报错到阈值就提醒管理员(db):
    kind = f"TypeError{uuid.uuid4().hex[:8]}"
    window = config.SENTRY_ALERT_WINDOW_MINUTES * 60
    for _ in range(config.SENTRY_FRONTEND_ALERT_THRESHOLD - 1):
        locks.note_error(f"前端｜{kind}|前端 /activity/:id", window)
    monitoring.alert_frequent(db)
    assert not [n for n in inbox(db, ADMIN, "页面报错") if kind in n.content]
    locks.note_error(f"前端｜{kind}|前端 /activity/:id", window)
    assert monitoring.alert_frequent(db) >= 1
    发出的 = [n for n in inbox(db, ADMIN, "页面报错") if kind in n.content]
    assert len(发出的) == 1
    # 监控列表用的「前端｜」前缀不进通知：标题已经说了是页面报错
    assert f"「{kind}」" in 发出的[0].content
    assert "/activity/:id" in 发出的[0].content
    # 当天同一个错误不再提醒
    locks.note_error(f"前端｜{kind}|前端 /activity/:id", window)
    monitoring.alert_frequent(db)
    assert len([n for n in inbox(db, ADMIN, "页面报错") if kind in n.content]) == 1


def test_构建号原样保留而学号仍被盖(client, sdk):
    import sentry_sdk

    client.post("/api/client-errors", json=_report())
    # 构建号格式不对（比如塞了个学号进来）时照样盖掉
    client.post("/api/client-errors", json=_report(build=学号, message="另一条"))
    sentry_sdk.flush()
    assert len(sdk) == 2
    正常, 冒充 = sdk
    assert 正常["tags"]["build"] == "20261201080000"
    assert 学号 not in json.dumps(正常, ensure_ascii=False, default=str)
    assert 冒充["tags"]["build"] == "[数字]"


@pytest.mark.parametrize("message", ["Script error.", "Script error", " script error. "])
def test_外站脚本的无信息报错不转报(client, sdk, message):
    import sentry_sdk

    r = client.post("/api/client-errors", json={"kind": "error", "type": "string",
                                                "message": message, "route": "/login"})
    assert r.json() == {"enabled": True, "accepted": False}
    sentry_sdk.flush()
    assert sdk == []
    # 不占这个 IP 的限频额度
    assert locks.rate_count("client-error:testclient") == 0


def test_带堆栈的Script_error照报(client, sdk):
    import sentry_sdk

    r = client.post("/api/client-errors", json={"kind": "error", "message": "Script error.",
                                                "stack": CHROME_STACK})
    assert r.json() == {"enabled": True, "accepted": True}
    sentry_sdk.flush()
    assert len(sdk) == 1


WECHAT_MESSAGE = ("undefined is not an object (evaluating "
                  "'window.weixinPostMessageHandlers.weixinDispatchMessage.postMessage')")


@pytest.mark.parametrize("fields", [
    # GlitchTip 上实际收到的那条：iPhone 微信里页面切到后台时报的
    {"type": "TypeError", "message": WECHAT_MESSAGE,
     "stack": "@https://yvruc.example/sso-callback:1:200\nreplaceState@[native code]"},
    {"type": "TypeError", "message": "Cannot read properties of undefined",
     "stack": "TypeError: x\n    at WeixinJSBridge.invoke (https://yvruc.example/sso-callback:1:9)"},
])
def test_微信注入脚本的报错不转报(client, sdk, fields):
    import sentry_sdk

    r = client.post("/api/client-errors", json={"kind": "error", "route": "/sso-callback", **fields})
    assert r.json() == {"enabled": True, "accepted": False}
    sentry_sdk.flush()
    assert sdk == []
    assert locks.rate_count("client-error:testclient") == 0


def test_普通TypeError照报(client, sdk):
    import sentry_sdk

    r = client.post("/api/client-errors", json={
        "kind": "error", "type": "TypeError", "route": "/activity/:id",
        "message": "undefined is not an object (evaluating 'row.position.name')",
        "stack": CHROME_STACK})
    assert r.json() == {"enabled": True, "accepted": True}
    sentry_sdk.flush()
    assert len(sdk) == 1


# ======================= 首页兜底脚本报的启动失败 =======================

BOOT_DIAG = "\n".join([
    "启动诊断 2026-12-01T14:27:53.000Z",
    "结果：失败：页面加载完 4 秒后主程序仍未挂载",
    "地址：yvruc.rucommunity.cn/login",
    "来源：https://weixin110.qq.com/cgi-bin/mmspamsupport-bin/newredirectconfirmcgi",
    "浏览器：Mozilla/5.0 (Phone; OpenHarmony 7.0) ArkWeb/7.0.0.40 MicroMessenger/8.0.24.37",
    "时间线：",
    "  120ms DOMContentLoaded",
    "  900ms 加载失败 script /assets/index-abc.js",
    "报错（1）：",
    f"  130ms error Script error.（学号 {学号} 身份证 {身份证}）",
] + [f"  资源计时 /assets/chunk-{i}.js 12ms 本地缓存" for i in range(80)])


def _boot(**kw) -> dict:
    return {"kind": "boot", "type": "BootFailure",
            "message": "页面启动失败：页面加载完 4 秒后主程序仍未挂载",
            "route": "/login", "diag": BOOT_DIAG, **kw}


def test_启动失败带着诊断转报且不带个人信息(client, sdk):
    import sentry_sdk

    r = client.post("/api/client-errors", json=_boot())
    assert r.json() == {"enabled": True, "accepted": True}
    sentry_sdk.flush()
    assert len(sdk) == 1
    event = sdk[0]
    text = json.dumps(event, ensure_ascii=False, default=str)
    for 不该出现 in (学号, 身份证):
        assert 不该出现 not in text, f"{不该出现} 被报了出去"
    assert event["tags"]["kind"] == "boot"
    exc = event["exception"]["values"][0]
    assert exc["type"] == "前端｜BootFailure"
    assert exc["mechanism"]["type"] == "frontend.boot"
    # 诊断拆成几段放进 extra，每段都没被监控 SDK 截断，拼回去就是原文（脱敏后）
    parts = [event["extra"][k] for k in sorted(event["extra"], key=lambda k: int(k[4:]))]
    assert 1 < len(parts) <= 10
    assert all(len(p) <= client_errors.DIAG_CHUNK for p in parts)
    joined = "\n".join(parts)
    assert "weixin110.qq.com" in joined
    assert "加载失败 script /assets/index-abc.js" in joined
    assert "资源计时 /assets/chunk-10.js" in joined


def test_启动失败里的Script_error不被过滤(client, sdk):
    import sentry_sdk

    r = client.post("/api/client-errors", json=_boot(message="Script error.", diag="报错：Script error."))
    assert r.json() == {"enabled": True, "accepted": True}
    sentry_sdk.flush()
    assert len(sdk) == 1


def test_启动诊断有长度上限(client, sdk):
    r = client.post("/api/client-errors", json=_boot(diag="x" * (client_errors.MAX_DIAG + 1)))
    assert r.status_code == 422


def test_诊断按行拆段_超长的行切开():
    chunks = client_errors.diag_chunks("短行\n" + "y" * 2500 + "\n尾巴")
    assert chunks == {"启动诊断1": "短行", "启动诊断2": "y" * 1000, "启动诊断3": "y" * 1000,
                      "启动诊断4": "y" * 500 + "\n尾巴"}
