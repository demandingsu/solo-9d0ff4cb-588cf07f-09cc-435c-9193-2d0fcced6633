"""``/api/foreman/needs`` 流式化改造的回归测试。

覆盖：
- 新的有界内存实现 ``needs_snapshot`` 与旧全量 ``recompute`` 在随机
  时间线（含同刻登记顺序、pending/applied/rejected 补登）下结论与
  pending 列表完全一致；HTTP 响应保持原字段格式；
- 固定展厅/门/pending 数量时，needs 查询的 Python  traced 峰值不随
  流水条数线性增长；
- 长流水回放期间，其他连接的上报在 WAL 下全部成功且事后可见。
"""

from __future__ import annotations

import gc
import random
import threading
import tracemalloc
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import db as dbmod
from app.adjudication import needs_snapshot, recompute
from app.main import create_app
from app import service


# ------------------------------------------------------------------ 辅助

def ago_dt(minutes: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


def make_client(tmp_path, name: str = "needs.db"):
    app = create_app(db_path=str(tmp_path / name), seed=False)
    return app, TestClient(app)


def seed_event_stream(path: str, per_table: int) -> None:
    """在给定库上播种演示拓扑 + 每表 per_table 条流水（直接 SQL）。"""
    conn = dbmod.connect(path)
    try:
        dbmod.create_schema(conn)
        dbmod.seed_demo(conn)
        ts0 = 1_764_576_000_000_000
        door_rows, check_rows = [], []
        reg = 0
        for i in range(per_table):
            reg += 1
            us = ts0 + i * 1_000_000
            door_rows.append((
                reg, (i % 4) + 1, "open" if i % 2 == 0 else "close",
                f"2026-12-01T00:00:{i % 60:02d}.000000Z", us,
                "live", None, "seed", None, "2026-12-01T00:00:00Z",
            ))
        for i in range(per_table):
            reg += 1
            us = ts0 + 10**12 + i * 1_000_000
            check_rows.append((
                reg, (i % 6) + 1,
                f"2026-12-02T00:00:{i % 60:02d}.000000Z", us,
                "seed", None, "2026-12-01T00:00:00Z",
            ))
        conn.executemany(
            "INSERT INTO door_events(reg_seq,door_id,action,occurred_at,"
            "occurred_us,source,backfill_id,actor,note,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            door_rows,
        )
        conn.executemany(
            "INSERT INTO check_records(reg_seq,hall_id,occurred_at,"
            "occurred_us,inspector,note,created_at) VALUES (?,?,?,?,?,?,?)",
            check_rows,
        )
        conn.execute("UPDATE app_meta SET value=? WHERE key='reg_seq'", (reg,))
        conn.commit()
    finally:
        conn.close()


# ------------------------------------------------------------------ 响应格式

def test_needs_http_response_matches_full_snapshot_subset(tmp_path):
    _app, client = make_client(tmp_path)
    with client:
        # 丰富脚本：查空生效 -> 开门触发整区 -> pending 补登 + 期间查空
        # -> 矛盾补登 rejected -> 合法补登 applied 重判。
        for code in ("B1", "B2"):
            r = client.post("/api/halls", json={"code": code, "name": f"厅{code}"})
            assert r.status_code == 201, r.text
        r = client.post("/api/doors", json={
            "code": "D34", "hall_a_code": "B1", "hall_b_code": "B2"})
        assert r.status_code == 201, r.text

        assert client.post("/api/checks", json={
            "hall_code": "B1", "occurred_at": ago_dt(120).isoformat()}).json()["effective"]
        assert client.post("/api/door-events", json={
            "door_code": "D34", "action": "open",
            "occurred_at": ago_dt(100).isoformat()}).status_code == 201

        bf = client.post("/api/backfills", json={
            "door_code": "D34", "action": "close",
            "occurred_at": ago_dt(90).isoformat()}).json()["backfill"]
        mid = client.post("/api/checks", json={
            "hall_code": "B1", "occurred_at": ago_dt(70).isoformat()}).json()["check"]["id"]

        bad = client.post("/api/backfills", json={
            "door_code": "D34", "action": "close",
            "occurred_at": ago_dt(150).isoformat()}).json()["backfill"]["id"]
        assert client.post(f"/api/backfills/{bad}/apply").status_code == 409
        assert client.post(f"/api/backfills/{bf['id']}/apply").status_code == 200

        needs_resp = client.get("/api/foreman/needs")
        assert needs_resp.status_code == 200, needs_resp.text
        needs = needs_resp.json()
        snap = client.get("/api/foreman/halls").json()

        # 响应格式与旧版逐字段一致
        assert set(needs.keys()) == {
            "generated_at", "needs_patrol_codes",
            "needs_patrol_count", "pending_backfills",
        }
        assert needs["needs_patrol_count"] == len(needs["needs_patrol_codes"])
        assert needs["needs_patrol_codes"] == snap["needs_patrol_codes"] == ["B2"]
        assert needs["pending_backfills"] == snap["pending_backfills"] == []
        for p in needs["pending_backfills"]:
            assert set(p.keys()) == {
                "id", "door_id", "door_code", "action", "occurred_at",
                "status", "actor", "note",
            }

        # 补登期间那条查空经新链路口径同样被重判为生效
        checks = client.get("/api/checks").json()
        assert next(c for c in checks if c["id"] == mid)["effective"] is True


# ------------------------------------------------------------------ 随机对拍

@pytest.mark.parametrize("seed", [1, 2, 3, 42, 20261202])
def test_needs_snapshot_parity_with_recompute_random_timelines(tmp_path, seed):
    rng = random.Random(seed)
    db_path = str(tmp_path / f"fuzz-{seed}.db")
    conn = dbmod.connect(db_path)
    try:
        dbmod.create_schema(conn)

        n_halls = rng.randint(2, 8)
        codes = [f"H{seed}_{i}" for i in range(n_halls)]
        for code in codes:
            service.create_hall(conn, code, f"随机厅{code}")

        n_doors = rng.randint(1, 10)
        door_codes = []
        for k in range(n_doors):
            a, b = rng.sample(codes, 2)
            dcode = f"D{seed}_{k}"
            service.create_door(conn, dcode, f"随机门{k}", a, b)
            door_codes.append(dcode)

        # 随机混合：开关门 / 查空 / 补登（含同刻批次与必然失败的矛盾补登）
        for i in range(220):
            kind = rng.random()
            when = ago_dt(rng.uniform(1, 24 * 60))
            if kind < 0.4:
                service.register_door_event(
                    conn, rng.choice(door_codes),
                    rng.choice(["open", "close"]), when, f"门岗{seed}", None)
            elif kind < 0.8:
                service.register_check(
                    conn, rng.choice(codes), when, f"巡查{seed}", None)
            else:
                # 同刻批次：同一时刻连续登记 2~4 条，压 reg_seq tie-break
                if rng.random() < 0.3:
                    tie = ago_dt(rng.uniform(1, 600))
                    for _ in range(rng.randint(2, 4)):
                        if rng.random() < 0.5:
                            service.register_door_event(
                                conn, rng.choice(door_codes),
                                rng.choice(["open", "close"]), tie, None, None)
                        else:
                            service.register_check(
                                conn, rng.choice(codes), tie, None, None)
                bf = service.create_backfill(
                    conn, rng.choice(door_codes),
                    rng.choice(["open", "close"]),
                    ago_dt(rng.uniform(1, 900)), "补登", None)
                try:
                    service.apply_backfill(conn, bf["id"])
                except service.ApiError:
                    pass  # 矛盾 / 重复 -> rejected，正是要对拍的分支

        full = recompute(conn)
        lean = needs_snapshot(conn)

        assert lean["needs_patrol_codes"] == full["needs_patrol_codes"], (
            f"seed={seed} codes differ: lean={lean['needs_patrol_codes']} "
            f"full={full['needs_patrol_codes']}"
        )
        assert lean["needs_patrol_count"] == full["needs_patrol_count"]
        assert lean["pending_backfills"] == full["pending_backfills"]

        # POST /api/checks 走 target_check_id 即时回显：每条查空的
        # effective / reason 都必须与全量回放逐字一致（含未关门清单顺序）。
        for cv in full["checks"]:
            probe = needs_snapshot(conn, target_check_id=cv["id"])
            eff, reason = probe.pop("_target_check_verdict")
            assert eff == cv["effective"], (seed, cv["id"], eff, cv["effective"])
            assert reason == cv["reason"], (seed, cv["id"], reason, cv["reason"])
    finally:
        conn.close()

    # 用全新连接再对拍一次（验证快照事务在独立连接上同样成立）
    conn2 = dbmod.connect(db_path)
    try:
        lean2 = needs_snapshot(conn2)
        full2 = recompute(conn2)
        assert lean2["needs_patrol_codes"] == full2["needs_patrol_codes"]
        assert lean2["pending_backfills"] == full2["pending_backfills"]
    finally:
        conn2.close()


def test_reset_on_populated_db_with_applied_backfill(tmp_path):
    """回归：库中存在 door_events <-> backfills 循环外键数据时，
    POST /api/admin/reset 不得因 FK 约束失败（演示第 0 步会先重置）。"""
    _app, client = make_client(tmp_path, "reset-pop.db")
    with client:
        for code in ("R1", "R2"):
            assert client.post("/api/halls", json={"code": code, "name": code}).status_code == 201
        assert client.post("/api/doors", json={
            "code": "DR", "hall_a_code": "R1", "hall_b_code": "R2"}).status_code == 201
        assert client.post("/api/checks", json={
            "hall_code": "R1", "occurred_at": ago_dt(120).isoformat()}).status_code == 201
        assert client.post("/api/door-events", json={
            "door_code": "DR", "action": "open",
            "occurred_at": ago_dt(100).isoformat()}).status_code == 201
        bf = client.post("/api/backfills", json={
            "door_code": "DR", "action": "close",
            "occurred_at": ago_dt(90).isoformat()}).json()["backfill"]["id"]
        assert client.post(f"/api/backfills/{bf}/apply").status_code == 200
        # 再制造一条 rejected 补登与大量普通流水，覆盖各表有行的情况
        bad = client.post("/api/backfills", json={
            "door_code": "DR", "action": "close",
            "occurred_at": ago_dt(200).isoformat()}).json()["backfill"]["id"]
        assert client.post(f"/api/backfills/{bad}/apply").status_code == 409

        r = client.post("/api/admin/reset", json={"confirm": True})
        assert r.status_code == 200, r.text
        needs = client.get("/api/foreman/needs").json()
        assert needs["needs_patrol_codes"] == ["A", "B", "C", "D", "E", "F"]
        assert needs["pending_backfills"] == []
        assert client.get("/api/door-events").json() == []
        assert client.get("/api/checks").json() == []


# ------------------------------------------------------------------ 线程亲和 / 并发 HTTP

def test_connection_allows_handoff_across_threads(tmp_path):
    """get_db 的建连线程与同步端点线程可能不同：connect 必须允许跨线程交接。"""
    db_path = str(tmp_path / "threads.db")
    conn = dbmod.connect(db_path)  # 主线程建连
    dbmod.create_schema(conn)
    outcome: dict = {}

    def worker():
        try:
            row = conn.execute("SELECT 1 AS n").fetchone()
            outcome["n"] = row["n"]
        except BaseException as exc:  # noqa: BLE001
            outcome["err"] = repr(exc)
        finally:
            conn.close()  # 关闭也可能发生在另一个线程

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=30)
    assert outcome.get("n") == 1, outcome


def test_http_concurrent_traffic_has_no_thread_affinity_500s(tmp_path):
    """多线程并发打真实 FastAPI 栈：needs 读 + 门记录 / 查空写全部成功。

    这正是回放期间门岗 / 巡查员并发上报的自动化缩影；旧的
    check_same_thread=True 会在依赖建连线程与端点线程不一致时
    抛 sqlite3.ProgrammingError -> 500。
    """
    _app, client = make_client(tmp_path, "http-conc.db")
    with client:
        assert client.post("/api/halls", json={"code": "H1", "name": "厅1"}).status_code == 201
        assert client.post("/api/halls", json={"code": "H2", "name": "厅2"}).status_code == 201
        assert client.post("/api/doors", json={
            "code": "D12", "hall_a_code": "H1", "hall_b_code": "H2"}).status_code == 201

        errors: list[tuple] = []
        err_lock = threading.Lock()

        def burst():
            try:
                for i in range(25):
                    r = client.get("/api/foreman/needs")
                    if r.status_code != 200:
                        with err_lock:
                            errors.append(("needs", r.status_code, r.text[:120]))
                    r = client.post("/api/door-events", json={
                        "door_code": "D12", "action": "open" if i % 2 else "close"})
                    if r.status_code != 201:
                        with err_lock:
                            errors.append(("door", r.status_code, r.text[:120]))
                    r = client.post("/api/checks", json={"hall_code": "H1"})
                    if r.status_code != 201:
                        with err_lock:
                            errors.append(("check", r.status_code, r.text[:120]))
            except BaseException as exc:  # noqa: BLE001
                with err_lock:
                    errors.append(("exc", repr(exc)))

        threads = [threading.Thread(target=burst) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=180)
        assert not errors, errors[:5]
        # 并发写入全部入账
        assert len(client.get("/api/door-events").json()) == 6 * 25
        assert len(client.get("/api/checks").json()) == 6 * 25


# ------------------------------------------------------------------ 内存有界

def _traced_peak(fn):
    gc.collect()
    tracemalloc.start(10)
    try:
        result = fn()
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak, result


def test_needs_peak_python_memory_flat_vs_stream_length(tmp_path):
    short_db = str(tmp_path / "short.db")
    long_db = str(tmp_path / "long.db")
    seed_event_stream(short_db, 1_500)    # 每表 1.5k
    seed_event_stream(long_db, 40_000)    # 每表 40k（流水放大 ~27 倍）

    conn_s = dbmod.connect(short_db)
    conn_l = dbmod.connect(long_db)
    try:
        peak_s, payload_s = _traced_peak(lambda: needs_snapshot(conn_s))
        peak_l, payload_l = _traced_peak(lambda: needs_snapshot(conn_l))
    finally:
        conn_s.close()
        conn_l.close()

    # 两个库的拓扑 / pending 数量相同，结论结构一致（行数不同但规则相同）
    assert payload_s["needs_patrol_count"] == payload_l["needs_patrol_count"] == 4
    # 绝对峰值很小（流式归并只保留两行当前记录），且不随流水线性增长。
    assert peak_l < 20 * 1024 * 1024, f"long peak {peak_l / 1e6:.1f}MB 超出预算"
    assert peak_l <= peak_s * 5 + 2 * 1024 * 1024, (
        f"peak grew with stream: short={peak_s} long={peak_l}")


# ------------------------------------------------------------------ 并发上报

def test_concurrent_reports_during_replay_all_commit_and_become_visible(tmp_path):
    db_path = str(tmp_path / "conc.db")
    seed_event_stream(db_path, 20_000)  # 长流水撑出回放窗口

    setup = dbmod.connect(db_path)
    try:
        service.create_hall(setup, "CC1", "并发厅1")
        service.create_hall(setup, "CC2", "并发厅2")
        service.create_door(setup, "DCC", "并发门", "CC1", "CC2")
        # CC1 在门全关时查空生效 -> 初始待巡只剩 CC2
        service.register_check(setup, "CC1", ago_dt(120), "准备", None)
    finally:
        setup.close()

    n_writers = 4
    per_writer = 12
    # 参与屏障的线程：4 个写入线程 + 1 个回放读线程，保证它们同时进入
    # 回放 / 写入阶段，最大化“回放期间上报”的重叠。
    barrier = threading.Barrier(n_writers + 1)
    errors: list[BaseException] = []

    def writer(wid: int):
        conn = dbmod.connect(db_path)
        try:
            barrier.wait()
            for i in range(per_writer):
                action = "open" if i % 2 == 0 else "close"
                service.register_door_event(
                    conn, "DCC", action, ago_dt(60 - i), f"门岗{wid}", None)
                service.register_check(
                    conn, "CC1" if i % 2 else "CC2", ago_dt(59 - i),
                    f"巡查{wid}", None)
        except BaseException as exc:  # noqa: BLE001 - 测试中收集所有线程异常
            errors.append(exc)
        finally:
            conn.close()

    def reader():
        rconn = dbmod.connect(db_path)
        try:
            barrier.wait()
            for _ in range(3):
                needs_snapshot(rconn)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            rconn.close()

    rthread = threading.Thread(target=reader)
    wthreads = [threading.Thread(target=writer, args=(w,)) for w in range(n_writers)]
    rthread.start()
    for t in wthreads:
        t.start()
    rthread.join(timeout=60)
    for t in wthreads:
        t.join(timeout=60)

    assert not errors, f"并发期间出现异常：{errors!r}"

    verify = dbmod.connect(db_path)
    try:
        n_dcc = verify.execute(
            "SELECT COUNT(*) AS n FROM door_events WHERE door_id = "
            "(SELECT id FROM doors WHERE code='DCC')").fetchone()["n"]
        assert n_dcc == n_writers * per_writer
        # 并发结束后的查询必须正常返回，且能看到全部已提交记录
        payload = needs_snapshot(verify)
        assert set(payload.keys()) == {
            "generated_at", "needs_patrol_codes",
            "needs_patrol_count", "pending_backfills"}
        assert payload["needs_patrol_count"] == len(payload["needs_patrol_codes"])
    finally:
        verify.close()
