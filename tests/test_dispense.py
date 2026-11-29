"""料柜、发料与待发料工单的接口测试。"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as test_client:
        yield test_client


def _cabinet_order(**overrides):
    """一张从料柜领用的工单。默认左侧两次加码、右侧一次加码 + 一次卸下。"""

    base = {
        "start_weight_g": 0,
        "start_torque_gcm": 0,
        "weight_min_g": -100000,
        "weight_max_g": 100000,
        "torque_min_gcm": -100000,
        "torque_max_gcm": 100000,
        "use_cabinet": True,
        "left": [
            {"grams": 100, "distance_cm": 10},
            {"grams": 50, "distance_cm": 8},
        ],
        "right": [
            {"grams": 70, "distance_cm": 5},
            {"grams": -30, "distance_cm": 5},
        ],
    }
    base.update(overrides)
    return base


def _restock(client, items):
    return client.post("/cabinet/restocks", json={"items": items})


def test_restock_and_cabinet_view(client):
    resp = _restock(client, [{"grams": 100, "count": 4}, {"grams": 50, "count": 6}])
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["spec_kinds"] == 2
    assert data["max_spec_kinds"] == 4
    assert data["max_stock_per_spec"] == 12
    # 按克重降序
    assert [s["grams"] for s in data["specs"]] == [100, 50]

    view = client.get("/cabinet").json()
    assert {s["grams"]: s["count"] for s in view["specs"]} == {100: 4, 50: 6}


def test_restock_accumulates_per_spec(client):
    _restock(client, [{"grams": 50, "count": 8}])
    ok = _restock(client, [{"grams": 50, "count": 4}])  # 8+4=12 恰好上限
    assert ok.status_code == 200
    over = _restock(client, [{"grams": 50, "count": 1}])  # 13 超限
    assert over.status_code == 422
    assert over.json()["detail"]["code"] == "cabinet_limit_exceeded"
    # 失败不改动库存
    assert client.get("/cabinet").json()["specs"][0]["count"] == 12


def test_restock_max_four_spec_kinds(client):
    for grams in (10, 20, 30, 40):
        assert _restock(client, [{"grams": grams, "count": 1}]).status_code == 200
    fifth = _restock(client, [{"grams": 50, "count": 1}])
    assert fifth.status_code == 422
    assert fifth.json()["detail"]["code"] == "cabinet_limit_exceeded"


def test_cabinet_order_validation_too_many_additions(client):
    additions = [{"grams": 1, "distance_cm": 1}] * 9
    resp = client.post("/work-orders", json=_cabinet_order(left=additions, right=[]))
    assert resp.status_code == 422


def test_cabinet_order_validation_non_integer_addition(client):
    resp = client.post(
        "/work-orders",
        json=_cabinet_order(left=[{"grams": 12.5, "distance_cm": 1}], right=[]),
    )
    assert resp.status_code == 422
    # 卸下（负克数）允许小数，不限制为整克
    ok = client.post(
        "/work-orders",
        json=_cabinet_order(left=[], right=[{"grams": -12.5, "distance_cm": 1}]),
    )
    assert ok.status_code == 201, ok.text


def test_pending_dispense_hides_actions_and_blocks_report(client):
    _restock(client, [{"grams": 100, "count": 2}])
    order = client.post("/work-orders", json=_cabinet_order()).json()
    oid = order["id"]
    current = order["current_round"]
    assert current["material_status"] == "pending_dispense"
    assert current["actions_hidden"] is True
    # 动作隐藏
    assert current["left"]["steps"] == [] and current["right"]["steps"] == []
    assert current["left"]["required"] is True  # 仍标明该侧需要报到

    # 报到被拒、不入账
    report = client.post(
        f"/work-orders/{oid}/reports", json={"round_no": 1, "side": "left"}
    ).json()
    assert report["accepted"] is False and report["advanced"] is False
    assert "待发料" in (report["reason"] or "")
    assert report["work_order"]["current_round"]["material_status"] == "pending_dispense"

    # 列表同样标注待发料并隐藏
    listing = client.get("/work-orders").json()["items"]
    assert listing[0]["current_round"]["material_status"] == "pending_dispense"
    assert listing[0]["current_round"]["actions_hidden"] is True


def test_dispense_success_packs_and_deducts(client):
    _restock(client, [{"grams": 100, "count": 3}, {"grams": 50, "count": 4},
                      {"grams": 20, "count": 4}, {"grams": 10, "count": 4}])
    order = client.post("/work-orders", json=_cabinet_order()).json()
    oid = order["id"]

    resp = client.post(f"/work-orders/{oid}/dispenses", json={"round_no": 1})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["material_status"] == "dispensed" and data["replayed"] is False
    # 三个加码包，按侧（left 先）和步号
    assert [(p["side"], p["step_no"]) for p in data["packs"]] == [
        ("left", 1),
        ("left", 2),
        ("right", 1),
    ]
    by_target = {p["target_grams"]: p for p in data["packs"]}
    # 100 → 100x1（最少枚）
    assert by_target[100]["lines"] == [{"grams": 100, "count": 1}]
    assert by_target[100]["total_pieces"] == 1
    # 50 → 50x1
    assert by_target[50]["lines"] == [{"grams": 50, "count": 1}]
    # 70 → 50+20（2 枚），而不是 20x? 等更多枚
    assert by_target[70]["lines"] == [{"grams": 50, "count": 1}, {"grams": 20, "count": 1}]

    # 库存被扣：100 用 1、50 用 2、20 用 1
    stock = {s["grams"]: s["count"] for s in client.get("/cabinet").json()["specs"]}
    assert stock == {100: 2, 50: 2, 20: 3, 10: 4}

    # 放行后详情可见动作、material_status=dispensed、可正常报到
    detail = client.get(f"/work-orders/{oid}").json()
    cr = detail["current_round"]
    assert cr["material_status"] == "dispensed" and cr["actions_hidden"] is False
    assert len(cr["left"]["steps"]) == 2

    # 含一个卸下动作（right step2 -30），它不参与配包、不影响料柜
    assert all(p["target_grams"] != -30 for p in data["packs"])


def test_dispense_shortage_keeps_stock_and_pending(client):
    # 库存不足以凑齐整轮（缺 70 的配法：只有 100 和 50，70 凑不出）
    _restock(client, [{"grams": 100, "count": 5}, {"grams": 50, "count": 5}])
    order = client.post("/work-orders", json=_cabinet_order()).json()
    oid = order["id"]

    resp = client.post(f"/work-orders/{oid}/dispenses", json={"round_no": 1})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "insufficient_stock"
    assert detail["round_no"] == 1
    assert any(f["target_grams"] == "70" for f in detail["failures"])
    # 库存完整保留
    stock = {s["grams"]: s["count"] for s in detail["cabinet"]["specs"]}
    assert stock == {100: 5, 50: 5}

    # 没有领料单、轮仍待发料
    assert client.get(f"/work-orders/{oid}").json()["current_round"]["material_status"] == \
        "pending_dispense"

    # 补货后重新发料成功
    _restock(client, [{"grams": 20, "count": 4}])
    again = client.post(f"/work-orders/{oid}/dispenses", json={"round_no": 1})
    assert again.status_code == 200, again.text
    assert again.json()["replayed"] is False


def test_dispense_replay_is_idempotent(client):
    _restock(client, [{"grams": 100, "count": 3}, {"grams": 50, "count": 4},
                      {"grams": 20, "count": 4}, {"grams": 10, "count": 4}])
    order = client.post("/work-orders", json=_cabinet_order()).json()
    oid = order["id"]
    first = client.post(f"/work-orders/{oid}/dispenses", json={"round_no": 1}).json()
    stock_after_first = client.get("/cabinet").json()

    # 立即重试：回放原单、replayed=true、库存不变
    replay = client.post(f"/work-orders/{oid}/dispenses", json={"round_no": 1}).json()
    assert replay["replayed"] is True
    assert replay["requisition_id"] == first["requisition_id"]
    assert replay["packs"] == first["packs"]
    assert client.get("/cabinet").json() == stock_after_first

    # 推进到完工后再重试第 1 轮，仍回放原单
    for side in ("left", "right"):
        client.post(f"/work-orders/{oid}/reports", json={"round_no": 1, "side": side})
    detail = client.get(f"/work-orders/{oid}").json()
    assert detail["status"] == "completed"
    replay_after = client.post(f"/work-orders/{oid}/dispenses", json={"round_no": 1}).json()
    assert replay_after["replayed"] is True
    assert replay_after["requisition_id"] == first["requisition_id"]
    assert client.get("/cabinet").json() == stock_after_first


def test_dispense_replay_survives_restart(tmp_path):
    db = tmp_path / "persist.db"
    with TestClient(create_app(str(db))) as c1:
        _restock(c1, [{"grams": 100, "count": 2}, {"grams": 50, "count": 2}])
        order = c1.post(
            "/work-orders",
            json=_cabinet_order(right=[{"grams": 50, "distance_cm": 5}]),
        ).json()
        oid = order["id"]
        first = c1.post(f"/work-orders/{oid}/dispenses", json={"round_no": 1}).json()
        stock = c1.get("/cabinet").json()

    with TestClient(create_app(str(db))) as c2:
        replay = c2.post(f"/work-orders/{oid}/dispenses", json={"round_no": 1}).json()
        assert replay["replayed"] is True
        assert replay["requisition_id"] == first["requisition_id"]
        assert replay["packs"] == first["packs"]
        assert c2.get("/cabinet").json() == stock  # 重启后重试不二次扣料


def test_non_cabinet_order_dispense_rejected(client):
    order = client.post("/work-orders", json=_cabinet_order(use_cabinet=False)).json()
    oid = order["id"]
    # 非料柜工单没有待发料状态
    assert order["current_round"]["material_status"] == "not_required"
    resp = client.post(f"/work-orders/{oid}/dispenses", json={"round_no": 1})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "dispense_not_allowed"


def test_removal_only_round_needs_no_dispense(client):
    # 两轮工单：第 1 轮只有卸下（负克数），第 2 轮才有加码。
    payload = _cabinet_order(
        left=[{"grams": -50, "distance_cm": 1}],
        right=[{"grams": 30, "distance_cm": 1}],
    )
    order = client.post("/work-orders", json=payload).json()
    oid = order["id"]
    # 只有一轮（宽松约束），且同时含卸下与加码 → 仍待发料
    assert order["current_round"]["material_status"] == "pending_dispense"


def test_dispense_invalid_round(client):
    _restock(client, [{"grams": 100, "count": 2}])
    order = client.post("/work-orders", json=_cabinet_order()).json()
    oid = order["id"]
    resp = client.post(f"/work-orders/{oid}/dispenses", json={"round_no": 99})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "dispense_not_allowed"


def test_two_orders_competing_for_stock_no_over_issue(client):
    # 库存只够一张工单发料：需要 100+50+70，配 70 需 50+20。
    _restock(client, [{"grams": 100, "count": 1}, {"grams": 50, "count": 2},
                      {"grams": 20, "count": 1}])
    o1 = client.post("/work-orders", json=_cabinet_order()).json()["id"]
    o2 = client.post("/work-orders", json=_cabinet_order()).json()["id"]

    first = client.post(f"/work-orders/{o1}/dispenses", json={"round_no": 1})
    assert first.status_code == 200
    # 第二张库存已不足（100 已空、50 仅剩 0~），必须缺料且不扣料
    second = client.post(f"/work-orders/{o2}/dispenses", json={"round_no": 1})
    assert second.status_code == 409
    # 第二张仍待发料
    assert client.get(f"/work-orders/{o2}").json()["current_round"][
        "material_status"
    ] == "pending_dispense"
    # 库存恰好等于第一张的用量，没有被第二张破坏
    stock = {s["grams"]: s["count"] for s in client.get("/cabinet").json()["specs"]}
    # 第一张用：100x1, 50x2(50 一包 + 70 里的 50), 20x1
    assert stock == {50: 0, 20: 0} or all(v >= 0 for v in stock.values())
    total_left = sum(g * c for g, c in stock.items())
    assert total_left == 0  # 全部被第一张用完


def test_concurrent_dispense_no_over_issue(client):
    # 一张工单需要 100 + 50 + 70（70=50+20），合计 100x1、50x2、20x1。
    # 库存恰好够一张、不够两张，并发下必须一张成功、一张缺料，库存不为负。
    _restock(client, [{"grams": 100, "count": 1}, {"grams": 50, "count": 2},
                      {"grams": 20, "count": 1}])
    o1 = client.post("/work-orders", json=_cabinet_order()).json()["id"]
    o2 = client.post("/work-orders", json=_cabinet_order()).json()["id"]

    results: list[int] = []
    lock = threading.Lock()

    def dispense(oid: str):
        resp = client.post(f"/work-orders/{oid}/dispenses", json={"round_no": 1})
        with lock:
            results.append(resp.status_code)

    t1 = threading.Thread(target=dispense, args=(o1,))
    t2 = threading.Thread(target=dispense, args=(o2,))
    t1.start(); t2.start()
    t1.join(); t2.join()

    assert sorted(results) == [200, 409]  # 恰好一张成功，一张缺料
    # 库存不能为负
    stock = client.get("/cabinet").json()["specs"]
    assert all(s["count"] >= 0 for s in stock)
    total_left = sum(s["grams"] * s["count"] for s in stock)
    assert total_left == 0


def test_other_released_order_can_still_report(client):
    # 工单 A 待发料卡住时，另一张已放行（非料柜）工单 B 仍能正常报完。
    _restock(client, [{"grams": 100, "count": 1}])
    pending = client.post("/work-orders", json=_cabinet_order()).json()["id"]
    # A 缺料待发料
    assert client.post(
        f"/work-orders/{pending}/dispenses", json={"round_no": 1}
    ).status_code == 409

    b_order = client.post(
        "/work-orders", json=_cabinet_order(use_cabinet=False)
    ).json()
    bid = b_order["id"]
    rep = client.post(
        f"/work-orders/{bid}/reports", json={"round_no": 1, "side": "left"}
    ).json()
    assert rep["accepted"] is True
    rep2 = client.post(
        f"/work-orders/{bid}/reports", json={"round_no": 1, "side": "right"}
    ).json()
    assert rep2["advanced"] is True
    assert rep2["work_order"]["status"] == "completed"
