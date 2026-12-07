"""把存储行 / 请求模型转换为求解器输入，并实现“入账不变量”判定。

核心约定：每个工单在创建时求出原最优最少揭板数 ``C*``。
每次报板入账，都把“已有固定 + 本次提议”作为硬约束重新精确求解：

* 无解                      -> 退回，原因来自求解诊断，固定记录不变；
* 有解但最少揭板数 > C*     -> 退回（该提议无法再按原最少揭板数铺完），固定记录不变；
* 有解且最少揭板数 == C*    -> 受理，写入 fixed_placements，并返回余下铺法。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .solver import (
    Board,
    SolveResult,
    canon_pattern,
    normalize_orientation,
    solve_layout,
)


@dataclass
class Decision:
    kind: str                      # accept / reject / duplicate
    reason: str | None
    constrained_min: int | None
    result: SolveResult | None


# ---- 载荷 / 行 -> 求解器对象 ----------------------------------------------

def board_records_from_payload(boards_in: list[Any]) -> list[dict[str, Any]]:
    """把 pydantic BoardIn 列表转成可持久化的规范记录，并做业务校验。"""
    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_orig_pos: dict[int, str] = {}

    for b in boards_in:
        bid = b.board_id.strip()
        if not bid:
            raise ValueError("存在空的板号")
        if bid in seen_ids:
            raise ValueError(f"板号重复：{bid} 在同一存单中只能出现一次（每块板限用一次）")
        seen_ids.add(bid)

        pa = canon_pattern(b.pattern_a)
        pb = canon_pattern(b.pattern_b)
        if pa == "" or pb == "":
            raise ValueError(f"板 {bid} 的两端纹样号不能为空")

        orig_pos = b.original_position
        orig_ori = None
        if b.original_orientation is not None and str(b.original_orientation).strip() != "":
            orig_ori = normalize_orientation(b.original_orientation)

        is_old = orig_pos is not None
        removable = b.removable
        if is_old:
            if orig_ori is None:
                raise ValueError(
                    f"旧板 {bid} 填写了原板位 {orig_pos}，但缺少/无法识别原朝向"
                    f"（请用 a_left=正向 或 b_left=掉头，也可写“正向/掉头”）"
                )
            if orig_pos in seen_orig_pos:
                raise ValueError(
                    f"原板位 {orig_pos} 同时填给了旧板 {seen_orig_pos[orig_pos]} 和 {bid}，"
                    f"一块板位上原只能有一块贴好的板"
                )
            seen_orig_pos[orig_pos] = bid
            if removable is None:
                # 未显式说明能否揭下时，按“可揭”处理（能留则留，必要时可揭）
                removable = True
            if removable is False and orig_pos is None:
                raise ValueError(f"不可揭旧板 {bid} 必须填写原板位")
        else:
            # 新板不应携带旧板朝向/可揭标志造成歧义；忽略这些字段
            orig_ori = None
            removable = None

        records.append({
            "board_id": bid,
            "pattern_a": pa,
            "pattern_b": pb,
            "is_old": is_old,
            "original_position": orig_pos,
            "original_orientation": orig_ori,
            "removable": removable,
        })
    return records


def boards_from_rows(rows: list[Any]) -> list[Board]:
    boards: list[Board] = []
    for i, r in enumerate(rows):
        d = dict(r)
        removable_raw = d.get("removable")
        if d.get("is_old"):
            removable = bool(removable_raw) if removable_raw is not None else True
        else:
            removable = True
        boards.append(Board(
            index=i,
            board_id=d["board_id"],
            pattern_a=canon_pattern(d["pattern_a"]),
            pattern_b=canon_pattern(d["pattern_b"]),
            is_old=bool(d.get("is_old")),
            original_position=d.get("original_position"),
            original_orientation=d.get("original_orientation"),
            removable=removable,
        ))
    return boards


def locks_from_fixed(fixed_rows: list[Any], boards: list[Board]) -> dict[int, tuple[int, str]]:
    index_by_id = {b.board_id: b.index for b in boards}
    locks: dict[int, tuple[int, str]] = {}
    for r in fixed_rows:
        d = dict(r)
        bid = d["board_id"]
        if bid not in index_by_id:
            # 理论上不会发生（外键+同一工单板清单）；防御性跳过会导致求解失真，故直接报错
            raise ValueError(f"固定记录引用了本单不存在的板号 {bid}")
        o = normalize_orientation(d["orientation"])
        locks[int(d["position"])] = (index_by_id[bid], o)
    return locks


# ---- 详情装配 -------------------------------------------------------------

def fixed_echo(fixed_rows: list[Any]) -> list[dict[str, Any]]:
    from .solver import ORIENT_LABELS

    out = []
    for r in fixed_rows:
        d = dict(r)
        try:
            o = normalize_orientation(d["orientation"])
        except Exception:
            o = d["orientation"]
        out.append({
            "id": d.get("id"),
            "position": int(d["position"]),
            "board_id": d["board_id"],
            "orientation": o,
            "orientation_label": ORIENT_LABELS.get(o, o),
            "reporter": d.get("reporter"),
            "report_id": d.get("report_id"),
            "created_at": d.get("created_at"),
        })
    return out


def build_job_detail(job: dict[str, Any]) -> dict[str, Any]:
    boards = boards_from_rows(job["boards"])
    fixed_rows = job.get("fixed_placements", [])
    try:
        locks = locks_from_fixed(fixed_rows, boards)
        solve_error: str | None = None
    except ValueError as exc:
        locks = {}
        solve_error = str(exc)

    result = None
    if solve_error is None:
        result = solve_layout(
            int(job["positions"]),
            job["start_pattern"],
            job["end_pattern"],
            boards,
            locks,
        )

    n = int(job["positions"])
    fixed_positions = {int(dict(r)["position"]) for r in fixed_rows}
    # “余下铺法”= 尚未被工人报板受理固定的板位（含不可揭、待工人确认的旧板）
    remaining_steps = (
        [s.to_dict() for s in result.steps if s.position not in fixed_positions]
        if result.feasible and result.steps else []
    )
    detail: dict[str, Any] = {
        "job_id": job["id"],
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "positions": n,
        "start_pattern": job["start_pattern"],
        "end_pattern": job["end_pattern"],
        "initial_status": job["status"],
        "initial_reason": job.get("reason"),
        "original_min_removals": job["min_removals"],
        "boards": [dict(r) for r in job["boards"]],
        "fixed_placements": fixed_echo(fixed_rows),
        "fixed_count": len(fixed_rows),
        "remaining_positions": [p for p in range(n) if p not in fixed_positions],
        "all_reported": len(fixed_rows) >= n,
        "reports": job.get("reports", []),
    }

    if solve_error is not None:
        detail["current_plan"] = {
            "feasible": False,
            "min_removals": None,
            "reason": solve_error,
            "plan": [],
            "remaining_plan": [],
            "seams": [],
            "removed_boards": [],
            "kept_old_boards": [],
        }
        return detail

    assert result is not None
    detail["current_plan"] = {
        "feasible": result.feasible,
        "min_removals": result.min_removals,
        "reason": "；".join(result.diagnostics) if result.diagnostics else None,
        "plan": result.to_plan(),
        "remaining_plan": remaining_steps,
        "seams": result.seams,
        "removed_boards": result.removed_boards,
        "kept_old_boards": result.kept_old_boards,
    }
    return detail


# ---- 报板决策（纯函数，便于在事务内调用） ----------------------------------

def evaluate_proposal(job: dict[str, Any], position: int, board_id: str,
                      orientation_raw: str) -> Decision:
    boards = boards_from_rows(job["boards"])
    by_id = {b.board_id: b for b in boards}
    c_star = job.get("min_removals")

    if board_id not in by_id:
        available = ", ".join(by_id.keys())
        return Decision(
            "reject",
            f"板号 {board_id!r} 不在本存单的板件清单中；本单可用板号：{available}。",
            None, None,
        )

    orientation = normalize_orientation(orientation_raw)
    n = int(job["positions"])
    if not (0 <= position < n):
        return Decision("reject", f"板位 {position} 超出本排范围 0..{n - 1}。", None, None)

    fixed_rows = job.get("fixed_placements", [])
    for r in fixed_rows:
        d = dict(r)
        fpos = int(d["position"])
        fbid = d["board_id"]
        fori = normalize_orientation(d["orientation"])
        if fpos == position:
            if fbid == board_id and fori == orientation:
                locks = locks_from_fixed(fixed_rows, boards)
                res = solve_layout(n, job["start_pattern"], job["end_pattern"], boards, locks)
                return Decision("duplicate", None, res.min_removals if res.feasible else None, res)
            return Decision(
                "reject",
                f"板位 {position} 已受理固定为板 {fbid}（{fori}），该位不能再改报；"
                f"本次提议（板 {board_id}，朝向 {orientation}）退回，固定记录不变。",
                None, None,
            )
        if fbid == board_id:
            return Decision(
                "reject",
                f"板号 {board_id} 已受理固定在板位 {fpos}（每块板限用一次），"
                f"不能再把它报到板位 {position}；提议退回，固定记录不变。",
                None, None,
            )

    locks = locks_from_fixed(fixed_rows, boards)
    candidate_locks = dict(locks)
    candidate_locks[position] = (by_id[board_id].index, orientation)
    result = solve_layout(
        n, job["start_pattern"], job["end_pattern"], boards, candidate_locks
    )

    if not result.feasible:
        return Decision("reject", "；".join(result.diagnostics), None, result)

    if c_star is None:
        return Decision("reject", "本单创建时即无解，没有“原最少揭板数”可供入账核对。",
                         result.min_removals, result)

    if result.min_removals is not None and result.min_removals > int(c_star):
        return Decision(
            "reject",
            f"该报板在已有固定记录上可以铺满，但精确求解得到的最少揭板数为 "
            f"{result.min_removals} 块，高于本单原最优最少揭板数 {c_star} 块。"
            f"按“入账时须仍能按原最少揭板数铺完”的约定，此提议不能受理，已退回；"
            f"固定记录未做任何改动。",
            result.min_removals, result,
        )

    return Decision("accept", None, result.min_removals, result)
