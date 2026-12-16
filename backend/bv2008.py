"""志愿北京（www.bv2008.cn）客户端：学分认定导入用。

这是志愿北京网页前端自己在用的网关，不是对外的对接接口：签名是无密钥的 SM3，
app_id 用官网前端的值。对方改版会让这里失效，失效的症状是网关返回业务错误，
统一抛 `BVError`，由调用方提示学生稍后再试或找管理员。

一次导入按顺序调：
    1. create_login_qr   出二维码（匿名）
    2. check_login       轮询扫码状态，确认后拿到 accessToken（约 1 小时有效）
    3. fetch_profile     本人资料：uid、打码的姓名和证件号、明文出生日期、性别、实名状态
    4. fetch_proof_name  「志愿服务记录证明」里的完整姓名，只给无内地身份证的同学调
    5. fetch_records     志愿服务明细，自动翻页

accessToken、证件号、证明文档都只在一次请求里用，不落库、不落盘。
身份比对（`match_identity`）是纯函数，平台这边只存比对通过后的 uid。
"""
from __future__ import annotations

import io
import json
import secrets
import time
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date, datetime

from cryptography.hazmat.primitives import hashes

from . import config

GATEWAY_PATH = "/api-gateway/jpaas-jags-server/interface/gateway"
PROOF_PATH = ("/api-gateway/jpaas-zybjuser-server/interface/userProof/"
              "downloadUserProofConditions")
# 登录与资料走用户中心的 app_id，明细走前台的 app_id；用错网关会报「应用不存在」
APP_USER = "zybjuser"
APP_FRONT = "zybjfront"
TIMEOUT = 20
# 证明文档实测约 440KB；超过这个大小不解析，挡住异常响应把内存吃满
PROOF_MAX_BYTES = 8 * 1024 * 1024
PAGE_SIZE = 50
# 正常人几十到几百条；翻到这么多页还没完，多半是对方分页参数变了，停下报错
MAX_PAGES = 40

# 扫码状态：1 未扫码，3 已确认。其余取值都当作二维码失效
QR_PENDING = "1"
QR_CONFIRMED = "3"

# 证件类型 111 是居民身份证（GB/T 22116 的编码）
CERT_TYPE_ID_CARD = "111"
# 性别：1 男，2 女（GB/T 2261.1）
GENDER = {"1": "男", "2": "女"}


class BVError(RuntimeError):
    """志愿北京返回失败，或返回的结构和预期对不上。message 可直接给用户看。"""


def base_url() -> str:
    return config.BV2008_BASE_URL.rstrip("/")


# ---------------------------------------------------------------- 签名与请求

def sm3_hex(data: str) -> str:
    h = hashes.Hash(hashes.SM3())
    h.update(data.encode("utf-8"))
    return h.finalize().hex()


def build_sign(form: dict[str, str]) -> str:
    """网关签名：7 个字段按字段名字典序拼成 k=v&k=v，取 SM3 小写十六进制。

    header（放 accessToken 的那一项）不参与签名。纯函数，签错时网关只回一句
    「签名错误」，必须能单测。
    """
    keys = ("app_id", "biz_content", "charset", "interface_id", "origin",
            "timestamp", "version")
    return sm3_hex("&".join(f"{k}={form[k]}" for k in keys))


def build_form(interface_id: str, biz: dict, *, app_id: str,
               token: str = "", timestamp: str | None = None) -> dict[str, str]:
    header = {"accessSource": "pc"}
    if token:
        header["accessToken"] = token
    form = {
        "app_id": app_id,
        "interface_id": interface_id,
        "version": "1.0",
        "header": json.dumps(header, separators=(",", ":")),
        "biz_content": json.dumps(biz, separators=(",", ":"), ensure_ascii=False),
        "charset": "utf8",
        "timestamp": timestamp or str(int(time.time() * 1000)),
        "origin": "1",
    }
    form["sign"] = build_sign(form)
    return form


def _multipart(form: dict[str, str]) -> tuple[bytes, str]:
    boundary = "----yvruc" + secrets.token_hex(12)
    parts = []
    for k, v in form.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{k}"\r\n\r\n{v}\r\n')
    parts.append(f"--{boundary}--\r\n")
    return "".join(parts).encode("utf-8"), f"multipart/form-data; boundary={boundary}"


def _http(req: urllib.request.Request, limit: int) -> bytes:
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310
            data = resp.read(limit + 1)
    except OSError as exc:  # 连不上、超时、HTTP 错误码
        raise BVError("连接志愿北京失败，请稍后再试") from exc
    if len(data) > limit:
        raise BVError("志愿北京返回的内容过大")
    return data


def post_gateway(interface_id: str, biz: dict, *, app_id: str,
                 token: str = "") -> dict:
    """调一个网关接口，返回业务层的 data。"""
    body, ctype = _multipart(build_form(interface_id, biz, app_id=app_id, token=token))
    req = urllib.request.Request(  # noqa: S310
        base_url() + GATEWAY_PATH, data=body, method="POST",
        headers={"Content-Type": ctype, "Accept": "application/json"})
    raw = _http(req, 4 * 1024 * 1024)
    try:
        outer = json.loads(raw)
    except ValueError as exc:
        raise BVError("志愿北京返回的不是 JSON") from exc
    return unwrap(outer)


def unwrap(outer) -> dict:
    """剥掉网关的两层壳：外层 {"data": "<JSON 串>"}，内层 {"success","code","message","data"}。

    失败一律在内层：签名错、token 过期、参数不对，HTTP 都是 200。
    """
    if not isinstance(outer, dict):
        raise BVError("志愿北京返回结构异常")
    inner = outer.get("data")
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError as exc:
            raise BVError("志愿北京返回结构异常") from exc
    if not isinstance(inner, dict):
        raise BVError(outer.get("message") or outer.get("msg") or "志愿北京返回结构异常")
    if not inner.get("success"):
        msg = inner.get("message") or inner.get("msg") or "志愿北京调用失败"
        raise BVError(f"{msg}（{inner.get('code')}）" if inner.get("code") else msg)
    data = inner.get("data")
    return data if isinstance(data, dict) else {}


def _result(data: dict) -> dict:
    rd = data.get("resultData")
    if not isinstance(rd, dict):
        raise BVError("志愿北京返回结构异常")
    return rd


# ---------------------------------------------------------------- 1、2 扫码登录

@dataclass
class LoginQR:
    code_id: str
    content: str     # 二维码里编码的网址


def create_login_qr() -> LoginQR:
    rd = _result(post_gateway("createCityCode", {}, app_id=APP_USER))
    code_id = rd.get("codeId")
    content = (rd.get("codeData") or {}).get("codeContent")
    if not code_id or not content:
        raise BVError("志愿北京没有返回二维码")
    return LoginQR(str(code_id), str(content))


def check_login(code_id: str) -> tuple[str, str]:
    """返回 (状态, accessToken)。状态 pending / confirmed / expired；只有 confirmed 带 token。"""
    rd = _result(post_gateway("checkCodeStatus", {"codeId": code_id}, app_id=APP_USER))
    status = str(rd.get("status", ""))
    if status == QR_PENDING:
        return "pending", ""
    if status == QR_CONFIRMED:
        token = (rd.get("data") or {}).get("accessToken")
        if not token:
            raise BVError("志愿北京没有返回登录凭据")
        return "confirmed", str(token)
    return "expired", ""


# ---------------------------------------------------------------- 3 本人资料

@dataclass
class Profile:
    uid: str
    masked_name: str        # 打码的姓名，如「*霄宇」
    masked_cert: str        # 打码的证件号，只留首尾各一位
    cert_type: str          # 111 居民身份证
    birthdate: str          # 8 位 YYYYMMDD，可能为空
    gender: str             # 男 / 女 / 空
    verified: bool          # 已实名认证

    @property
    def has_id_card(self) -> bool:
        return self.cert_type == CERT_TYPE_ID_CARD


def parse_profile(data: dict) -> Profile:
    user = ((_result(data).get("currUserRoleInfo") or {}).get("user")) or {}
    uid = str(user.get("uid") or "").strip()
    if not uid:
        raise BVError("志愿北京没有返回账号信息")
    birth = str(user.get("birthdate") or "").strip()
    return Profile(
        uid=uid,
        masked_name=str(user.get("name") or "").strip(),
        masked_cert=str(user.get("certNo") or "").strip().upper(),
        cert_type=str(user.get("certType") or "").strip(),
        birthdate=birth if len(birth) == 8 and birth.isdigit() else "",
        gender=GENDER.get(str(user.get("gender") or "").strip(), ""),
        verified=str(user.get("isAuth") or "").strip().upper() == "T",
    )


def fetch_profile(token: str) -> Profile:
    return parse_profile(post_gateway("zybjfrontcurrUserInfo", {}, app_id=APP_USER,
                                      token=token))


# ---------------------------------------------------------------- 4 证明里的完整姓名

def fetch_proof_name(token: str) -> str:
    """下载「志愿服务记录证明」（Word），只在内存里取出完整姓名。

    每调一次志愿北京都会现生成一份证明，所以只给无内地身份证的同学调。
    """
    query = urllib.parse.urlencode({"selType": 1, "textName": "全部历史"})
    req = urllib.request.Request(  # noqa: S310
        f"{base_url()}{PROOF_PATH}?{query}",
        headers={"Accept": "application/json, text/plain, */*", "accesssource": "pc",
                 "accesstoken": token, "Cookie": f"accessToken={token}; userType=1",
                 "Referer": base_url() + "/"})
    data = _http(req, PROOF_MAX_BYTES)
    try:
        return proof_name_from_docx(data)
    finally:
        del data


def proof_name_from_docx(data: bytes) -> str:
    """从证明文档的表格里找「姓名」右边那一格。

    直接读 docx 包里的 word/document.xml：表格里每格的文字按顺序排出来，
    取「姓名」之后第一个非空、不是「姓名」的格子。不依赖表格行列布局。
    """
    if not data.startswith(b"PK"):
        raise BVError("志愿北京没有返回证明文档")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            info = zf.getinfo("word/document.xml")
            if info.file_size > PROOF_MAX_BYTES:
                raise BVError("证明文档过大")
            xml = zf.read(info)
    except (zipfile.BadZipFile, KeyError) as exc:
        raise BVError("证明文档无法解析") from exc
    cells = _docx_cells(xml)
    for i, text in enumerate(cells):
        if _squash(text) in ("姓名", "姓名:", "姓名："):
            for nxt in cells[i + 1:]:
                name = _squash(nxt)
                if name and name not in ("姓名", "姓名:", "姓名："):
                    return name
            break
    raise BVError("证明文档里没有找到姓名")


def _squash(text: str) -> str:
    return "".join(text.split())


def _docx_cells(xml: bytes) -> list[str]:
    from xml.etree import ElementTree as ET

    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    root = ET.fromstring(xml)  # noqa: S314 —— 文档来自志愿北京，没有外部实体
    return ["".join(t.text or "" for t in tc.iter(f"{ns}t"))
            for tc in root.iter(f"{ns}tc")]


# ---------------------------------------------------------------- 5 志愿服务明细

@dataclass
class Record:
    record_id: str          # 志愿北京这条记录的 id，导入去重用
    activity_id: str
    activity_name: str
    org_name: str
    service_date: date | None    # 服务日期，认定范围按它判
    activity_end: date | None
    hours: float
    notes: str
    record_type: str
    state: str              # 实测只见过 3；其他值不计入，标给管理员
    publicity: str
    updated_at: datetime | None


def _date(raw) -> date | None:
    try:
        return datetime.strptime(str(raw or "").strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _datetime(raw) -> datetime | None:
    try:
        return datetime.strptime(str(raw or "").strip()[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def parse_record(item: dict) -> Record:
    rid = str(item.get("iid") or "").strip()
    if not rid:
        raise BVError("志愿北京返回的记录缺少编号")
    try:
        hours = round(float(item.get("durationHour") or 0), 2)
    except (TypeError, ValueError):
        hours = 0.0
    return Record(
        record_id=rid,
        activity_id=str(item.get("activityIid") or "").strip(),
        activity_name=str(item.get("activityName") or "").strip(),
        org_name=str(item.get("orgName") or "").strip(),
        service_date=_date(item.get("time")),
        activity_end=_date(item.get("activityEnd")),
        hours=hours,
        notes=str(item.get("notes") or "").strip(),
        record_type=str(item.get("recordType") or "").strip(),
        state=str(item.get("state") or "").strip(),
        publicity=str(item.get("isPublicity") or "").strip(),
        updated_at=_datetime(item.get("updateTime")),
    )


def _records_page(token: str, page_no: int) -> tuple[list[dict], int]:
    biz = {
        "pageNo": page_no, "pageSize": PAGE_SIZE, "activityId": "", "recordType": "",
        "activityName": "", "startTime": "", "serverClassify": "", "endTime": "",
        # 必须是 1：空或 2、3、4 都返回「状态标识异常」
        "durationType": "1", "durationStatus": "", "isPublicity": "",
    }
    rd = _result(post_gateway("getMyDurationRecordList", biz, app_id=APP_FRONT, token=token))
    items = rd.get("dataList") or []
    try:
        total = int(rd.get("totalCount") or 0)
    except (TypeError, ValueError):
        total = 0
    return [i for i in items if isinstance(i, dict)], total


def fetch_records(token: str) -> list[Record]:
    """拉全部明细。按记录 id 去重：翻页期间对方有新记录插入时，同一条可能出现两次。"""
    seen: dict[str, Record] = {}
    for page in range(1, MAX_PAGES + 1):
        items, total = _records_page(token, page)
        for item in items:
            rec = parse_record(item)
            seen.setdefault(rec.record_id, rec)
        if not items or len(seen) >= total:
            return list(seen.values())
    raise BVError("志愿北京的记录太多，翻页没有结束，请联系管理员")


# ---------------------------------------------------------------- 身份比对

def match_identity(*, id_card: str, no_mainland_id: bool, gender: str,
                   name: str, profile: Profile, proof_name: str = "") -> str:
    """平台资料和志愿北京资料比对。通过返回空串，不通过返回原因（给管理员看，不给学生看）。

    有内地身份证：证件类型是身份证，首位、第 7–14 位生日、末位、性别都要对上。
    无内地身份证：性别加「志愿服务记录证明」里的完整姓名。
    两种都要求志愿北京账号已实名：实名制下同一证件只有一个账号。
    """
    if not profile.verified:
        return "志愿北京账号未实名认证"
    if not gender or profile.gender != gender:
        return "性别不一致"
    if no_mainland_id:
        if not proof_name:
            return "没有取到证明里的姓名"
        if _squash(proof_name) != _squash(name):
            return "姓名不一致"
        return ""
    card = (id_card or "").strip().upper()
    if len(card) != 18:
        return "平台上没有完整的身份证号"
    if not profile.has_id_card:
        return "志愿北京登记的不是居民身份证"
    masked = profile.masked_cert
    if len(masked) < 2 or masked[0] != card[0] or masked[-1] != card[-1]:
        return "身份证号首末位不一致"
    if profile.birthdate != card[6:14]:
        return "出生日期不一致"
    return ""
