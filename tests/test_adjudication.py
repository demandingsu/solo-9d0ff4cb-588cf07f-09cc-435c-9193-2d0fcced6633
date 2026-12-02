"""端到端规则测试：通过 FastAPI TestClient 走完整 HTTP 链路 + 真实 SQLite。

覆盖任务要求的全部关键语义：
- 初始各厅待查、门全关；
- 实际时刻排序、同刻按登记顺序；
- 只有厅门全关时查空才生效；
- 开门触发整个连通区域重巡，关门不撤销；
- 补登两阶段、补登期间可报查空、成功后用全部记录重判、失败维持原判定；
- 演示重置与基础错误处理。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def ago(minutes: float = 0, seconds: float = 0) -> str:
    t = datetime.now(timezone.utc) - timedelta(minutes=minutes, seconds=seconds)
    return t.isoformat()


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "pytest.db"), seed=False)
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------------------ 辅助

def add_hall(c: TestClient, code: str, name: str | None = None) -> dict:
    r = c.post("/api/halls", json={"code": code, "name": name or f"展厅{code}"})
    assert r.status_code == 201, r.text
    return r.json()


def add_door(c: TestClient, code: str, a: str, b: str) -> dict:
    r = c.post("/api/doors", json={"code": code, "hall_a_code": a, "hall_b_code": b})
    assert r.status_code == 201, r.text
    return r.json()


def door_event(c: TestClient, door: str, action: str, when: str, **extra) -> dict:
    r = c.post(
        "/api/door-events",
        json={"door_code": door, "action": action, "occurred_at": when, **extra},
    )
    assert r.status_code == 201, r.text
    return r.json()


def report_check(c: TestClient, hall: str, when: str, **extra) -> dict:
    r = c.post(
        "/api/checks",
        json={"hall_code": hall, "occurred_at": when, "inspector": "测试巡查员", **extra},
    )
    assert r.status_code == 201, r.text
    return r.json()


def snapshot(c: TestClient) -> dict:
    r = c.get("/api/foreman/halls")
    assert r.status_code == 200, r.text
    return r.json()


def state_of(c: TestClient, code: str) -> dict:
    return next(h for h in snapshot(c)["halls"] if h["code"] == code)


def needs_codes(c: TestClient) -> list[str]:
    return c.get("/api/foreman/needs").json()["needs_patrol_codes"]


def check_view(c: TestClient, check_id: int) -> dict:
    return next(x for x in c.get("/api/checks").json() if x["id"] == check_id)


# ------------------------------------------------------------------ 初始状态

def test_initial_state_all_pending_doors_closed(client: TestClient):
    add_hall(client, "H1")
    add_hall(client, "H2")
    add_door(client, "D12", "H1", "H2")

    snap = snapshot(client)
    assert snap["needs_patrol_codes"] == ["H1", "H2"]
    assert {h["state"] for h in snap["halls"]} == {"pending"}
    assert all(d["state"] == "closed" for d in snap["door_states_now"])
    assert snap["counts"] == {
        "halls": 2, "doors": 1, "door_events": 0,
        "check_records": 0, "pending_backfills": 0,
    }
    # /docs 与 OpenAPI 可用
    assert client.get("/docs").status_code == 200
    assert client.get("/api/health").json()["status"] == "ok"


# ------------------------------------------------------------------ 查空生效条件

def test_check_effective_only_when_all_doors_closed(client: TestClient):
    add_hall(client, "A")
    add_hall(client, "B")
    add_door(client, "DAB", "A", "B")

    # 门全关时查空 -> 生效，A 不再待巡
    resp = report_check(client, "A", ago(120))
    assert resp["effective"] is True
    assert state_of(client, "A")["state"] == "clear"
    assert needs_codes(client) == ["B"]

    # 开门后查空 -> 不生效
    door_event(client, "DAB", "open", ago(30))
    resp = report_check(client, "A", ago(20))
    assert resp["effective"] is False
    assert "开启" in resp["reason"]
    assert state_of(client, "A")["needs_patrol"] is True


# ------------------------------------------------------------------ 开门触发 + 关门不撤销

def test_open_triggers_whole_component_and_close_is_sticky(client: TestClient):
    add_hall(client, "A")
    add_hall(client, "B")
    add_door(client, "DAB", "A", "B")

    # A 早已查空生效
    report_check(client, "A", ago(120))
    assert needs_codes(client) == ["B"]

    # 开门：连通区域 {A,B} 中 B 仍待查 -> 整区重巡
    door_event(client, "DAB", "open", ago(90), actor="门岗-丙")
    assert needs_codes(client) == ["A", "B"]
    a = state_of(client, "A")
    assert a["state"] == "awaiting_recheck"
    assert any("连通区域 ['A', 'B']" in r for r in a["reasons"])

    # 关门：不撤销复查
    door_event(client, "DAB", "close", ago(80))
    assert needs_codes(client) == ["A", "B"]
    assert all(d["state"] == "closed" for d in snapshot(client)["door_states_now"])

    # 重新查空（此时门已关）-> 逐个销项
    assert report_check(client, "A", ago(70))["effective"] is True
    assert needs_codes(client) == ["B"]
    assert report_check(client, "B", ago(60))["effective"] is True
    assert needs_codes(client) == []
    assert all(h["state"] == "clear" for h in snapshot(client)["halls"])


def test_static_component_propagates_transitively(client: TestClient):
    """连通区域按“门连着哪两个厅”的拓扑分量计算，可跨多扇门传递。"""
    add_hall(client, "A")
    add_hall(client, "B")
    add_hall(client, "C")
    add_door(client, "D12", "A", "B")
    add_door(client, "D23", "B", "C")

    report_check(client, "A", ago(120))  # A 在 D12 关闭时查空生效
    assert needs_codes(client) == ["B", "C"]

    # 打开 D23（B-C）；D12 虽关着，拓扑上 A 仍与该区域连通 -> A 一并重巡
    door_event(client, "D23", "open", ago(90))
    assert needs_codes(client) == ["A", "B", "C"]


def test_disconnected_components_do_not_cross(client: TestClient):
    add_hall(client, "A")
    add_hall(client, "B")
    add_hall(client, "C")
    add_hall(client, "D")
    add_door(client, "DAB", "A", "B")
    add_door(client, "DCD", "C", "D")

    report_check(client, "A", ago(120))
    door_event(client, "DAB", "open", ago(90))  # 只影响 {A,B}
    assert needs_codes(client) == ["A", "B", "C", "D"]
    # C/D 从未被触碰，仍是初始 pending（不是被复查状态）
    assert state_of(client, "C")["state"] == "pending"


# ------------------------------------------------------------------ 同刻登记顺序

def test_same_timestamp_tie_breaks_by_registration_order(client: TestClient):
    # 组 1：同一时刻先登记查空、后登记关门 -> 查空时刻门仍开着 -> 不生效
    add_hall(client, "C1")
    add_hall(client, "C2")
    add_door(client, "DC", "C1", "C2")
    door_event(client, "DC", "open", ago(30))
    tie_t = ago(20)
    c_check = report_check(client, "C1", tie_t)          # 登记序较小
    door_event(client, "DC", "close", tie_t)             # 同刻、登记序较大
    assert check_view(client, c_check["check"]["id"])["effective"] is False

    # 组 2：同一时刻先登记关门、后登记查空 -> 查空生效
    add_hall(client, "E1")
    add_hall(client, "E2")
    add_door(client, "DE", "E1", "E2")
    door_event(client, "DE", "open", ago(30))
    tie_t2 = ago(19)
    door_event(client, "DE", "close", tie_t2)            # 登记序较小
    e_check = report_check(client, "E1", tie_t2)         # 同刻、登记序较大
    assert e_check["effective"] is True


# ------------------------------------------------------------------ 补登

def test_backfill_pending_then_check_then_apply_rejudges_all(client: TestClient):
    add_hall(client, "B1")
    add_hall(client, "B2")
    add_door(client, "D34", "B1", "B2")

    # 初始查空 B1 生效；随后开门触发整区复查；真实的关门事件漏报
    assert report_check(client, "B1", ago(120))["effective"] is True
    door_event(client, "D34", "open", ago(100))

    # 1) 提交补登申请（补关门 @ -90min）-> pending，不改变判定
    r = client.post("/api/backfills", json={
        "door_code": "D34", "action": "close", "occurred_at": ago(90),
        "note": "对讲机故障漏报关门",
    })
    assert r.status_code == 201, r.text
    bf_ok = r.json()["backfill"]
    assert bf_ok["status"] == "pending"

    # 2) 补登期间巡查员照常报查空（B1 @ -70）；按“已生效门记录”它不生效
    mid_check = report_check(client, "B1", ago(70), inspector="巡查员-乙")
    assert mid_check["effective"] is False

    snap = snapshot(client)
    assert snap["needs_patrol_codes"] == ["B1", "B2"]
    assert [b["id"] for b in snap["pending_backfills"]] == [bf_ok["id"]]
    # 已生效门记录里只有开门一条
    assert [(e["action"], e["source"]) for e in client.get("/api/door-events").json()] == [
        ("open", "live")
    ]

    # 3) 一条时间线矛盾的补登（在开门之前补关门）-> apply 失败、驳回、判定不变
    r_bad = client.post("/api/backfills", json={
        "door_code": "D34", "action": "close", "occurred_at": ago(150),
    })
    bf_bad = r_bad.json()["backfill"]
    r_apply_bad = client.post(f"/api/backfills/{bf_bad['id']}/apply")
    assert r_apply_bad.status_code == 409
    assert "补登失败" in r_apply_bad.json()["detail"]
    bad_view = next(b for b in client.get("/api/backfills").json() if b["id"] == bf_bad["id"])
    assert bad_view["status"] == "rejected" and bad_view["reason"]

    assert needs_codes(client) == ["B1", "B2"]
    assert len(client.get("/api/door-events").json()) == 1

    # 4) 合法补登生效 -> 用补齐门记录 + 此前全部查空重判
    r_apply = client.post(f"/api/backfills/{bf_ok['id']}/apply")
    assert r_apply.status_code == 200, r_apply.text
    body = r_apply.json()
    assert body["backfill"]["status"] == "applied"
    assert body["door_event"]["source"] == "backfill"

    # 关键：补登期间那条 B1 查空，在补齐时间线后变为生效
    assert check_view(client, mid_check["check"]["id"])["effective"] is True
    assert state_of(client, "B1")["state"] == "clear"
    assert needs_codes(client) == ["B2"]  # B2 从未有效查空

    # 5) 补登后巡查员再给 B2 查空（门已关）-> 全部销项
    assert report_check(client, "B2", ago(50))["effective"] is True
    assert needs_codes(client) == []


def test_one_shot_backfill_failure_leaves_original_records(client: TestClient):
    add_hall(client, "X1")
    add_hall(client, "X2")
    add_door(client, "DX", "X1", "X2")

    # 没有任何开门记录就一步补登 close -> 时间线矛盾 -> 409
    r = client.post("/api/door-events/backfill", json={
        "door_code": "DX", "action": "close", "occurred_at": ago(10),
    })
    assert r.status_code == 409
    assert client.get("/api/door-events").json() == []
    bfs = client.get("/api/backfills").json()
    assert len(bfs) == 1 and bfs[0]["status"] == "rejected"
    assert needs_codes(client) == ["X1", "X2"]  # 仍按原门记录（初始全关、各厅待查）

    # 合法的一步式补登 open（初始关闭 -> open）成功
    r = client.post("/api/door-events/backfill", json={
        "door_code": "DX", "action": "open", "occurred_at": ago(5),
    })
    assert r.status_code == 201, r.text
    events = client.get("/api/door-events").json()
    assert len(events) == 1 and events[0]["source"] == "backfill"


def test_duplicate_backfill_rejected(client: TestClient):
    add_hall(client, "Y1")
    add_hall(client, "Y2")
    add_door(client, "DY", "Y1", "Y2")
    ts = ago(40)
    door_event(client, "DY", "open", ts)
    r = client.post("/api/door-events/backfill", json={
        "door_code": "DY", "action": "open", "occurred_at": ts,
    })
    assert r.status_code == 409
    assert "重复" in r.json()["detail"]


def test_cancel_pending_backfill(client: TestClient):
    add_hall(client, "Z1")
    add_hall(client, "Z2")
    add_door(client, "DZ", "Z1", "Z2")
    bf = client.post("/api/backfills", json={
        "door_code": "DZ", "action": "close", "occurred_at": ago(10),
    }).json()["backfill"]
    r = client.post(f"/api/backfills/{bf['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    r2 = client.post(f"/api/backfills/{bf['id']}/apply")
    assert r2.status_code == 409


# ------------------------------------------------------------------ 管理 / 错误

def test_reset_endpoint(client: TestClient):
    assert client.post("/api/admin/reset", json={"confirm": False}).status_code == 400
    add_hall(client, "TEMP")
    assert "TEMP" in [h["code"] for h in client.get("/api/halls").json()]

    r = client.post("/api/admin/reset", json={"confirm": True})
    assert r.status_code == 200, r.text
    codes = [h["code"] for h in client.get("/api/halls").json()]
    assert codes == ["A", "B", "C", "D", "E", "F"]  # 恢复演示拓扑
    assert needs_codes(client) == ["A", "B", "C", "D", "E", "F"]


def test_error_cases(client: TestClient):
    add_hall(client, "A")
    # 不存在的展厅
    assert client.post("/api/checks", json={"hall_code": "NOPE"}).status_code == 404
    # 非法 action（Pydantic 422）
    add_hall(client, "B")
    add_door(client, "DAB", "A", "B")
    r = client.post("/api/door-events", json={"door_code": "DAB", "action": "boom"})
    assert r.status_code == 422
    # 同一扇门两端不能是同一厅（服务层 422）
    r = client.post("/api/doors", json={"code": "DD", "hall_a_code": "A", "hall_b_code": "A"})
    assert r.status_code == 422
    # 根页面与 OpenAPI
    assert "闭馆巡查" in client.get("/").text
    schema = client.get("/openapi.json").json()
    for path in ["/api/foreman/halls", "/api/foreman/needs", "/api/backfills/{backfill_id}/apply",
                 "/api/door-events/backfill"]:
        assert path in schema["paths"]
