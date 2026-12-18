"""发通知可以带链接：站内每个链接一个按钮；企业微信卡片里的字点不了，推送正文
末尾列出链接名称，卡片点开进「消息通知」。"""
from __future__ import annotations

import pytest

from backend import config
from backend.integrations import msgcenter
from conftest import login


def _send(client, admin, act_id, links, content="请提前填好问卷"):
    return client.post(f"/api/staff/activities/{act_id}/notify", headers=admin,
                       json={"scope": "all", "title": "活动须知",
                             "content": content, "links": links})


def test_链接存进通知_名称不填叫链接N_没写开头补https(client, admin, enrolled_activity):
    act, _shift, u = enrolled_activity
    r = _send(client, admin, act.id, [
        {"name": " 健康问卷 ", "url": "https://wj.ruc.edu.cn/q/1"},
        {"name": "", "url": "pan.ruc.edu.cn/s/map"},
        {"name": "旧站", "url": "HTTP://old.ruc.edu.cn"},
    ])
    assert r.status_code == 200, r.text
    item = client.get("/api/me/notifications",
                      headers=login(client, u.student_id)).json()["items"][0]
    assert item["data"]["links"] == [
        {"name": "健康问卷", "url": "https://wj.ruc.edu.cn/q/1"},
        {"name": "链接 2", "url": "https://pan.ruc.edu.cn/s/map"},
        {"name": "旧站", "url": "HTTP://old.ruc.edu.cn"},
    ]
    # 站内正文不带推送那一行：链接在卡片上另有按钮
    assert item["content"] == "请提前填好问卷"
    # 正文是管理者自己写的：站内正文里的网址可点
    assert item["data"][msgcenter.LINKIFY] is True


@pytest.mark.parametrize("url", ["javascript:alert(1)", "ftp://x.cn/a",
                                 "https://有 空格.cn", "https://" + "a" * 500])
def test_网址只收http和https(client, admin, enrolled_activity, url):
    act, _shift, _u = enrolled_activity
    r = _send(client, admin, act.id, [{"name": "", "url": "https://ok.cn"},
                                      {"name": "", "url": url}])
    assert r.status_code == 400
    assert r.json()["detail"] == "第 2 个链接的网址需以 http:// 或 https:// 开头"


def test_链接个数名称长度和空网址(client, admin, enrolled_activity):
    act, _shift, _u = enrolled_activity
    six = [{"name": "", "url": f"https://x.cn/{i}"} for i in range(6)]
    r = _send(client, admin, act.id, six)
    assert r.status_code == 400 and r.json()["detail"] == "链接最多 5 个"
    r = _send(client, admin, act.id, [{"name": "名" * 21, "url": "https://x.cn"}])
    assert r.status_code == 400 and r.json()["detail"] == "第 1 个链接的名称最多 20 字"
    r = _send(client, admin, act.id, [{"name": "问卷", "url": "  "}])
    assert r.status_code == 400 and r.json()["detail"] == "请填写第 1 个链接的网址"


def test_推送正文列出链接名称_卡片进消息通知(client, admin, enrolled_activity,
                                  monkeypatch):
    act, _shift, _u = enrolled_activity
    seen = []
    monkeypatch.setattr(msgcenter, "real_mode", lambda *_: True)
    monkeypatch.setattr(msgcenter, "_send",
                        lambda sid, title, content, url="": seen.append((content, url)) or True)
    monkeypatch.setattr(config, "SITE_URL", "https://p.cn")
    r = _send(client, admin, act.id, [{"name": "健康问卷", "url": "https://wj.cn/1"},
                                      {"name": "", "url": "https://pan.cn/2"}])
    assert r.status_code == 200, r.text
    msgcenter.flush()
    assert seen == [("请提前填好问卷\n\n链接：健康问卷、链接 2"
                     "（请点开本消息，在平台「消息通知」里打开）",
                     "https://p.cn/messages")]


def test_企业微信卡片_管理者正文有网址也进消息通知(monkeypatch):
    monkeypatch.setattr(config, "SITE_URL", "https://p.cn")
    link = msgcenter._link_for
    assert (link("custom", {"activity_id": "a1", msgcenter.LINKIFY: True}, False,
                 "详见 https://x.cn/a") == "https://p.cn/messages")
    # 正文里混着志愿者写的字（没打标记）：有网址也照旧进活动页
    assert (link("custom", {"activity_id": "a1"}, False, "理由：见 https://x.cn/a")
            == "https://p.cn/activity/a1")
    assert (link("custom", {"activity_id": "a1", "links": [{"name": "a", "url": "https://x.cn"}]},
                 False) == "https://p.cn/messages")
    # 没链接、正文没网址的照旧进活动页
    assert link("custom", {"activity_id": "a1", "links": []}, False, "明早八点集合") \
        == "https://p.cn/activity/a1"
