"""志愿北京客户端：签名、拆壳、翻页、证明文档取姓名、身份比对。不出网。"""
from __future__ import annotations

import io
import json
import zipfile
from datetime import date

import pytest

from backend import bv2008
from backend.bv2008 import BVError, Profile


def test_sm3_standard_vector():
    # GB/T 32905 附录 A 示例 1
    assert bv2008.sm3_hex("abc") == (
        "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0")


def test_sign_uses_seven_fields_in_order_and_ignores_header():
    form = bv2008.build_form("checkCodeStatus", {"codeId": "abc"}, app_id="zybjuser",
                             token="TOKEN", timestamp="1700000000000")
    raw = ('app_id=zybjuser&biz_content={"codeId":"abc"}&charset=utf8'
           '&interface_id=checkCodeStatus&origin=1&timestamp=1700000000000&version=1.0')
    assert form["sign"] == bv2008.sm3_hex(raw)
    assert json.loads(form["header"]) == {"accessSource": "pc", "accessToken": "TOKEN"}
    other = bv2008.build_form("checkCodeStatus", {"codeId": "abc"}, app_id="zybjuser",
                              timestamp="1700000000000")
    assert other["sign"] == form["sign"]


def test_unwrap_inner_failure_raises_with_code():
    outer = {"data": json.dumps({"success": False, "code": 6016, "message": "状态标识异常"})}
    with pytest.raises(BVError, match="状态标识异常（6016）"):
        bv2008.unwrap(outer)


def test_unwrap_success_returns_data():
    outer = {"data": json.dumps({"success": True, "data": {"resultData": {"x": 1}}})}
    assert bv2008.unwrap(outer) == {"resultData": {"x": 1}}


@pytest.mark.parametrize("status,expect", [
    ("1", ("pending", "")), ("3", ("confirmed", "tok")), ("2", ("expired", "")),
])
def test_check_login_states(monkeypatch, status, expect):
    def fake(interface_id, biz, **kw):
        assert interface_id == "checkCodeStatus" and biz == {"codeId": "c1"}
        return {"resultData": {"status": status, "data": {"accessToken": "tok"}}}
    monkeypatch.setattr(bv2008, "post_gateway", fake)
    assert bv2008.check_login("c1") == expect


def _item(iid, **kw):
    base = {"iid": iid, "activityIid": "9319497", "activityName": "书香情浓",
            "orgName": "校园社区服务部", "time": "2025-10-19", "activityEnd": "2026-02-28",
            "recordType": "2", "state": "3", "durationHour": 1.0, "notes": "",
            "isPublicity": "1", "updateTime": "2025-10-19 00:00:00"}
    base.update(kw)
    return base


def test_parse_record_fields():
    rec = bv2008.parse_record(_item("460774265", durationHour="7.5", activityName=""))
    assert rec.record_id == "460774265"
    assert rec.service_date == date(2025, 10, 19)
    assert rec.activity_end == date(2026, 2, 28)
    assert rec.hours == 7.5 and rec.activity_name == "" and rec.state == "3"


def test_fetch_records_pages_until_total_and_dedups(monkeypatch):
    pages = {
        1: [_item(str(i)) for i in range(50)],
        # 翻页期间对方插入了一条，第 49 条被挤到第二页又出现一次
        2: [_item("49"), _item("50"), _item("51")],
    }
    calls = []

    def fake(token, page_no):
        calls.append(page_no)
        return pages.get(page_no, []), 52
    monkeypatch.setattr(bv2008, "_records_page", fake)
    recs = bv2008.fetch_records("tok")
    assert [r.record_id for r in recs] == [str(i) for i in range(52)]
    assert calls == [1, 2]


def test_fetch_records_stops_on_runaway_paging(monkeypatch):
    n = iter(range(10 ** 6))
    monkeypatch.setattr(bv2008, "_records_page",
                        lambda token, page: ([_item(str(next(n)))], 10 ** 6))
    with pytest.raises(BVError):
        bv2008.fetch_records("tok")


def test_parse_profile():
    data = {"resultData": {"currUserRoleInfo": {"user": {
        "uid": "229440804", "name": "*霄宇", "certNo": "3****************x",
        "certType": "111", "birthdate": 20071106, "gender": "1", "isAuth": "T"}}}}
    p = bv2008.parse_profile(data)
    assert p == Profile(uid="229440804", masked_name="*霄宇", masked_cert="3****************X",
                        cert_type="111", birthdate="20071106", gender="男", verified=True)
    assert p.has_id_card


def _docx(cells: list[str]) -> bytes:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    tcs = "".join(f"<w:tc><w:p><w:r><w:t>{c}</w:t></w:r></w:p></w:tc>" for c in cells)
    xml = (f'<?xml version="1.0"?><w:document xmlns:w="{ns}"><w:body><w:tbl>'
           f"<w:tr>{tcs}</w:tr></w:tbl></w:body></w:document>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


def test_proof_name_from_docx():
    data = _docx(["志愿服务记录证明", "姓 名", "", "Anna Smith", "志愿者编号", "123"])
    assert bv2008.proof_name_from_docx(data) == "AnnaSmith"


def test_proof_name_rejects_non_docx():
    with pytest.raises(BVError):
        bv2008.proof_name_from_docx(b'{"success":false}')
    with pytest.raises(BVError, match="没有找到姓名"):
        bv2008.proof_name_from_docx(_docx(["志愿者编号", "123"]))


CARD = "110105200711061234"


def _profile(**kw) -> Profile:
    base = dict(uid="1", masked_name="*霄宇", masked_cert="1****************4",
                cert_type="111", birthdate="20071106", gender="男", verified=True)
    base.update(kw)
    return Profile(**base)


def _match(profile, **kw):
    args = dict(id_card=CARD, no_mainland_id=False, gender="男", name="马霄宇",
                profile=profile)
    args.update(kw)
    return bv2008.match_identity(**args)


def test_match_mainland_passes():
    assert _match(_profile()) == ""
    # 平台存的末位是小写 x 也认
    assert _match(_profile(masked_cert="1****************X"),
                  id_card="11010520071106123x") == ""


@pytest.mark.parametrize("change,reason", [
    ({"verified": False}, "未实名"),
    ({"gender": "女"}, "性别"),
    ({"birthdate": "20071107"}, "出生日期"),
    ({"masked_cert": "2****************4"}, "首末位"),
    ({"masked_cert": "1****************5"}, "首末位"),
    ({"cert_type": "414"}, "不是居民身份证"),
])
def test_match_mainland_rejects(change, reason):
    assert reason in _match(_profile(**change))


def test_match_mainland_ignores_name():
    # 负责人 2026-12-09 定：有身份证的不比姓名
    assert _match(_profile(masked_name="*小明")) == ""


def test_match_mainland_needs_full_card_on_platform():
    assert "身份证号" in _match(_profile(), id_card="")


def test_match_no_mainland_uses_gender_and_proof_name():
    p = _profile(cert_type="414", masked_cert="E*******1", birthdate="")
    kw = dict(id_card="", no_mainland_id=True, name="Anna Smith")
    assert _match(p, proof_name="Anna  Smith", **kw) == ""
    assert "姓名" in _match(p, proof_name="Anna Lee", **kw)
    assert "姓名" in _match(p, proof_name="", **kw)
    assert "性别" in _match(p, proof_name="Anna Smith", gender="女", **kw)
