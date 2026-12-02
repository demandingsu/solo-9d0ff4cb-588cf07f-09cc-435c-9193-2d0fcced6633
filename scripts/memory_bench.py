#!/usr/bin/env python3
"""领班极简接口 /api/foreman/needs 的内存对照基准（仅标准库 + 本 app 包）。

验证目标（对应本次改动）：
    展厅数、门数、pending 补登单数固定时，``needs_snapshot``
    （/api/foreman/needs 的实现）的 Python 峰值内存不随
    door_events / check_records 流水条数增长；并与旧实现
    ``recompute``（改动前 /api/foreman/needs 内部调用的全量回放）
    做短 / 长流水对照，同时对拍两者的待巡清单与 pending 列表。

用法（在仓库根目录；无需安装 fastapi，只用 sqlite3）：

    python3 scripts/memory_bench.py all

也可以分步执行，便于把测量进程与播种进程隔离（RSS 更干净）：

    python3 scripts/memory_bench.py seed     --db /tmp/mb/long.db --rows 200000
    python3 scripts/memory_bench.py measure   --db /tmp/mb/long.db --fn needs
    python3 scripts/memory_bench.py measure   --db /tmp/mb/long.db --fn recompute
    python3 scripts/memory_bench.py measure   --db /tmp/mb/long.db --fn needs --trace
    python3 scripts/memory_bench.py parity    --db /tmp/mb/long.db

输出 JSON 行，字段：
    traced_peak_kb  tracemalloc 口径本次调用的 Python 分配峰值
    rss_max_mb      本进程 ru_maxrss 峰值 RSS（Linux 单位 KB）
    seconds         本次查询墙钟耗时
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import resource
import sqlite3
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db as dbmod  # noqa: E402
from app.adjudication import needs_snapshot, recompute  # noqa: E402
from app.timeutil import iso_from_us  # noqa: E402


# ---------------------------------------------------------------- 播种

def seed_database(db_path: str, rows: int, pending: int) -> None:
    """建库 + 演示拓扑（6 厅 4 门，数量固定）+ 短/长两条流水。

    每个表插入 ``rows`` 行：door_events 与 check_records 各 ``rows``，
    全局 reg_seq 共用且单调；时间戳在约 12 天窗口内逐秒递增，
    门动作按轮询交替（不做业务校验，内存测量只关心行数）。
    """
    for suffix in ("", "-wal", "-shm"):
        p = Path(db_path + suffix)
        if p.exists():
            p.unlink()

    conn = dbmod.connect(db_path)
    try:
        dbmod.create_schema(conn)
        dbmod.seed_demo(conn)  # A-F 六厅、D1-D4 四门

        ts0 = 1_764_576_000_000_000  # 2026-12-01T00:00:00Z（微秒）
        door_rows: list[tuple] = []
        check_rows: list[tuple] = []
        reg = 0

        for i in range(rows):
            reg += 1
            us = ts0 + i * 1_000_000
            # action 随全局序号交替；door_id 在 1..4 间轮询
            action = "open" if i % 2 == 0 else "close"
            door_rows.append((
                reg, (i % 4) + 1, action, iso_from_us(us), us,
                "live", None, "bench", None, "2026-12-01T00:00:00.000000Z",
            ))
        for i in range(rows):
            reg += 1
            us = ts0 + 10**12 + i * 1_000_000
            check_rows.append((
                reg, (i % 6) + 1, iso_from_us(us), us,
                "bench-inspector", None, "2026-12-01T00:00:00.000000Z",
            ))

        conn.executemany(
            "INSERT INTO door_events(reg_seq, door_id, action, occurred_at, "
            "occurred_us, source, backfill_id, actor, note, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            door_rows,
        )
        conn.executemany(
            "INSERT INTO check_records(reg_seq, hall_id, occurred_at, "
            "occurred_us, inspector, note, created_at) VALUES (?,?,?,?,?,?,?)",
            check_rows,
        )

        # 固定数量的 pending 补登单（不写 door_events，不影响判定）。
        for i in range(pending):
            us = ts0 - (i + 1) * 3_600_000_000  # 更早的历史时刻
            conn.execute(
                "INSERT INTO backfills(door_id, action, occurred_at, "
                "occurred_us, actor, note, status, created_at) "
                "VALUES (?,?,?,?,?,?, 'pending', ?)",
                (
                    (i % 4) + 1,
                    "close" if i % 2 == 0 else "open",
                    f"2026-11-30T2{3 - i}:00:00.000000Z",
                    us,
                    "bench",
                    "内存基准固定 pending 单",
                    "2026-12-01T00:00:00.000000Z",
                ),
            )

        conn.execute("UPDATE app_meta SET value = ? WHERE key = 'reg_seq'", (reg,))
        conn.commit()

        n_de = conn.execute("SELECT COUNT(*) AS n FROM door_events").fetchone()["n"]
        n_ck = conn.execute("SELECT COUNT(*) AS n FROM check_records").fetchone()["n"]
        n_pf = conn.execute(
            "SELECT COUNT(*) AS n FROM backfills WHERE status='pending'"
        ).fetchone()["n"]
        print(
            f"[seed] {db_path}: door_events={n_de} check_records={n_ck} "
            f"pending={n_pf} (halls=6 doors=4)",
            flush=True,
        )
    finally:
        conn.close()
        # 释放播种期的大列表，避免污染后续（同进程模式下）RSS 判断。
        del door_rows, check_rows
        gc.collect()


# ---------------------------------------------------------------- 测量

def _counts(conn: sqlite3.Connection) -> tuple[int, int, int]:
    de = conn.execute("SELECT COUNT(*) AS n FROM door_events").fetchone()["n"]
    ck = conn.execute("SELECT COUNT(*) AS n FROM check_records").fetchone()["n"]
    pf = conn.execute(
        "SELECT COUNT(*) AS n FROM backfills WHERE status='pending'"
    ).fetchone()["n"]
    return int(de), int(ck), int(pf)


def measure(db_path: str, fn: str, trace: bool) -> dict:
    conn = dbmod.connect(db_path)
    try:
        n_de, n_ck, n_pf = _counts(conn)
        gc.collect()
        traced_peak_kb = None
        if trace:
            tracemalloc.start(10)
        t0 = time.perf_counter()
        if fn == "needs":
            payload = needs_snapshot(conn)
            result_codes = payload["needs_patrol_codes"]
            result_pending = len(payload["pending_backfills"])
        elif fn == "recompute":
            snap = recompute(conn)
            result_codes = snap["needs_patrol_codes"]
            result_pending = len(snap["pending_backfills"])
            payload = snap  # 保持引用到计时结束
        else:
            raise SystemExit(f"未知 fn={fn}")
        seconds = time.perf_counter() - t0
        if trace:
            _current, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            traced_peak_kb = round(peak / 1024, 1)
        rss_max_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
        out = {
            "db": db_path,
            "fn": fn,
            "door_events": n_de,
            "check_records": n_ck,
            "pending_backfills": n_pf,
            "seconds": round(seconds, 3),
            "traced_peak_kb": traced_peak_kb,
            "rss_max_mb": rss_max_mb,
            "needs_patrol_codes": result_codes,
            "pending_returned": result_pending,
        }
        print(json.dumps(out, ensure_ascii=False), flush=True)
        return out
    finally:
        conn.close()


def parity(db_path: str) -> dict:
    conn = dbmod.connect(db_path)
    try:
        lean = needs_snapshot(conn)
        full = recompute(conn)
        ok_codes = lean["needs_patrol_codes"] == full["needs_patrol_codes"]
        ok_count = lean["needs_patrol_count"] == full["needs_patrol_count"]
        ok_pending = lean["pending_backfills"] == full["pending_backfills"]
        out = {
            "db": db_path,
            "needs_codes_parity": ok_codes,
            "count_parity": ok_count,
            "pending_parity": ok_pending,
            "lean_codes": lean["needs_patrol_codes"],
            "full_codes": full["needs_patrol_codes"],
        }
        print(json.dumps(out, ensure_ascii=False), flush=True)
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------- all 编排

def run_child(args: list[str]) -> dict:
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    last = [line for line in proc.stdout.splitlines() if line.strip().startswith("{")]
    if not last:
        raise RuntimeError(f"子进程无 JSON 输出：{args}\n{proc.stderr[-2000:]}")
    return json.loads(last[-1])


def run_script(args: list[str]) -> None:
    """运行本子命令的子进程（播种等），输出直接透传。"""
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), *args],
        text=True,
        check=True,
    )
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)


def cmd_all(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    short_db = str(workdir / "short.db")
    long_db = str(workdir / "long.db")

    print("=" * 78)
    print(f"短流水：每表 {args.short_rows} 行；长流水：每表 {args.long_rows} 行；"
          f"pending={args.pending}；拓扑固定 6 厅 4 门")
    print("=" * 78)
    # 播种也放在子进程里：保证测量子进程从一个轻量父进程 fork，
    # 其 ru_maxrss 不会带上播种期大列表的高水位（ru_maxrss 跨 exec 保留）。
    run_script(["seed", "--db", short_db, "--rows", str(args.short_rows),
                "--pending", str(args.pending)])
    run_script(["seed", "--db", long_db, "--rows", str(args.long_rows),
                "--pending", str(args.pending)])

    print("\n-- 新实现 needs_snapshot（/api/foreman/needs 现状，无 trace：耗时/RSS）--")
    needs_short = run_child(["measure", "--db", short_db, "--fn", "needs"])
    needs_long = run_child(["measure", "--db", long_db, "--fn", "needs"])

    print("\n-- 新实现 needs_snapshot 的 tracemalloc Python 分配峰值 --")
    needs_short_trace = run_child(["measure", "--db", short_db, "--fn", "needs", "--trace"])
    needs_long_trace = run_child(["measure", "--db", long_db, "--fn", "needs", "--trace"])

    print("\n-- 旧实现 recompute（改动前 /needs 内部走的全量回放，RSS 对照）--")
    old_short = run_child(["measure", "--db", short_db, "--fn", "recompute"])
    old_long = run_child(["measure", "--db", long_db, "--fn", "recompute"])

    print("\n-- 判定 / 响应子集对拍（长库）--")
    parity(long_db)

    print("\n" + "=" * 78)
    print("汇总")
    print("=" * 78)
    print(f"{'实现':<22}{'每表行数':>10}{'耗时s':>10}{'trace峰值MB':>14}{'RSS峰值MB':>12}")
    rows = [
        ("needs 短流水", needs_short, needs_short_trace),
        ("needs 长流水", needs_long, needs_long_trace),
        ("recompute 短流水(旧)", old_short, None),
        ("recompute 长流水(旧)", old_long, None),
    ]
    summary: list[dict] = []
    for label, r, tr in rows:
        trace_mb = (tr["traced_peak_kb"] / 1024 if tr and tr.get("traced_peak_kb") is not None else None)
        print(
            f"{label:<22}{r['check_records']:>10}{r['seconds']:>10.3f}"
            f"{(f'{trace_mb:.4f}' if trace_mb is not None else '-'):>14}"
            f"{r['rss_max_mb']:>12.1f}"
        )
        summary.append({"label": label, "measure": r, "trace": tr})

    t_short = needs_short_trace["traced_peak_kb"] or 0
    t_long = needs_long_trace["traced_peak_kb"] or 0
    print(
        f"\n[结论] needs 的 tracemalloc 峰值：短 {t_short / 1024:.3f} MB -> "
        f"长 {t_long / 1024:.3f} MB（流水放大 {args.long_rows / max(args.short_rows, 1):.0f} 倍）；"
        f"无 trace 子进程 RSS 峰值：短 {needs_short['rss_max_mb']} MB -> "
        f"长 {needs_long['rss_max_mb']} MB；"
        f"旧 recompute RSS：短 {old_short['rss_max_mb']} MB -> 长 {old_long['rss_max_mb']} MB。"
    )
    out_path = workdir / "memory-bench-result.json"
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"机器可读结果已写入：{out_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="foreman/needs 内存对照基准")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_seed = sub.add_parser("seed", help="播种一个基准数据库")
    p_seed.add_argument("--db", required=True)
    p_seed.add_argument("--rows", type=int, default=200_000, help="每张流水表的行数")
    p_seed.add_argument("--pending", type=int, default=3)

    p_mea = sub.add_parser("measure", help="测量一次查询")
    p_mea.add_argument("--db", required=True)
    p_mea.add_argument("--fn", choices=["needs", "recompute"], required=True)
    p_mea.add_argument("--trace", action="store_true",
                       help="启用 tracemalloc 测量 Python 分配峰值（会显著拖慢）")

    p_par = sub.add_parser("parity", help="对拍 needs_snapshot 与 recompute")
    p_par.add_argument("--db", required=True)

    p_all = sub.add_parser("all", help="播种短/长库并完成全部对照")
    p_all.add_argument("--workdir", default="/tmp/memory-bench")
    p_all.add_argument("--short-rows", type=int, default=2_000)
    p_all.add_argument("--long-rows", type=int, default=200_000)
    p_all.add_argument("--pending", type=int, default=3)
    p_all.add_argument("--json", action="store_true")

    args = parser.parse_args()
    if args.cmd == "seed":
        seed_database(args.db, args.rows, args.pending)
        return 0
    if args.cmd == "measure":
        measure(args.db, args.fn, trace=args.trace)
        return 0
    if args.cmd == "parity":
        parity(args.db)
        return 0
    if args.cmd == "all":
        return cmd_all(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
