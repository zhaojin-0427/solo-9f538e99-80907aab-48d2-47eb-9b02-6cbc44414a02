"""织坊余纱续绕工单服务（FastAPI）。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
演示入口：http://localhost:8000/docs
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

from . import db, service
from .schemas import BreakIn, OrderCreate, ReportIn, RewindIn, ScrapIn

APP_TITLE = "织坊同色余纱续绕接单系统"
APP_DESCRIPTION = """
把至多 8 筒同色余纱按给定筒序接成一根经纱，覆盖「废边 + 试布块」排列。

核心规则：

* 接头只能落在**废边**或**已报废的试布**内；
* 续绕单按步骤列出每筒用量与接头坐标（整厘米）；
* 绕工凭当前续绕单的步骤号报实绕长度，**同一步骤重报只记一笔**；
* 实绕短于计划即视为纱筒提前用尽，按实绕位置自动重排，旧单未做步骤停用；
* 断在试布内可「拆回上一道废边再绕」（拆下的纱不回用）或「报废这块再接」；
* 任何重排都保证未报废试布块数 ≥ 最低交样块数；无解时返回缺口并保留全部实绕记录。

报废确认（`POST /api/orders/{id}/scrap`）以**短报记录的实际用尽点**和待报废试布为准：
省略位置/段号时照常办理；传入与短报不符的位置或段号会被退回（待确认状态与原台账不变）。
核对发现历史报废确认与短报不符的工单（含已显示完工的）会标为 `pending_verification`
（待核），暂停新的报数、断纱及恢复操作，详情列出用尽点、错报位置与误报废段。

演示建议：打开 `/docs`，先 `POST /api/orders` 建单，再按返回的
`current_sheet.steps` 逐步骤 `POST /api/orders/{id}/reports`。
"""

ROOT_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>织坊余纱续绕系统</title>
<style>
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:860px;margin:48px auto;padding:0 20px;color:#1f2937;line-height:1.7}
h1{font-size:28px;margin-bottom:8px} .sub{color:#6b7280;margin-top:0}
.card{border:1px solid #e5e7eb;border-radius:12px;padding:20px 24px;margin:20px 0;box-shadow:0 1px 2px rgba(0,0,0,.04)}
a.btn{display:inline-block;background:#0f766e;color:#fff;padding:10px 22px;border-radius:8px;text-decoration:none;font-weight:600;margin-right:12px}
a.link{color:#0f766e}
code{background:#f3f4f6;padding:2px 6px;border-radius:4px}
ul{padding-left:22px}
</style></head><body>
<h1>织坊同色余纱续绕接单系统</h1>
<p class="sub">FastAPI + SQLite · 整厘米排程 · 接头禁区校验 · 实绕进度与重排</p>
<div class="card">
  <a class="btn" href="/docs">打开 /docs 交互式演示</a>
  <a class="link" href="/redoc">ReDoc 文档</a> · <a class="link" href="/healthz">健康检查</a>
</div>
<div class="card">
  <strong>最快演示路径</strong>
  <ol>
    <li>在 <code>POST /api/orders</code> 用示例体建单（5 段排列 + 2 筒余纱 + 最低 2 块）；</li>
    <li>从响应 <code>current_sheet</code> 读取步骤、每筒用量与接头位置；</li>
    <li>用 <code>POST /api/orders/{id}/reports</code> 按步骤号报实绕长度（可重复提交验证幂等）；</li>
    <li>尝试短报触发“提前用尽重排”，或用 <code>/breaks</code> + 拆回/报废体验断纱恢复；</li>
    <li><code>GET /api/orders/{id}</code> 查看工单、版本、实绕台账与事件流。</li>
  </ol>
  <p>完整 curl  walkthrough 见仓库 <code>README.md</code>。</p>
</div>
</body></html>"""


def create_app() -> FastAPI:
    app = FastAPI(
        title=APP_TITLE,
        description=APP_DESCRIPTION,
        version="1.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_tags=[
            {"name": "工单", "description": "建单、查询工单与续绕单"},
            {"name": "进度", "description": "绕工报实绕长度（幂等）"},
            {"name": "断纱恢复", "description": "断在试布内后的拆回 / 报废处理"},
        ],
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 启动即建表（幂等），便于直接 uvicorn 与测试 TestClient 使用。
    # 随后核对既有库中的历史工单：报废确认与短报用尽点不符的（含已完工单）
    # 标为待核；只追加复核记录与事件，不动原台账。
    db.init_db()
    service.audit_all_orders()

    @app.exception_handler(service.ApiError)
    async def api_error_handler(_: Request, exc: service.ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "请求参数校验失败：长度必须为正整数整厘米，筒数至多 8，步骤号为正整数。",
                    "details": jsonable_encoder(exc.errors()),
                }
            },
        )

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def root() -> HTMLResponse:
        return HTMLResponse(ROOT_HTML)

    @app.get("/healthz", tags=["工单"], summary="健康检查")
    async def healthz() -> dict:
        conn = db.connect()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"status": "ok", "service": "weaving-continuation", "db": db.DB_PATH}

    # ---- 工单 -------------------------------------------------------------

    @app.post(
        "/api/orders",
        tags=["工单"],
        status_code=201,
        summary="创建工单并生成首版续绕单（无解时返回 no_solution 与缺口）",
    )
    async def create_order(payload: OrderCreate) -> dict:
        return service.create_order(payload)

    @app.get("/api/orders", tags=["工单"], summary="工单列表")
    async def list_orders() -> list[dict]:
        return service.list_orders()

    @app.get("/api/orders/{order_id}", tags=["工单"], summary="工单详情（含当前续绕单、版本、实绕记录、事件流）")
    async def get_order(order_id: str) -> dict:
        return service.get_order_safe(order_id)

    # ---- 进度 -------------------------------------------------------------

    @app.post(
        "/api/orders/{order_id}/reports",
        tags=["进度"],
        summary="按步骤号报实绕长度；同一步骤重复提交只记一笔",
    )
    async def report(order_id: str, payload: ReportIn) -> dict:
        return service.submit_report(order_id, payload)

    # ---- 断纱 -------------------------------------------------------------

    @app.post(
        "/api/orders/{order_id}/breaks",
        tags=["断纱恢复"],
        status_code=201,
        summary="登记断在试布内的断纱（给出步骤号与断前实绕长度/绝对坐标）",
    )
    async def open_break(order_id: str, payload: BreakIn) -> dict:
        return service.open_break(order_id, payload)

    @app.post(
        "/api/orders/{order_id}/breaks/{incident_id}/rewind",
        tags=["断纱恢复"],
        summary="拆回上一道废边再绕（拆下的纱不回用），按回拆点重排",
    )
    async def rewind_break(order_id: str, incident_id: str, payload: RewindIn | None = None) -> dict:
        note = payload.note if payload else None
        return service.resolve_rewind(order_id, incident_id, note=note)

    @app.post(
        "/api/orders/{order_id}/breaks/{incident_id}/scrap",
        tags=["断纱恢复"],
        summary="报废断口所在试布块并从断口处再接重排",
    )
    async def scrap_break(order_id: str, incident_id: str) -> dict:
        return service.resolve_scrap_break(order_id, incident_id)

    @app.post(
        "/api/orders/{order_id}/scrap",
        tags=["断纱恢复"],
        summary="报废确认：以短报实际用尽点/待报废试布为准（省略照常办理，不符退回）",
    )
    async def scrap_block(order_id: str, payload: ScrapIn) -> dict:
        return service.scrap_decision(order_id, payload)

    return app


app = create_app()
