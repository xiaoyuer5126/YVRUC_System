"""劳务时长在活动概览与数据总览里单独显示，不与志愿时长相加。

  ① 活动概览的 hours 另给 pay：同一套结算（settle_sums 的第二项），与活动汇总表
    这场活动那一行的「劳务时数」相等；志愿时长 total 不含劳务；
  ② 数据总览另给 hours_pay：按同一区间（活动结束时间）算，等于导出表合计行的
    「劳务时数」；hours_total 仍只算志愿时长；
  ③ 没有劳务的活动 pay 是 0（界面据此不显示劳务那一格）。

造数与读表用 test_export_summary 那套助手，与汇总表量的是同一张口径。
"""
from __future__ import annotations

from datetime import datetime

from conftest import ADMIN, login
from test_export_summary import COUNCIL, HOURS, PAY, _activity, _hours, _row, _rows, _seg

# 2017 年 5 月：离别的用例造的活动都远，区间里只有这里造的几场
MAY = {"start": "2017-05-01", "end": "2017-05-31"}
MAY_Q = f"?start={MAY['start']}&end={MAY['end']}"


def _overview(client, headers, act) -> dict:
    r = client.get(f"/api/staff/activities/{act.id}/overview", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["hours"]


def test_概览与总览给出劳务时长且与汇总表一致(client, db, take_student):
    council = login(client, COUNCIL)
    admin = login(client, ADMIN)
    act, g = _activity(db, "五月有劳务", datetime(2017, 5, 6, 9),
                       datetime(2017, 5, 6, 12))
    # 一笔：志愿 1.1（66 分钟→1.0）+ 劳务 2.3（→2.5）；另一笔：只有劳务 0.25+0.25（→0.5）
    _hours(db, act, take_student(), _seg(1.1, g.start_time),
           _seg(2.3, g.start_time, reward="pay"))
    _hours(db, act, take_student(), _seg(0.25, g.start_time, reward="pay"),
           _seg(0.25, g.start_time, kind="manual", reward="pay", label="加时"))
    plain, g2 = _activity(db, "五月无劳务", datetime(2017, 5, 9, 9),
                          datetime(2017, 5, 9, 12))
    _hours(db, plain, take_student(), _seg(2, g2.start_time))

    _r, _h, rows, total, _n = _rows(client, council, MAY_Q)
    row = _row(rows, act)
    assert (row[HOURS], row[PAY]) == (1.0, 3.0)

    hours = _overview(client, admin, act)
    assert (hours["total"], hours["pay"]) == (row[HOURS], row[PAY])
    assert _overview(client, admin, plain)["pay"] == 0

    cards = client.get("/api/staff/overview", headers=council,
                       params=MAY).json()["cards"]
    assert cards["hours_total"] == total[HOURS] == 3.0
    assert cards["hours_pay"] == total[PAY] == 3.0


def test_总览的劳务时长按活动结束时间归区间(client, db, take_student):
    """六月结束的活动不进五月的劳务时长，进六月的。"""
    council = login(client, COUNCIL)
    june = {"start": "2017-06-01", "end": "2017-06-30"}
    base = client.get("/api/staff/overview", headers=council,
                      params=june).json()["cards"]["hours_pay"]
    act, g = _activity(db, "六月劳务", datetime(2017, 6, 3, 9),
                       datetime(2017, 6, 3, 12))
    _hours(db, act, take_student(), _seg(2, g.start_time, reward="pay"))

    got = client.get("/api/staff/overview", headers=council,
                     params=june).json()["cards"]
    assert round(got["hours_pay"] - base, 1) == 2.0
    may = client.get("/api/staff/overview", headers=council,
                     params=MAY).json()["cards"]
    _r, _h, _rows_, total, _n = _rows(client, council, MAY_Q)
    assert may["hours_pay"] == total[PAY]
