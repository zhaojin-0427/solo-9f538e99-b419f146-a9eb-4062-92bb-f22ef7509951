"""还夹业务编排：把请求模型转成求解器输入，并封装建单/回报/中止/重开规则。

与排板服务一致，这里只放纯业务判定与响应装配；真正的 SQLite 事务与并发
串行化由路由层调用 ``Storage.immediate_transaction`` 完成。

关键规则（与任务约定逐条对应）：

* 同一工单同时只允许一张 ``open`` 还夹单；建第二张返回 409。
* 凭单按序回报：只接受“下一个待回报序号”；已完成序号的重报按幂等处理，
  只记一次（``clamp_order_actions`` 上有唯一幂等键）。
* 最后一步（卸目标夹）回报后才把单据置为 ``returned``（归还成立）。
* 中止保留已回报的夹位快照，旧单置 ``aborted`` 且不能再推进；
  重开按“当前实际夹位”重新求解一张新单。
"""

from __future__ import annotations

from typing import Any

from .clamp_solver import (
    OBJECTIVE_LABELS,
    OBJECTIVE_TOTAL,
    ClampSpec,
    plan_clamp_return,
    validate_spec,
)
from .schemas import ClampOrderIn

# 单据状态
STATUS_OPEN = "open"
STATUS_RETURNED = "returned"
STATUS_ABORTED = "aborted"


# ---- 模型转换 -------------------------------------------------------------

def specs_from_payload(body: ClampOrderIn) -> list[ClampSpec]:
    return [
        ClampSpec(
            clamp_id=c.clamp_id.strip(),
            compatible=tuple(c.compatible),
            position=c.position,
        )
        for c in body.clamps
    ]


def clamps_snapshot(body: ClampOrderIn) -> list[dict[str, Any]]:
    return [
        {
            "clamp_id": c.clamp_id.strip(),
            "compatible": list(c.compatible),
            "position": c.position,
        }
        for c in body.clamps
    ]


def current_clamps_from_order(order: dict[str, Any]) -> list[ClampSpec]:
    """按一张（可能已中止、已部分回报的）单据还原当前实际夹位。

    做法：从建单登记的初始夹位出发，顺序重放已完成动作，得到每把夹具的
    当前板位；可夹板位登记不变。
    """
    positions = {c["clamp_id"]: c["position"] for c in order["clamps"]}
    done = [a for a in order.get("actions", []) if a["status"] == "completed"]
    for a in sorted(done, key=lambda x: x["step_no"]):
        cid = a["clamp_id"]
        if a["action"] == "夹":
            positions[cid] = a["position"]
        else:  # 卸
            positions[cid] = None
    return [
        ClampSpec(
            clamp_id=c["clamp_id"],
            compatible=tuple(c["compatible"]),
            position=positions[c["clamp_id"]],
        )
        for c in order["clamps"]
    ]


def objective_code(raw: str) -> str:
    code = (raw or OBJECTIVE_TOTAL).strip().lower()
    aliases = {
        "total": "total", "t": "total", "总次数": "total", "总次数最少": "total",
        "夹卸总次数": "total", "夹卸总次数最少": "total",
        "ladder": "ladder", "l": "ladder", "登梯": "ladder",
        "登梯次数": "ladder", "登梯次数最少": "ladder",
        "登梯夹卸次数": "ladder", "登梯板位夹卸次数最少": "ladder",
    }
    return aliases.get(code, code)


# ---- 建单 -----------------------------------------------------------------

def build_order_plan(
    body: ClampOrderIn, n_positions: int | None
) -> tuple[list[ClampSpec], Any]:
    """返回 (夹具规格, 求解结果)；objective 已归一。"""
    clamps = specs_from_payload(body)
    objective = objective_code(body.objective)
    result = plan_clamp_return(
        clamps,
        wet_positions=set(body.wet_positions),
        ladder_positions=set(body.ladder_positions),
        target_id=body.target_clamp_id.strip(),
        objective=objective,
        n_positions=n_positions,
    )
    return clamps, result


def validate_before_create(
    body: ClampOrderIn, n_positions: int | None
) -> tuple[list[ClampSpec], list[str], str]:
    """供路由在事务前做字段级校验，返回 (规格, 诊断, 归一objective)。"""
    clamps = specs_from_payload(body)
    objective = objective_code(body.objective)
    if objective not in OBJECTIVE_LABELS:
        return clamps, [f"未知出单目标 {body.objective!r}，仅支持 total / ladder。"], objective
    diag = validate_spec(
        clamps,
        set(body.wet_positions),
        set(body.ladder_positions),
        body.target_clamp_id.strip(),
        n_positions,
    )
    return clamps, diag, objective


# ---- 详情装配 -------------------------------------------------------------

def order_detail(order: dict[str, Any]) -> dict[str, Any]:
    plan = order["plan"]
    done_steps = {a["step_no"] for a in order.get("actions", [])
                  if a["status"] == "completed"}
    return {
        "order_id": order["id"],
        "job_id": order["job_id"],
        "status": order["status"],
        "target_clamp_id": order["target_clamp_id"],
        "objective": order["objective"],
        "objective_label": OBJECTIVE_LABELS.get(order["objective"], order["objective"]),
        "wet_positions": order["wet_positions"],
        "ladder_positions": order["ladder_positions"],
        "clamps": order["clamps"],
        "total_actions": order["total_actions"],
        "ladder_actions": order["ladder_actions"],
        "last_completed_step": order["last_completed_step"],
        "next_step_no": order["next_step_no"],
        "reason": order["reason"],
        "created_at": order.get("created_at"),
        "updated_at": order.get("updated_at"),
        "plan": plan,
        "next_action": next((s for s in plan if s["step_no"] == order["next_step_no"]), None),
        "remaining_steps": [s for s in plan if s["step_no"] not in done_steps],
        "completed_steps": sorted(done_steps),
        "actions": order.get("actions", []),
    }


def expected_step(order: dict[str, Any], step_no: int) -> dict[str, Any] | None:
    return next((s for s in order["plan"] if s["step_no"] == step_no), None)
