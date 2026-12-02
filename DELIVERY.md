# 交付报告：闭馆巡查 · 查空与复查判定服务

- 任务：用 FastAPI 写服务，SQLite 记录展厅、门连着哪两个厅、开关门与查空记录；
  实现“实际时刻排序（同刻按登记顺序）、门全关查空才生效、开门触发整区重巡且
  关门不撤销、漏报补登两阶段与失败维持原判定、补登成功全量重判”；
  Docker Compose 启动并从 `/docs` 演示；交付前核对改动并实测指定场景。
- 交付位置：`/workspace`（git 仓库 `main` 分支，初始提交为空归档；本次全部为新增文件，
  未执行 git commit——用户未要求提交）。
- 结论：**12/12 自动化测试通过；对真实 uvicorn 服务的 48/48 项端到端断言通过**；
  Docker Compose 配置与 Dockerfile 已校验，且在 Python 3.12（与镜像基础版本一致）
  下用锁定依赖完成启动验证。本沙箱无 Docker 守护进程且禁止 user namespace，
  容器内 `docker compose up` 未能在本机实际执行（见第 5 节“未完成项”）。

---

## 1. 实现概览

### 1.1 数据模型（SQLite，`app/db.py`）

| 表 | 作用 | 关键字段 |
| --- | --- | --- |
| `halls` | 展厅 | `code` 唯一业务编码、`name`、`id` 即登记先后 |
| `doors` | 门，记录连着哪两个厅 | `code`、`hall_a_id`→`halls.id`、`hall_b_id`→`halls.id`，CHECK 两端不同 |
| `door_events` | **已生效**的开关门记录 | `door_id`、`action('open'/'close')`、`occurred_at`、`occurred_us`（实际时刻 UTC 微秒排序键）、`reg_seq`（全局登记序，与查空共用）、`source('live'/'backfill')`、`backfill_id`、`actor`、`note` |
| `check_records` | 查空记录 | `hall_id`、`occurred_at`、`occurred_us`、`reg_seq`、`inspector`、`note` |
| `backfills` | 补登单状态机 | `status('pending'/'applied'/'rejected'/'cancelled')`、补登的门/动作/实际时刻、`reason`、`applied_event_id` |
| `app_meta` | 全局 `reg_seq` 计数器 | 开关门与查空共用单调登记序号 |

设计要点：

- **实际时刻与登记顺序分离**：`occurred_us` 表示事件真实发生时间（补登的历史事件
  即使刚录入也回到过去位置），`reg_seq` 表示入库登记顺序；回放排序键为
  `(occurred_us, reg_seq)`，精确落实“按实际时刻判断，同刻按登记顺序”。
- **补登不污染原判定**：pending 补登只存在于 `backfills` 表；只有 apply 校验通过才
  向 `door_events` 插入 `source='backfill'` 的记录。失败只把补登单置 `rejected`
  并写原因，不写门记录。

### 1.2 判定引擎（`app/adjudication.py`，`recompute()`，第 34 行起）

每次领班查询都从全部已提交记录**全量回放**（不维护易被历史插入打乱的增量状态）：

1. 初始：所有厅 `needs_patrol=True`（状态 `pending`），所有门 `closed`。
2. 合并开关门与查空为统一时间线并按 `(occurred_us, reg_seq)` 排序
   （`adjudication.py:108`）。
3. 回放 `open`：置门开启 → 求该门在门-厅拓扑图中的**静态连通分量**（BFS，
   `adjudication.py:79-96`）→ 若分量内存在任一 `needs_patrol=True` 的厅，
   则整个分量全部置待巡并追加可审计依据（`adjudication.py:117-145`），
   同时生成 `triggers` 记录（触发门、时刻、分量编码、触发时仍待查的厅）。
4. 回放 `close`：仅置门关闭，**不清除**复查标记。
5. 回放查空：检查该厅全部关联门在当前回放点的状态；全关则 `effective=True`、
   该厅销项（`clear`，记录最近生效查空）；否则 `effective=False` 并给出未关门清单，
   状态不变。
6. 输出每厅 `state`（`pending` 初始待查 / `awaiting_recheck` 曾生效后被触发 /
   `clear` 查空通过）、`reasons` 依据链、当前门状态、每条查空的重判结论、
   触发链、pending 补登单与计数。

全量回放天然满足补登重判：补登成功后新门记录带着过去的 `occurred_us` 和最大的
`reg_seq` 进入时间线，与“此前收到的全部查空”一起重新回放——补登期间那条原本
不生效的查空可能因此变为生效（实测正是如此）。

### 1.3 API 与补登状态机（`app/main.py`、`app/service.py`、`app/schemas.py`）

- 基础数据：`POST/GET /api/halls`、`POST/GET /api/doors`。
- 记录：`POST /api/door-events`（实时登记即生效）、`GET /api/door-events`；
  `POST /api/checks`（**任何时候都收单**，响应直接带本次判定）、`GET /api/checks`。
- 补登：
  - `POST /api/backfills` 创建 pending 申请（校验编码存在、时刻不在未来、无重复）；
  - `POST /api/backfills/{id}/apply` 执行
    `_validate_backfill_timeline()`（`service.py:249`）：把候选事件按实际时刻插回，
    用既有记录折叠出此前门状态，要求 `open` 前为 closed、`close` 前为 open，
    并做重复检测；矛盾即驳回（409 + rejected 留痕），通过则写门记录并 applied
    （`service.py:284`）；
  - `POST /api/backfills/{id}/cancel`；
  - `POST /api/door-events/backfill` 一步式补登（申请+生效，失败 409 不写记录）。
- 领班：`GET /api/foreman/needs`（极简：待巡编码列表）与
  `GET /api/foreman/halls`（完整判定快照，`main.py:314`）。
- 演示辅助：`GET /` 中文状态看板（原生 JS 拉领班快照渲染）、`/docs` Swagger
  （所有接口带中文 summary 与字段说明）、`GET /api/health`、
  `POST /api/admin/reset`（需 `confirm:true`，清空并恢复 6 厅 4 门演示拓扑）。
- 全局业务错误 `ApiError` 统一转 JSON（404/409/422/400），Pydantic 校验失败
  由 FastAPI 返回 422；开放 CORS 便于演示。

### 1.4 容器化（`Dockerfile`、`docker-compose.yml`）

- `Dockerfile`：`python:3.12-slim-bookworm`，先装 `requirements.txt`
  （`fastapi==0.165.0`、`uvicorn[standard]==0.55.0`，已在 Python 3.12 实测安装
  并启动），拷贝 `app/`，`MUSEUM_DB=/data/museum.db`，内置 `HEALTHCHECK`，
  CMD 为 `uvicorn app.main:app --host 0.0.0.0 --port 8000`。
- `docker-compose.yml`：服务 `museum-patrol`，端口 `8000:8000`，
  命名卷 `museum-patrol-data` 持久化 `/data`，compose 级健康检查，
  `restart: unless-stopped`。
- `.dockerignore`/`.gitignore` 排除 `.git`、缓存、`*.db`、测试产物等。
- 首次启动自动建表并播种演示拓扑：A–F 六个展厅；D1(A-B)、D2(B-C)、D3(C-D)
  构成 4 厅连通链，D4(E-F) 为独立连通块；**无任何事件记录**，即“各厅待查、
  门全关”的初始态，方便从 `/docs` 直接开演。

### 1.5 需求逐条对照

| 题目要求 | 落地位置 / 验证 |
| --- | --- |
| FastAPI 服务 | `app/main.py`，`/docs` 200 |
| SQLite 记展厅、门连哪两厅、开关门与查空记录 | `app/db.py` 五张表 |
| 起初各厅待查、门全关 | `recompute` 初始状态 + 播种无记录；测试 `test_initial_state_all_pending_doors_closed` |
| 按实际时刻判断，同刻按登记顺序 | 排序键 `(occurred_us, reg_seq)`；测试 `test_same_timestamp_tie_breaks_by_registration_order`（正反两种登记顺序） |
| 只有厅门全关时查空才生效 | 回放点检查关联门状态；测试 `test_check_effective_only_when_all_doors_closed` |
| 开门后相通厅里有待查 → 整个连通区域重巡 | 开门分支静态分量传播；测试 `test_open_triggers_whole_component...`、`test_static_component_propagates_transitively`、`test_disconnected_components_do_not_cross` |
| 关门也不撤销复查 | close 不触碰标记；测试断言关门后仍待巡 |
| 漏报开关门可补登，补登期间仍可报查空 | pending 申请 + 查空接口不受补登影响；e2e 步骤 9–10 |
| 领班先按已生效门记录判定 | 快照只回放 `door_events`；pending 单仅展示；e2e 步骤 11 |
| 补登成功后用补齐门记录 + 此前全部查空重判 | apply 后全量 `recompute`；e2e 步骤 13 断言补登期间查空由不生效变生效、待巡列表收缩 |
| 补登失败仍按原门记录判断 | 矛盾补登 409/rejected、门记录不增加、待巡不变；e2e 步骤 12 + 测试 `test_one_shot_backfill_failure...` |
| Docker Compose 启动、/docs 演示 | 提供 `Dockerfile` + `docker-compose.yml`；YAML 校验通过；同命令在 Py3.12 验证（容器内实际构建受沙箱限制，见未完成项） |
| 交付前核对改动并实测 | 编译、12 测试、48 项 e2e、文件清点（见第 4 节） |

---

## 2. 实测结果

### 2.1 自动化测试（pytest，12/12 通过）

命令：`/tmp/pyenv/bin/python -m pytest tests/ -v`（Python 3.11.2，
fastapi 0.165.0 / starlette 1.10.0 / pydantic 2.14.4 / httpx 0.29.0）。

```
tests/test_adjudication.py::test_initial_state_all_pending_doors_closed PASSED
tests/test_adjudication.py::test_check_effective_only_when_all_doors_closed PASSED
tests/test_adjudication.py::test_open_triggers_whole_component_and_close_is_sticky PASSED
tests/test_adjudication.py::test_static_component_propagates_transitively PASSED
tests/test_adjudication.py::test_disconnected_components_do_not_cross PASSED
tests/test_adjudication.py::test_same_timestamp_tie_breaks_by_registration_order PASSED
tests/test_adjudication.py::test_backfill_pending_then_check_then_apply_rejudges_all PASSED
tests/test_adjudication.py::test_one_shot_backfill_failure_leaves_original_records PASSED
tests/test_adjudication.py::test_duplicate_backfill_rejected PASSED
tests/test_adjudication.py::test_cancel_pending_backfill PASSED
tests/test_adjudication.py::test_reset_endpoint PASSED
tests/test_adjudication.py::test_error_cases PASSED
======================== 12 passed, 1 warning in 2.17s =========================
```

原始输出：[`docs/pytest-transcript.txt`](pytest-transcript.txt)
（warning 仅为 Starlette 对新版 httpx 测试客户端的弃用提示，不影响结果；
报告中引用的 2.06s/2.17s 为不同次运行的耗时，各次结论均为 12 passed）。

### 2.2 真实 HTTP 端到端实测（48/48 断言通过，退出码 0）

以**全新 SQLite 库** `/tmp/museum_final.db` 启动真实 uvicorn
（命令与 Docker CMD 同款：`uvicorn app.main:app --host 127.0.0.1 --port 8000`），
运行 `python3 scripts/e2e_demo.py --base-url http://127.0.0.1:8000`。
完整原始记录：[`docs/e2e-transcript.txt`](e2e-transcript.txt)（48 行 `✅ PASS`、
0 行 `❌ FAIL`，汇总“通过 48 项，失败 0 项”）。

题目点名的两个实测动作，关键观察如下（运行批次编码 `T1201234954`）：

**(a) 开门触发复查（主线 A，步骤 3–6）**

- `-120min` 对 `…A1` 查空（D-A 门初始关）→ `effective=true`，领班待巡只剩 `…A2`；
- `-90min` 打开门 `D…A`：快照 `triggers` 记录
  `component_codes=[…A1,…A2]`、`pending_codes_at_trigger=[…A2]`、`fired=true`；
  `…A1` 由 `clear` 变为 `awaiting_recheck`，两厅均 `needs_patrol=true`；
- `-80min` 关门后查询：**两厅仍待巡**（关门不撤销），门当前状态 `closed`；
- 随后分别在 `-70/-60min` 对两厅查空（门已关）→ 均生效，A 线最终全部 `clear`。

**(b) 补登期间报查空 + 成功/失败重判（主线 B，步骤 9–14）**

时间线（B1/B2 与门 `D…B`）：`-120m` B1 查空生效 → `-100m` 开门触发整区复查 →
`-90m` 的关门**漏报**。

1. `POST /api/backfills` 补登 `-90m close` → 补登单 `#1` 为 `pending`；
2. **补登期间** `POST /api/checks` 对 B1 报 `-70m` 查空 → HTTP 201 正常收单，
   但按当时已生效门记录（只有 `-100m open`）判定 `effective=false`，
   原因“查空时刻该厅仍有门处于开启状态：D…B”；
3. 领班查询：B1/B2 均待巡，快照含 `pending_backfills=[#1]`，
   `/api/door-events` 中该门只有 1 条 `open`（pending 补登未写入门记录）；
4. 失败路径：另提 `-150m close` 补登单 `#2`（早于开门，时间线矛盾）→
   `apply` 返回 **409“补登失败，仍按原门记录判定：…缺少此前的开门记录”**，
   单 `#2` 置 `rejected` 并留原因；再次查询待巡列表不变、门记录仍为 1 条；
   服务日志对应 `POST /api/backfills/2/apply HTTP/1.1 409`，无异常栈；
5. 成功路径：`POST /api/backfills/1/apply` → **200**，生成
   `source='backfill'` 门记录；重判后——
   - 补登期间那条 B1 `-70m` 查空在 `GET /api/checks` 中变为
     **`effective=true`**（补齐的 `-90m` 关门早于该查空）；
   - B1 状态 `clear`，领班待巡列表 B 组收缩为只剩 `B2`；
   - 门当前状态回放为 `closed`；
6. 补登后对 B2 `-50m` 查空生效，本批 6 个实测厅最终全部无需再巡。

**(c) 同刻按登记顺序（步骤 15，2 项断言）**

- 同一时刻 `T` 先登记 C1 查空、后登记 DC 关门 → 查空判定**不生效**
  （同刻 reg_seq 小者先回放，查空时门仍开）；
- 另一组同一时刻先登记 DE 关门、后登记 E1 查空 → 查空**生效**。

另外对运行中的服务实测：`GET /docs` → 200（Swagger UI）、`GET /` → 200
（中文看板）、`GET /openapi.json` → 200（含全部目标路径）、
`GET /api/health` → 200；uvicorn 访问日志中所有请求状态符合预期，无 traceback。

README 第 3 节给出的 curl 演示序列（重置 → 查空 → 开门触发 ABCD 整区 →
补登期间查空不生效 → pending 查询 → apply 重判销项 → 矛盾补登 409）
也已用独立标准库脚本按文档逐步执行核对，**17 项预期全部成立**
（含 409 响应中的驳回原因与 rejected 留痕），保证照文档操作即可复现。

### 2.3 容器等价验证（因沙箱无 Docker）

- `docker-compose.yml` 用 PyYAML 解析并断言关键结构
  （端口 `8000:8000`、`MUSEUM_DB=/data/museum.db`、命名卷名
  `museum-patrol-data`、healthcheck）通过。
- 用 uv 安装独立 **Python 3.12** 环境，按 `requirements.txt` 安装
  fastapi 0.165.0 / uvicorn 0.55.0（与 Dockerfile 基础镜像同系），
  启动 `uvicorn app.main:app`（端口 8001）：`/api/health` 200、
  首次播种后 `/api/foreman/needs` 返回 `['A'..'F']`、`/docs` 200。
- 最终 8000 端口实测服务本身使用 Python 3.11 + 同一套锁定依赖，
  启动命令与容器 CMD 完全一致。

## 3. 交付前核对（改动核对）

- `python -m compileall app scripts tests` 通过（无语法错误）。
- 全量 pytest 12/12 通过；e2e 48/48 通过（上述记录为最终代码下的干净库复跑结果；
  最后一次对 `app/main.py` 仅改动模块级 `MUSEUM_SEED` 读取与导入清理，
  改动后已重跑 pytest 12/12）。
- 工作区文件清单（不含 `.git`、`__pycache__`、`.pytest_cache`）：

```
.dockerignore  .gitignore  Dockerfile  README.md  DELIVERY.md
docker-compose.yml  requirements.txt
app/__init__.py  app/db.py  app/adjudication.py  app/schemas.py
app/service.py  app/main.py  app/timeutil.py
scripts/e2e_demo.py
tests/conftest.py  tests/test_adjudication.py
docs/e2e-transcript.txt  docs/pytest-transcript.txt
test-results/pytest.txt
```

- `git status`：上述文件均为新增未跟踪（仓库初始提交为空树，无既有代码被修改；
  会话开始时工作区 clean）。未在 `/workspace` 留下任何 `*.db`
  （所有实测库都在 `/tmp`）。
- 复现实验：`docker compose up --build` 后执行
  `python3 scripts/e2e_demo.py`（脚本仅用标准库，也可用 `--base-url` 指向
  任意地址）；或 `python -m pytest tests/ -q`。

## 4. 设计取舍（需要评审知晓的口径）

1. **“连通区域”按门表拓扑静态连通分量计算**：门记录定义“门连着哪两个厅”，
   分量不因门当前开/关而改变；开门事件是复查触发时机，门的开/关状态用于
   查空生效判定。此口径下开门可沿拓扑链传播（测试
   `test_static_component_propagates_transitively` 锁定）。若题意要求仅按
   “当前开启的门”做动态连通，改动集中在 `app/adjudication.py` 开门分支的
   分量求解（约 10 行），引擎其余部分不变。
2. **补登失败规则**题目未定义，本实现采用确定性的“时间线动作一致性 + 重复检测”
   （open 前须 closed、close 前须 open、同门同刻同动作不可重复）。任何失败都
   不写 `door_events`，从而保证“仍按原门记录判断”。
3. 领班查询为**当前时刻全量快照**（事件回放至全部记录末尾）；未提供
   as-of 历史时点查询与分页。

## 5. 未完成项 / 限制

1. **未在本沙箱实际执行 `docker compose up --build`**：环境中没有 `docker`/
   `dockerd`/`docker-compose`，无 `/var/run/docker.sock`，当前用户 uid=1001
   无 root/sudo，且 `unshare -Ur` 被拒（user namespace 不可用），
   rootless Docker 也无法搭建。已用“Python 3.12 + 锁定依赖 + 与 Dockerfile
   相同的 uvicorn 启动命令 + Compose YAML 校验”做了等价验证；
   **需在有 Docker 的验收环境执行一次 `docker compose up --build` 完成容器级
   验收**（若构建网络无法访问 PyPI，需配置内网 pip 镜像）。
2. **无身份认证与权限模型**：领班与巡查员共用同一 API 面，未区分角色/签名；
   生产化需加鉴权、操作人审计与速率限制。
3. **未做并发压测**：SQLite + 每请求连接适用于闭馆巡查这类低频演示/中小规模
   场景；多写入并发下依赖 SQLite 忙等待（`busy_timeout=30000`），高并发应迁移
   PostgreSQL。
4. **未提交 git commit / 未打镜像标签推送**：按约定仅在用户明确要求时提交；
   镜像仅由 Compose 本地构建（`museum-patrol-fastapi:1.0.0`）。
5. 前端仅提供一个零依赖的状态看板与 Swagger 文档，未做独立巡查员/领班 UI；
   所有业务能力均通过 API 与 `/docs` 提供，符合题目“从 /docs 演示”的要求。
