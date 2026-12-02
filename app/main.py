"""FastAPI 入口：闭馆巡查「查空 / 开门触发复查 / 补登重判」服务。

启动（Docker Compose）：
    docker compose up --build
然后浏览器打开 http://localhost:8000/docs 即可在线演示。

本地开发：
    pip install -r requirements.txt
    uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Iterator

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from . import __version__, service
from .adjudication import recompute
from .db import DB_PATH, connect, init_db
from .schemas import (
    BackfillCreate,
    CheckCreate,
    DoorCreate,
    DoorEventCreate,
    HallCreate,
    ResetRequest,
)

TAGS_MASTER = "1. 基础数据（展厅 / 门）"
TAGS_DOOR = "2. 开关门记录（实时登记）"
TAGS_CHECK = "3. 查空记录（巡查员上报）"
TAGS_BACKFILL = "4. 漏报补登（申请 / 生效 / 失败）"
TAGS_FOREMAN = "5. 领班查询（还得再巡的展厅）"
TAGS_ADMIN = "6. 演示管理"

ROOT_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>闭馆巡查 · 查空与复查判定</title>
<style>
  body{font-family:-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#f4f6f8;color:#1f2933}
  header{background:#0f3d56;color:#fff;padding:20px 28px}
  header h1{margin:0 0 6px;font-size:22px}
  header p{margin:0;opacity:.85;font-size:14px}
  main{max-width:980px;margin:24px auto;padding:0 16px}
  .cards{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}
  .card{background:#fff;border-radius:10px;padding:16px 18px;box-shadow:0 1px 3px rgba(0,0,0,.08);flex:1;min-width:150px}
  .card .n{font-size:28px;font-weight:700;color:#0f3d56}
  .card .l{font-size:13px;color:#52606d;margin-top:4px}
  table{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 1px 3px rgba(0,0,0,.08)}
  th,td{padding:10px 12px;text-align:left;border-bottom:1px solid #eef1f4;font-size:14px}
  th{background:#e8eef3;color:#334e68}
  .badge{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px}
  .b-pending{background:#fff3cd;color:#8a6100}
  .b-recheck{background:#fde2e1;color:#9b1c1c}
  .b-clear{background:#d3f9d8;color:#1b5e20}
  .a{display:inline-block;margin-right:12px;margin-top:8px}
  a.btn{display:inline-block;padding:10px 18px;border-radius:8px;background:#1279c2;color:#fff;text-decoration:none;font-size:14px}
  a.btn.secondary{background:#52606d}
  code{background:#eef1f4;padding:1px 6px;border-radius:4px}
  .note{font-size:13px;color:#52606d;line-height:1.7}
</style>
</head>
<body>
<header>
  <h1>闭馆巡查 · 查空 / 开门触发复查 / 补登重判</h1>
  <p>FastAPI + SQLite · 判定按实际时刻排序，同刻按登记顺序 · <a href="/docs" style="color:#9fd3ff">在 /docs 在线演示接口</a> · <a href="/redoc" style="color:#9fd3ff">ReDoc</a></p>
</header>
<main>
  <div style="margin:8px 0 16px">
    <a class="btn" href="/docs">打开 Swagger /docs 演示</a>
    <a class="btn secondary" href="/api/foreman/halls">领班查询 JSON</a>
    <a class="btn secondary" href="/api/health">健康检查</a>
    <button class="btn secondary" onclick="load()">刷新状态</button>
  </div>
  <div class="cards" id="cards"><div class="card"><div class="n">…</div><div class="l">加载中</div></div></div>
  <table>
    <thead><tr><th>展厅</th><th>名称</th><th>状态</th><th>当前开启的门</th><th>最近生效查空</th></tr></thead>
    <tbody id="rows"></tbody>
  </table>
  <p class="note">
    规则：初始各厅待查、门全关；查空仅在该厅全部门关闭时生效；开门后其连通区域内若仍有待查厅，
    整个连通区域标记重巡，关门不撤销；漏报开关门可补登，补登成功后用补齐的门记录与全部历史查空重判，
    补登失败则维持原判定。完整端到端实测脚本：<code>python3 scripts/e2e_demo.py --base-url http://localhost:8000</code>
  </p>
</main>
<script>
const STATE_LABEL = {pending:['初始待查','b-pending'], awaiting_recheck:['等待复查','b-recheck'], clear:['查空通过','b-clear']};
async function load(){
  const r = await fetch('/api/foreman/halls'); const d = await r.json();
  document.getElementById('cards').innerHTML = `
    <div class="card"><div class="n">${d.counts.halls}</div><div class="l">展厅总数</div></div>
    <div class="card"><div class="n" style="color:#9b1c1c">${d.needs_patrol_count}</div><div class="l">还得再巡的展厅</div></div>
    <div class="card"><div class="n">${d.counts.doors}</div><div class="l">门</div></div>
    <div class="card"><div class="n">${d.counts.door_events}</div><div class="l">已生效开关门记录</div></div>
    <div class="card"><div class="n">${d.counts.check_records}</div><div class="l">查空记录</div></div>
    <div class="card"><div class="n">${d.counts.pending_backfills}</div><div class="l">待处理补登单</div></div>`;
  document.getElementById('rows').innerHTML = d.halls.map(h => {
    const [label, cls] = STATE_LABEL[h.state] || [h.state, 'b-pending'];
    const doors = h.open_doors_now.map(x=>x.code).join(', ') || '—';
    return `<tr><td><code>${h.code}</code></td><td>${h.name}</td>
      <td><span class="badge ${cls}">${label}</span></td>
      <td>${doors}</td><td>${h.last_effective_check_at || '—'}</td></tr>`;
  }).join('');
}
load();
</script>
</body>
</html>
"""


def create_app(db_path: str | None = None, seed: bool = True) -> FastAPI:
    """构造应用。``db_path`` 主要给测试注入临时数据库；默认读环境变量。"""
    app = FastAPI(
        title="闭馆巡查服务：查空与复查判定",
        version=__version__,
        description=(
            "闭馆后巡查员上报查空，领班通过本接口获取**还得再巡的展厅**。\n\n"
            "核心规则：\n"
            "1. 初始各厅待查、所有门关闭；\n"
            "2. 所有记录按**实际时刻**排序判定，同一时刻按**登记顺序**（全局 reg_seq）；\n"
            "3. 查空仅在该厅关联门**全部关闭**时生效；\n"
            "4. 开门后，若该门所属连通区域内仍有待查厅，**整个连通区域重巡**，关门不撤销；\n"
            "5. 漏报开关门可补登：pending 补登不影响当前判定；apply 成功后按补齐的门记录与"
            "此前全部查空**全量重判**；补登失败维持原门记录判定。\n\n"
            "Docker Compose 启动后从 <code>/docs</code> 开始演示。"
        ),
        openapi_tags=[
            {"name": TAGS_MASTER, "description": "展厅与门（门记录连着哪两个厅）的登记与查询"},
            {"name": TAGS_DOOR, "description": "开关门实时记录，登记即生效"},
            {"name": TAGS_CHECK, "description": "巡查员查空上报，收单留痕，是否生效由引擎判定"},
            {"name": TAGS_BACKFILL, "description": "漏报事件补登：申请 → 校验生效 / 失败驳回"},
            {"name": TAGS_FOREMAN, "description": "领班接口：还得再巡的展厅与完整判定快照"},
            {"name": TAGS_ADMIN, "description": "演示环境重置"},
        ],
    )
    app.state.db_path = db_path or DB_PATH

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 导入即建表 + 播种，保证 TestClient 与 uvicorn 直接启动都可用。
    init_db(app.state.db_path, seed=seed)

    @app.exception_handler(service.ApiError)
    async def api_error_handler(_request: Request, exc: service.ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.message, "details": exc.details},
        )

    def get_db() -> Iterator[sqlite3.Connection]:
        connection = connect(app.state.db_path)
        try:
            yield connection
        finally:
            connection.close()

    # ------------------------------------------------------------ 页面 / 健康

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index() -> str:
        return ROOT_HTML

    @app.get("/api/health", tags=[TAGS_FOREMAN], summary="健康检查")
    def health() -> dict[str, Any]:
        return {"status": "ok", "service": "museum-patrol", "version": __version__,
                "db": app.state.db_path}

    # ------------------------------------------------------------ 基础数据

    @app.post("/api/halls", tags=[TAGS_MASTER], status_code=201,
              summary="登记一个展厅（新展厅初始即为待查）")
    def create_hall(body: HallCreate, conn: sqlite3.Connection = Depends(get_db)) -> dict:
        return service.create_hall(conn, body.code, body.name)

    @app.get("/api/halls", tags=[TAGS_MASTER], summary="展厅列表")
    def get_halls(conn: sqlite3.Connection = Depends(get_db)) -> list[dict]:
        return service.list_halls(conn)

    @app.post("/api/doors", tags=[TAGS_MASTER], status_code=201,
              summary="登记一扇门，并指明它连着哪两个展厅")
    def create_door(body: DoorCreate, conn: sqlite3.Connection = Depends(get_db)) -> dict:
        return service.create_door(
            conn, body.code, body.name, body.hall_a_code, body.hall_b_code
        )

    @app.get("/api/doors", tags=[TAGS_MASTER], summary="门列表（含两端展厅编码与当前状态）")
    def get_doors(conn: sqlite3.Connection = Depends(get_db)) -> list[dict]:
        return service.list_doors(conn)

    # ------------------------------------------------------------ 开关门记录

    @app.post("/api/door-events", tags=[TAGS_DOOR], status_code=201,
              summary="上报一条开关门记录（实时登记，立即作为已生效门记录）")
    def post_door_event(body: DoorEventCreate, conn: sqlite3.Connection = Depends(get_db)) -> dict:
        event = service.register_door_event(
            conn, body.door_code, body.action, body.occurred_at, body.actor, body.note
        )
        snapshot = recompute(conn)
        return {
            "door_event": event,
            "message": "开关门记录已登记并生效；领班快照已按最新时间线重判。",
            "needs_patrol_codes": snapshot["needs_patrol_codes"],
        }

    @app.get("/api/door-events", tags=[TAGS_DOOR], summary="开关门记录（按实际时刻+登记序）")
    def get_door_events(conn: sqlite3.Connection = Depends(get_db)) -> list[dict]:
        return service.list_door_events(conn)

    # ------------------------------------------------------------ 查空记录

    @app.post("/api/checks", tags=[TAGS_CHECK], status_code=201,
              summary="巡查员上报查空（任何时候都可报；是否生效按门状态回放判定）")
    def post_check(body: CheckCreate, conn: sqlite3.Connection = Depends(get_db)) -> dict:
        check = service.register_check(
            conn, body.hall_code, body.occurred_at, body.inspector, body.note
        )
        verdict = recompute(conn)
        item = next(c for c in verdict["checks"] if c["id"] == check["id"])
        return {
            "check": check,
            "effective": item["effective"],
            "reason": item["reason"],
            "message": (
                "查空已收单；该记录在判定时间线上"
                + ("生效（厅门全关）。" if item["effective"] else "暂不生效（当时有门开启），记录保留并参与后续重判。")
            ),
            "needs_patrol_codes": verdict["needs_patrol_codes"],
        }

    @app.get("/api/checks", tags=[TAGS_CHECK],
             summary="查空记录列表（含全量回放后的生效/不生效结论）")
    def get_checks(conn: sqlite3.Connection = Depends(get_db)) -> list[dict]:
        return recompute(conn)["checks"]

    # ------------------------------------------------------------ 补登

    @app.post("/api/backfills", tags=[TAGS_BACKFILL], status_code=201,
              summary="提交漏报开关门补登申请（pending，尚不改变领班判定）")
    def post_backfill(body: BackfillCreate, conn: sqlite3.Connection = Depends(get_db)) -> dict:
        bf = service.create_backfill(
            conn, body.door_code, body.action, body.occurred_at, body.actor, body.note
        )
        return {
            "backfill": bf,
            "message": "补登申请已受理（pending）。在此期间巡查员仍可正常报查空；"
                       "领班查询仍按已生效门记录判定。调用 /apply 校验通过后才补齐门记录并重判。",
        }

    @app.get("/api/backfills", tags=[TAGS_BACKFILL], summary="补登单列表")
    def get_backfills(conn: sqlite3.Connection = Depends(get_db)) -> list[dict]:
        return service.list_backfills(conn)

    @app.post("/api/backfills/{backfill_id}/apply", tags=[TAGS_BACKFILL],
              summary="生效补登：时间线校验通过则写入门记录并全量重判；失败则驳回且原判定不变")
    def apply_backfill(backfill_id: int, conn: sqlite3.Connection = Depends(get_db)) -> dict:
        result = service.apply_backfill(conn, backfill_id)
        snapshot = recompute(conn)
        return {
            **result,
            "message": "补登成功：已用补齐的门记录与此前收到的全部查空重新判定。",
            "foreman": snapshot,
        }

    @app.post("/api/backfills/{backfill_id}/cancel", tags=[TAGS_BACKFILL],
              summary="取消待处理补登单")
    def cancel_backfill(backfill_id: int, conn: sqlite3.Connection = Depends(get_db)) -> dict:
        return service.cancel_backfill(conn, backfill_id)

    @app.post("/api/door-events/backfill", tags=[TAGS_BACKFILL], status_code=201,
              summary="一步式补登：提交并立即校验生效（失败返回 409，不写门记录）")
    def backfill_once(body: BackfillCreate, conn: sqlite3.Connection = Depends(get_db)) -> dict:
        bf = service.create_backfill(
            conn, body.door_code, body.action, body.occurred_at, body.actor, body.note
        )
        try:
            result = service.apply_backfill(conn, bf["id"])
        except service.ApiError:
            # 失败时补登单已被标记 rejected；把驳回信息一并返回。
            raise
        snapshot = recompute(conn)
        return {
            **result,
            "message": "补登成功并已重判。",
            "needs_patrol_codes": snapshot["needs_patrol_codes"],
        }

    # ------------------------------------------------------------ 领班查询

    @app.get("/api/foreman/needs", tags=[TAGS_FOREMAN],
             summary="领班极简接口：当前还得再巡的展厅编码列表")
    def foreman_needs(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
        snap = recompute(conn)
        return {
            "generated_at": snap["generated_at"],
            "needs_patrol_codes": snap["needs_patrol_codes"],
            "needs_patrol_count": snap["needs_patrol_count"],
            "pending_backfills": snap["pending_backfills"],
        }

    @app.get("/api/foreman/halls", tags=[TAGS_FOREMAN],
             summary="领班完整快照：每个厅的待巡状态、依据、门状态、查空判定与触发记录")
    def foreman_halls(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
        return recompute(conn)

    # ------------------------------------------------------------ 演示管理

    @app.post("/api/admin/reset", tags=[TAGS_ADMIN],
              summary="清空数据并恢复初始演示拓扑（需 confirm=true）")
    def admin_reset(body: ResetRequest, conn: sqlite3.Connection = Depends(get_db)) -> dict:
        return service.reset_demo(conn, body.confirm)

    return app


# 模块级应用：uvicorn app.main:app
# 播种开关由 MUSEUM_SEED 控制（Compose 中置 1；测试用 create_app 注入临时库）。
app = create_app(seed=os.environ.get("MUSEUM_SEED", "1") != "0")
