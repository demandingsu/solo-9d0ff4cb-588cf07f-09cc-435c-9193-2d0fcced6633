#!/usr/bin/env python3
"""端到端实测脚本：对运行中的服务（Docker Compose 或本地 uvicorn）跑通
任务要求的两条主线：

A. 开门触发复查 + 关门不撤销 + 重新查空销项；
B. 漏报关门补登（pending 期间照常报查空）-> 矛盾补登失败、原判定不变
   -> 合法补登成功，用补齐门记录与此前全部查空重判。
另外校验“同一时刻按登记顺序”的 tie-break。

仅使用 Python 标准库，目标地址由 --base-url 指定，默认 http://127.0.0.1:8000。
用法：
    python3 scripts/e2e_demo.py
    python3 scripts/e2e_demo.py --base-url http://localhost:8000
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone


class Runner:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.passed = 0
        self.failed = 0
        self.failures: list[str] = []

    # ------------------------------------------------------------ HTTP
    def call(self, method: str, path: str, body: dict | None = None):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}
        except urllib.error.URLError as exc:
            raise SystemExit(f"无法连接 {url}：{exc.reason}。请先启动服务（docker compose up 或 uvicorn）。")

    # ------------------------------------------------------------ 断言
    def check(self, title: str, cond: bool, detail: str = ""):
        if cond:
            self.passed += 1
            print(f"  ✅ PASS | {title}")
        else:
            self.failed += 1
            self.failures.append(title)
            print(f"  ❌ FAIL | {title} {('— ' + detail) if detail else ''}")

    def step(self, n: int, title: str):
        print(f"\n── 步骤 {n:02d} · {title}")

    def ago(self, minutes: float) -> str:
        t = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        return t.isoformat()

    def hall_state(self, snap: dict, code: str) -> dict:
        return next(h for h in snap["halls"] if h["code"] == code)

    def run(self) -> int:
        print("=" * 78)
        print("闭馆巡查服务 · 端到端实测")
        print(f"目标服务: {self.base}")
        print(f"时间基准: {datetime.now(timezone.utc).isoformat()}")
        print("=" * 78)

        status, health = self.call("GET", "/api/health")
        self.check("健康检查 /api/health 返回 200", status == 200 and health.get("status") == "ok",
                   f"status={status}, body={health}")

        run = time.strftime("%m%d%H%M%S")
        a1, a2 = f"T{run}A1", f"T{run}A2"
        b1, b2 = f"T{run}B1", f"T{run}B2"
        c1, c2, e1, e2 = f"T{run}C1", f"T{run}C2", f"T{run}E1", f"T{run}E2"
        d12, d34, dc, de = f"D{run}A", f"D{run}B", f"D{run}C", f"D{run}E"

        # ============================================================ A 线
        print("\n" + "■" * 40 + " 主线 A：开门触发复查 + 关门不撤销 " + "■" * 40)
        self.step(1, f"登记展厅 {a1}/{a2} 与门 {d12}（连接两厅）")
        for code, name in [(a1, f"实测A厅-{run}"), (a2, f"实测B厅-{run}")]:
            st, body = self.call("POST", "/api/halls", {"code": code, "name": name})
            self.check(f"创建展厅 {code}", st == 201, f"{st} {body}")
        st, body = self.call("POST", "/api/doors",
                             {"code": d12, "name": "实测门A", "hall_a_code": a1, "hall_b_code": a2})
        self.check(f"创建门 {d12} 连接 {a1}-{a2}", st == 201, f"{st} {body}")

        self.step(2, "初始领班查询：两个新厅均为待查、门全关")
        st, snap = self.call("GET", "/api/foreman/halls")
        s1, s2 = self.hall_state(snap, a1), self.hall_state(snap, a2)
        self.check("初始两厅 needs_patrol=True", s1["needs_patrol"] and s2["needs_patrol"])
        self.check("初始状态均为 pending", s1["state"] == "pending" and s2["state"] == "pending",
                   f"{s1['state']}/{s2['state']}")
        dstate = next(d for d in snap["door_states_now"] if d["door_code"] == d12)
        self.check("门初始 closed", dstate["state"] == "closed", str(dstate))

        self.step(3, f"巡查员甲在 -120min 对 {a1} 报查空（门全关）→ 应生效")
        st, body = self.call("POST", "/api/checks",
                             {"hall_code": a1, "occurred_at": self.ago(120), "inspector": "巡查员-甲"})
        self.check("查空受理且判定生效", st == 201 and body.get("effective") is True, f"{st} {body}")
        st, snap = self.call("GET", "/api/foreman/halls")
        self.check(f"{a1} 查空后变为 clear", self.hall_state(snap, a1)["state"] == "clear")
        self.check(f"领班待巡列表只剩 {a2}",
                   [c for c in snap["needs_patrol_codes"] if c.startswith(f"T{run}A")] == [a2],
                   str(snap["needs_patrol_codes"]))

        self.step(4, f"-90min 开门 {d12}：{a2} 仍待查 → 整个连通区域 {{{a1},{a2}}} 重巡")
        st, body = self.call("POST", "/api/door-events",
                             {"door_code": d12, "action": "open", "occurred_at": self.ago(90),
                              "actor": "门岗-丙"})
        self.check("开门记录登记 201", st == 201, f"{st} {body}")
        st, snap = self.call("GET", "/api/foreman/halls")
        s1, s2 = self.hall_state(snap, a1), self.hall_state(snap, a2)
        self.check("开门后两厅都 needs_patrol", s1["needs_patrol"] and s2["needs_patrol"])
        self.check(f"{a1} 由 clear 变为 awaiting_recheck", s1["state"] == "awaiting_recheck", s1["state"])
        trig = [t for t in snap["triggers"] if t["door_code"] == d12][-1]
        self.check("触发记录给出整区编码与待查厅",
                   trig["fired"] and set(trig["component_codes"]) == {a1, a2}
                   and trig["pending_codes_at_trigger"] == [a2], str(trig))
        self.check("a1 依据中写明连通区域重巡且关门不撤销",
                   any("连通区域" in r and "关门也不撤销" in r for r in s1["reasons"]))

        self.step(5, f"-80min 关门 {d12}（实时补报关门，用于验证关门不撤销）")
        st, body = self.call("POST", "/api/door-events",
                             {"door_code": d12, "action": "close", "occurred_at": self.ago(80)})
        self.check("关门记录登记 201", st == 201, f"{st} {body}")
        st, snap = self.call("GET", "/api/foreman/halls")
        self.check("关门后复查标记不撤销：两厅仍待巡",
                   self.hall_state(snap, a1)["needs_patrol"]
                   and self.hall_state(snap, a2)["needs_patrol"])
        dstate = next(d for d in snap["door_states_now"] if d["door_code"] == d12)
        self.check("门当前状态已为 closed", dstate["state"] == "closed")

        self.step(6, "关门后分别对两厅重新查空 → 全部销项")
        st, b1r = self.call("POST", "/api/checks",
                            {"hall_code": a1, "occurred_at": self.ago(70), "inspector": "巡查员-甲"})
        st2, b2r = self.call("POST", "/api/checks",
                              {"hall_code": a2, "occurred_at": self.ago(60), "inspector": "巡查员-丁"})
        self.check(f"{a1} 复查查空生效", b1r.get("effective") is True, str(b1r.get("reason")))
        self.check(f"{a2} 复查查空生效", b2r.get("effective") is True, str(b2r.get("reason")))
        st, snap = self.call("GET", "/api/foreman/halls")
        self.check("A 线两厅最终均 clear",
                   self.hall_state(snap, a1)["state"] == "clear"
                   and self.hall_state(snap, a2)["state"] == "clear")

        # ============================================================ B 线
        print("\n" + "■" * 40 + " 主线 B：漏报补登 · 期间报查空 · 失败/成功重判 " + "■" * 40)
        self.step(7, f"登记补登专用厅 {b1}/{b2} 与门 {d34}")
        for code, name in [(b1, f"实测补登C厅-{run}"), (b2, f"实测补登D厅-{run}")]:
            st, body = self.call("POST", "/api/halls", {"code": code, "name": name})
            self.check(f"创建展厅 {code}", st == 201, f"{st} {body}")
        st, body = self.call("POST", "/api/doors",
                             {"code": d34, "hall_a_code": b1, "hall_b_code": b2})
        self.check(f"创建门 {d34}", st == 201, f"{st} {body}")

        self.step(8, f"-120min {b1} 查空生效；-100min 开门 {d34} 触发整区复查；"
                     f"但 -90min 的关门漏报")
        st, body = self.call("POST", "/api/checks",
                             {"hall_code": b1, "occurred_at": self.ago(120), "inspector": "巡查员-乙"})
        self.check(f"{b1} 初始查空生效", body.get("effective") is True, str(body))
        st, body = self.call("POST", "/api/door-events",
                             {"door_code": d34, "action": "open", "occurred_at": self.ago(100)})
        self.check("开门记录登记", st == 201, f"{st} {body}")

        self.step(9, "提交 -90min 漏报关门的补登申请（pending）")
        st, body = self.call("POST", "/api/backfills", {
            "door_code": d34, "action": "close", "occurred_at": self.ago(90),
            "actor": "门岗-戊", "note": "当时对讲机故障，关门事件漏报",
        })
        self.check("补登申请受理 201", st == 201, f"{st} {body}")
        bf_ok = body["backfill"]["id"]
        self.check("补登单状态 pending", body["backfill"]["status"] == "pending")

        self.step(10, f"★补登期间：巡查员乙对 {b1} 报查空（-70min）——服务照常收单")
        st, mid = self.call("POST", "/api/checks", {
            "hall_code": b1, "occurred_at": self.ago(70), "inspector": "巡查员-乙",
            "note": "补登处理中照常巡查上报",
        })
        mid_check_id = mid["check"]["id"]
        self.check("补登期间查空被正常接收 201", st == 201, f"{st} {mid}")
        self.check("按原（已生效）门记录：-70min 门仍开着，该查空暂不生效",
                   mid.get("effective") is False and "开启" in (mid.get("reason") or ""),
                   str(mid.get("reason")))

        self.step(11, "领班此时查询：先按已生效门记录判定 → B 组两厅均待巡，且挂着 pending 补登")
        st, snap = self.call("GET", "/api/foreman/halls")
        self.check(f"原判定下 {b1}/{b2} 均 needs_patrol",
                   self.hall_state(snap, b1)["needs_patrol"]
                   and self.hall_state(snap, b2)["needs_patrol"])
        self.check("快照列出 pending 补登单",
                   any(x["id"] == bf_ok for x in snap["pending_backfills"]))
        st, events = self.call("GET", "/api/door-events")
        d34_events = [e for e in events if e["door_code"] == d34]
        self.check("已生效门记录仅有 open 一条（pending 补登未写入）",
                   len(d34_events) == 1 and d34_events[0]["action"] == "open",
                   str(d34_events))

        self.step(12, "构造一条时间线矛盾的补登（-150min 补关门，早于开门）并生效 → 应失败")
        st, bad = self.call("POST", "/api/backfills", {
            "door_code": d34, "action": "close", "occurred_at": self.ago(150),
            "note": "错误的补登测试",
        })
        bf_bad = bad["backfill"]["id"]
        st, applied = self.call("POST", f"/api/backfills/{bf_bad}/apply")
        self.check("矛盾补登 apply 返回 409", st == 409, f"status={st} body={applied}")
        self.check("失败信息说明仍按原门记录判定", "补登失败" in applied.get("detail", ""),
                   str(applied))
        st, bfs = self.call("GET", "/api/backfills")
        bad_view = next(x for x in bfs if x["id"] == bf_bad)
        self.check("失败补登单标记 rejected 并记录原因",
                   bad_view["status"] == "rejected" and bool(bad_view.get("reason")))
        st, snap = self.call("GET", "/api/foreman/halls")
        self.check("补登失败后领班判定不变：B 组仍两厅待巡",
                   self.hall_state(snap, b1)["needs_patrol"]
                   and self.hall_state(snap, b2)["needs_patrol"])
        st, events = self.call("GET", "/api/door-events")
        self.check("失败补登没有写入门记录（仍只有 1 条）",
                   len([e for e in events if e["door_code"] == d34]) == 1)

        self.step(13, "★合法补登（-90min 关门）生效 → 用补齐门记录 + 此前全部查空重判")
        st, applied_ok = self.call("POST", f"/api/backfills/{bf_ok}/apply")
        self.check("合法补登 apply 返回 200", st == 200, f"status={st} body={applied_ok}")
        self.check("补登单 applied 且产生 source=backfill 的门记录",
                   applied_ok.get("backfill", {}).get("status") == "applied"
                   and applied_ok.get("door_event", {}).get("source") == "backfill",
                   str(applied_ok)[:300])
        st, checks = self.call("GET", "/api/checks")
        mid_view = next(c for c in checks if c["id"] == mid_check_id)
        self.check("重判后：补登期间那条 B1 查空变为生效（补齐的关门早于查空）",
                   mid_view["effective"] is True, str(mid_view))
        st, snap = self.call("GET", "/api/foreman/halls")
        self.check(f"重判后 {b1} 转为 clear", self.hall_state(snap, b1)["state"] == "clear",
                   self.hall_state(snap, b1)["state"])
        self.check(f"重判后只剩 {b2} 还得再巡",
                   [c for c in snap["needs_patrol_codes"] if c.startswith(f"T{run}B")] == [b2],
                   str(snap["needs_patrol_codes"]))
        dstate = next(d for d in snap["door_states_now"] if d["door_code"] == d34)
        self.check("D34 当前门状态 closed（补齐关门记录回放结果）", dstate["state"] == "closed")

        self.step(14, f"补登完成后巡查员对 {b2} 报查空 → B 组全部销项")
        st, body = self.call("POST", "/api/checks",
                             {"hall_code": b2, "occurred_at": self.ago(50), "inspector": "巡查员-丁"})
        self.check(f"{b2} 查空生效", body.get("effective") is True, str(body.get("reason")))
        st, snap = self.call("GET", "/api/foreman/needs")
        run_needs = [c for c in snap["needs_patrol_codes"] if c.startswith(f"T{run}")]
        self.check("本次实测全部 6 个厅最终均无需再巡", run_needs == [], str(run_needs))

        # ============================================================ 同刻顺序
        print("\n" + "■" * 40 + " 附加校验：同一实际时刻按登记顺序 " + "■" * 40)
        self.step(15, "两组同刻事件：check 与 close 同一时刻、登记顺序相反")
        for code, name in [(c1, f"同刻C厅-{run}"), (c2, f"同刻C副-{run}"),
                           (e1, f"同刻E厅-{run}"), (e2, f"同刻E副-{run}")]:
            self.call("POST", "/api/halls", {"code": code, "name": name})
        self.call("POST", "/api/doors", {"code": dc, "hall_a_code": c1, "hall_b_code": c2})
        self.call("POST", "/api/doors", {"code": de, "hall_a_code": e1, "hall_b_code": e2})
        self.call("POST", "/api/door-events", {"door_code": dc, "action": "open", "occurred_at": self.ago(30)})
        tie_t = self.ago(20)
        _, cc = self.call("POST", "/api/checks", {"hall_code": c1, "occurred_at": tie_t})
        self.call("POST", "/api/door-events", {"door_code": dc, "action": "close", "occurred_at": tie_t})
        st, checks = self.call("GET", "/api/checks")
        cc_view = next(x for x in checks if x["id"] == cc["check"]["id"])
        self.check("同刻先查空后关门：查空判定不生效（登记序决定先后）", cc_view["effective"] is False)

        self.call("POST", "/api/door-events", {"door_code": de, "action": "open", "occurred_at": self.ago(30)})
        tie_t2 = self.ago(19)
        self.call("POST", "/api/door-events", {"door_code": de, "action": "close", "occurred_at": tie_t2})
        _, ec = self.call("POST", "/api/checks", {"hall_code": e1, "occurred_at": tie_t2})
        st, checks = self.call("GET", "/api/checks")
        ec_view = next(x for x in checks if x["id"] == ec["check"]["id"])
        self.check("同刻先关门后查空：查空判定生效", ec_view["effective"] is True)

        # ============================================================ 汇总
        print("\n" + "=" * 78)
        print(f"实测汇总：通过 {self.passed} 项，失败 {self.failed} 项")
        if self.failures:
            print("失败项：")
            for f in self.failures:
                print(f"  - {f}")
        st, final = self.call("GET", "/api/foreman/needs")
        print(f"最终领班待巡列表（全库）: {final.get('needs_patrol_codes')}")
        print("=" * 78)
        return 1 if self.failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="闭馆巡查服务端到端实测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000",
                        help="服务地址，默认 http://127.0.0.1:8000")
    args = parser.parse_args()
    return Runner(args.base_url).run()


if __name__ == "__main__":
    sys.exit(main())
