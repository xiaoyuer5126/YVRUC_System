"""一键分配的匹配算法：与暴力最优解对拍。

匹配写错的表现是「有人没排上、岗位却空着」——不会报错，只会让老师
以为是名额不够，手动补的时候还未必补得对。所以这里用穷举出的最大匹配
逐个校验，而不是只测几个手写用例。
"""
from __future__ import annotations

import itertools
import random

from backend.assign import balance, match


def brute_force_max(candidates, quota):
    """穷举所有分配方案，返回能排上的最多人数。"""
    people = [who for who, _ in candidates]
    options = {who: opts for who, opts in candidates}
    best = 0
    # 每个人要么不排，要么去他能去的某个岗位
    choices = [[None] + list(options[w]) for w in people]
    for combo in itertools.product(*choices):
        used: dict[str, int] = {}
        ok = True
        for pid in combo:
            if pid is None:
                continue
            used[pid] = used.get(pid, 0) + 1
            if used[pid] > quota[pid]:
                ok = False
                break
        if ok:
            best = max(best, sum(1 for c in combo if c is not None))
    return best


def check(candidates, quota):
    placed = match(candidates, quota)
    options = {who: opts for who, opts in candidates}
    # 结果必须合法：只去能去的岗位，且不超名额
    used: dict[str, int] = {}
    for who, pid in placed.items():
        assert pid in options[who], f"{who} 被排进了不满足条件的 {pid}"
        used[pid] = used.get(pid, 0) + 1
        assert used[pid] <= quota[pid], f"{pid} 超名额"
    return len(placed), brute_force_max(candidates, quota)


def test_贪心会漏人的经典反例():
    """甲不限(1)、乙限女(1)，报名顺序 女A、男B：必须两个人都排上。

    贪心让女A占了甲，男B进不了乙 → 乙空着、B没岗位。增广路（让位）要能
    把女A挪到乙；让位那层加了 seen 约束之后，这条路也必须还在。
    """
    candidates = [("女A", ["甲", "乙"]), ("男B", ["甲"])]
    got, best = check(candidates, {"甲": 1, "乙": 1})
    assert got == best == 2
    assert match(candidates, {"甲": 1, "乙": 1}) == {"女A": "乙", "男B": "甲"}


def test_没有能去的岗位就不排():
    assert match([("谁都去不了", [])], {"A": 1}) == {}


def test_随机对拍():
    rnd = random.Random(20260827)
    for case in range(300):
        n_pos = rnd.randint(1, 4)
        n_people = rnd.randint(1, 6)
        quota = {f"p{i}": rnd.randint(1, 2) for i in range(n_pos)}
        candidates = []
        for j in range(n_people):
            opts = [p for p in quota if rnd.random() < 0.6]
            candidates.append((f"u{j}", opts))
        got, best = check(candidates, quota)
        assert got == best, (f"第{case}例没排到最优：排上 {got}，最优 {best}\n"
                             f"  岗位 {quota}\n  候选 {candidates}")


def test_先到先得():
    """名额只有一个时，报名早的人拿到。"""
    placed = match([("早", ["甲"]), ("晚", ["甲"])], {"甲": 1})
    assert placed == {"早": "甲"}


def test_连续性优先():
    """两个岗位都能去时，优先回到上次待过的岗位。"""
    placed = match([("甲同学", ["p1", "p2"])], {"p1": 1, "p2": 1},
                   prefer={"甲同学": "p2"})
    assert placed["甲同学"] == "p2"


def test_连续性不能以牺牲总人数为代价():
    """优先只是排序，不是硬约束：为了照顾连续性而少排人是不可接受的。

    A 想回 p1，但 B 只能去 p1——A 得让出来去 p2。
    """
    candidates = [("A", ["p1", "p2"]), ("B", ["p1"])]
    placed = match(candidates, {"p1": 1, "p2": 1}, prefer={"A": "p1"})
    assert placed == {"A": "p2", "B": "p1"}


def test_名额不够时不会卡死():
    """让位那一层必须受 seen 约束，否则被挤走的人回头再挤同一批岗位。

    名额充足时走不到让位这一层，所以这个坑一直没露出来；名额一旦不够，
    请求会直接挂死（实测 18 人抢 14 个位子就再也回不来）。
    放到线程里跑、限时等它：挂死的话用例报失败而不是把整轮测试拖住，
    也不像量墙钟那样会被一台慢机器误判。
    """
    import threading

    n, quota = 18, {"A": 8, "B": 6}
    candidates = [(f"u{i}", ["A", "B"]) for i in range(n)]
    out: dict = {}
    worker = threading.Thread(
        target=lambda: out.update(placed=match(candidates, quota)), daemon=True)
    worker.start()
    worker.join(timeout=30)
    assert not worker.is_alive(), "名额不够就算不出来 = 挂死"
    placed = out["placed"]
    assert len(placed) == 14, f"14 个位子该排满，实际 {len(placed)}"
    assert sum(1 for p in placed.values() if p == "A") == 8
    assert sum(1 for p in placed.values() if p == "B") == 6
    # 先到先得：排上的是前 14 个人
    assert set(placed) == {f"u{i}" for i in range(14)}


# ======================= 名额按缺口均摊 =======================

def _solve(candidates, quota, cap=None, base=None, prefer=None):
    placed = match(candidates, quota, prefer)
    fixed = {w for w, p in placed.items() if (prefer or {}).get(w) == p}
    return balance(placed, candidates, quota, cap or dict(quota), base, fixed)


def _counts(placed, quota):
    return {p: sum(1 for x in placed.values() if x == p) for p in quota}


def test_人不够时按缺口均摊():
    """三个岗位各 10 人、来了 15 人：排成 5、5、5，而不是 10、5、0。"""
    quota = {"甲": 10, "乙": 10, "丙": 10}
    candidates = [(f"u{i}", ["甲", "乙", "丙"]) for i in range(15)]
    assert _counts(_solve(candidates, quota), quota) == {"甲": 5, "乙": 5, "丙": 5}


def test_均摊按名额比例():
    """名额 10 和 20、来 15 人：各缺一半，排成 5、10。"""
    quota = {"甲": 10, "乙": 20}
    candidates = [(f"u{i}", ["甲", "乙"]) for i in range(15)]
    assert _counts(_solve(candidates, quota), quota) == {"甲": 5, "乙": 10}


def test_均摊把已在岗的人算进去():
    """甲已经有 4 人在岗（名额 10，空 6），乙 10 个空位，来 6 人：甲 +1、乙 +5，两边都是 5 人。"""
    quota = {"甲": 6, "乙": 10}
    candidates = [(f"u{i}", ["甲", "乙"]) for i in range(6)]
    placed = _solve(candidates, quota, cap={"甲": 10, "乙": 10}, base={"甲": 4})
    assert _counts(placed, quota) == {"甲": 1, "乙": 5}


def test_均摊不越过硬条件_可以一个顶一个():
    """乙只有 A 能去；B、C 只能去甲。A 先被排进甲时，要把 A 挪去乙，B、C 留甲。

    再加一层：丙只有 D 能去、D 也能去甲。均摊靠「一个顶一个」完成，谁也不去不能去的岗位。
    """
    quota = {"甲": 4, "乙": 4, "丙": 4}
    candidates = [("A", ["甲", "乙"]), ("B", ["甲"]), ("C", ["甲"]),
                  ("D", ["甲", "丙"])]
    placed = _solve(candidates, quota)
    assert placed == {"A": "乙", "B": "甲", "C": "甲", "D": "丙"}


def test_均摊不改变谁排得上():
    """均摊只在已排上的人之间挪，人数和名单都和匹配结果一样，且不超名额、不违条件。"""
    rnd = random.Random(20261203)
    for case in range(300):
        n_pos = rnd.randint(1, 4)
        quota = {f"p{i}": rnd.randint(1, 4) for i in range(n_pos)}
        candidates = [(f"u{j}", [p for p in quota if rnd.random() < 0.6])
                      for j in range(rnd.randint(1, 10))]
        before = dict(match(candidates, quota))
        after = balance(dict(before), candidates, quota, dict(quota))
        assert set(after) == set(before), f"第{case}例排上的人变了"
        opts = dict(candidates)
        for who, pid in after.items():
            assert pid in opts[who], f"第{case}例 {who} 被挪进了不能去的 {pid}"
        for p, n in _counts(after, quota).items():
            assert n <= quota[p], f"第{case}例 {p} 超名额"


def test_均摊不挪同岗延续的人():
    """同岗延续排回原岗位的人不被挪走：两人都想回甲，甲 2 人、乙 0 人照样。"""
    quota = {"甲": 10, "乙": 10}
    candidates = [("A", ["甲", "乙"]), ("B", ["甲", "乙"])]
    placed = _solve(candidates, quota, prefer={"A": "甲", "B": "甲"})
    assert placed == {"A": "甲", "B": "甲"}


def test_人够时不挪():
    """名额正好排满时，均摊什么也不做。"""
    quota = {"甲": 2, "乙": 2}
    candidates = [(f"u{i}", ["甲", "乙"]) for i in range(4)]
    assert _counts(_solve(candidates, quota), quota) == {"甲": 2, "乙": 2}
