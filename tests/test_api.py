"""API 全链路测试：出单、确认扣料、出单后扣料整单退回、无解、重复确认。"""
import os
import tempfile

import pytest

# 在导入应用前指定独立测试库
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["WALLPAPER_DB_PATH"] = _tmp.name

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    db.reset_db()
    with TestClient(app) as c:
        yield c


def _order_payload(**over):
    payload = {
        "pattern_repeat": 50,
        "offset_cm": 15,
        "first_top": 10,
        "net_lengths": [100, 100, 100],
    }
    payload.update(over)
    return payload


def test_rolls_seeded_and_max_three(client):
    rolls = client.get("/rolls").json()
    assert len(rolls) == 3
    assert {r["version"] for r in rolls} == {0}
    # 第 4 卷被拒
    resp = client.post("/rolls", json={"remaining": 100, "break_position": 0})
    assert resp.status_code == 409


def test_create_order_shape_and_top_positions(client):
    resp = client.post("/orders", json=_order_payload())
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "created"
    # 花位 10,25,40
    assert body["panel_top_positions"] == [10, 25, 40]
    # 每幅都在裁单里，且每步耗料 = 料头 + 净长
    panels = [
        cut
        for rp in body["roll_plans"]
        for cut in rp["cut_sequence"]
    ]
    assert sorted(c["panel_index"] for c in panels) == [1, 2, 3]
    for cut in panels:
        assert cut["consumed_cm"] == cut["head_trim_cm"] + cut["net_length_cm"]
    assert body["total_consumed_cm"] == body["total_net_cm"] + body["total_head_trim_cm"]


def test_confirm_order_deducts_and_updates_break_position(client):
    before = {r["id"]: r for r in client.get("/rolls").json()}
    order = client.post("/orders", json=_order_payload()).json()
    oid = order["order_id"]

    resp = client.post(f"/orders/{oid}/confirm")
    assert resp.status_code == 200
    assert resp.json()["status"] == "confirmed"

    after = {r["id"]: r for r in client.get("/rolls").json()}
    for rp in order["roll_plans"]:
        rid = rp["roll_id"]
        assert after[rid]["remaining"] == before[rid]["remaining"] - rp["total_consumed_cm"]
        assert after[rid]["break_position"] == rp["break_position_after"]
        assert after[rid]["version"] == before[rid]["version"] + 1

    # 单据可查
    got = client.get(f"/orders/{oid}").json()
    assert got["status"] == "confirmed"


def test_confirm_twice_rejected(client):
    oid = client.post("/orders", json=_order_payload()).json()["order_id"]
    assert client.post(f"/orders/{oid}/confirm").status_code == 200
    resp = client.post(f"/orders/{oid}/confirm")
    assert resp.status_code == 409
    assert "不能重复确认" in resp.json()["detail"]


def test_order_returned_when_roll_adjusted_after_issue_even_if_position_wraps(client):
    # 出单
    order = client.post("/orders", json=_order_payload()).json()
    oid = order["order_id"]
    used_rid = order["roll_plans"][0]["roll_id"]
    roll_before = next(r for r in client.get("/rolls").json() if r["id"] == used_rid)

    # 出单后外部扣料 50cm，新断口花位刻意绕回与原值相同
    resp = client.post(
        f"/rolls/{used_rid}/adjust",
        json={"deduct_cm": 50, "new_break_position": roll_before["break_position"]},
    )
    assert resp.status_code == 200
    assert resp.json()["break_position"] == roll_before["break_position"]  # 花位绕回原处
    assert resp.json()["version"] == roll_before["version"] + 1

    remaining_after_adjust = next(
        r for r in client.get("/rolls").json() if r["id"] == used_rid
    )["remaining"]

    # 确认 -> 409 整单退回
    resp = client.post(f"/orders/{oid}/confirm")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "ORDER_RETURNED"
    assert detail["changed_rolls"][0]["roll_id"] == used_rid

    # 单据状态 returned，且库存没有因确认再变动
    got = client.get(f"/orders/{oid}").json()
    assert got["status"] == "returned"
    roll_now = next(r for r in client.get("/rolls").json() if r["id"] == used_rid)
    assert roll_now["remaining"] == remaining_after_adjust


def test_no_feasible_plan_returns_422(client):
    before = len(client.get("/orders").json())
    # 每幅 1000cm，远超余卷 -> 无解
    resp = client.post("/orders", json=_order_payload(net_lengths=[1000, 1000]))
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "NO_FEASIBLE_PLAN"
    # 无解不留单
    assert len(client.get("/orders").json()) == before


def test_validation_errors(client):
    # first_top >= 花距
    resp = client.post("/orders", json=_order_payload(first_top=50))
    assert resp.status_code == 422
    # 超过 7 幅
    resp = client.post("/orders", json=_order_payload(net_lengths=[100] * 8))
    assert resp.status_code == 422
    # 净长非正
    resp = client.post("/orders", json=_order_payload(net_lengths=[100, 0]))
    assert resp.status_code == 422
    # 花距非正
    resp = client.post("/orders", json=_order_payload(pattern_repeat=0))
    assert resp.status_code == 422


def test_unknown_order_and_roll(client):
    assert client.post("/orders/WPNOPE/confirm").status_code == 404
    assert client.post("/rolls/999/adjust", json={"deduct_cm": 1, "new_break_position": 0}).status_code == 404


def test_optimization_prefers_less_head_trim(client):
    # 重置为已知库存：卷1 断口 0，卷2 断口 25；要花位 30 的单幅
    client.post("/admin/reset")
    # 播种数据断口为 0/20/40，花距 50；首幅花位 30，净长 100
    body = client.post(
        "/orders",
        json={"pattern_repeat": 50, "offset_cm": 0, "first_top": 30, "net_lengths": [100]},
    ).json()
    # 卷2 断口 20 -> 头 10；卷1 断口 0 -> 头 30；卷3 断口 40 -> 头 40
    assert len(body["roll_plans"]) == 1
    assert body["roll_plans"][0]["roll_id"] == 2
    assert body["roll_plans"][0]["cut_sequence"][0]["head_trim_cm"] == 10
    assert body["total_consumed_cm"] == 110
