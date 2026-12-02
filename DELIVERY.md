# 交付报告（第二轮）：`/api/foreman/needs` 内存收敛与并发一致性

- 任务：领班只查待巡清单（`GET /api/foreman/needs`）时，旧实现仍把
  历史开关门记录、查空记录与全部判定明细装入内存。要求在**沿用原判定
  与响应格式**的前提下降低该接口内存：展厅 / 门 / 待处理补登数量不变时，
  查询的 Python 峰值内存不随开关门、查空流水条数增长；补登与迟报仍按
  实际时刻判定、同刻按登记顺序；待巡清单与 pending 补登列表来自开始
  取数时同一份已提交数据；回放期间门岗 / 巡查员仍能完成上报，期间入账
  的记录留到下次查询；用 Docker Compose 启动并在 `/docs` 演示；完工前
  对照短 / 长流水内存、自测补登与回放期间上报，并写清实现、实测与
  未完成项。
- 位置：`/workspace`（git 仓库 `main`；本轮未执行 git commit——用户
  未要求提交）。
- 结论：**23/23 自动化测试通过（原 12 + 新增 11）；对最终代码的真实
  uvicorn 服务 48/48 端到端断言通过；README 演示序列 17/17 核对通过；
  短（4 千行）/ 长（40 万行）流水对照中，`/needs` 的 tracemalloc
  Python 分配峰值恒定 0.021 MB、子进程 RSS 15.4→17.4 MB，而旧全量
  回放长流水 RSS 峰值 695.7 MB；随机时间线（含同刻批次、pending /
  applied / rejected 补登）下新流式实现与旧 `recompute` 的待巡列表、
  pending 列表乃至每条查空的 effective/reason 逐字一致；两轮真实
  HTTP 并发自测共 12/12 组快照探针捕获“在途旧快照、下次查询可见”，
  所有并发上报 201、服务端零 5xx。**
- 沙箱限制（与首轮相同，见第 6 节）：本环境无 Docker 守护进程 / 任何
  容器运行时、禁止 user namespace、uid=1001 无 root，**无法在此实际
  执行 `docker compose up`**；已用“锁定依赖 + 与 Docker CMD 完全相同
  的 uvicorn 命令 + `/docs` 实测 + Compose YAML 结构校验”做等价验证，
  容器级验收需在有 Docker 的环境执行一次。

---

## 1. 问题定位

旧版 `foreman_needs` 直接调用 `adjudication.recompute(conn)` 再取 4 个
字段。`recompute` 为生成完整快照做了以下**与极简接口无关**的内存装载：

1. `SELECT *` 把全部 `door_events`、`check_records` 读成 `sqlite3.Row`
   并逐行 `dict(...)` 物化为两个列表（随流水线性增长）；
2. 再把每行包成 `(occurred_us, reg_seq, kind, dict)` 元组构造统一
   `timeline` 并排序（流水 × 额外引用）；
3. 回放后还构造 `check_verdict`（每条查空一条）、`hall_reasons`
   （每个触发 / 生效事件一条中文字符串）、`triggers`、以及
   `check_views` / `door_event_views` 等全量响应视图。

实测旧路径（Python 3.11，fastapi 0.165.0）：每表 5 万行（合计 10 万
流水）时 `recompute` tracemalloc 峰值 **166.9 MB**、进程 RSS
**354.7 MB**；每表 20 万行（合计 40 万）时 RSS 峰值 **695.7 MB**、
耗时 14.6 s。领班一次只需要“待巡编码 + pending 补登”，这些明细全部
是浪费。

## 2. 已实现的改动

### 2.1 流式有界回放 `needs_snapshot()`（`app/adjudication.py`）

新增 `needs_snapshot(conn, *, target_check_id=None)`，成为
`/api/foreman/needs` 的实现：

- **只常驻小集合**：`load_topology()` 一次性加载展厅、门（题目约定
  数量不变），构建 `hall_by_id / door_by_id / doors_by_hall` 与
  门—厅静态连通分量 `component_of`（BFS，与原逻辑同一函数抽出）；
  `needs[hid]`、`door_is_open[did]` 两个布尔字典 + pending 补登视图
  （仅 8 个响应字段）。
- **两条有序覆盖索引游标二路归并**：门流水按
  `(occurred_us, reg_seq, door_id, action)` 覆盖索引
  `idx_door_events_replay_order` 顺序扫描，查空流水按
  `(occurred_us, reg_seq, hall_id)` 覆盖索引
  `idx_checks_replay_order` 顺序扫描（`EXPLAIN QUERY PLAN` 确认
  `SCAN ... USING COVERING INDEX`，无排序、无回表）。Python 侧只
  保留两路各**一行当前记录**，手工按 `(occurred_us, reg_seq)` 归并，
  不构造 timeline、不物化 dict 列表、不保存判定明细 / 依据链。
  `reg_seq` 是开关门与查空共用的全局唯一登记序号，故排序键在整条
  时间线上无并列，归并顺序与旧 `timeline.sort(key=(us, reg_seq))`
  完全等价——**补登（过去实际时刻 + 最大 reg_seq）与迟报都回到其
  实际时刻位置，同刻按登记顺序**。
- **判定规则逐行对齐**：open → 置门开、求静态分量、分量内任一厅
  `needs=True` 则整区置待巡（粘性）；close → 仅置门关；check →
  该厅关联门在回放点全关才 `needs[hall]=False`。不产生
  reasons/triggers/verdicts，但对 `target_check_id`（供
  `POST /api/checks` 回显）会在恰好回放至该查空时记录与
  `recompute` **逐字相同**的 `(effective, reason)`（含未关门编码
  顺序与中文文案）。
- **响应格式不变**：返回仍是
  `{generated_at, needs_patrol_codes, needs_patrol_count,
  pending_backfills}`，pending 元素仍是
  `{id, door_id, door_code, action, occurred_at, status, actor, note}`
  8 键；编码按 halls `ORDER BY id` 收集，与旧
  `needs_codes = [h["code"] for h in hall_views if ...]` 同序。
  带 `target_check_id` 时额外的 `_target_check_verdict` 私有键只在
  写接口内 `pop`，HTTP `/needs` 永远是固定 4 字段（有测试断言键集合）。
- `recompute()` 改为复用 `load_topology()`，回放与视图逻辑一行未改，
  继续服务 `/api/foreman/halls`、`GET /api/checks` 与补登 apply 的
  完整 `foreman` 快照。

写接口也改用流式引擎以消除长流水下的写后全量回放：
`POST /api/door-events` 与一步式 `POST /api/door-events/backfill`
用 `needs_snapshot()` 取 `needs_patrol_codes`；`POST /api/checks`
用 `needs_snapshot(..., target_check_id=新查空id)` 一次归并同时拿到
本条生效结论 / 原因与当前待巡列表，响应字段与文案保持不变。

### 2.2 一致性与并发（`app/db.py`、`app/main.py`）

- **单一快照事务**：`needs_snapshot` 在函数开始执行
  `BEGIN`（若调用方已在事务中则复用），拓扑、pending、两条游标全部
  处于同一读事务，结束 `COMMIT`、异常 `ROLLBACK`。因此“待巡清单”
  与“待处理补登列表”来自**开始取数时同一份已提交数据**；SQLite
  读事务的快照在首读时固定，回放期间其他连接提交的记录对本次查询
  不可见，自然留到下一次查询。
- **启用 WAL**：`SCHEMA_SQL` 首条 `PRAGMA journal_mode=WAL;`
  （对已有卷库也会在启动 `create_schema` 时幂等生效）。WAL 下读
  回放不阻塞写提交、写提交不阻塞读，配合既有
  `busy_timeout=30000`，保证回放期间门岗 / 巡查员上报可并发完成。
- **修复跨线程连接亲和性（自测中发现的真实 500）**：FastAPI 对同步
  生成器依赖 `get_db` 的 `__enter__`（建连）与同步端点（使用连接）
  可能调度到 anyio 线程池的不同工作线程，连接还可能在另一线程关闭；
  SQLite 默认 `check_same_thread=True` 会抛
  `ProgrammingError: SQLite objects created in a thread...`，
  高并发下约 12% 请求 500（已用并发脚本复现并定位到
  `fastapi/concurrency.py:37 contextmanager_in_threadpool` 的
  `run_in_threadpool(cm.__enter__)`）。由于每请求独占自己的连接、
  不存在同一连接被多线程并发使用，`db.connect()` 改为
  `sqlite3.connect(..., check_same_thread=False)` 是安全的标准做法；
  新增跨线程交接测试与 6 线程 × 25 轮的真实 HTTP 并发测试锁定。
- **修复已填充库的重置 500（自测中发现的既有潜伏缺陷）**：
  `door_events.backfill_id → backfills.id` 与
  `backfills.applied_event_id → door_events.id` 构成循环外键；
  `PRAGMA foreign_keys=ON` 下 `DROP TABLE door_events` 会隐式删行
  并做外键校验，被已 applied 补登单引用而报
  `FOREIGN KEY constraint failed`（旧测试只重置近乎空的库故未
  暴露；README 演示第 0 步在用过的库上会踩中）。`reset_all()`
  现在在该连接上先 `PRAGMA foreign_keys=OFF` 再 DROP / 重建
  （连接级开关，请求连接响应后即关闭，不影响其他连接），并新增
  “含 applied/rejected 补登的库重置”回归测试。

### 2.3 新增测试与实测脚本

- `tests/test_needs_streaming.py`（新增，11 个用例）：
  1. HTTP `/needs` 响应键集合 / 字段形状与 `/foreman/halls` 子集一致，
     且覆盖 pending→期间查空→矛盾补登 409→合法 apply 重判全链；
  2. 5 个随机种子（含同刻批次、随机开门/关门/查空、随机补登
     apply 成功或 409）下 `needs_snapshot` 与 `recompute` 的
     `needs_patrol_codes / count / pending_backfills` 完全一致，
     并对**每一条查空**比较 target 路径的 `effective/reason` 与
     全量回放逐字相等；另用全新连接二次对拍快照事务；
  3. 短（每表 1.5k）/ 长（每表 40k）库的 tracemalloc 峰值有上界且
     不随流水放大；
  4. 4 写线程 + 1 回放线程屏障并发，所有上报入账且事后可查；
  5. 连接跨线程交接；6 线程 × 25 轮真实 FastAPI 栈并发流量零 500、
     300 条写全部入账；
  6. 含循环外键数据的库 `POST /api/admin/reset` 返回 200 并恢复
     A–F 初始态。
- `scripts/memory_bench.py`（新增，纯标准库 + app 包）：
  `seed / measure / parity / all` 子命令，播种固定 6 厅 4 门 +
  固定 3 张 pending + 短/长流水，子进程测量 tracemalloc 峰值与
  `ru_maxrss`，并对拍两套实现；`all` 的播种 / 测量均在轻量父进程
  fork 的子进程中进行，避免播种期大列表污染 RSS 高水位。
- `scripts/replay_concurrency_check.py`（新增，纯标准库 HTTP）：
  持续并发读 needs + 多线程上报门记录 / 查空并校验响应格式；用多组
  全新厅/门做“先查空销项 → 在途 needs 查询期间上报开门”的快照
  探针，判定在途响应是否为旧快照（该厅不出现）以及下次查询是否
  反映整区重巡；汇总成功 / 失败与捕获组数。
- 证据文件：`docs/memory-bench.txt`、
  `docs/replay-concurrency.txt`（最终代码温和并发主证据）、
  `docs/replay-concurrency-long-100k.txt`（10 万行/表长流水 6/6
  探针）、刷新 `docs/pytest-transcript.txt`（23 passed）与
  `docs/e2e-transcript.txt`（48/48，最终代码）、
  `test-results/pytest.txt`。
- 文档：`README.md` 更新 API 表、第 6 节（内存对照方法与实测表、
  并发自测方法）、第 7 节目录。

## 3. 需求逐条对照

| 题目要求 | 落地与验证 |
| --- | --- |
| 降低 `/api/foreman/needs` 内存，不装历史门记录 / 查空 / 判定明细 | 路由改调 `needs_snapshot` 流式归并；不再物化流水 / verdict / reasons（`app/adjudication.py:337`） |
| 沿用原判定 | 同一拓扑构建与同一套回放分支；随机 5 种子 × 220 事件对拍 needs 列表 / pending / 每条查空结论与原因，全部一致 |
| 沿用响应格式 | 顶层 4 键、pending 8 键与旧版逐字段相同；HTTP 测试断言键集合；e2e 48 项与 README 17 项全过 |
| 厅 / 门 / pending 数量不变时 Python 峰值不随流水增长 | 活动状态 O(厅+门+pending)，两路游标各一行；100 倍流水下 tracemalloc 峰值恒 0.0215 MB；RSS 15.4→17.4 MB |
| 补登、迟报按实际时刻；同刻按登记顺序 | 归并键 `(occurred_us, reg_seq)` 与旧排序键相同；`reg_seq` 全局唯一；随机同刻批次测试与既有 `test_same_timestamp_tie_breaks_by_registration_order` 锁定 |
| 待巡清单与 pending 列表按开始取数时同一份已提交数据生成 | 单一 `BEGIN` 快照事务覆盖全部读取；WAL 快照隔离 |
| 回放期间门岗 / 巡查员仍能完成上报 | WAL 读写不互斥 + `check_same_thread=False` + 每请求独立连接；live 并发自测所有上报 201、服务端零 5xx；pytest 并发用例 |
| 期间入账记录留到下次查询 | 12/12 组探针观察到在途查询返回旧判定、紧接的下次查询包含开门触发后的整区状态；并发写入事后计数正确 |
| Docker Compose 启动、`/docs` 演示 | `Dockerfile` / `docker-compose.yml` 未改启动方式与依赖；本地以相同 CMD + 锁定依赖跑真实 uvicorn，`/docs`、`/`、`/openapi.json` 均 200；Compose YAML 结构校验通过；容器实际构建受沙箱限制（第 6 节） |
| 完工前核对改动、短长内存对照、自测补登与回放期间上报、写清结果与未完成项 | 编译、23 测试、48 e2e、17 README 核对、内存对照、两轮并发自测均完成，原始输出在 `docs/`，本报告第 4–6 节 |

## 4. 实测结果

### 4.1 自动化测试：23/23 通过

命令 `PYTHONPATH=/tmp/pydeps python3 -m pytest tests/ -v`
（Python 3.11.2；fastapi 0.165.0 / starlette 1.10.0 / pydantic 2.14.4 /
httpx 0.29.0 / pytest 9.2.0，依赖按 `requirements.txt` 同版本安装）：

```
tests/test_adjudication.py .................... 12 passed
tests/test_needs_streaming.py ........... 11 passed
======================== 23 passed, 1 warning in 25.19s ========================
```

warning 仅为 Starlette 对新版 httpx 测试客户端的弃用提示。
原始输出：[`docs/pytest-transcript.txt`](pytest-transcript.txt)
（`test-results/pytest.txt` 同步）。

### 4.2 真实 HTTP 端到端：48/48 通过（最终代码）

以全新库启动与 Docker CMD 同款命令
`python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000`
（`MUSEUM_DB=/tmp/museum-final2.db`），运行
`python3 scripts/e2e_demo.py --base-url http://127.0.0.1:8000`：
**通过 48 项，失败 0，退出码 0**，覆盖开门触发整区 + 关门不撤销 +
重新查空销项、补登 pending 期间查空不生效、矛盾补登 409/rejected、
合法补登后期间查空变生效且待巡收缩、同刻登记顺序两组。原始输出：
[`docs/e2e-transcript.txt`](e2e-transcript.txt)。服务访问日志中
除两条预期 409（矛盾补登）外无 5xx / traceback。

另按 README 第 3 节 curl 序列用标准库驱动逐步核对（重置 → 初始
A–F → 09:00 A 查空 → 09:10 D1 开门整区 → 09:30 A 查空不生效且
原因含 D1 → 补登 09:20 关门 pending 且 needs 仍 6 厅并列出补登 →
apply 后 A 销项为 B,C,D,E,F、09:30 查空重判生效 → 08:00 矛盾补登
409/rejected → 判定不变、D1 恰为 open(live 09:10)+close(backfill
09:20) 两条）：**17/17 成立**；并在该已填充库上再次调用
`POST /api/admin/reset` 验证修复后返回 200、恢复 A–F。

`GET /docs` → 200（Swagger UI）、`GET /` → 200（中文看板）、
`GET /openapi.json` → 200 且含全部目标路径；`PRAGMA journal_mode`
为 `wal`，5 个业务索引（含 2 个新回放覆盖索引）均已创建。

### 4.3 短 / 长流水内存对照（`scripts/memory_bench.py all`，最终代码）

固定拓扑 6 厅 4 门、3 张 pending；短库每表 2,000 行（合计 4 千），
长库每表 200,000 行（合计 40 万），流水放大 100 倍。每个 measure
是独立子进程，tracemalloc 仅包围查询调用，RSS 取
`ru_maxrss`：

| 实现 / 场景 | 每表行数 | 耗时 | tracemalloc 峰值 | 子进程 RSS 峰值 |
| --- | ---: | ---: | ---: | ---: |
| **新 `needs_snapshot` · 短** | 2,000 | 0.025 s | **0.0215 MB** | 15.4 MB |
| **新 `needs_snapshot` · 长** | 200,000 | 2.40 s | **0.0215 MB** | 17.4 MB |
| 旧 `recompute` · 短 | 2,000 | 0.139 s | — | 22.8 MB |
| 旧 `recompute` · 长 | 200,000 | 14.6 s | — | **695.7 MB** |

长库对拍：`needs_codes_parity=true / count_parity=true /
pending_parity=true`（两者均得 `['A','B','C','D']`，与该播种
时间线的门状态一致）。结论：**Python 分配峰值与流水条数无关
（21.5 KB 恒定，即两路各一行 + 小集合）**；进程 RSS 仅随解释器 /
SQLite 页缓存小幅上升约 2 MB，而旧全量路径在 40 万行时接近
0.7 GB 且随条数线性增长。原始输出：
[`docs/memory-bench.txt`](memory-bench.txt)，机器可读结果
`/tmp/memory-bench-final2/memory-bench-result.json`。

### 4.4 回放期间上报与快照隔离自测

**主证据（最终代码，4 万行/表 = 8 万流水，2 读 + 2 写持续流量，
6 组快照探针，端口 8016）**，原始输出
[`docs/replay-concurrency.txt`](replay-concurrency.txt)：

- 持续阶段 needs 成功 2 / 失败 0、上报成功 2 / 失败 0（沙箱 CPU
  争用下个别请求耗时十余秒，客户端超时 120 s 内均完成）；
- **6/6 探针**：在途 `GET /api/foreman/needs` 的快照早于开门触发
  提交，响应仍不含已预销项的探针厅（旧判定），同组紧接的下一次
  查询即包含整区两个厅（新入账记录生效）；
- 服务端访问日志合计 `16 × 200`、`35 × 201`，**无 5xx /
  ProgrammingError / database is locked / Traceback**；
  采样服务进程 RSS 全程 51.1–59.8 MB（写路径已走流式，无旧
  recompute 的数百 MB 尖峰）。

**长流水补充证据（10 万行/表 = 20 万流水，3 读 + 3 写，端口 8012，
同一流式引擎 + WAL + 跨线程连接修复；写回显当时仍为旧 recompute）**：
[`docs/replay-concurrency-long-100k.txt`](replay-concurrency-long-100k.txt)
中 **6/6 探针同样捕获在途旧快照并在下次查询可见**，常驻上报
3/3 成功、needs 2/2 成功、零失败，服务端无 5xx；该轮服务 RSS
采样最大 702.6 MB 来自旧写路径的全量 recompute（本轮已将写路径
改为流式，主证据 RSS 已降至 ~60 MB）。

**环境争用诊断（如实记录）**：在本沙箱内用 12 个线程对 10 万行
覆盖索引做纯扫描，所有线程均能正确完成但单路耗时从 solo 的
~1.4 s 退化到 ~95 s（进度按 2 万行一批推进，无死锁、无锁错误，
SQLite 3.40.1）。这是该受限沙箱在高并发 CPU 争用下的吞吐坍塌，
不是正确性问题；也解释了一次过激的 7–12 路同时大扫描压测中
请求在客户端超时前未完成、以及当时自测脚本空延迟列表导致的
`IndexError`（**该脚本健壮性缺陷已修复**：无完成请求时不再
崩溃，改为输出说明；压测并发度已调回贴近题意的“一次回放 +
少量上报”）。在正常资源的 Docker 宿主上，40 万行单次 needs
回放约 2.4 s，少量并发上报不受影响。

## 5. 交付前核对（改动核对）

- `python -m compileall app scripts tests` 通过；两个新脚本
  `--help` 与语法解析通过。
- 全量 pytest 23/23（最终代码，含本轮新增对拍 / 并发 / 重置用例）；
  e2e 48/48 与 README 17/17 均在最终代码的真实 uvicorn 上复跑。
- 改动文件（相对初始归档 `HEAD` 可逐文件 diff 核对）：
  `app/adjudication.py`、`app/db.py`、`app/main.py`；新增
  `tests/test_needs_streaming.py`、`scripts/memory_bench.py`、
  `scripts/replay_concurrency_check.py`；更新 `README.md`、
  `DELIVERY.md`、`docs/*`、`test-results/pytest.txt`。
- 工作区 `/workspace` 下无任何 `*.db / *.db-wal / *.db-shm`
  （所有实测库均在 `/tmp`：`memory-bench*`、`conc-*.db`、
  `museum-*.db` 等）；`.gitignore` 已覆盖这些产物与
  `__pycache__`。
- 无遗留测试服务进程（8000/8012/8013/8014/8015/8016 均已停止）。
- 未执行 git commit / 推送（按约定仅在用户明确要求时提交）。

复现实验命令：

```bash
# 测试（依赖见 requirements.txt，另需 pytest httpx）
PYTHONPATH=/tmp/pydeps python3 -m pytest tests/ -q

# 内存对照（无需 fastapi）
python3 scripts/memory_bench.py all

# 服务 + 端到端
docker compose up --build        # 验收环境（本沙箱无 Docker，见第 6 节）
python3 scripts/e2e_demo.py --base-url http://localhost:8000

# 回放期间并发上报自测（先准备长库并启动服务）
python3 scripts/memory_bench.py seed --db /tmp/conc.db --rows 40000
MUSEUM_DB=/tmp/conc.db uvicorn app.main:app --host 127.0.0.1 --port 8016
python3 scripts/replay_concurrency_check.py --base-url http://127.0.0.1:8016
```

## 6. 未完成项 / 限制

1. **未在本沙箱实际执行 `docker compose up --build`**：环境无
   `docker` / `docker-compose` / `podman` 等运行时，无
   `/var/run/docker.sock`，`unshare -Ur` 被拒（user namespace
   不可用），当前 uid=1001 无 root/sudo，无法搭建 rootless
   Docker。已完成的等价验证：`docker-compose.yml` 经 PyYAML 解析
   并断言端口 `8000:8000`、`MUSEUM_DB=/data/museum.db`、
   `MUSEUM_SEED=1`、命名卷 `museum-patrol-data`、healthcheck；
   `Dockerfile` 仍为 `python:3.12-slim-bookworm` + 锁定依赖
   （fastapi 0.165.0 / uvicorn 0.55.0）+ 原 CMD；本地用 Python
   3.11.2 安装同版本依赖并以**与 CMD 完全相同**的
   `uvicorn app.main:app --host 0.0.0.0 --port 8000` 多轮启动，
   `/docs` 200、全部实测通过；代码仅使用标准库与既有依赖且带
   `from __future__ import annotations`，首轮交付已在独立
   Python 3.12 环境验证过同一套依赖与启动命令。**请在有 Docker 的
   验收环境执行一次 `docker compose up --build` 并打开
   <http://localhost:8000/docs> 完成容器级验收**（构建若需访问
   PyPI，可配置内网镜像；本地实测用清华镜像安装依赖正常）。
2. **完整快照接口仍全量物化**：`GET /api/foreman/halls`、
   `GET /api/checks` 以及 `POST /api/backfills/{id}/apply` 响应中的
   `foreman` 快照本身包含全部流水 / 判定明细 / 依据链，其内存随
   条数增长是响应内容的固有要求，不在本题 `/needs` 范围内；这些
   路径保持原实现与格式。各**写接口**的即时判定已改走流式引擎。
3. **极端并发大流水的沙箱性能**：本沙箱 CPU 争用下 12 路 10 万行
   扫描会把单路耗时放大到约 95 s（正确性无误）。验收若在同型受限
   沙箱内跑高并发压测，建议使用脚本默认的温和并发或中等流水；
   生产 Docker 宿主无此限制。未做正式并发压测 / 性能基准体系，
   SQLite + 每请求连接适用于闭馆巡查这类低频场景。
4. 仍无身份认证 / 角色权限 / 速率限制与操作审计；未做 git commit；
   前端仍为零依赖看板 + Swagger（符合“从 /docs 演示”的要求）。
