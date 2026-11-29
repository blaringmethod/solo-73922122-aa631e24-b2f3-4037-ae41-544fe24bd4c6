"""核心规划器测试, 含与朴素 BFS 的对拍。"""

from __future__ import annotations

import random
from decimal import Decimal

from app.planner import Bounds, Step, plan_rounds


def naive_min_rounds(start_w, start_t, bounds, left, right):
    """朴素 BFS: 直接枚举矩形内每个状态, 不做区间最值优化。"""
    nl, nr = len(left), len(right)

    def pos(i, j):
        w = start_w
        t = start_t
        for k in range(i):
            w += left[k].grams
            t -= left[k].grams * left[k].distance_cm
        for k in range(j):
            w += right[k].grams
            t += right[k].grams * right[k].distance_cm
        return w, t

    def ok(i, j):
        w, t = pos(i, j)
        return bounds.weight_min <= w <= bounds.weight_max and bounds.torque_min <= t <= bounds.torque_max

    if not ok(0, 0):
        return None

    from collections import deque

    dist = {(0, 0): 0}
    queue = deque([(0, 0)])
    while queue:
        i, j = queue.popleft()
        if (i, j) == (nl, nr):
            return dist[(i, j)]
        for i2 in range(i, nl + 1):
            for j2 in range(j, nr + 1):
                if (i2, j2) == (i, j):
                    continue
                if all(ok(a, b) for a in range(i, i2 + 1) for b in range(j, j2 + 1)):
                    if (i2, j2) not in dist:
                        dist[(i2, j2)] = dist[(i, j)] + 1
                        queue.append((i2, j2))
    return None


def _steps(raw):
    return [Step(Decimal(g), Decimal(d)) for g, d in raw]


def _check_plan(plan, start_w, start_t, bounds, left, right):
    """校验返回的方案确实合法, 且轮次覆盖全部动作、保持顺序。"""
    assert plan.feasible
    li = ri = 0
    for rnd in plan.rounds:
        assert rnd.left_start == li and rnd.right_start == ri
        assert rnd.left_count + rnd.right_count > 0
        li += rnd.left_count
        ri += rnd.right_count
    assert li == len(left) and ri == len(right)
    for rnd in plan.rounds:
        for a in range(rnd.left_start, rnd.left_start + rnd.left_count + 1):
            for b in range(rnd.right_start, rnd.right_start + rnd.right_count + 1):
                w = start_w + sum((s.grams for s in left[:a]), Decimal(0)) + sum((s.grams for s in right[:b]), Decimal(0))
                t = start_t
                t -= sum((s.grams * s.distance_cm for s in left[:a]), Decimal(0))
                t += sum((s.grams * s.distance_cm for s in right[:b]), Decimal(0))
                assert bounds.weight_min <= w <= bounds.weight_max
                assert bounds.torque_min <= t <= bounds.torque_max


def test_empty_actions():
    result = plan_rounds(
        Decimal(0), Decimal(0), Bounds(Decimal(-10), Decimal(10), Decimal(-10), Decimal(10)), [], []
    )
    assert result.feasible and result.rounds == ()


def test_start_out_of_bounds():
    result = plan_rounds(
        Decimal(50), Decimal(0), Bounds(Decimal(0), Decimal(10), Decimal(-100), Decimal(100)), [], []
    )
    assert not result.feasible and result.code == "start_out_of_bounds"


def test_single_side_only():
    # 左侧两步, 必须两轮(每轮只能连续前缀)
    left = _steps([(10, 1), (10, 1)])
    result = plan_rounds(
        Decimal(0), Decimal(0), Bounds(Decimal(0), Decimal(100), Decimal(-100), Decimal(100)), left, []
    )
    assert result.feasible
    _check_plan(result, Decimal(0), Decimal(0),
                Bounds(Decimal(0), Decimal(100), Decimal(-100), Decimal(100)), left, [])


def test_opposite_torque_cannot_share_round():
    # 左 +10*10 (力矩-100), 右 +10*10 (力矩+100), 两点状态都合法,
    # 但轮内可以穿插, 中间状态仍只有这两步 ⇒ 其实两个组合状态都合法。
    # 换成范围只允许单侧: 上限 0 力矩时, 右侧状态不合法, 不能同轮。
    left = _steps([(10, 10)])
    right = _steps([(10, 10)])
    bounds = Bounds(Decimal(0), Decimal(100), Decimal(-100), Decimal(0))
    result = plan_rounds(Decimal(0), Decimal(0), bounds, left, right)
    assert result.feasible
    _check_plan(result, Decimal(0), Decimal(0), bounds, left, right)
    assert len(result.rounds) == 2


def test_round_interleaving_requirement():
    # 左 -10 克 (重量+10? 注意负克数会减重), 构造:
    # 左步 grams=+100, 右步 grams=-100, 重量: 单独左=100 合法, 单独右=-100 合法,
    # 两者都做=0 合法, 所以能同轮。
    # 但若下限 50: 单独右状态 -100 非法 ⇒ 不能同轮。
    left = _steps([(100, 1)])
    right = _steps([(-100, 1)])
    loose = Bounds(Decimal(-200), Decimal(200), Decimal(-1000), Decimal(1000))
    plan = plan_rounds(Decimal(0), Decimal(0), loose, left, right)
    assert len(plan.rounds) == 1

    # 起始 0 合法; 单独做右 (-100) 越下限, 单独做左 (+100) 与都做 (0) 都合法。
    strict = Bounds(Decimal(-50), Decimal(150), Decimal(-1000), Decimal(1000))
    plan = plan_rounds(Decimal(0), Decimal(0), strict, left, right)
    assert plan.feasible
    assert len(plan.rounds) == 2


def test_disjoint_ranges_infeasible():
    # 第一步就超重, 无解
    left = _steps([(1000, 1)])
    result = plan_rounds(
        Decimal(0), Decimal(0), Bounds(Decimal(0), Decimal(10), Decimal(-100), Decimal(100)), left, []
    )
    assert not result.feasible and result.code == "no_feasible_plan"


def test_random_against_naive():
    rng = random.Random(20261129)
    for _ in range(300):
        nl = rng.randint(0, 4)
        nr = rng.randint(0, 4)
        left = _steps([(rng.randint(-30, 30), rng.randint(0, 5)) for _ in range(nl)])
        right = _steps([(rng.randint(-30, 30), rng.randint(0, 5)) for _ in range(nr)])
        start_w = Decimal(rng.randint(-20, 20))
        start_t = Decimal(rng.randint(-50, 50))
        wmin = Decimal(rng.randint(-50, 10))
        wmax = Decimal(rng.randint(0, 80))
        tmin = Decimal(rng.randint(-200, -20))
        tmax = Decimal(rng.randint(-20, 200))
        if wmin > wmax or tmin > tmax:
            continue
        bounds = Bounds(wmin, wmax, tmin, tmax)
        expected = naive_min_rounds(start_w, start_t, bounds, left, right)
        result = plan_rounds(start_w, start_t, bounds, left, right)
        if expected is None:
            assert not result.feasible, (start_w, start_t, bounds, left, right)
        else:
            assert result.feasible, (start_w, start_t, bounds, left, right)
            assert len(result.rounds) == expected, (
                len(result.rounds), expected, start_w, start_t, bounds, left, right
            )
            _check_plan(result, start_w, start_t, bounds, left, right)


def test_decimal_precision():
    left = _steps([("0.1", "0.2"), ("0.2", "0.1")])
    bounds = Bounds(Decimal("0"), Decimal("1"), Decimal("-1"), Decimal("1"))
    result = plan_rounds(Decimal("0"), Decimal("0"), bounds, left, [])
    assert result.feasible
    _check_plan(result, Decimal("0"), Decimal("0"), bounds, left, [])
