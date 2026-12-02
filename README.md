# 闭馆巡查服务：查空生效 · 开门触发复查 · 漏报补登重判

用 **FastAPI + SQLite + Docker Compose** 实现的闭馆巡查后端。巡查员上报“查空”，
领班通过接口拿到**当前还得再巡的展厅**；系统按事件的**实际时刻**回放全部记录
（同一时刻按**登记顺序**），并完整实现“门全关查空才生效”“开门触发整个连通
区域重巡且关门不撤销”“漏报开关门可补登、补登成功后全量重判、失败维持原判定”。

启动后打开 **<http://localhost:8000/docs>** 即可在 Swagger UI 中逐接口演示；
根路径 <http://localhost:8000/> 有一个简易状态看板。

---

## 1. 快速开始（Docker Compose，推荐）

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up --build

# 看到 uvicorn 启动后：
#   演示文档 : http://localhost:8000/docs
#   状态看板 : http://localhost:8000/
#   领班接口 : http://localhost:8000/api/foreman/halls
#   健康检查 : http://localhost:8000/api/health
```

- 数据库在容器内 `/data/museum.db`，由命名卷 `museum-patrol-data` 持久化；
  首次启动自动建表并写入演示拓扑（6 厅 4 门，初始无任何记录：各厅待查、门全关）。
- 端口 `8000`；停止：`docker compose down`；清空数据重来：`docker compose down -v`
  （或调用 `POST /api/admin/reset`，body `{"confirm": true}`）。

## 2. 本地直接运行（没有 Docker 时）

需要 Python 3.11+：

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 可选：跑自动化测试（需要 pytest、httpx）
pip install pytest httpx

uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或：python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MUSEUM_DB` | `museum_patrol.db`（当前目录） | SQLite 文件路径；Compose 中为 `/data/museum.db` |
| `MUSEUM_SEED` | `1` | 模块级启动时是否播种演示拓扑（`0` 关闭） |

## 3. 从 /docs 演示的推荐路线

Swagger 中按分组操作即可；也可以直接跑无人值守的端到端脚本（纯标准库）：

```bash
# 服务在 8000 上运行时（容器或本地均可，脚本在宿主机执行）
python3 scripts/e2e_demo.py --base-url http://localhost:8000
```

脚本会创建带时间戳的独立展厅/门，自动验证两条主线并打印 48 项断言，
完整输出见 [`docs/e2e-transcript.txt`](docs/e2e-transcript.txt)。

手工 curl 最小演示（演示库已预置 A–F 六厅、D1–D4 四门；下面用一组自洽的
历史时刻，可反复执行，第 0 步会先重置）：

```bash
BASE=http://localhost:8000

# 0) 重置为干净演示拓扑（6 厅 A-F、4 门 D1-D4，无任何记录：各厅待查、门全关）
curl -s -X POST $BASE/api/admin/reset -H 'Content-Type: application/json' \
  -d '{"confirm": true}'

# 1) 初始：领班拿到 6 个待巡厅 [A,B,C,D,E,F]
curl -s $BASE/api/foreman/needs

# 2) 09:00 A 厅查空（D1 全关）-> 生效，A 销项，待巡变为 [B,C,D,E,F]
curl -s -X POST $BASE/api/checks -H 'Content-Type: application/json' \
  -d '{"hall_code":"A","occurred_at":"2026-12-01T09:00:00+00:00","inspector":"甲"}'

# 3) 09:10 打开 D1（A-B）。D1-D2-D3 把 A/B/C/D 连成同一拓扑连通区域，
#    其中 B/C/D 仍待查 -> 整个 {A,B,C,D} 重巡，A 由 clear 变回 awaiting_recheck
curl -s -X POST $BASE/api/door-events -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"open","occurred_at":"2026-12-01T09:10:00+00:00","actor":"门岗丙"}'
curl -s $BASE/api/foreman/needs

# 4) 09:30 巡查员对 A 报查空：09:20 的关门漏报尚未补登，已生效门记录里 D1 仍开，
#    本条查空被收单但判定不生效（记录保留，补登后会自动重判）
curl -s -X POST $BASE/api/checks -H 'Content-Type: application/json' \
  -d '{"hall_code":"A","occurred_at":"2026-12-01T09:30:00+00:00","inspector":"甲"}'

# 5) 补登 09:20 漏报的 D1 关门（pending；此刻领班查询仍只按已生效门记录判定）
curl -s -X POST $BASE/api/backfills -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"close","occurred_at":"2026-12-01T09:20:00+00:00","note":"对讲机故障漏报"}'
#    用上一步返回的 backfill.id 生效（重置后首个补登单 id 为 1）：
curl -s -X POST $BASE/api/backfills/1/apply

# 6) 重判结果：补齐的 09:20 关门早于 09:30 查空 -> A 的那条查空变为生效、A 销项；
#    链上剩 B,C,D 待巡；另一连通块 E,F 从未查空，仍在待巡列表
curl -s $BASE/api/foreman/needs
curl -s $BASE/api/checks | python3 -m json.tool | grep -E '"(id|hall_code|effective)"' | head -30

# 7) 补登失败示例：在开门时刻之前（08:00）补一条关门，时间线矛盾 -> HTTP 409，
#    补登单 rejected，门记录与领班判定保持不变
curl -s -i -X POST $BASE/api/door-events/backfill -H 'Content-Type: application/json' \
  -d '{"door_code":"D1","action":"close","occurred_at":"2026-12-01T08:00:00+00:00"}'
```

> 时间戳也可以不传（默认服务器当前时刻）；补登必须显式给出漏报事件的**实际时刻**。
> 同一时刻的事件用相同 ISO 时间即可，系统按全局登记序号 `reg_seq` 定先后。

## 4. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 中文状态看板（HTML） |
| GET | `/docs` | Swagger 演示文档 |
| GET | `/api/health` | 健康检查 |
| POST | `/api/halls` | 登记展厅（初始即待查） |
| GET | `/api/halls` | 展厅列表 |
| POST | `/api/doors` | 登记门，指定 `hall_a_code`/`hall_b_code`（门连着哪两个厅） |
| GET | `/api/doors` | 门列表（含两端编码） |
| POST | `/api/door-events` | 实时上报开关门（立即作为已生效门记录） |
| GET | `/api/door-events` | 开关门记录（按实际时刻+登记序） |
| POST | `/api/checks` | 巡查员报查空（始终收单；返回本次是否生效） |
| GET | `/api/checks` | 查空记录及回放后的生效结论 |
| POST | `/api/backfills` | 提交补登申请（`pending`，不改变当前判定） |
| GET | `/api/backfills` | 补登单列表 |
| POST | `/api/backfills/{id}/apply` | 校验并生效补登；失败驳回（409），原判定不变 |
| POST | `/api/backfills/{id}/cancel` | 取消 pending 补登单 |
| POST | `/api/door-events/backfill` | 一步式补登（申请+生效；失败 409 且不写门记录） |
| GET | `/api/foreman/needs` | **领班极简接口：还得再巡的展厅编码**（流式归并回放，峰值内存不随流水条数增长；响应格式不变） |
| GET | `/api/foreman/halls` | 领班完整快照（每厅状态/依据、门状态、查空判定、触发链、pending 补登） |
| POST | `/api/admin/reset` | 演示重置（需 `{"confirm": true}`） |

## 5. 判定语义（实现口径）

1. **统一时间线**：开关门记录与查空记录共用全局单调登记序号 `reg_seq`；
   每条记录带实际时刻 `occurred_us`（UTC 微秒）。回放排序键为
   `(occurred_us, reg_seq)` —— 先按实际时刻，同一时刻按登记顺序。
   见 [`app/adjudication.py`](app/adjudication.py) 的 `recompute()`。
2. **初始状态**：所有展厅 `needs_patrol=true`（`pending`），所有门 `closed`。
3. **查空生效条件**：回放至该查空的逻辑位置时，该厅所有关联门均为关闭；
   否则该条查空标记 `effective=false` 并记录原因，且不改变待巡状态。
   查空记录永远保留，补登重判时会重新计算其结论。
4. **开门触发复查**：每条 `open` 记录回放后，取该门在“门—厅拓扑图”中的
   **静态连通分量**（门表的每条边就是“门连着的两个厅”，BFS 求分量）。
   若分量内任一厅此刻仍需巡查，则分量内**所有厅**置为待巡（`awaiting_recheck`），
   并在快照 `triggers` 与各厅 `reasons` 中留下触发依据。
5. **关门不撤销**：`close` 只把该门状态置为关闭，不清除任何复查标记；
   只有之后在“全部门关闭”的时刻收到对该厅的生效查空，才会销项。
6. **补登与重判**：
   - `POST /api/backfills` 只创建 `pending` 补登单，**不写** `door_events`，
     所以领班查询仍严格按已生效门记录判定；补登期间查空照常受理。
   - `apply` 时做确定性时间线校验：把候选事件放回其实际时刻位置，
     用既有记录折叠出此前门状态，要求 `open` 前为 closed、`close` 前为 open，
     并拒绝同一门/动作/时刻的重复记录。校验失败 → 补登单 `rejected`（留原因）、
     返回 409、不新增门记录，查询结论与原门记录完全一致。
   - 校验通过 → 写入 `source='backfill'` 的门记录并把补登单置 `applied`；
     此后任何领班查询都从全部 `door_events` + 全部 `check_records` 全量回放，
     等价于“用补齐的门记录及此前收到的全部查空重判”。

> 口径说明：题目中“相通的厅 / 连通区域”按门表定义的**拓扑连通分量**实现
> （门是否关闭不改变“这扇门连着哪两个厅”的拓扑关系；开门是触发时机，
> 开关状态用于查空生效判定）。若业务上希望只按“当前开着的门”做动态连通，
> 只需调整 `app/adjudication.py` 中开门分支的分量计算（约 10 行），
> 测试 `test_static_component_propagates_transitively` 锁定了当前口径。

## 6. 测试、内存对照与实测

```bash
# 单元/接口测试（23 个用例，FastAPI TestClient + 临时 SQLite）
pip install pytest httpx
python -m pytest tests/ -v
# 最近一次结果：23 passed，见 docs/pytest-transcript.txt

# 对运行中的服务做 48 项端到端断言
python3 scripts/e2e_demo.py --base-url http://localhost:8000
# 最近一次结果：通过 48 / 失败 0，见 docs/e2e-transcript.txt
```

### 6.1 `/api/foreman/needs` 的内存对照（短流水 vs 长流水）

领班极简接口已改为**流式二路归并回放**（`app/adjudication.py` 的
`needs_snapshot`）：展厅 / 门 / pending 补登为固定小集合常驻；
开关门与查空两条流水各走 `(occurred_us, reg_seq)` 覆盖索引游标，
Python 侧只保留两行当前记录归并，不装载历史记录、判定明细与依据链。
待巡清单与 pending 列表在同一个 `BEGIN` 快照事务中生成；数据库启用
WAL，回放期间门岗 / 巡查员的上报可并发提交，新入账记录对本次查询
不可见、留到下次查询。

```bash
# 一键播种短/长库并对照（标准库 + app 包，无需 fastapi）
python3 scripts/memory_bench.py all
# 或分步：seed / measure / parity，见脚本 --help
```

最近一次实测（本机 Python 3.11 + 锁定依赖；拓扑固定 6 厅 4 门、
3 张 pending 补登；短库每表 2 千行、长库每表 20 万行，流水放大 100 倍）：

| 实现 / 场景 | 每表行数 | 耗时 | tracemalloc Python 峰值 | 子进程 RSS 峰值 |
| --- | ---: | ---: | ---: | ---: |
| 新 `needs_snapshot` · 短流水 | 2,000 | 0.025 s | **0.021 MB** | 15.4 MB |
| 新 `needs_snapshot` · 长流水 | 200,000 | 2.40 s | **0.021 MB** | 17.4 MB |
| 旧 `recompute`（改动前 /needs 全量回放）· 短 | 2,000 | 0.139 s | — | 22.8 MB |
| 旧 `recompute` · 长 | 200,000 | 14.6 s | — | **695.7 MB** |

即：展厅 / 门 / pending 数量不变时，`/api/foreman/needs` 的 Python
峰值内存不随两条流水条数增长；同一长库上 `needs_snapshot` 与
`recompute` 的待巡编码列表、计数、pending 列表逐字段一致
（`memory_bench.py parity` 与 `tests/test_needs_streaming.py` 的
5 组随机时间线对拍锁定）。完整原始输出见
[`docs/memory-bench.txt`](docs/memory-bench.txt)。

### 6.2 回放期间并发上报自测

```bash
# 先用长流水库启动服务（或直接用 memory_bench seed 的库）
python3 scripts/memory_bench.py seed --db /tmp/conc.db --rows 100000
MUSEUM_DB=/tmp/conc.db uvicorn app.main:app --host 127.0.0.1 --port 8012
# 另一个终端：
python3 scripts/replay_concurrency_check.py --base-url http://127.0.0.1:8012
```

脚本（纯标准库）在持续 `GET /api/foreman/needs` 的同时多线程上报
开关门与查空，断言所有上报 201、needs 响应格式不变；并用多组
“先查空销项、在途查询期间开门”的探针验证快照隔离——在途查询返回
旧判定（该厅不出现），下一次查询反映整区重巡。最终代码的温和并发
实测（每表 4 万行、2 读 2 写、6 组探针）见
[`docs/replay-concurrency.txt`](docs/replay-concurrency.txt)（6/6
捕获在途旧快照、零失败、服务 RSS 约 60 MB）；10 万行/表长流水的
6/6 探针补充记录见
[`docs/replay-concurrency-long-100k.txt`](docs/replay-concurrency-long-100k.txt)。
本轮在自测中还修复了高并发下 FastAPI 同步依赖跨线程使用 SQLite 的
500 问题（`connect(check_same_thread=False)`）与已填充库重置的循环
外键 500 问题，详见 [`DELIVERY.md`](DELIVERY.md)。

交付说明（实现细节、实测过程与未完成项）见 [`DELIVERY.md`](DELIVERY.md)。

## 7. 目录结构

```
app/
  main.py          FastAPI 应用、路由、中文看板、异常处理
  schemas.py       请求模型（含 /docs 字段说明）
  db.py            SQLite schema、连接（WAL / 跨线程交接）、全局登记序号、演示拓扑播种、重置
  adjudication.py  事件回放 / 全量重判 recompute（完整快照）；needs_snapshot 流式有界内存版（/api/foreman/needs）
  service.py       用例层：登记、补登状态机与时间线校验
  timeutil.py      实际时刻解析与排序键
scripts/
  e2e_demo.py                   标准库端到端实测脚本（48 项断言）
  memory_bench.py                /api/foreman/needs 短/长流水内存对照与判定对拍
  replay_concurrency_check.py    长流水回放期间并发上报 + 快照隔离探针（标准库）
tests/
  test_adjudication.py        12 个规则/接口测试
  test_needs_streaming.py     11 个流式内存 / 随机对拍 / 并发 / 重置回归测试
  conftest.py
Dockerfile        python:3.12-slim + uvicorn，含 HEALTHCHECK
docker-compose.yml  服务 + 命名卷 + 端口 + 健康检查
requirements.txt  固定版本依赖
docs/             实测记录（pytest / e2e / 内存对照 / 并发自测原始输出）
```
