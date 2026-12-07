"""还夹规划求解器（纯函数、无 IO，便于单测与暴力 oracle 对比）。

业务模型（与任务约定一致）：

* 一排板的若干板位中，工长标出 **未干板位** ``wet_positions``：这类板位上的胶
  没干，任意一步做完后每块未干板仍至少有一把夹具夹着；
* 其中部分板位需要登梯才能作业，记为 ``ladder_positions``；
* 至多 8 把夹具，每把夹具登记至多两个 **可夹板位** ``compatible``，
  以及当前夹在哪个板位（``None`` = 空闲）。一把夹具一次只能夹一块板，
  挪夹必须先卸再夹（拆成“卸”“夹”两个动作，各算一次夹卸）；
* 指定一把 **在用** 的目标夹具要归还：规划出逐步夹卸清单，
  **最后一步** 才把目标夹具卸下（卸下即视为归还动作）；
* 两种出单目标：
    - ``total``  按夹卸总次数最少（并列时登梯次数最少）；
    - ``ladder`` 按登梯板位的夹卸次数最少（并列时总次数最少）。
  无论按哪条出单，单据上都同时列出“夹卸总次数”和“登梯夹卸次数”两项。

求解方法：状态 = 每把夹具当前所在板位（-1=空闲）的元组；每个动作是
“某把夹具夹上某个可夹板位”或“某把夹具从板位卸下”，单位代价，
Dijkstra 在满足“每步后未干板位全覆盖”的可行状态空间内按字典序代价搜索，
因此返回的清单对所选目标是 **精确最优**，不是启发式。目标夹具在搜索中
保持原位（其最终卸下只可能是最后一步，任何提前卸下都不可能更优），
找到最优终态后再把“卸目标夹”作为最后一步拼回。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---- 出单目标 -------------------------------------------------------------

OBJECTIVE_TOTAL = "total"     # 夹卸总次数最少
OBJECTIVE_LADDER = "ladder"  # 登梯板位夹卸次数最少

OBJECTIVE_LABELS = {
    OBJECTIVE_TOTAL: "夹卸总次数最少",
    OBJECTIVE_LADDER: "登梯板位夹卸次数最少",
}

IDLE = -1  # 状态元组里表示“空闲”的板位哨兵


@dataclass(frozen=True)
class ClampSpec:
    """一把夹具的登记信息。"""

    clamp_id: str
    compatible: tuple[int, ...]                 # 至多两个可夹板位
    position: int | None                        # 当前板位；None=空闲


@dataclass(frozen=True)
class Action:
    """单个夹卸动作。kind: attach=夹 / detach=卸。"""

    kind: str
    clamp_id: str
    position: int | None                        # attach 必给板位；detach 给原板位
    ladder: bool                                # 该动作是否在登梯板位上


@dataclass
class PlanStep:
    """清单上的一步（序号从 1 开始），并附做完这一步后的现场快照。"""

    step_no: int
    action: str                                 # “夹”/“卸”
    clamp_id: str
    position: int | None
    ladder: bool
    clamp_positions: dict[str, int | None]      # 动作后每把夹具所在板位
    wet_coverage: list[int]                     # 动作后仍被夹住的未干板位


@dataclass
class ClampPlanResult:
    feasible: bool
    objective: str
    steps: list[PlanStep] = field(default_factory=list)
    total_actions: int = 0
    ladder_actions: int = 0
    diagnostics: list[str] = field(default_factory=list)

    def to_steps(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for s in self.steps:
            out.append({
                "step_no": s.step_no,
                "action": s.action,
                "clamp_id": s.clamp_id,
                "position": s.position,
                "ladder": s.ladder,
                "clamp_positions": dict(s.clamp_positions),
                "wet_coverage": list(s.wet_coverage),
            })
        return out


# ---- 输入校验（返回中文诊断，不抛异常，由服务层映射为 422/409） -----------

def validate_spec(
    clamps: list[ClampSpec],
    wet_positions: set[int],
    ladder_positions: set[int],
    target_id: str,
    n_positions: int | None = None,
) -> list[str]:
    diag: list[str] = []

    if not 1 <= len(clamps) <= 8:
        diag.append(f"夹具数量须在 1..8 把之间，实得 {len(clamps)} 把。")

    ids = [c.clamp_id for c in clamps]
    if len(set(ids)) != len(ids):
        dup = sorted({x for x in ids if ids.count(x) > 1})
        diag.append(f"夹具编号重复：{', '.join(dup)}；同一工单内夹具编号必须唯一。")

    target = next((c for c in clamps if c.clamp_id == target_id), None)
    if target is None:
        diag.append(f"目标夹具 {target_id!r} 不在夹具登记清单中。")
    elif target.position is None:
        diag.append(f"目标夹具 {target_id} 当前为空闲状态；还夹单只能指定一把在用夹具。")

    if n_positions is not None:
        bad_wet = [p for p in wet_positions if not (0 <= p < n_positions)]
        if bad_wet:
            diag.append(f"未干板位 {sorted(bad_wet)} 超出本排板位范围 0..{n_positions - 1}。")
        bad_lad = [p for p in ladder_positions if not (0 <= p < n_positions)]
        if bad_lad:
            diag.append(f"登梯板位 {sorted(bad_lad)} 超出本排板位范围 0..{n_positions - 1}。")

    for c in clamps:
        if len(c.compatible) > 2:
            diag.append(f"夹具 {c.clamp_id} 登记了 {len(c.compatible)} 个可夹板位，"
                        f"一把夹具至多登记两个板位。")
        if len(set(c.compatible)) != len(c.compatible):
            diag.append(f"夹具 {c.clamp_id} 的可夹板位存在重复登记：{list(c.compatible)}。")
        if n_positions is not None:
            bad = [p for p in c.compatible if not (0 <= p < n_positions)]
            if bad:
                diag.append(f"夹具 {c.clamp_id} 的可夹板位 {bad} 超出本排范围 "
                            f"0..{n_positions - 1}。")
        if c.position is not None:
            if n_positions is not None and not (0 <= c.position < n_positions):
                diag.append(f"夹具 {c.clamp_id} 当前所在板位 {c.position} 超出本排范围 "
                            f"0..{n_positions - 1}。")
            elif c.position not in c.compatible:
                diag.append(f"夹具 {c.clamp_id} 当前夹在板位 {c.position}，"
                            f"但该板位不在它登记的可夹板位 {list(c.compatible)} 中。")

    if not diag:
        # 初始现场只要求“一把夹具只夹一块板”（position 单值天然保证）；
        # 同一板位被两把夹具同夹视为合法瞬态（换夹先上后卸），不拒绝。

        # 初始时每块未干板必须已被某把夹具夹住，否则第一步之前就已经失保。
        # 这属于登记与现场不一致的字段级问题，归 422；而“能否在归还目标后仍
        # 全程保住未干板”是可排性问题，下沉到 plan_clamp_return 判 409。
        covered = {c.position for c in clamps if c.position is not None}
        uncovered = sorted(wet_positions - covered)
        if uncovered:
            diag.append("以下未干板位当前没有任何夹具夹着，无法保证作业期间始终有夹具："
                        f"板位 {uncovered}。")
        # 覆盖未干板的夹具本身也必须能夹该板位（登记一致），上面已逐把校验。

        # 登梯板位允许是已干板位（作业中夹具可能经过），这里只做提示性校验：
        # 若某登梯位没有任何夹具可夹，它永远不会产生动作，登记了也无意义。
        known = wet_positions | covered | {p for c in clamps for p in c.compatible}
        if not ladder_positions <= known:
            extra = sorted(ladder_positions - known)
            diag.append(f"登梯板位 {extra} 既不是未干板位，也没有任何夹具可夹/在夹，"
                        "清单中不会出现这些板位的动作。")

    return diag


def _static_coverability(
    clamps: list[ClampSpec], wet_positions: set[int], target_id: str
) -> list[str]:
    """可排性诊断：每块未干板至少有一把“非目标”夹具能夹，否则归还目标后必失保。"""
    diag: list[str] = []
    non_target_can: dict[int, list[str]] = {p: [] for p in wet_positions}
    for c in clamps:
        if c.clamp_id == target_id:
            continue
        for p in c.compatible:
            if p in non_target_can:
                non_target_can[p].append(c.clamp_id)
    for p in sorted(wet_positions):
        if not non_target_can.get(p):
            diag.append(
                f"未干板位 {p} 只有目标夹具 {target_id} 能夹（其余夹具的可夹板位"
                "都不含该位）；目标夹具最后必须归还为空闲，该板位将无夹具可保，"
                "因此排不出还夹清单。"
            )
    return diag


# ---- 规划 -----------------------------------------------------------------

def plan_clamp_return(
    clamps: list[ClampSpec],
    wet_positions: set[int],
    ladder_positions: set[int],
    target_id: str,
    objective: str = OBJECTIVE_TOTAL,
    n_positions: int | None = None,
) -> ClampPlanResult:
    """求一份精确最优的逐步夹卸清单，最后一步卸目标夹。"""
    if objective not in OBJECTIVE_LABELS:
        return ClampPlanResult(
            feasible=False, objective=objective,
            diagnostics=[f"未知出单目标 {objective!r}，仅支持 total / ladder。"],
        )

    diagnostics = validate_spec(clamps, wet_positions, ladder_positions, target_id, n_positions)
    if diagnostics:
        return ClampPlanResult(feasible=False, objective=objective, diagnostics=diagnostics)

    # 可排性（非字段错误）：静态可保性不满足直接判“排不出”，由路由映射为 409。
    coverability = _static_coverability(clamps, set(wet_positions), target_id)
    if coverability:
        return ClampPlanResult(feasible=False, objective=objective, diagnostics=coverability)

    index = {c.clamp_id: i for i, c in enumerate(clamps)}
    target_idx = index[target_id]
    target = clamps[target_idx]
    target_pos = target.position
    assert target_pos is not None  # validate_spec 已保证目标在用

    wet = set(wet_positions)
    ladder = set(ladder_positions)

    def is_legal(state: tuple[int, ...]) -> bool:
        """每个动作后：未干板位至少有一把夹具夹着。"""
        covered = {p for p in state if p != IDLE}
        return wet <= covered

    start = tuple(IDLE if c.position is None else c.position for c in clamps)
    assert is_legal(start)

    def cost_pair(kind: str, position: int | None) -> tuple[int, int]:
        """(总次数增量, 登梯次数增量)。每个夹/卸动作总次数 +1。"""
        on_ladder = position in ladder if position is not None else False
        return (1, 1 if on_ladder else 0)

    def ordered_cost(total: int, lad: int) -> tuple[int, int]:
        if objective == OBJECTIVE_TOTAL:
            return (total, lad)      # 主目标：总次数
        return (lad, total)          # 主目标：登梯次数

    # Dijkstra：best[key] = 到达该状态的最优 (total, ladder) 实际计数
    import heapq

    best: dict[tuple[int, ...], tuple[int, int]] = {start: (0, 0)}
    parent: dict[tuple[int, ...], tuple[tuple[int, ...], Action]] = {}
    heap: list[tuple[tuple[int, int], int, tuple[int, ...]]] = []
    counter = 0
    heapq.heappush(heap, (ordered_cost(0, 0), counter, start))

    while heap:
        _prio, _tie, state = heapq.heappop(heap)
        cur_total, cur_lad = best[state]
        if ordered_cost(cur_total, cur_lad) != _prio:
            continue  # 该状态已被更优路径更新，丢弃过期堆条目

        for i, c in enumerate(clamps):
            if i == target_idx:
                # 目标夹在搜索中保持原位；最终卸下作为最后一步统一拼接
                continue
            here = state[i]

            # 动作 1：卸下当前夹具（仅当它夹着；且卸后未干板仍全覆盖）
            if here != IDLE:
                new_state = list(state)
                new_state[i] = IDLE
                new_key = tuple(new_state)
                if is_legal(new_key):
                    d_total, d_lad = cost_pair("detach", here)
                    cand = (cur_total + d_total, cur_lad + d_lad)
                    if new_key not in best or ordered_cost(*cand) < ordered_cost(*best[new_key]):
                        best[new_key] = cand
                        parent[new_key] = (
                            state,
                            Action(kind="detach", clamp_id=c.clamp_id,
                                   position=here, ladder=here in ladder),
                        )
                        counter += 1
                        heapq.heappush(heap, (ordered_cost(*cand), counter, new_key))

            # 动作 2：空闲夹具夹到某个可夹板位。
            # 规则只要求“一把夹具一次只夹一块板”（由 here==IDLE 保证），不禁止
            # 同一板位被两把夹具短暂同夹：未干板位换夹必须“先上新夹、再卸旧夹”，
            # 双夹是交接的合法瞬态；旧夹随后卸下即恢复一位一夹。
            if here == IDLE:
                for pos in c.compatible:
                    new_state = list(state)
                    new_state[i] = pos
                    new_key = tuple(new_state)
                    if not is_legal(new_key):  # 夹上不会丢失覆盖，防御性保留
                        continue
                    d_total, d_lad = cost_pair("attach", pos)
                    cand = (cur_total + d_total, cur_lad + d_lad)
                    if new_key not in best or ordered_cost(*cand) < ordered_cost(*best[new_key]):
                        best[new_key] = cand
                        parent[new_key] = (
                            state,
                            Action(kind="attach", clamp_id=c.clamp_id,
                                   position=pos, ladder=pos in ladder),
                        )
                        counter += 1
                        heapq.heappush(heap, (ordered_cost(*cand), counter, new_key))

    # 终态条件：目标夹具仍在原板位（搜索中未动），其余状态任意，
    # 只要该状态下把目标卸下后未干板仍全覆盖。
    goal_candidates: list[tuple[tuple[int, ...], tuple[int, int]]] = []
    for key, (tot, lad) in best.items():
        if key[target_idx] != target_pos:
            continue
        without_target = tuple(IDLE if i == target_idx else p for i, p in enumerate(key))
        if is_legal(without_target):
            goal_candidates.append((key, (tot, lad)))

    if not goal_candidates:
        return ClampPlanResult(
            feasible=False, objective=objective,
            diagnostics=[
                "在“每步做完每块未干板仍至少有一把夹具、挪夹须先卸、一把夹具一次"
                "只夹一块板”的约束下，无法把目标夹具以外的夹具调度到足以接替的"
                "板位组合（典型原因：可夹板位互相串成死锁，腾不出空闲夹具去接"
                "目标夹具所夹板位）。请增加可夹该板位的空闲夹具或放宽可夹板位登记。"
            ],
        )

    goal_key, (goal_total, goal_lad) = min(
        goal_candidates, key=lambda item: ordered_cost(item[1][0], item[1][1])
    )

    # 回溯动作链
    chain: list[Action] = []
    cur = goal_key
    while cur != start:
        prev, action = parent[cur]
        chain.append(action)
        cur = prev
    chain.reverse()

    # 重放动作链，装配逐步清单（含每步后的现场快照）
    steps: list[PlanStep] = []
    state = start
    run_total = 0
    run_lad = 0
    for action in chain:
        i = index[action.clamp_id]
        new_state = list(state)
        if action.kind == "attach":
            assert new_state[i] == IDLE and action.position is not None
            new_state[i] = action.position
        else:
            assert new_state[i] == action.position
            new_state[i] = IDLE
        state = tuple(new_state)
        run_total += 1
        run_lad += 1 if action.ladder else 0
        steps.append(_make_step(len(steps) + 1, action, state, clamps, wet))

    # 最后一步：卸目标夹（此时卸后未干板仍全覆盖，由 goal 判定保证）
    final_action = Action(
        kind="detach", clamp_id=target_id, position=target_pos,
        ladder=target_pos in ladder,
    )
    final_state = list(state)
    final_state[target_idx] = IDLE
    final_state_t = tuple(final_state)
    assert is_legal(final_state_t)
    run_total += 1
    run_lad += 1 if final_action.ladder else 0
    steps.append(_make_step(len(steps) + 1, final_action, final_state_t, clamps, wet))

    assert run_total == goal_total + 1
    return ClampPlanResult(
        feasible=True,
        objective=objective,
        steps=steps,
        total_actions=run_total,
        ladder_actions=run_lad,
    )


def _make_step(
    step_no: int,
    action: Action,
    state: tuple[int, ...],
    clamps: list[ClampSpec],
    wet: set[int],
) -> PlanStep:
    positions = {
        c.clamp_id: (None if state[i] == IDLE else state[i])
        for i, c in enumerate(clamps)
    }
    covered = sorted(p for p in wet if p in set(state))
    return PlanStep(
        step_no=step_no,
        action="夹" if action.kind == "attach" else "卸",
        clamp_id=action.clamp_id,
        position=action.position,
        ladder=action.ladder,
        clamp_positions=positions,
        wet_coverage=covered,
    )
