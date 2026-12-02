#!/usr/bin/env python3
"""回放期间并发上报自测（仅 Python 标准库），针对运行中的服务。

验证本次内存改动附带的一致性 / 并发要求：

1. 长流水（由 scripts/memory_bench.py seed 或手工灌入）正在被
   ``GET /api/foreman/needs`` 流式回放时，门岗 ``POST /api/door-events``
   与巡查员 ``POST /api/checks`` 仍能全部完成（201，无 5xx / 超时 /
   SQLite busy）。
2. 每次 needs 响应保持原格式（4 个顶层字段；pending 元素 8 个字段），
   且 count 与编码列表长度一致。
3. 快照隔离：对“已查空销项”的展厅，在一次 needs 查询在途期间上报
   其门 open；若该次查询的快照早于入账，响应仍不含该厅（旧判定），
   而**下一次**查询必须看到开门触发后的整区重巡（该厅重新出现）。
   脚本用多组全新厅/门 + 延迟扫描尽量捕获在途旧快照；捕获到则
   打印明确证据，未捕获则如实报告（不影响硬断言）。

用法：
    python3 scripts/replay_concurrency_check.py --base-url http://127.0.0.1:8012
    # 可选：--duration 15 --writers 3 --readers 2 --probes 6
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone


class Client:
    def __init__(self, base: str, timeout: float = 120.0):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, body: dict | None = None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw[:500]}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return -1, {"error": repr(exc)}


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.writer_ok = 0
        self.writer_fail = 0
        self.reader_ok = 0
        self.reader_fail = 0
        self.errors: list[str] = []
        self.needs_latency: list[float] = []

    def add_error(self, msg: str):
        with self.lock:
            if len(self.errors) < 50:
                self.errors.append(msg)


NEEDS_KEYS = {"generated_at", "needs_patrol_codes", "needs_patrol_count", "pending_backfills"}
PENDING_KEYS = {"id", "door_id", "door_code", "action", "occurred_at", "status", "actor", "note"}


def valid_needs(body: dict) -> bool:
    if set(body.keys()) != NEEDS_KEYS:
        return False
    codes = body["needs_patrol_codes"]
    if not isinstance(codes, list) or not all(isinstance(c, str) for c in codes):
        return False
    if body["needs_patrol_count"] != len(codes):
        return False
    if not isinstance(body["pending_backfills"], list):
        return False
    return all(set(p.keys()) == PENDING_KEYS for p in body["pending_backfills"])


def ago_iso(minutes: float) -> str:
    from datetime import timedelta

    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--duration", type=float, default=15.0)
    ap.add_argument("--writers", type=int, default=3)
    ap.add_argument("--readers", type=int, default=2)
    ap.add_argument("--probes", type=int, default=6)
    ap.add_argument("--overlap-delays", default="0,0.15,0.3,0.5,0.8,1.2")
    args = ap.parse_args()

    cli = Client(args.base_url)
    stats = Stats()
    run = time.strftime("%m%d%H%M%S")
    print("=" * 78)
    print(f"回放期间并发上报自测  target={args.base_url}  run={run}")
    print(f"时长 {args.duration}s；writers={args.writers} readers={args.readers} probes={args.probes}")
    print("=" * 78)

    st, health = cli.call("GET", "/api/health")
    if st != 200 or health.get("status") != "ok":
        print(f"❌ 服务不可用：status={st} body={health}")
        return 2
    print("✅ 健康检查通过")

    # ------------------------------------------------------------ 常驻流量组
    t_h1, t_h2, t_d = f"CC{run}W1", f"CC{run}W2", f"DCC{run}W"
    for code, name in [(t_h1, f"并发流量厅1-{run}"), (t_h2, f"并发流量厅2-{run}")]:
        st, body = cli.call("POST", "/api/halls", {"code": code, "name": name})
        assert st == 201, (st, body)
    st, body = cli.call("POST", "/api/doors",
                        {"code": t_d, "name": "并发流量门", "hall_a_code": t_h1, "hall_b_code": t_h2})
    assert st == 201, (st, body)
    print(f"✅ 流量拓扑就绪：{t_h1}/{t_h2} + {t_d}")

    stop = threading.Event()

    def reader_loop(idx: int):
        while not stop.is_set():
            t0 = time.perf_counter()
            st, body = cli.call("GET", "/api/foreman/needs")
            dt = time.perf_counter() - t0
            if st == 200 and valid_needs(body):
                with stats.lock:
                    stats.reader_ok += 1
                    stats.needs_latency.append(dt)
            else:
                with stats.lock:
                    stats.reader_fail += 1
                stats.add_error(f"reader#{idx} bad needs: status={st} body={str(body)[:200]}")

    def writer_loop(idx: int):
        n = 0
        while not stop.is_set():
            n += 1
            if n % 2 == 1:
                # 门岗实时开关门上报（不传 occurred_at -> 服务器当前时刻）
                action = "open" if n % 4 == 1 else "close"
                st, body = cli.call("POST", "/api/door-events",
                                    {"door_code": t_d, "action": action, "actor": f"门岗并发{idx}"})
                kind = "door"
            else:
                # 巡查员查空上报
                hall = t_h1 if n % 4 == 2 else t_h2
                st, body = cli.call("POST", "/api/checks",
                                    {"hall_code": hall, "inspector": f"巡查员并发{idx}"})
                kind = "check"
            if st == 201:
                with stats.lock:
                    stats.writer_ok += 1
            else:
                with stats.lock:
                    stats.writer_fail += 1
                stats.add_error(f"writer#{idx} {kind} failed: status={st} body={str(body)[:200]}")

    threads = [threading.Thread(target=reader_loop, args=(i,), daemon=True)
               for i in range(args.readers)]
    threads += [threading.Thread(target=writer_loop, args=(i,), daemon=True)
                for i in range(args.writers)]
    for t in threads:
        t.start()
    print(f"▶ 持续并发流量 {args.duration}s（读 needs + 写门记录/查空）...")
    time.sleep(args.duration)
    stop.set()
    for t in threads:
        t.join(timeout=60)

    lat = sorted(stats.needs_latency)
    if lat:
        med_ms = lat[len(lat) // 2] * 1000
        p95_ms = lat[min(len(lat) - 1, int(len(lat) * 0.95))] * 1000
        lat_txt = f"延迟中位 {med_ms:.0f}ms / p95 {p95_ms:.0f}ms"
    else:
        lat_txt = "本阶段无完成的 needs 请求（高负载下请求在计时窗口外完成，见探针阶段）"
    print(f"\n流量阶段：needs 成功 {stats.reader_ok} 失败 {stats.reader_fail} "
          f"（{lat_txt}）；"
          f"上报成功 {stats.writer_ok} 失败 {stats.writer_fail}")
    if stats.errors:
        print("  错误样例：")
        for e in stats.errors[:10]:
            print("   -", e)

    hard_fail = stats.writer_fail > 0 or stats.reader_fail > 0

    # ------------------------------------------------------------ 快照滞后探针
    print("\n── 快照隔离探针：在途 needs 查询 vs 回放期间入账的开门 ──")
    delays = [float(x) for x in args.overlap_delays.split(",") if x.strip()]
    lag_observed = 0
    probes_ok = 0
    for i in range(args.probes):
        p1, p2, pd = f"CL{run}P{i}A", f"CL{run}P{i}B", f"DCL{run}P{i}"
        for code, name in [(p1, f"探针厅A{i}"), (p2, f"探针厅B{i}")]:
            st, body = cli.call("POST", "/api/halls", {"code": code, "name": name})
            if st != 201:
                print(f"  ❌ 探针{i} 建厅失败 {st} {body}")
                hard_fail = True
                continue
        st, body = cli.call("POST", "/api/doors",
                            {"code": pd, "hall_a_code": p1, "hall_b_code": p2})
        if st != 201:
            print(f"  ❌ 探针{i} 建门失败 {st} {body}")
            hard_fail = True
            continue
        # 门初始全关 -> p1 的历史查空生效，p1 销项；p2 从未查空仍待巡。
        st, body = cli.call("POST", "/api/checks",
                            {"hall_code": p1, "occurred_at": ago_iso(120), "inspector": "探针准备"})
        if st != 201 or body.get("effective") is not True:
            print(f"  ❌ 探针{i} 预置查空未生效：{st} {body}")
            hard_fail = True
            continue

        delay = delays[i % len(delays)]
        reader_result: dict = {}

        def read_needs():
            s, b = cli.call("GET", "/api/foreman/needs")
            reader_result["status"] = s
            reader_result["body"] = b

        rt = threading.Thread(target=read_needs, daemon=True)
        rt.start()
        time.sleep(delay)  # 让 GET 先进入长流水回放
        # 回放期间门岗上报“开门”（服务端先提交入账，随后才做写后重判回包）
        wst, wbody = cli.call("POST", "/api/door-events",
                              {"door_code": pd, "action": "open",
                               "occurred_at": ago_iso(0), "actor": "探针门岗"})
        rt.join(timeout=120)

        rb = reader_result.get("body") or {}
        reader_saw_p1 = p1 in (rb.get("needs_patrol_codes") or [])
        write_ok = wst == 201
        probes_ok += 1
        if write_ok and reader_result.get("status") == 200:
            if not reader_saw_p1:
                lag_observed += 1
                print(f"  ✅ 探针{i} delay={delay:.2f}s：在途 needs 快照早于开门入账，"
                      f"响应仍不含 {p1}（旧判定）；上报 201")
            else:
                print(f"  · 探针{i} delay={delay:.2f}s：在途查询已看到开门（快照晚于入账或回放很快）")
        else:
            print(f"  ❌ 探针{i} 异常：write={wst} {str(wbody)[:160]} "
                  f"reader_status={reader_result.get('status')}")
            hard_fail = True

        # 下一次查询必须看到补齐后的状态：整区 {p1,p2} 均待巡
        st, after = cli.call("GET", "/api/foreman/needs")
        codes = after.get("needs_patrol_codes") or []
        if st == 200 and p1 in codes and p2 in codes:
            print(f"  ✅ 探针{i} 下次查询：{p1}/{p2} 均在待巡列表（新入账记录已生效）")
        else:
            print(f"  ❌ 探针{i} 下次查询未反映开门：status={st} codes含{p1}={p1 in codes} "
                  f"含{p2}={p2 in codes} body={str(after)[:200]}")
            hard_fail = True

    print("\n" + "=" * 78)
    print(f"汇总：常驻上报成功 {stats.writer_ok} / 失败 {stats.writer_fail}；"
          f"needs 读取成功 {stats.reader_ok} / 失败 {stats.reader_fail}；"
          f"探针 {probes_ok} 组，捕获在途旧快照 {lag_observed} 组。")
    if lag_observed == 0:
        print("提示：未捕获到“在途旧快照”，通常是流水不够长 / 延迟扫描未覆盖回放窗口；")
        print("      快照隔离由 needs_snapshot 的单一 BEGIN 读事务 + WAL 保证，")
        print("      可加大 memory_bench seed 的 --rows 后重跑本脚本。")
    print("结论：" + ("❌ 存在硬失败" if hard_fail else "✅ 所有硬断言通过（上报全部完成、响应格式正确、下次查询可见新记录）"))
    print("=" * 78)
    return 1 if hard_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
