"""料柜配包求解器。

料柜里是若干"整克规格"的砝码，每种规格有有限枚数。发料时对每次加码
（正克数）单独配一包，要求：

- 一包内各规格克重 × 枚数之和恰好等于目标克数；
- 不能超过料柜当前每种规格的可用枚数；
- 在所有可行配法中取**总枚数最少**的；枚数相同时，优先用更大克重的规格，
  保证结果确定。

实现是带回溯与记忆化的 DFS：状态为 (当前规格下标, 剩余克数)，按规格从大到小
枚举取用枚数，用"枚数下界"剪枝。整轮有多个包时，调用方逐包求解并扣除暂定
用量，任何一包配不齐则整轮不扣料。
"""

from __future__ import annotations

from dataclasses import dataclass

INF = 10**9


@dataclass(frozen=True)
class PackLine:
    """一包中的一种规格及其枚数。"""

    grams: int
    count: int


@dataclass(frozen=True)
class PackResult:
    feasible: bool
    lines: tuple[PackLine, ...] = ()
    reason: str | None = None


def _format_stock(stock: dict[int, int]) -> str:
    return "、".join(f"{grams}g×{count}" for grams, count in sorted(stock.items()))


def shortage_reason(target: int, stock: dict[int, int]) -> str:
    """配不齐时给出可读原因。stock 应只包含当前有库存的规格。"""

    total = sum(grams * count for grams, count in stock.items())
    if not stock:
        return f"加码 {target}g 无法配包：料柜已无库存"
    if target > total:
        return (
            f"加码 {target}g 无法配包：料柜全部库存仅 {total}g"
            f"（{_format_stock(stock)}），不足 {target - total}g"
        )
    return (
        f"加码 {target}g 无法用现有规格恰好凑出"
        f"（现有库存：{_format_stock(stock)}）"
    )


def solve_pack(target: int, stock: dict[int, int]) -> PackResult:
    """为单个目标克数求一枚数最少的配包。

    stock 为 {规格克重: 可用枚数}，只读取、不修改。配不齐时返回
    ``feasible=False`` 并带原因。
    """

    if target <= 0:
        return PackResult(False, reason=f"目标克数必须为正整数，收到 {target}")

    # 规格从大到小，枚数为 0 的规格不参与，但保留用于缺料诊断。
    denominations = sorted(
        (grams for grams, count in stock.items() if count > 0), reverse=True
    )
    if not denominations:
        return PackResult(False, reason=shortage_reason(target, stock))

    n = len(denominations)
    memo: dict[tuple[int, int], tuple[int, ...] | None] = {}

    def dfs(index: int, remaining: int) -> tuple[int, ...] | None:
        """返回从 denominations[index:] 凑出 remaining 的各规格枚数元组。

        枚数最少优先；同枚数时大规格在前（枚举从大到小，首个最优即确定）。
        """

        if remaining == 0:
            return (0,) * (n - index)
        if index == n:
            return None
        key = (index, remaining)
        if key in memo:
            return memo[key]

        grams = denominations[index]
        max_by_stock = stock[grams]
        max_by_value = remaining // grams
        upper = min(max_by_stock, max_by_value)

        best: tuple[int, ...] | None = None
        # 从多用大规格开始枚举：同样总枚数时，大规格多的方案先出现。
        for take in range(upper, -1, -1):
            rest = dfs(index + 1, remaining - take * grams)
            if rest is None:
                continue
            candidate = (take,) + rest
            if best is None or sum(candidate) < sum(best):
                best = candidate
        memo[key] = best
        return best

    counts = dfs(0, target)
    if counts is None:
        return PackResult(False, reason=shortage_reason(target, stock))

    lines = tuple(
        PackLine(grams=denominations[i], count=count)
        for i, count in enumerate(counts)
        if count > 0
    )
    return PackResult(True, lines=lines)


def plan_round_packs(
    targets: list[int], stock: dict[int, int]
) -> tuple[list[tuple[PackLine, ...]] | None, list[dict[str, str]]]:
    """为一整轮的多个加码目标逐包配包。

    按目标从大到小处理（大包对库存约束最紧，先定大包更容易尽早发现缺料），
    每配好一包就从暂定库存里扣除。全部配齐才返回方案；任一包配不齐则返回
    ``(None, 失败明细)``，调用方必须整轮回滚、不扣任何库存。
    """

    available = dict(stock)
    failures: list[dict[str, str]] = []
    # 记录原始顺序，返回时按调用方给定的 targets 顺序排列。
    order = sorted(range(len(targets)), key=lambda i: targets[i], reverse=True)
    positioned: list[tuple[PackLine, ...] | None] = [None] * len(targets)

    for idx in order:
        target = targets[idx]
        result = solve_pack(target, available)
        if not result.feasible:
            failures.append({"target_grams": str(target), "reason": result.reason or "配包失败"})
            continue
        positioned[idx] = result.lines
        for line in result.lines:
            available[line.grams] -= line.count

    if failures:
        return None, failures
    plans = [pack for pack in positioned if pack is not None]
    return plans, []
