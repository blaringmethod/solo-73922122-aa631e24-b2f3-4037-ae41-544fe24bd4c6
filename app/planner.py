"""最小轮次规划器。

杠杆展台规则:
- 每一步只属于一侧(left/right), 每侧动作严格保持录入顺序。
- 一步的力矩贡献 = 侧符号 * 有符号克数 * 距支点厘米数, 左负右正。
- 一轮内可以取左、右两侧各自剩余动作的一段前缀, 并以任意顺序穿插执行。
  "无论怎样穿插" 都要满足范围 ⇒ 该轮涉及的所有左右前缀组合状态都必须合法。
- 一轮必须至少包含一个动作; 目标是用最少轮数完成全部动作。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Sequence

ZERO = Decimal(0)
INF = 10**9


@dataclass(frozen=True)
class Step:
    grams: Decimal
    distance_cm: Decimal


@dataclass(frozen=True)
class Bounds:
    weight_min: Decimal
    weight_max: Decimal
    torque_min: Decimal
    torque_max: Decimal


@dataclass(frozen=True)
class RoundPlan:
    round_no: int
    left_start: int
    left_count: int
    right_start: int
    right_count: int

    @property
    def required_sides(self) -> tuple[str, ...]:
        sides: list[str] = []
        if self.left_count:
            sides.append("left")
        if self.right_count:
            sides.append("right")
        return tuple(sides)


@dataclass(frozen=True)
class PlanResult:
    feasible: bool
    rounds: tuple[RoundPlan, ...] = ()
    code: str | None = None
    message: str | None = None


class _RangeExtrema:
    """区间最值表, 用于 O(1) 判断一轮覆盖的矩形区域。"""

    __slots__ = ("mins", "maxs")

    def __init__(self, values: Sequence[Decimal]) -> None:
        n = len(values)
        mins: list[list[Decimal]] = [[ZERO] * n for _ in range(n)]
        maxs: list[list[Decimal]] = [[ZERO] * n for _ in range(n)]
        for start in range(n):
            low = high = values[start]
            for end in range(start, n):
                value = values[end]
                if value < low:
                    low = value
                if value > high:
                    high = value
                mins[start][end] = low
                maxs[start][end] = high
        self.mins = mins
        self.maxs = maxs

    def min(self, start: int, end: int) -> Decimal:
        return self.mins[start][end]

    def max(self, start: int, end: int) -> Decimal:
        return self.maxs[start][end]


def _prefixes(steps: Sequence[Step], side_sign: int) -> tuple[list[Decimal], list[Decimal]]:
    weights = [ZERO]
    torques = [ZERO]
    for step in steps:
        weights.append(weights[-1] + step.grams)
        torques.append(torques[-1] + Decimal(side_sign) * step.grams * step.distance_cm)
    return weights, torques


def plan_rounds(
    start_weight: Decimal,
    start_torque: Decimal,
    bounds: Bounds,
    left: Sequence[Step],
    right: Sequence[Step],
) -> PlanResult:
    n_left = len(left)
    n_right = len(right)

    left_w, left_t = _prefixes(left, -1)
    right_w, right_t = _prefixes(right, +1)

    left_w_range = _RangeExtrema(left_w)
    left_t_range = _RangeExtrema(left_t)
    right_w_range = _RangeExtrema(right_w)
    right_t_range = _RangeExtrema(right_t)

    def state_ok(i: int, j: int) -> bool:
        weight = start_weight + left_w[i] + right_w[j]
        torque = start_torque + left_t[i] + right_t[j]
        return (
            bounds.weight_min <= weight <= bounds.weight_max
            and bounds.torque_min <= torque <= bounds.torque_max
        )

    def round_ok(i: int, j: int, i2: int, j2: int) -> bool:
        """从 (i,j) 走到 (i2,j2) 的一轮, 其矩形内所有组合状态是否都合法。"""
        weight_low = start_weight + left_w_range.min(i, i2) + right_w_range.min(j, j2)
        weight_high = start_weight + left_w_range.max(i, i2) + right_w_range.max(j, j2)
        if weight_low < bounds.weight_min or weight_high > bounds.weight_max:
            return False
        torque_low = start_torque + left_t_range.min(i, i2) + right_t_range.min(j, j2)
        torque_high = start_torque + left_t_range.max(i, i2) + right_t_range.max(j, j2)
        if torque_low < bounds.torque_min or torque_high > bounds.torque_max:
            return False
        return True

    if not state_ok(0, 0):
        return PlanResult(
            False,
            code="start_out_of_bounds",
            message="起始总重或力矩已经超出允许范围，无法开工。",
        )

    if n_left == 0 and n_right == 0:
        return PlanResult(True, ())

    # dp[i][j] = 完成 i 个左侧动作与 j 个右侧动作所需的最少轮数
    dp = [[INF] * (n_right + 1) for _ in range(n_left + 1)]
    parent: dict[tuple[int, int], tuple[int, int]] = {}
    dp[0][0] = 0

    for i in range(n_left + 1):
        for j in range(n_right + 1):
            if dp[i][j] == INF:
                continue
            for i2 in range(i, n_left + 1):
                for j2 in range(j, n_right + 1):
                    if i2 == i and j2 == j:
                        continue
                    if not round_ok(i, j, i2, j2):
                        continue
                    candidate = dp[i][j] + 1
                    if candidate < dp[i2][j2]:
                        dp[i2][j2] = candidate
                        parent[(i2, j2)] = (i, j)

    if dp[n_left][n_right] == INF:
        return PlanResult(
            False,
            code="no_feasible_plan",
            message="在保持各侧顺序且任意穿插都满足范围的前提下，无法完成全部动作。",
        )

    rounds_reversed: list[RoundPlan] = []
    cursor = (n_left, n_right)
    round_no = dp[n_left][n_right]
    while cursor != (0, 0):
        prev = parent[cursor]
        rounds_reversed.append(
            RoundPlan(
                round_no=round_no,
                left_start=prev[0],
                left_count=cursor[0] - prev[0],
                right_start=prev[1],
                right_count=cursor[1] - prev[1],
            )
        )
        cursor = prev
        round_no -= 1
    rounds_reversed.reverse()

    return PlanResult(True, tuple(rounds_reversed))
