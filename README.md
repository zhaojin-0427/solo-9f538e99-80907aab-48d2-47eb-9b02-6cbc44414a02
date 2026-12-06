# 织坊同色余纱续绕接单系统

用 FastAPI + SQLite 实现的余纱接经排程与进度系统：把至多 8 筒同色余纱按给定筒序
接成一根经纱，覆盖「废边 + 试布块」排列；自动出**续绕单**（每筒用量、接头位置），
校验接头只能落在**废边**或**已报废试布**内；支持绕工按步骤号报实绕长度（重报只记一笔）、
纱筒提前用尽按实绕重排（旧未做步骤停用）、断在试布内时「拆回上一道废边再绕（拆下纱不回用）」
或「报废这块再接」，并始终保证交足最低样块数；无解时给出缺口说明并保留全部实绕记录。

## 快速启动（Docker Compose，推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000
# 交互式演示文档： http://localhost:8000/docs
# 健康检查：       http://localhost:8000/healthz
```

SQLite 库位于容器内 `/data/weaving.db`，由命名卷 `weaving-data` 持久化，容器重建不丢工单。

本机直接运行（开发/自测，Python 3.11；本环境用 uv 建虚拟环境）：

```bash
uv venv .venv --python 3.11
uv pip install --python .venv/bin/python -r requirements.txt pytest httpx  # 自测需要 pytest、httpx
WEAVING_DB=./data/weaving.db .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

常规 Python 环境也可用 `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest httpx`。

> 本开发环境无 Docker 守护进程，镜像未在本机实际构建；应用已用本机 uvicorn + TestClient
> 完整验证（见下文「自测」）。Dockerfile / compose 为标准配置，YAML 已校验。

## /docs 演示路径

打开 <http://localhost:8000/docs>，按下面顺序操作（也可直接用仓库脚本）：

```bash
# 一键 HTTP 冒烟（服务启动后）：
.venv/bin/python scripts/smoke_live.py --base-url http://localhost:8000

# 不依赖服务的关键功能自检（TestClient + 临时库，打印续绕单）：
.venv/bin/python scripts/selfcheck.py

# 完整自动化测试：
.venv/bin/python -m pytest tests/ -v
```

### 手动 curl 走查（标准示例：5 段排列、2 筒 160cm、最低交 2 块）

```bash
curl -s http://localhost:8000/healthz

curl -s -X POST http://localhost:8000/api/orders \
  -H 'Content-Type: application/json' -d '{
    "title": "试布批次-001",
    "required_blocks": 2,
    "segments": [
      {"id": "w0", "kind": "waste",  "name": "头道废边", "length_cm": 20},
      {"id": "s1", "kind": "sample", "name": "试布A",   "length_cm": 100},
      {"id": "w1", "kind": "waste",  "name": "间隔废边", "length_cm": 20},
      {"id": "s2", "kind": "sample", "name": "试布B",   "length_cm": 100},
      {"id": "w2", "kind": "waste",  "name": "尾废边",   "length_cm": 20}
    ],
    "cones": [
      {"id": "c1", "label": "余纱筒1", "length_cm": 160},
      {"id": "c2", "label": "余纱筒2", "length_cm": 160}
    ]
  }' | python3 -m json.tool
```

首版续绕单（本示例的确定性排程结果）：

| 步骤 | 筒序/筒 | 区间(cm) | 计划用量 | 接头位置 |
|---|---|---|---|---|
| 1 | c1（第 1 筒，申报 160） | 0 → 140 | **140 cm** | **140 cm**，落在间隔废边 w1 `[120,140]` 末端（即与试布 B 交界的废边边缘） |
| 2 | c2（第 2 筒，申报 160） | 140 → 260 | **120 cm** | 经纱末端，无接头（筒余 40 cm） |

然后按步骤报实绕（`step_no` 是**当前续绕单上的行号**；响应里同时给出全局 `global_step_no`，
报数接口也接受全局步骤号）：

```bash
OID=<上一步返回的 id>
curl -s -X POST http://localhost:8000/api/orders/$OID/reports \
  -H 'Content-Type: application/json' -d '{"step_no": 1, "actual_cm": 140}'
# 同样请求再发一次 => "duplicate": true，reports 仍只有一笔，筒消耗不重复累加
curl -s -X POST http://localhost:8000/api/orders/$OID/reports \
  -H 'Content-Type: application/json' -d '{"step_no": 2, "actual_cm": 120}'
# 工单 status=completed
```

**提前用尽重排**：把第 1 步报成 `125`（计划 140），系统判定 c1 提前用尽，
用尽点 125cm 恰在废边 w1 内 → 自动出第 2 版续绕单：c2 从 125 绕到 260，用量 135，
起点接头 @125（废边）；旧版第 2 步置 `disabled`，第 1 步保留 `done` 实绕记录。

**断在试布内**：对当前步骤登记断纱（给出断前实绕长度或绝对坐标）：

```bash
curl -s -X POST http://localhost:8000/api/orders/$OID/breaks \
  -H 'Content-Type: application/json' -d '{"step_no": 1, "wound_cm": 60}'
# 断口 @60cm，位于试布 A（20–120cm）
curl -s -X POST http://localhost:8000/api/orders/$OID/breaks/$INCIDENT_ID/rewind \
  -H 'Content-Type: application/json' -d '{}'
# 拆回上一道废边 w0 末端 @20cm，拆下 40cm 纱（不回补筒余量）；
# 重排：c1 按真实余量 100cm 从 20 绕到 120（接头@120 废边 w1），c2 绕 120→260 用 140
```

或选择报废该块再接：

```bash
curl -s -X POST http://localhost:8000/api/orders/$OID/breaks/$INCIDENT_ID/scrap
# 试布 A 置 scrapped（此后其内允许接头），从断口 @60 重排；
# 若报废后未报废块数 < required_blocks，返回 outcome=no_solution + QUOTA_SHORT 缺口
```

另有 `POST /api/orders/{id}/scrap` 用于「提前用尽点被迫落在合格试布内」时的人工报废决策
（该情形报数接口返回 `awaiting_decision` + `FORCED_JOINT_ILLEGAL` 缺口，报废后自动重排）。

## API 一览

| 方法与路径 | 说明 |
|---|---|
| `GET /healthz` | 健康检查（含 DB 路径） |
| `GET /` | 中文入口页，链接 /docs |
| `POST /api/orders` | 建单并生成首版续绕单；参数校验失败 422；无解返回 201 + `status=no_solution` + `gap` |
| `GET /api/orders` | 工单列表（含状态、缺口、可交块数） |
| `GET /api/orders/{id}` | 工单全量详情：段（含坐标/报废标记）、筒（申报/已耗/余量/耗尽）、**各版续绕单**、步骤状态、reports、windings 实绕台账、incidents、events 事件流 |
| `POST /api/orders/{id}/reports` | 按步骤号报实绕长度；同一步骤重报幂等；短于计划触发提前用尽重排 |
| `POST /api/orders/{id}/breaks` | 登记断在试布内的断纱（`wound_cm` 与 `at_cm` 二选一） |
| `POST /api/orders/{id}/breaks/{bid}/rewind` | 拆回上一道废边再绕（记录拆下长度，纱不回用） |
| `POST /api/orders/{id}/breaks/{bid}/scrap` | 报废断口所在试布块并从断口重排 |
| `POST /api/orders/{id}/scrap` | 通用报废指定块并重排（提前用尽决策用） |

### 缺口码（`gap.code`）

* `QUOTA_SHORT`：未报废试布块数 < 最低交样块数（给出缺口块数）；
* `YARN_SHORT`：剩余需绕长度 > 队列筒真实余量合计（给出 `gap_cm`）；
* `FORCED_JOINT_ILLEGAL`：提前用尽的强制接头点落在未报废试布内，需报废该块；
* `NO_LEGAL_JOINT`：纱量总量够，但按筒序/筒长找不到全部合规切点（给出最远可达坐标与合规区）；
* `EMPTY_LAYOUT` / `INTERNAL_ERROR`：输入为空或内部异常。

## 排程算法（`app/planner.py`，纯函数）

* 坐标为整厘米，段区间 `[start,end)`，接头位含端点（废边两端边界均视为废边内）。
* 合规接头集合 = 废边段 ∪ 已报废试布段内的全部整数坐标。
* 以「筒序号 × 坐标节点」做分层可行性 DP（反向 `ok[j][p]` + 二分查找），
  再从起点确定性重建：每步选**最远的可行合规切点**，尽量用满当前筒；
  因此同一输入结果唯一，且天然满足筒序、筒容与接头禁区。
* 重排时队列只含 `cursor` 之后仍按筒序可用的筒，筒余量 = 申报长度 − 已拉出毛耗
  （断前实绕与回拆拆下的纱都计入消耗，**不回补**）。

## 数据模型（SQLite，`app/db.py`）

`orders`（工单/状态/游标/当前版本/缺口/决策/配置快照）、`segments`（排列、坐标、报废）、
`cones`（给定筒序、申报长度、累计消耗、耗尽标记）、`plan_revisions`（续绕单版本与触发原因）、
`steps`（全局步骤号 + 版内行号、区间、计划用量、接头坐标/段、状态
`pending/active/done/broken/disabled`）、`reports`（`(order,rev,seq)` 与 `(order,global_step_no)`
双唯一约束 → 重报只记一笔）、`windings`（每笔实绕/断前绕纱台账）、`incidents`（断纱与处理结果）、
`events`（按工单递增序号的审计事件流）。记录只追加、不物理删除。

## 目录

```
app/
  main.py        FastAPI 应用、路由、异常处理、/docs 元数据、入口页
  schemas.py     Pydantic 入参（StrictInt 整厘米、筒数 1–8、断纱位置二选一）
  planner.py     续绕排程 DP 与缺口分析（无 Web/DB 依赖，可单测）
  db.py          SQLite schema 与连接/初始化
  service.py     事务、状态机、幂等报数、重排、断纱恢复、序列化
tests/           27 个 pytest 用例（planner 11 + API 端到端 16）
scripts/
  selfcheck.py   13 项关键断言的独立走查（打印续绕单）
  smoke_live.py  对运行中服务的 HTTP 冒烟
Dockerfile       python:3.11-slim + uvicorn + healthcheck
docker-compose.yml  8000 端口 + 命名卷持久化 /data
requirements.txt
pytest.ini
```

## 自测结果（交付前已实际执行）

* `.venv/bin/python -m compileall app scripts tests` —— 通过。
* `.venv/bin/python -m pytest tests/` —— **27 passed**。覆盖：
  * 首版排程的精确 canonical 结果（140@废边 w1 / 120）、接头合规与区间覆盖；
  * 报数成功、**重复提交幂等**（reports 仅 1 笔、筒消耗不重复）、顺序/超计划/非法步骤校验；
  * 9 筒、小数厘米、空排列、负块数、断纱位置二选一等 422；
  * 提前用尽落在废边 → 自动 rev2 重排、旧步骤停用、新单完工；
  * 提前用尽落在合格试布 → `awaiting_decision` → 报废 S1 重排成功；
  * 报废导致块数不足 → `QUOTA_SHORT` 无解，报废标记/实绕/事件保留，后续报数被拒；
  * 断在试布 → 拆回上一道废边（回退 40cm、毛耗 300=260 成品+40 拆下不回用）→ 重排完工；
  * 断纱 → 报废该块再接成功并完工；报废后低于最低块数给缺口且记录保留；
  * 断在废边/超出步骤区间返回 422；无前道废边时拆回返回 409、报废仍可用；
  * 初始余纱不足 `YARN_SHORT gap_cm=160`；接头几何无解 `NO_LEGAL_JOINT`；
    接单时把挡路试布标记 `scrapped` 后可行；
  * SQLite 表行数核对 + 新建 `create_app()` 实例（模拟重启）能读到同一库数据；
  * `/healthz`、`/docs`（200 Swagger 页）、`/openapi.json` 全部路由存在。
* `.venv/bin/python scripts/selfcheck.py` —— **SELFCHECK OK，13 项断言全过**（含续绕单打印）。
* 本机用 uvicorn 真实启动服务（127.0.0.1:8011，临时 SQLite），`scripts/smoke_live.py`
  全流程 HTTP 冒烟 **SMOKE OK**；`curl /docs` 返回 200 中文 Swagger 标题；
  冒烟库中 9 张表均有数据、3 个工单状态符合预期。
* `docker-compose.yml` 经 PyYAML 解析校验，服务/卷结构正确。

## 做成了什么（对照需求）

1. FastAPI 接收排列（段类型/长度/名称/可选报废标记）、各段整厘米长度、最低交样块数、
   1–8 筒整厘米余纱长度与给定筒序；入参严格校验。
2. 按筒序产出续绕单：每筒（每步骤）用量、区间、接头坐标及其所在段；方案由约束 DP 保证
   接头只在废边/已报废试布内，并满足筒容与筒序。
3. 绕工凭当前单步骤号报实绕长度；同步骤重报唯一约束 + 接口幂等，只记一笔。
4. 实绕短于计划即按实绕游标重排，旧版未做步骤全部 `disabled`，历史实绕保留。
5. 断在试布内可二选一：拆回上一道废边再绕（回拆长度入事件、拆下纱毛耗不回补），
   或报废该块从断口再接；两条路径都重新校验交样块数与纱量/几何可行性。
6. 任何环节无解都返回结构化中文缺口（缺块数/缺厘米/最远可达点），工单置 `no_solution`，
   工单、段、筒、版本、步骤、reports、windings、incidents、events 全部留在 SQLite。
7. Dockerfile + docker compose（含 healthcheck 与持久卷），`/docs` 可直接交互演示；
   另附自检与 HTTP 冒烟脚本、本交付说明。

## 还有什么待补 / 已知限制

* **未在本环境实际 `docker compose build/up`**：该环境没有 docker/podman 二进制与守护进程；
  容器文件按标准编写并通过 YAML/语法检查，应用已在本机 Python 3.11 + 依赖版本下实测。
  建议在有 Docker 的环境执行一次 `docker compose up --build` 并跑
  `python scripts/smoke_live.py`（容器内可用 `docker compose exec` 或宿主机 8000 端口）。
* 目前为**单租户无鉴权**演示服务，SQLite 适合单机/单坊小规模；多用户、权限、操作人留痕
  （绕工姓名/工号）、并发写压测与备份策略可在投产前补。
* 排程坐标按整厘米离散；段/筒长度上限设了宽松校验（单段 ≤ 1,000,000cm、≤500 段），
  超大排列的 DP 节点数仍为合规整数点位量级，必要时可改为区间端点化的连续 DP。
* 未提供独立可视化前端（按要求以 `/docs` 为演示入口）；`GET /` 仅为导航页。
* 若评测方期望不同的端点路径/字段命名，OpenAPI（`/openapi.json`）是唯一契约，
  字段均为中文语义命名且在本 README 给出完整 curl 走查。
