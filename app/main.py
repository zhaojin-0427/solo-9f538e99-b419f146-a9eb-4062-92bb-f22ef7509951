"""展台木饰板补排 —— FastAPI + SQLite 服务入口。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
文档：
    Swagger UI : http://127.0.0.1:8000/docs
    ReDoc      : http://127.0.0.1:8000/redoc
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from .schemas import (
    ClampAbortIn,
    ClampActionIn,
    ClampOrderIn,
    ClampReopenIn,
    DryRunIn,
    JobCreate,
    ReportIn,
)
from .clamp_service import (
    STATUS_ABORTED,
    STATUS_OPEN,
    STATUS_RETURNED,
    build_order_plan,
    clamps_snapshot,
    current_clamps_from_order,
    expected_step,
    objective_code,
    order_detail,
    validate_before_create,
)
from .clamp_solver import OBJECTIVE_LABELS, plan_clamp_return
from .service import (
    board_records_from_payload,
    build_job_detail,
    evaluate_proposal,
)
from .solver import Board, OrientationError, canon_pattern, normalize_orientation, solve_layout
from .storage import Storage, new_clamp_order_id, new_job_id

DB_PATH = os.environ.get("BOOTH_DB_PATH", "data/booth.db")
storage = Storage(DB_PATH)

app = FastAPI(
    title="展台木饰板补排 · 最少揭板铺法服务",
    description=(
        "接收整排板位数、首尾要接的纹样号与至多 10 块等宽板的两端纹样号"
        "（旧板另填原板位、朝向、能否揭下），精确求出揭板最少的铺满铺法；"
        "工人可并发报板，入账时校验仍能按原最少揭板数铺完才固定，并返回余下铺法。\n\n"
        "**核心规则**：旧板移位/掉头/换掉均算揭 1 块；不可揭旧板保持原位原向；"
        "每板限用一次；掉头时两端对调；每处接缝纹样号必须相同。\n\n"
        "交互流程：`POST /api/jobs` 建单并取最优铺法 → 两端工人并发 `POST /api/jobs/{id}/reports` "
        "报板入账 → 受理后固定并返回 `current_plan.remaining_plan`；退回的提议只留审计记录，不改固定记录。"
    ),
    version="1.0.0",
    contact={"name": "booth-panel-planner"},
    openapi_tags=[
        {"name": "工单", "description": "创建排板工单、查询存单与铺法"},
        {"name": "报板入账", "description": "工人报板位/板号/朝向，并发安全的受理与退回"},
        {"name": "还夹单", "description": "夹具归还：建单、逐步回报、中止与重开"},
        {"name": "演示", "description": "开箱即用的示例载荷"},
        {"name": "系统", "description": "健康检查与首页"},
    ],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """把 pydantic 结构错误收敛成统一中文 reason（含模型内自定义 ValueError）。"""
    reasons: list[str] = []
    for err in exc.errors():
        msg = err.get("msg", "")
        ctx = err.get("ctx") or {}
        # 模型级自定义校验抛出的 ValueError，msg 即中文原因
        if "value_error" in err.get("type", ""):
            raw = ctx.get("error", msg)
            reasons.append(str(raw).removeprefix("ValueError: "))
        else:
            loc = ".".join(str(x) for x in err.get("loc", []) if x != "body")
            reasons.append(f"{loc}：{msg}" if loc else msg)
    return JSONResponse(status_code=422, content={
        "accepted": False,
        "reason": "；".join(dict.fromkeys(reasons)) or "请求字段校验未通过",
    })


# ---- 示例载荷（/docs “Try it out” 可直接用） -------------------------------

DEMO_KEEP_ALL = {
    "positions": 3,
    "start_pattern": 1,
    "end_pattern": 9,
    "boards": [
        {"board_id": "O1", "pattern_a": 1, "pattern_b": 2,
         "original_position": 0, "original_orientation": "a_left", "removable": True},
        {"board_id": "O2", "pattern_a": 2, "pattern_b": 3,
         "original_position": 1, "original_orientation": "a_left", "removable": False},
        {"board_id": "O3", "pattern_a": 3, "pattern_b": 9,
         "original_position": 2, "original_orientation": "a_left", "removable": True},
        {"board_id": "N9", "pattern_a": 9, "pattern_b": 100},
    ],
}

DEMO_FLIP_ONE = {
    "positions": 4,
    "start_pattern": 1,
    "end_pattern": 9,
    "boards": [
        {"board_id": "O1", "pattern_a": 1, "pattern_b": 2,
         "original_position": 0, "original_orientation": "a_left", "removable": True},
        {"board_id": "O2", "pattern_a": 2, "pattern_b": 3,
         "original_position": 1, "original_orientation": "a_left", "removable": False},
        # O3 当前在原位但装反了（b_left），最优做法是原地掉头 -> 揭 1 块
        {"board_id": "O3", "pattern_a": 3, "pattern_b": 4,
         "original_position": 2, "original_orientation": "b_left", "removable": True},
        {"board_id": "N4", "pattern_a": 4, "pattern_b": 9},
    ],
}

DEMO_INFEASIBLE = {
    "positions": 2,
    "start_pattern": 1,
    "end_pattern": 9,
    "boards": [
        {"board_id": "A", "pattern_a": 1, "pattern_b": 2},
        {"board_id": "B", "pattern_a": 3, "pattern_b": 9},
    ],
}


# ---- 系统 -----------------------------------------------------------------

@app.get("/health", tags=["系统"], summary="健康检查（含 SQLite 连通性）")
def health() -> dict[str, Any]:
    try:
        conn = storage.connect()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        db_ok = True
    except Exception as exc:  # pragma: no cover
        db_ok = False
        return JSONResponse(status_code=503, content={"status": "degraded", "db": False, "error": str(exc)})
    return {"status": "ok", "service": "booth-panel-planner", "db": db_ok, "db_path": storage.db_path}


@app.get("/", response_class=HTMLResponse, tags=["系统"], include_in_schema=False)
def index() -> str:
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>展台木饰板补排服务</title>
<style>body{font-family:-apple-system,"Segoe UI","Noto Sans CJK SC",sans-serif;max-width:860px;
margin:48px auto;padding:0 20px;color:#1f2937;line-height:1.7}
h1{font-size:28px} a{color:#2563eb} code{background:#f3f4f6;padding:2px 6px;border-radius:4px}
.card{border:1px solid #e5e7eb;border-radius:10px;padding:16px 20px;margin:16px 0}
.ok{color:#047857;font-weight:600}</style></head><body>
<h1>🪵 展台木饰板补排 · 最少揭板铺法</h1>
<p>FastAPI + SQLite 服务已启动。交互文档（可直接在线试调）：</p>
<ul><li><a href="/docs"><b>Swagger UI / /docs</b></a> —— 推荐演示入口</li>
<li><a href="/redoc">ReDoc 文档</a></li><li><a href="/health">/health 健康检查</a></li>
<li><a href="/api/demo/examples">/api/demo/examples 示例载荷</a></li>
<li><a href="/api/jobs">/api/jobs 已有存单</a></li></ul>
<div class="card"><b>还夹 API（夹具归还）</b>
<ol><li>先 <code>POST /api/jobs</code> 建排板工单，再 <code>POST /api/jobs/{job_id}/clamp-orders</code>
登记未干板位、登梯板位、至多 8 把夹具（每把至多两个可夹板位）与要归还的在用夹具，
选 <code>total</code>（夹卸总次数最少）或 <code>ladder</code>（登梯夹卸次数最少）出单。</li>
<li>凭单逐步 <code>POST /api/clamp-orders/{order_id}/actions</code> 回报；
重报只记一次，最后一步（卸目标夹）回报后才记为归还。</li>
<li>需要中止用 <code>POST /api/clamp-orders/{order_id}/abort</code>，
保留已回报夹位；再用 <code>POST /api/clamp-orders/{order_id}/reopen</code> 按实际夹位重排。</li></ol></div>
<div class="card"><b>最快演示</b>
<ol><li>打开 <code>/docs</code> → <code>POST /api/jobs</code> → 点 “Try it out”，
请求体可直接用 <code>DEMO_KEEP_ALL</code>（三块旧板全部保留，最少揭板 0）。</li>
<li>复制返回的 <code>job_id</code>，对 <code>POST /api/jobs/{job_id}/reports</code>
分别报板位 0 的 <code>O1/a_left</code> 与板位 2 的 <code>O3/a_left</code>（两端可并发）。</li>
<li>观察受理后返回的 <code>current_plan.remaining_plan</code> 与固定记录。</li></ol></div>
<p class="ok">求解为子集 DP 精确最优；所有入账在 SQLite 事务内完成，并发报板安全。</p>
</body></html>"""


@app.get("/api/demo/examples", tags=["演示"], summary="返回三套可直接使用的示例请求体")
def demo_examples() -> dict[str, Any]:
    return {
        "DEMO_KEEP_ALL": {
            "description": "3 板位：O1/O2/O3 均为旧板且原向与最优链一致（O2 不可揭），"
                           "另有一块新板 N9 作干扰。最优最少揭板数=0，三块旧板全部留用。",
            "request": DEMO_KEEP_ALL,
            "expected_min_removals": 0,
            "expected_plan": [
                {"position": 0, "board_id": "O1", "orientation": "a_left"},
                {"position": 1, "board_id": "O2", "orientation": "a_left"},
                {"position": 2, "board_id": "O3", "orientation": "a_left"},
            ],
        },
        "DEMO_FLIP_ONE": {
            "description": "4 板位：O3 旧板原位但当前装反（b_left），最优为原地掉头，揭 1 块。",
            "request": DEMO_FLIP_ONE,
            "expected_min_removals": 1,
        },
        "DEMO_INFEASIBLE": {
            "description": "2 板位：两板中间纹样 2≠3，接缝不通，返回无解原因。",
            "request": DEMO_INFEASIBLE,
            "expected_status": "infeasible",
        },
        "DEMO_CLAMP_ORDER_TOTAL": {
            "description": "还夹单（total）：4 块未干板、板位1 需登梯；目标夹 C1 在板位0。"
                           "经登梯短链 4 次完成（登梯 2 次），末步卸 C1 才归还。",
            "endpoint": "POST /api/jobs/{job_id}/clamp-orders",
            "request": DEMO_CLAMP_ORDER,
            "expected_total_actions": 4,
            "expected_ladder_actions": 2,
        },
        "DEMO_CLAMP_ORDER_LADDER": {
            "description": "同一现场改 ladder 出单：绕开登梯位，6 次完成、登梯 0 次。",
            "endpoint": "POST /api/jobs/{job_id}/clamp-orders",
            "request": {**DEMO_CLAMP_ORDER, "objective": "ladder"},
            "expected_total_actions": 6,
            "expected_ladder_actions": 0,
        },
    }


# ---- 工单 -----------------------------------------------------------------

def _create_job_response(job_id: str, payload: JobCreate, records: list[dict[str, Any]],
                         result) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "status": "feasible" if result.feasible else "infeasible",
        "positions": payload.positions,
        "start_pattern": canon_pattern(payload.start_pattern),
        "end_pattern": canon_pattern(payload.end_pattern),
        "original_min_removals": result.min_removals,
        "reason": "；".join(result.diagnostics) if result.diagnostics else None,
        "removal_summary": {
            "old_board_total": sum(1 for r in records if r["is_old"]),
            "removed_count": result.min_removals or 0,
            "kept_old_count": len(result.kept_old_boards),
            "removed": result.removed_boards,
            "kept": result.kept_old_boards,
        },
        "plan": result.to_plan(),
        "seams": result.seams,
        "next_action": (
            "铺法已求出。工人可按 plan 向 POST /api/jobs/{job_id}/reports 报 "
            "position/board_id/orientation；两端工人可同时报，系统按原最少揭板数把关。"
            if result.feasible else
            "该排按所给条件无解，reason 为原因；可调整板件纹样或旧板约束后重新建单。"
        ),
    }


@app.post(
    "/api/jobs",
    tags=["工单"],
    summary="建单：接收排参数并求出揭板最少的铺满铺法（SQLite 存单）",
    openapi_extra={
        "requestBody": {
            "content": {
                "application/json": {
                    "examples": {
                        "留旧板-零揭板": {"summary": "三块旧板全部保留", "value": DEMO_KEEP_ALL},
                        "掉头一块": {"summary": "旧板原位装反，原地掉头揭1块", "value": DEMO_FLIP_ONE},
                        "无解示例": {"summary": "接缝纹样不通", "value": DEMO_INFEASIBLE},
                        "中文键名": {
                            "summary": "也接受中文键名",
                            "value": {
                                "板位数": 3, "首接纹样号": 1, "尾接纹样号": 9,
                                "boards": [
                                    {"板号": "O1", "两端纹样": [1, 2], "原板位": 0,
                                     "朝向": "正向", "能否揭下": True},
                                    {"板号": "O2", "两端纹样": [2, 3], "原板位": 1,
                                     "朝向": "正向", "能否揭下": False},
                                    {"板号": "O3", "两端纹样": [3, 9], "原板位": 2,
                                     "朝向": "正向", "能否揭下": True},
                                ],
                            },
                        },
                    }
                }
            }
        }
    },
)
def create_job(payload: JobCreate) -> dict[str, Any]:
    try:
        records = board_records_from_payload(payload.boards)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    boards = [
        Board(
            index=i,
            board_id=r["board_id"],
            pattern_a=r["pattern_a"],
            pattern_b=r["pattern_b"],
            is_old=r["is_old"],
            original_position=r["original_position"],
            original_orientation=r["original_orientation"],
            removable=r["removable"] if r["removable"] is not None else True,
        )
        for i, r in enumerate(records)
    ]
    result = solve_layout(
        payload.positions, payload.start_pattern, payload.end_pattern, boards
    )

    job_id = new_job_id()
    spec = {
        "positions": payload.positions,
        "start_pattern": canon_pattern(payload.start_pattern),
        "end_pattern": canon_pattern(payload.end_pattern),
        "boards": records,
    }
    storage.create_job(
        job_id=job_id,
        n_positions=payload.positions,
        start_pattern=spec["start_pattern"],
        end_pattern=spec["end_pattern"],
        min_removals=result.min_removals,
        status="feasible" if result.feasible else "infeasible",
        reason="；".join(result.diagnostics) if result.diagnostics else None,
        spec=spec,
        initial_plan=result.to_plan() if result.feasible else None,
        boards=records,
    )
    return _create_job_response(job_id, payload, records, result)


@app.get("/api/jobs", tags=["工单"], summary="列出所有存单")
def list_jobs() -> dict[str, Any]:
    return {"jobs": storage.list_jobs()}


@app.get("/api/jobs/{job_id}", tags=["工单"], summary="查询存单：规格、固定记录、当前最优余下铺法")
def get_job(job_id: str) -> dict[str, Any]:
    job = storage.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"存单 {job_id} 不存在")
    return build_job_detail(job)


# ---- 报板 / 入账 ----------------------------------------------------------

@app.post(
    "/api/jobs/{job_id}/reports",
    tags=["报板入账"],
    summary="工人报板位/板号/朝向并即时入账；并发安全，按原最少揭板数把关",
    responses={
        200: {"description": "受理成功（或幂等重复），返回固定结果与余下铺法"},
        409: {"description": "提议被退回：无解或会使最少揭板数高于原 C*；固定记录不变"},
        404: {"description": "存单不存在"},
        422: {"description": "字段/朝向/板位非法"},
    },
)
def submit_report(job_id: str, body: ReportIn) -> JSONResponse:
    # 先做与工单无关的字段校验（朝向）
    try:
        orientation = normalize_orientation(body.orientation)
    except OrientationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # 事务外做只读前置检查，保证“无解单报板”的退回响应形状与其他退回一致
    pre_job = storage.get_job(job_id)
    if pre_job is None:
        raise HTTPException(status_code=404, detail=f"存单 {job_id} 不存在")
    if pre_job["status"] != "feasible" or pre_job["min_removals"] is None:
        return JSONResponse(
            status_code=409,
            content={
                "job_id": job_id,
                "accepted": False,
                "decision": "rejected",
                "reason": f"存单 {job_id} 创建时即无解"
                          f"（{pre_job.get('reason') or '无原因'}），不能报板入账。",
                "fixed_records_unchanged": True,
            },
        )
    if body.position >= int(pre_job["positions"]):
        raise HTTPException(
            status_code=422,
            detail=f"板位 {body.position} 超出本排范围 0..{int(pre_job['positions']) - 1}",
        )

    decision_kind: str | None = None
    decision_reason: str | None = None
    decision_min: int | None = None
    report_id: int | None = None

    with storage.immediate_transaction() as conn:
        job_row = storage.get_job_row(conn, job_id)
        if job_row is None:  # 防御性：无删除接口，正常不会发生
            raise HTTPException(status_code=404, detail=f"存单 {job_id} 不存在")
        if job_row["status"] != "feasible" or job_row["min_removals"] is None:
            return JSONResponse(  # pragma: no cover - 并发状态不变，仅防御
                status_code=409,
                content={"job_id": job_id, "accepted": False, "decision": "rejected",
                         "reason": "存单当前不可入账（初始无解）。",
                         "fixed_records_unchanged": True},
            )

        board_rows = conn.execute(
            "SELECT * FROM job_boards WHERE job_id=? ORDER BY ord, id", (job_id,)
        ).fetchall()
        fixed_rows = storage.list_fixed(conn, job_id)

        job_view = {
            "id": job_id,
            "positions": job_row["n_positions"],
            "start_pattern": job_row["start_pattern"],
            "end_pattern": job_row["end_pattern"],
            "min_removals": job_row["min_removals"],
            "boards": [dict(r) for r in board_rows],
            "fixed_placements": [dict(r) for r in fixed_rows],
        }
        decision = evaluate_proposal(
            job_view, body.position, body.board_id, body.orientation
        )
        decision_kind = decision.kind
        decision_reason = decision.reason
        decision_min = decision.constrained_min

        status = {
            "accept": "accepted",
            "reject": "rejected",
            "duplicate": "duplicate",
        }[decision.kind]
        report_id = storage.insert_report(
            conn,
            job_id=job_id,
            position=body.position,
            board_id=body.board_id,
            orientation=orientation,
            reporter=body.reporter,
            status=status,
            reason=decision.reason,
            constrained_min_removals=decision.constrained_min,
        )

        if decision.kind == "accept":
            storage.insert_fixed(
                conn,
                job_id=job_id,
                position=body.position,
                board_id=body.board_id,
                orientation=orientation,
                reporter=body.reporter,
                report_id=report_id,
            )
            storage.touch_job(conn, job_id)
        # reject / duplicate：只写 reports 审计，不动 fixed_placements

    # 事务已提交（或回滚），重新读取存单装配权威响应
    job = storage.get_job(job_id)
    assert job is not None
    detail = build_job_detail(job)

    base = {
        "job_id": job_id,
        "report_id": report_id,
        "reported": {
            "position": body.position,
            "board_id": body.board_id,
            "orientation": normalize_orientation(body.orientation),
            "reporter": body.reporter,
        },
        "original_min_removals": detail["original_min_removals"],
        "job": detail,
    }

    if decision_kind == "reject":
        base.update({
            "accepted": False,
            "decision": "rejected",
            "reason": decision_reason,
            "constrained_min_removals": decision_min,
            "fixed_records_unchanged": True,
        })
        return JSONResponse(status_code=409, content=base)

    base.update({
        "accepted": True,
        "decision": "accepted" if decision_kind == "accept" else "duplicate",
        "reason": decision_reason,
        "min_removals_now": detail["current_plan"]["min_removals"],
        "fixed_board": next(
            (f for f in detail["fixed_placements"]
             if f["position"] == body.position and f["board_id"] == body.board_id),
            None,
        ),
        "remaining_plan": detail["current_plan"]["remaining_plan"],
    })
    return JSONResponse(status_code=200, content=base)


@app.post(
    "/api/jobs/{job_id}/check",
    tags=["报板入账"],
    summary="试算报板提议（不落库、不改任何记录），用于固定前评估",
)
def check_report(job_id: str, body: DryRunIn) -> dict[str, Any]:
    try:
        normalize_orientation(body.orientation)
    except OrientationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    job = storage.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"存单 {job_id} 不存在")
    if job["status"] != "feasible":
        raise HTTPException(status_code=409, detail=f"存单 {job_id} 初始无解")
    decision = evaluate_proposal(job, body.position, body.board_id, body.orientation)
    return {
        "job_id": job_id,
        "would_accept": decision.kind in ("accept", "duplicate"),
        "decision": decision.kind,
        "reason": decision.reason,
        "constrained_min_removals": decision.constrained_min,
        "original_min_removals": job["min_removals"],
        "would_fix": {
            "position": body.position,
            "board_id": body.board_id,
            "orientation": normalize_orientation(body.orientation),
        },
        "note": "试算不写入 reports/fixed_placements；真正入账请调用 /reports。",
    }


@app.get("/api/jobs/{job_id}/reports", tags=["报板入账"], summary="查看报板审计流水")
def list_reports(job_id: str) -> dict[str, Any]:
    job = storage.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"存单 {job_id} 不存在")
    return {"job_id": job_id, "reports": job["reports"]}


# ---- 还夹单 ---------------------------------------------------------------

# /docs “Try it out” 可直接使用的还夹示例
DEMO_CLAMP_ORDER = {
    "wet_positions": [0, 1, 2, 3],
    "ladder_positions": [1],
    "target_clamp_id": "C1",
    "objective": "total",
    "clamps": [
        {"clamp_id": "C1", "compatible": [0], "position": 0},
        {"clamp_id": "C2", "compatible": [0, 2], "position": 2},
        {"clamp_id": "C4", "compatible": [0, 1], "position": 1},
        {"clamp_id": "C6", "compatible": [2, 3], "position": 3},
        {"clamp_id": "C5", "compatible": [1], "position": None},
        {"clamp_id": "C7", "compatible": [3], "position": None},
    ],
}


@app.post(
    "/api/jobs/{job_id}/clamp-orders",
    tags=["还夹单"],
    summary="建还夹单：登记夹具/未干/登梯板位与目标夹具，求精确最优逐步夹卸清单",
    responses={
        200: {"description": "排单成功，返回逐步清单与两项次数"},
        404: {"description": "工单不存在"},
        409: {"description": "该工单已有在办还夹单，或当前条件排不出（附原因）"},
        422: {"description": "登记字段非法（夹具数、可夹板位数、板位越界、目标空闲等）"},
    },
    openapi_extra={
        "requestBody": {
            "content": {
                "application/json": {
                    "examples": {
                        "夹卸总次数最少": {"summary": "total：经登梯短链", "value": DEMO_CLAMP_ORDER},
                        "登梯次数最少": {
                            "summary": "ladder：绕开登梯位",
                            "value": {**DEMO_CLAMP_ORDER, "objective": "ladder"},
                        },
                        "中文键名": {
                            "summary": "也接受中文键名",
                            "value": {
                                "未干板位": [0, 1], "登梯板位": [1],
                                "目标夹具": "C1", "出单目标": "总次数最少",
                                "夹具": [
                                    {"夹具编号": "C1", "可夹板位": [0], "当前板位": 0},
                                    {"夹具编号": "C2", "可夹板位": [0, 1], "当前板位": 1},
                                    {"夹具编号": "C3", "可夹板位": [0], "当前板位": None},
                                ],
                            },
                        },
                    }
                }
            }
        }
    },
)
def create_clamp_order(job_id: str, body: ClampOrderIn) -> JSONResponse:
    pre_job = storage.get_job(job_id)
    if pre_job is None:
        raise HTTPException(status_code=404, detail=f"存单 {job_id} 不存在")
    n_positions = int(pre_job["positions"])

    # 事务前字段/规则校验（不写库）
    _clamps, diag, objective = validate_before_create(body, n_positions)
    if diag:
        return JSONResponse(status_code=422, content={
            "job_id": job_id, "accepted": False, "reason": "；".join(diag),
        })

    with storage.immediate_transaction() as conn:
        if storage.get_job_row(conn, job_id) is None:
            raise HTTPException(status_code=404, detail=f"存单 {job_id} 不存在")
        if storage.find_open_clamp_order_row(conn, job_id) is not None:
            return JSONResponse(status_code=409, content={
                "job_id": job_id, "accepted": False,
                "reason": "同一工单同时只允许一张在办（open）还夹单；请先把当前单据"
                          "回报完成或中止后再建新单。",
            })

        _specs, result = build_order_plan(body, n_positions)
        if not result.feasible:
            # 排不出：不落 clamp_orders，直接 409 并说明原因
            return JSONResponse(status_code=409, content={
                "job_id": job_id, "accepted": False, "feasible": False,
                "reason": "；".join(result.diagnostics),
            })

        order_id = new_clamp_order_id()
        storage.insert_clamp_order(
            conn,
            order_id=order_id,
            job_id=job_id,
            target_clamp_id=body.target_clamp_id.strip(),
            objective=objective,
            wet_positions=sorted(set(body.wet_positions)),
            ladder_positions=sorted(set(body.ladder_positions)),
            clamps_snapshot=clamps_snapshot(body),
            plan=result.to_steps(),
            total_actions=result.total_actions,
            ladder_actions=result.ladder_actions,
        )
        storage.touch_job(conn, job_id)

    order = storage.get_clamp_order(order_id)
    assert order is not None
    detail = order_detail(order)
    return JSONResponse(status_code=200, content={
        "order_id": order_id, "job_id": job_id, "accepted": True, "status": STATUS_OPEN,
        "objective": objective,
        "total_actions": detail["total_actions"],
        "ladder_actions": detail["ladder_actions"],
        "order": detail,
    })


@app.get(
    "/api/clamp-orders/{order_id}",
    tags=["还夹单"],
    summary="查询还夹单：清单、已完成/剩余动作、当前状态",
)
def get_clamp_order(order_id: str) -> dict[str, Any]:
    order = storage.get_clamp_order(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"还夹单 {order_id} 不存在")
    return order_detail(order)


@app.get(
    "/api/jobs/{job_id}/clamp-orders",
    tags=["还夹单"],
    summary="列出某工单下全部还夹单（含已归还/已中止）",
)
def list_clamp_orders(job_id: str) -> dict[str, Any]:
    job = storage.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"存单 {job_id} 不存在")
    conn = storage.connect()
    try:
        rows = storage.list_clamp_order_rows(conn, job_id)
        orders = [order_detail(storage._clamp_order_to_dict(conn, r)) for r in rows]
    finally:
        conn.close()
    return {"job_id": job_id, "clamp_orders": orders}


@app.post(
    "/api/clamp-orders/{order_id}/actions",
    tags=["还夹单"],
    summary="凭单按序回报完成的夹/卸动作；重报只记一次，末步回报后才记为归还",
    responses={
        200: {"description": "动作受理（或幂等重复），返回推进后的单据"},
        404: {"description": "还夹单不存在"},
        409: {"description": "单据已归还/已中止，或回报序号与清单下一动不符"},
        422: {"description": "序号非法"},
    },
)
def report_clamp_action(order_id: str, body: ClampActionIn) -> JSONResponse:
    pre = storage.get_clamp_order(order_id)
    if pre is None:
        raise HTTPException(status_code=404, detail=f"还夹单 {order_id} 不存在")

    with storage.immediate_transaction() as conn:
        row = storage.get_clamp_order_row(conn, order_id)
        if row is None:  # pragma: no cover - 防御
            raise HTTPException(status_code=404, detail=f"还夹单 {order_id} 不存在")
        order = storage._clamp_order_to_dict(conn, row)

        if order["status"] != STATUS_OPEN:
            return JSONResponse(status_code=409, content={
                "order_id": order_id, "accepted": False, "status": order["status"],
                "reason": f"还夹单当前状态为 {order['status']}，旧单不能再推进；"
                          "如需继续，请按当前实际夹位调用重开接口。",
            })

        idem_key = str(body.step_no)
        existing = storage.get_clamp_action(conn, order_id, idem_key)
        if existing is not None:
            # 重报只记一次：返回幂等结果，不新增流水、不推进
            return JSONResponse(status_code=200, content={
                "order_id": order_id, "accepted": True, "decision": "duplicate",
                "status": order["status"], "step_no": body.step_no,
                "reason": "该序号动作已回报过，重报只记一次，未重复入账。",
                "order": order_detail(storage._clamp_order_to_dict(conn, row)),
            })

        expected = expected_step(order, body.step_no)
        if expected is None or body.step_no != order["next_step_no"]:
            want = order["next_step_no"]
            return JSONResponse(status_code=409, content={
                "order_id": order_id, "accepted": False, "status": STATUS_OPEN,
                "reason": f"须按清单顺序回报：当前应回报第 {want} 步，"
                          f"却收到第 {body.step_no} 步；请先回报第 {want} 步。",
                "next_action": order_detail(order)["next_action"],
            })

        storage.insert_clamp_action(
            conn,
            order_id=order_id,
            step_no=expected["step_no"],
            action=expected["action"],
            clamp_id=expected["clamp_id"],
            position=expected["position"],
            ladder=bool(expected["ladder"]),
            status="completed",
            reporter=body.reporter,
            idem_key=idem_key,
        )

        is_final = expected["step_no"] >= order["total_actions"]
        if is_final:
            # 最后一步（卸目标夹）回报后才记为归还
            storage.advance_clamp_order(conn, order_id, expected["step_no"],
                                        new_status=STATUS_RETURNED)
        else:
            storage.advance_clamp_order(conn, order_id, expected["step_no"])

        fresh_row = storage.get_clamp_order_row(conn, order_id)
        fresh = storage._clamp_order_to_dict(conn, fresh_row)
        result_status = fresh["status"]
        detail = order_detail(fresh)

    return JSONResponse(status_code=200, content={
        "order_id": order_id, "accepted": True, "decision": "accepted",
        "status": result_status,
        "completed_action": {
            "step_no": expected["step_no"], "action": expected["action"],
            "clamp_id": expected["clamp_id"], "position": expected["position"],
            "ladder": expected["ladder"],
        },
        "returned": result_status == STATUS_RETURNED,
        "next_action": detail["next_action"],
        "remaining_steps": detail["remaining_steps"],
        "order": detail,
    })


@app.post(
    "/api/clamp-orders/{order_id}/abort",
    tags=["还夹单"],
    summary="中止还夹单：保留已回报夹位，旧单置 aborted 且不能再推进",
)
def abort_clamp_order(order_id: str, body: ClampAbortIn) -> JSONResponse:
    pre = storage.get_clamp_order(order_id)
    if pre is None:
        raise HTTPException(status_code=404, detail=f"还夹单 {order_id} 不存在")

    with storage.immediate_transaction() as conn:
        row = storage.get_clamp_order_row(conn, order_id)
        if row is None:  # pragma: no cover
            raise HTTPException(status_code=404, detail=f"还夹单 {order_id} 不存在")
        order = storage._clamp_order_to_dict(conn, row)
        if order["status"] != STATUS_OPEN:
            return JSONResponse(status_code=409, content={
                "order_id": order_id, "accepted": False, "status": order["status"],
                "reason": f"还夹单已是 {order['status']} 状态，不能中止。",
            })
        storage.abort_clamp_order(conn, order_id, body.reason)
        fresh = storage._clamp_order_to_dict(
            conn, storage.get_clamp_order_row(conn, order_id))
        detail = order_detail(fresh)

    return JSONResponse(status_code=200, content={
        "order_id": order_id, "accepted": True, "status": STATUS_ABORTED,
        "reason": body.reason,
        "kept_completed_steps": detail["completed_steps"],
        "note": "已回报的夹位均保留；旧单不能再推进，可调用重开接口按实际夹位排新单。",
        "order": detail,
    })


@app.post(
    "/api/clamp-orders/{order_id}/reopen",
    tags=["还夹单"],
    summary="重开：按中止单保留的实际夹位重新求解一张新还夹单（可换出单目标/登记）",
    responses={
        200: {"description": "重排成功，返回新单据"},
        404: {"description": "原还夹单不存在"},
        409: {"description": "原单仍在办（须先中止）或当前实际夹位排不出"},
    },
)
def reopen_clamp_order(order_id: str, body: ClampReopenIn | None = None) -> JSONResponse:
    pre = storage.get_clamp_order(order_id)
    if pre is None:
        raise HTTPException(status_code=404, detail=f"还夹单 {order_id} 不存在")

    with storage.immediate_transaction() as conn:
        row = storage.get_clamp_order_row(conn, order_id)
        if row is None:  # pragma: no cover
            raise HTTPException(status_code=404, detail=f"还夹单 {order_id} 不存在")
        old = storage._clamp_order_to_dict(conn, row)
        job_row = storage.get_job_row(conn, old["job_id"])
        n_positions = int(job_row["n_positions"]) if job_row is not None else None

        if old["status"] == STATUS_OPEN:
            return JSONResponse(status_code=409, content={
                "order_id": order_id, "accepted": False,
                "reason": "原还夹单仍在办，重开前请先中止；同一工单同时只允许一张在办单。",
            })
        if storage.find_open_clamp_order_row(conn, old["job_id"]) is not None:
            return JSONResponse(status_code=409, content={
                "order_id": order_id, "accepted": False,
                "reason": "该工单已存在另一张在办还夹单，不能再重开。",
            })

        # 请求体给了完整新登记则整体替换；否则按原单保留的实际夹位与原参数重排。
        provided_new = body is not None and body.clamps is not None
        if provided_new:
            try:
                new_body = ClampOrderIn(
                    wet_positions=body.wet_positions if body.wet_positions is not None
                    else old["wet_positions"],
                    ladder_positions=body.ladder_positions if body.ladder_positions is not None
                    else old["ladder_positions"],
                    clamps=body.clamps,
                    target_clamp_id=body.target_clamp_id or old["target_clamp_id"],
                    objective=body.objective or old["objective"],
                )
            except Exception as exc:  # pydantic 校验错误
                return JSONResponse(status_code=422, content={
                    "order_id": order_id, "accepted": False, "reason": str(exc),
                })
            clamps, diag, objective = validate_before_create(new_body, n_positions)
            if diag:
                return JSONResponse(status_code=422, content={
                    "order_id": order_id, "accepted": False, "reason": "；".join(diag),
                })
            wet = set(new_body.wet_positions)
            ladder = set(new_body.ladder_positions)
            target_id = new_body.target_clamp_id.strip()
            clamps_for_solve = clamps
            snapshot = clamps_snapshot(new_body)
        else:
            objective = objective_code(body.objective) if (
                body is not None and body.objective) else old["objective"]
            if objective not in OBJECTIVE_LABELS:
                return JSONResponse(status_code=422, content={
                    "order_id": order_id, "accepted": False,
                    "reason": f"未知出单目标 {body.objective!r}，仅支持 total / ladder。",
                })
            wet = set(body.wet_positions) if (
                body is not None and body.wet_positions is not None) \
                else set(old["wet_positions"])
            ladder = set(body.ladder_positions) if (
                body is not None and body.ladder_positions is not None) \
                else set(old["ladder_positions"])
            if body is not None and body.target_clamp_id:
                target_id = body.target_clamp_id.strip()
            else:
                target_id = old["target_clamp_id"]
            clamps_for_solve = current_clamps_from_order(old)
            snapshot = [
                {"clamp_id": c.clamp_id, "compatible": list(c.compatible),
                 "position": c.position}
                for c in clamps_for_solve
            ]

        result = plan_clamp_return(
            clamps_for_solve, wet_positions=wet, ladder_positions=ladder,
            target_id=target_id, objective=objective, n_positions=n_positions,
        )
        if not result.feasible:
            return JSONResponse(status_code=409, content={
                "order_id": order_id, "accepted": False, "feasible": False,
                "reason": "按当前实际夹位重排失败：" + "；".join(result.diagnostics),
            })

        new_id = new_clamp_order_id()
        storage.insert_clamp_order(
            conn,
            order_id=new_id,
            job_id=old["job_id"],
            target_clamp_id=target_id,
            objective=objective,
            wet_positions=sorted(wet),
            ladder_positions=sorted(ladder),
            clamps_snapshot=snapshot,
            plan=result.to_steps(),
            total_actions=result.total_actions,
            ladder_actions=result.ladder_actions,
        )
        storage.touch_job(conn, old["job_id"])

    new_order = storage.get_clamp_order(new_id)
    assert new_order is not None
    return JSONResponse(status_code=200, content={
        "order_id": new_id, "reopened_from": order_id, "job_id": old["job_id"],
        "accepted": True, "status": STATUS_OPEN, "objective": objective,
        "total_actions": result.total_actions,
        "ladder_actions": result.ladder_actions,
        "order": order_detail(new_order),
    })


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
    )
