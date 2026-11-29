"""配包求解器测试。"""

from __future__ import annotations

from app.pack import PackLine, plan_round_packs, solve_pack


def test_exact_single_denomination():
    result = solve_pack(100, {100: 3, 50: 4})
    assert result.feasible
    assert result.lines == (PackLine(100, 1),)


def test_minimum_pieces_prefers_large():
    # 150 可以 100+50（2 枚）或 50*3（3 枚），应取 2 枚。
    result = solve_pack(150, {100: 2, 50: 5})
    assert result.feasible
    assert result.lines == (PackLine(100, 1), PackLine(50, 1))
    assert sum(line.count for line in result.lines) == 2


def test_respects_stock_limit():
    # 只有 1 枚 100，150 必须 100 + 50，不能用两枚 100。
    result = solve_pack(150, {100: 1, 50: 5})
    assert result.feasible
    assert result.lines == (PackLine(100, 1), PackLine(50, 1))


def test_combination_requires_smaller_coins():
    # 经典硬币问题：贪心会给 30+? 但只有 30/12/6，凑 36 → 30+6 或 12*3，
    # 都是 2 枚/3 枚；30+6 = 2 枚最优。
    result = solve_pack(36, {30: 1, 12: 3, 6: 1})
    assert result.feasible
    assert sum(line.count for line in result.lines) == 2
    total = sum(line.grams * line.count for line in result.lines)
    assert total == 36


def test_greedy_where_greedy_fails_backtracks():
    # 目标 40，规格 30、20、10，库存各若干；贪心先取 30，剩 10 需 1 枚 → 2 枚；
    # 而 20*2 也是 2 枚。再构造一个贪心必错场景：
    # 目标 30，规格 25(1枚)、10(3枚)、5(1枚)。贪心 25 + 5 = 2 枚可行；
    # 目标 40：25+10+5=3 枚，或 10*4 但只有 3 枚 → 取 25+10+5。
    result = solve_pack(40, {25: 1, 10: 3, 5: 1})
    assert result.feasible
    assert sum(line.grams * line.count for line in result.lines) == 40
    assert sum(line.count for line in result.lines) == 3


def test_infeasible_no_combination():
    # 规格都是偶数，目标为奇数，无法恰好凑出。
    result = solve_pack(13, {10: 2, 4: 3})
    assert not result.feasible
    assert "无法" in (result.reason or "")


def test_infeasible_total_too_small():
    result = solve_pack(100, {10: 5})
    assert not result.feasible
    assert "仅 50g" in (result.reason or "")


def test_empty_stock():
    result = solve_pack(50, {})
    assert not result.feasible
    assert "无库存" in (result.reason or "")


def test_does_not_mutate_stock():
    stock = {100: 2, 50: 3}
    solve_pack(150, stock)
    assert stock == {100: 2, 50: 3}


def test_plan_round_packs_all_or_nothing():
    # 两包：200 与 50。库存 100x2 + 50x2。
    # 200 需 100x2，剩 50x2 可凑 50 → 成功。
    plans, failures = plan_round_packs([200, 50], {100: 2, 50: 2})
    assert failures == [] and plans is not None
    assert len(plans) == 2
    # 返回顺序与 targets 一致。
    first, second = plans
    assert sum(line.grams * line.count for line in first) == 200
    assert sum(line.grams * line.count for line in second) == 50


def test_plan_round_packs_shortage_rolls_back_all():
    # 三包目标 100、100、50，但库存只有 100x1 + 50x1：整轮失败。
    plans, failures = plan_round_packs([100, 100, 50], {100: 1, 50: 1})
    assert plans is None
    assert failures, "应给出缺料明细"
    assert any("100g" in f["reason"] or "100" in f["target_grams"] for f in failures)


def test_plan_round_packs_shared_inventory_no_overcommit():
    # 两包都要 100，但只有 1 枚 100 和两枚 50：
    # 第一包 100（用 100 那枚），第二包只能 50x2，仍恰好 100，应成功且不超用。
    plans, failures = plan_round_packs([100, 100], {100: 1, 50: 2})
    assert failures == [] and plans is not None
    used: dict[int, int] = {}
    for lines in plans:
        for line in lines:
            used[line.grams] = used.get(line.grams, 0) + line.count
    assert used == {100: 1, 50: 2}


def test_large_target_within_cabinet_limits():
    # 上限场景：4 种规格各 12 枚，最大单包 12 枚同规格。
    stock = {50: 12, 20: 12, 10: 12, 5: 12}
    result = solve_pack(600, stock)  # 50*12
    assert result.feasible
    assert result.lines == (PackLine(50, 12),)
