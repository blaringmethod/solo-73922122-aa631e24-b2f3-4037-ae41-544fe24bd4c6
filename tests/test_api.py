"""接口与持久化测试。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as test_client:
        yield test_client


def _payload(**overrides):
    base = {
        "start_weight_g": 1000,
        "start_torque_gcm": 0,
        "weight_min_g": 0,
        "weight_max_g": 5000,
        "torque_min_gcm": -100000,
        "torque_max_gcm": 100000,
        "left": [{"grams": 100, "distance_cm": 10}, {"grams": 50, "distance_cm": 8}],
        "right": [{"grams": 100, "distance_cm": 10}, {"grams": 50, "distance_cm": 8}],
    }
    base.update(overrides)
    return base


def test_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_create_and_current_round(client):
    response = client.post("/work-orders", json=_payload())
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["status"] == "in_progress"
    assert data["total_rounds"] == 1
    current = data["current_round"]
    assert current["round_no"] == 1
    assert current["left"]["required"] is True and current["right"]["required"] is True
    assert [s["step_no"] for s in current["left"]["steps"]] == [1, 2]
    assert [s["step_no"] for s in current["right"]["steps"]] == [1, 2]
    # 力矩左负右正
    assert current["left"]["steps"][0]["torque_gcm"] == "-1000"
    assert current["right"]["steps"][0]["torque_gcm"] == "1000"
    # 字符串小数保持精度
    assert data["start_weight_g"] == "1000"


def test_infeasible_creates_nothing(client):
    payload = _payload(
        start_weight_g=0,
        weight_min_g=0,
        weight_max_g=10,
        left=[{"grams": 1000, "distance_cm": 1}],
        right=[],
    )
    response = client.post("/work-orders", json=payload)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "no_feasible_plan"
    listing = client.get("/work-orders").json()
    assert listing["total"] == 0


def test_start_out_of_bounds(client):
    response = client.post("/work-orders", json=_payload(start_weight_g=99999))
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "start_out_of_bounds"
    assert client.get("/work-orders").json()["total"] == 0


def test_validation_limits(client):
    too_many = [{"grams": 1, "distance_cm": 1}] * 21
    response = client.post("/work-orders", json=_payload(left=too_many, right=[]))
    assert response.status_code == 422

    bad_distance = _payload(left=[{"grams": 1, "distance_cm": -1}], right=[])
    assert client.post("/work-orders", json=bad_distance).status_code == 422

    inverted = _payload(weight_min_g=10, weight_max_g=5)
    assert client.post("/work-orders", json=inverted).status_code == 422


def _make_two_round_order(client):
    """构造明确需要两轮的工单: 第 1 轮只能做左侧, 第 2 轮才能做右侧。

    左侧力矩 -100 落在 [-100, 0], 右侧力矩 +100 越上限; 右侧要等左侧做完后
    总力矩回到 0 才合法。
    """
    payload = _payload(
        start_weight_g=0,
        start_torque_gcm=0,
        weight_min_g=0,
        weight_max_g=100,
        torque_min_gcm=-100,
        torque_max_gcm=0,
        left=[{"grams": 10, "distance_cm": 10}],
        right=[{"grams": 10, "distance_cm": 10}],
    )
    response = client.post("/work-orders", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def test_two_round_and_report_flow(client):
    order = _make_two_round_order(client)
    oid = order["id"]
    assert order["total_rounds"] == 2
    first = order["current_round"]
    assert first["round_no"] == 1
    assert first["left"]["required"] is True
    assert first["right"]["required"] is False

    # 只有左侧需要报; 右报被拒
    rejected = client.post(
        f"/work-orders/{oid}/reports", json={"round_no": 1, "side": "right"}
    ).json()
    assert rejected["accepted"] is False
    assert rejected["advanced"] is False
    assert rejected["work_order"]["current_round"]["round_no"] == 1

    # 左报完 → 推进
    done = client.post(
        f"/work-orders/{oid}/reports", json={"round_no": 1, "side": "left"}
    ).json()
    assert done["accepted"] is True
    assert done["advanced"] is True
    second = done["work_order"]["current_round"]
    assert second["round_no"] == 2
    assert second["right"]["required"] is True

    # 重报第 1 轮: 不推进
    again = client.post(
        f"/work-orders/{oid}/reports", json={"round_no": 1, "side": "left"}
    ).json()
    assert again["accepted"] is False
    assert again["advanced"] is False
    assert again["work_order"]["current_round"]["round_no"] == 2

    # 提前报第 3 轮: 不动
    ahead = client.post(
        f"/work-orders/{oid}/reports", json={"round_no": 3, "side": "right"}
    ).json()
    assert ahead["accepted"] is False
    assert ahead["work_order"]["current_round"]["round_no"] == 2

    # 第 2 轮右侧报完: 完工
    duplicate = client.post(
        f"/work-orders/{oid}/reports", json={"round_no": 2, "side": "right"}
    ).json()
    assert duplicate["accepted"] is True and duplicate["advanced"] is True
    assert duplicate["work_order"]["status"] == "completed"
    assert duplicate["work_order"]["current_round"] is None

    # 完工后再报: 不推进
    after = client.post(
        f"/work-orders/{oid}/reports", json={"round_no": 2, "side": "right"}
    ).json()
    assert after["accepted"] is False and after["advanced"] is False


def test_same_round_both_sides_need_reports(client):
    payload = _payload(
        start_weight_g=0,
        start_torque_gcm=0,
        weight_min_g=-1000,
        weight_max_g=1000,
        torque_min_gcm=-1000,
        torque_max_gcm=1000,
        left=[{"grams": 10, "distance_cm": 1}],
        right=[{"grams": 10, "distance_cm": 1}],
    )
    order = client.post("/work-orders", json=payload).json()
    oid = order["id"]
    assert order["total_rounds"] == 1

    first = client.post(
        f"/work-orders/{oid}/reports", json={"round_no": 1, "side": "left"}
    ).json()
    assert first["accepted"] is True and first["advanced"] is False
    assert first["work_order"]["current_round"]["left"]["reported"] is True
    assert first["work_order"]["current_round"]["right"]["reported"] is False
    assert first["work_order"]["current_round"]["round_no"] == 1

    # 左重报: 不推进
    repeat = client.post(
        f"/work-orders/{oid}/reports", json={"round_no": 1, "side": "left"}
    ).json()
    assert repeat["advanced"] is False and repeat["work_order"]["current_round"]["round_no"] == 1

    second = client.post(
        f"/work-orders/{oid}/reports", json={"round_no": 1, "side": "right"}
    ).json()
    assert second["advanced"] is True
    assert second["work_order"]["status"] == "completed"


def test_persistence_across_restart(tmp_path):
    db = tmp_path / "persist.db"
    with TestClient(create_app(str(db))) as c1:
        order = _make_two_round_order(c1)
        oid = order["id"]
        c1.post(f"/work-orders/{oid}/reports", json={"round_no": 1, "side": "left"})
        assert c1.get(f"/work-orders/{oid}").json()["current_round"]["round_no"] == 2

    with TestClient(create_app(str(db))) as c2:
        reloaded = c2.get(f"/work-orders/{oid}").json()
        assert reloaded["current_round"]["round_no"] == 2
        assert reloaded["current_round"]["right"]["required"] is True
        done = c2.post(
            f"/work-orders/{oid}/reports", json={"round_no": 2, "side": "right"}
        ).json()
        assert done["advanced"] is True
        assert done["work_order"]["status"] == "completed"


def test_unknown_order_404(client):
    assert client.get("/work-orders/nope").status_code == 404
    assert (
        client.post("/work-orders/nope/reports", json={"round_no": 1, "side": "left"}).status_code
        == 404
    )


def test_list_pagination(client):
    for _ in range(3):
        client.post("/work-orders", json=_payload())
    page = client.get("/work-orders", params={"limit": 2}).json()
    assert page["total"] == 3 and len(page["items"]) == 2
    page2 = client.get("/work-orders", params={"limit": 2, "offset": 2}).json()
    assert len(page2["items"]) == 1


def test_zero_step_order_completes_immediately(client):
    payload = _payload(left=[], right=[])
    response = client.post("/work-orders", json=payload)
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["status"] == "completed"
    assert data["total_rounds"] == 0
    assert data["current_round"] is None
