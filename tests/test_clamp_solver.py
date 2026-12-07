"""还夹规划求解器单元测试 + 暴力 BFS oracle。

直接运行（只依赖标准库与 app.clamp_solver，不需要 fastapi）：
    PYTHONPATH=/workspace python3 tests/test_clamp_solver.py
"""

from __future__ import annotations

import random
import sys
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.clamp_solver import (  # noqa: E402
    IDLE,
    OBJECTIVE_LADDER,
    OBJECTIVE_TOTAL,
    ClampPlanResult,
    ClampSpec,
    plan_clamp_return,
    validate_spec,
)

FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}  {detail}")
        FAILURES.append(name)


def make_clamps(spec_rows: list[tuple[str, list[int], int | None]]) -> list[ClampSpec]:
    return [ClampSpec(cid, tuple(comp), pos) for cid, comp, pos in spec_rows]


def replay_and_validate(result: ClampPlanResult, clamps: list[ClampSpec],
                        wet: set[int], target_id: str) -> tuple[bool, str]:
    """独立复验返回的清单：动作合法性、每步覆盖、目标最后一步才归还。"""
    ids = [c.clamp_id for c in clamps]
    state = {c.clamp_id: c.position for c in clamps}
    target_final_done = False
    for idx, step in enumerate(result.steps, start=1):
        if step.step_no != idx:
            return False, "step_no 不连续"
        cid = step.clamp_id
        if cid not in state:
            return False, f"未知夹具 {cid}"
        spec = next(c for c in clamps if c.clamp_id == cid)
        if step.action == "夹":
            if state[cid] is not None:
                return False, f"{cid} 未卸就夹（一次只夹一块板）"
            if step.position not in spec.compatible:
                return False, f"{cid} 夹到未登记板位 {step.position}"
            # 规则只禁止“一把夹具同时夹两块板”；同一板位允许短暂双夹（先上后卸）
            state[cid] = step.position
        else:
            if state[cid] is None:
                return False, f"{cid} 空闲却做卸"
            if state[cid] != step.position:
                return False, f"{cid} 卸的板位 {step.position} 与现场 {state[cid]} 不符"
            state[cid] = None
        covered = {p for p in state.values() if p is not None}
        if not wet <= covered:
            return False, f"第 {step.step_no} 步后未干板失保：{sorted(wet - covered)}"
        if step.wet_coverage != sorted(p for p in wet if p in covered):
            return False, f"第 {step.step_no} 步 wet_coverage 快照不一致"
        if step.ladder != (step.position in LADDER_GLOBAL):
            return False, f"第 {step.step_no} 步 ladder 标记不符"
        if cid == target_id:
            if step.action != "卸":
                return False, "目标夹具在最后一步之前被移动"
            target_final_done = True
            if step.step_no != len(result.steps):
                return False, "目标夹具的卸下不是最后一步"
    if not target_final_done:
        return False, "清单未归还目标夹具"
    if state[target_id] is not None:
        return False, "目标夹具结束时未空闲"
    if result.total_actions != len(result.steps):
        return False, "total_actions 与步数不符"
    lad = sum(1 for s in result.steps if s.ladder)
    if lad != result.ladder_actions:
        return False, "ladder_actions 统计不符"
    return True, ""


# 复验时需要知道登梯集合（测试模块级变量，每个用例前重设）
LADDER_GLOBAL: set[int] = set()


# ---- 暴力 oracle：在可行状态空间 BFS，记录全部可达状态的最优双代价 --------

def brute_force_optimum(clamps: list[ClampSpec], wet: set[int],
                        ladder: set[int], target_id: str) -> tuple[int, int] | None:
    """返回 (最少总次数, 该最少总次数下的最少登梯次数)；无解返回 None。

    与求解器同约束：目标夹保持原位直到最后一步；每步后未干板全覆盖。
    """
    index = {c.clamp_id: i for i, c in enumerate(clamps)}
    t_idx = index[target_id]
    t_pos = clamps[t_idx].position
    start = tuple(IDLE if c.position is None else c.position for c in clamps)

    def legal(s):
        return wet <= {p for p in s if p != IDLE}

    # 每状态的最优 (total, ladder)，按 total 主序
    best = {start: (0, 0)}
    q = deque([start])
    goals: list[tuple[int, int]] = []
    while q:
        s = q.popleft()
        tot, lad = best[s]
        without = tuple(IDLE if i == t_idx else p for i, p in enumerate(s))
        if legal(without):
            goals.append((tot + 1, lad + (1 if t_pos in ladder else 0)))
        for i, c in enumerate(clamps):
            if i == t_idx:
                continue
            here = s[i]
            if here != IDLE:
                ns = tuple(IDLE if j == i else p for j, p in enumerate(s))
                if legal(ns):
                    cand = (tot + 1, lad + (1 if here in ladder else 0))
                    if ns not in best or cand < best[ns]:
                        best[ns] = cand
                        q.append(ns)
            if here == IDLE:
                for pos in c.compatible:
                    # 允许短暂双夹（先上后卸）：空闲夹具可夹任意可夹板位
                    ns = tuple(pos if j == i else p for j, p in enumerate(s))
                    if not legal(ns):
                        continue
                    cand = (tot + 1, lad + (1 if pos in ladder else 0))
                    if ns not in best or cand < best[ns]:
                        best[ns] = cand
                        q.append(ns)
    if not goals:
        return None
    return min(goals)


def brute_force_ladder_optimum(clamps: list[ClampSpec], wet: set[int],
                               ladder: set[int], target_id: str) -> tuple[int, int] | None:
    """(最少登梯次数, 该最少登梯次数下的最少总次数)。"""
    index = {c.clamp_id: i for i, c in enumerate(clamps)}
    t_idx = index[target_id]
    t_pos = clamps[t_idx].position
    start = tuple(IDLE if c.position is None else c.position for c in clamps)

    def legal(s):
        return wet <= {p for p in s if p != IDLE}

    # 按 (ladder, total) 字典序
    best = {start: (0, 0)}  # 值仍存 (total, ladder)
    q = deque([start])
    goals: list[tuple[int, int]] = []
    while q:
        s = q.popleft()
        tot, lad = best[s]
        without = tuple(IDLE if i == t_idx else p for i, p in enumerate(s))
        if legal(without):
            goals.append((lad + (1 if t_pos in ladder else 0), tot + 1))
        for i, c in enumerate(clamps):
            if i == t_idx:
                continue
            here = s[i]
            if here != IDLE:
                ns = tuple(IDLE if j == i else p for j, p in enumerate(s))
                if legal(ns):
                    cand_t, cand_l = tot + 1, lad + (1 if here in ladder else 0)
                    if ns not in best or (cand_l, cand_t) < (best[ns][1], best[ns][0]):
                        best[ns] = (cand_t, cand_l)
                        q.append(ns)
            if here == IDLE:
                for pos in c.compatible:
                    # 允许短暂双夹（先上后卸）
                    ns = tuple(pos if j == i else p for j, p in enumerate(s))
                    if not legal(ns):
                        continue
                    cand_t, cand_l = tot + 1, lad + (1 if pos in ladder else 0)
                    if ns not in best or (cand_l, cand_t) < (best[ns][1], best[ns][0]):
                        best[ns] = (cand_t, cand_l)
                        q.append(ns)
    if not goals:
        return None
    best_l, best_t = min(goals)
    return best_t, best_l


# ---- 固定用例 -------------------------------------------------------------

def test_simple_swap() -> None:
    print("[1] 基本换夹：目标夹在未干板位，空闲夹具接替，2 步完成（夹接替→卸目标）")
    # 板位 0/1 未干；C1(目标) 夹 0，C2 夹 1，C3 空闲可夹 0
    clamps = make_clamps([
        ("C1", [0, 1], 0),
        ("C2", [1, 0], 1),
        ("C3", [0], None),
    ])
    wet = {0, 1}
    ladder = set()
    global LADDER_GLOBAL
    LADDER_GLOBAL = ladder
    r = plan_clamp_return(clamps, wet, ladder, "C1", OBJECTIVE_TOTAL, n_positions=2)
    check("feasible", r.feasible, r.diagnostics)
    check("total=2", r.total_actions == 2, str(r.total_actions))
    check("ladder=0", r.ladder_actions == 0, str(r.ladder_actions))
    ok, why = replay_and_validate(r, clamps, wet, "C1")
    check("清单独立复验通过", ok, why)
    kinds = [(s.action, s.clamp_id, s.position) for s in r.steps]
    check("最后一步卸 C1", kinds[-1] == ("卸", "C1", 0), str(kinds))
    check("oracle 一致", brute_force_optimum(clamps, wet, ladder, "C1") == (2, 0))


def test_objective_tradeoff() -> None:
    print("[2] 两目标分歧：total 单 4 次/登梯 2 次；ladder 单 6 次/登梯 0 次")
    # 板位 0(目标,非梯)/1(登梯)/2/3(非梯) 全部未干
    # C1 目标夹 0（只可 0）；C4 夹梯位 1（可 0/1，可直接接替目标）；
    # C2 夹 2（可 0/2）；C6 夹 3（可 2/3）；C5 空闲只可夹梯 1；C7 空闲只可夹 3。
    # 经梯短链：C5夹1(梯)→卸C4(梯)→C4夹0→卸C1 = 4 次，登梯 2 次
    # 绕梯长链：C7夹3→卸C6→C6夹2→卸C2→C2夹0→卸C1 = 6 次，登梯 0 次
    clamps = make_clamps([
        ("C1", [0], 0),
        ("C2", [0, 2], 2),
        ("C4", [0, 1], 1),
        ("C6", [2, 3], 3),
        ("C5", [1], None),
        ("C7", [3], None),
    ])
    wet = {0, 1, 2, 3}
    ladder = {1}
    globals()["LADDER_GLOBAL"] = ladder

    rt = plan_clamp_return(clamps, wet, ladder, "C1", OBJECTIVE_TOTAL, n_positions=4)
    rl = plan_clamp_return(clamps, wet, ladder, "C1", OBJECTIVE_LADDER, n_positions=4)
    check("两单均可行", rt.feasible and rl.feasible, rt.diagnostics + rl.diagnostics)
    check("total 单 4 次/登梯 2", (rt.total_actions, rt.ladder_actions) == (4, 2),
          f"got {(rt.total_actions, rt.ladder_actions)}")
    check("ladder 单 6 次/登梯 0", (rl.total_actions, rl.ladder_actions) == (6, 0),
          f"got {(rl.total_actions, rl.ladder_actions)}")
    ok1, w1 = replay_and_validate(rt, clamps, wet, "C1")
    ok2, w2 = replay_and_validate(rl, clamps, wet, "C1")
    check("两份清单复验通过", ok1 and ok2, w1 + w2)
    check("total oracle 一致",
          brute_force_optimum(clamps, wet, ladder, "C1") == (4, 2))
    check("ladder oracle 一致",
          brute_force_ladder_optimum(clamps, wet, ladder, "C1") == (6, 0))


def test_tie_break_prefers_ladder() -> None:
    print("[2b] 同总次数下 tie-break：total 单在并列时选登梯更少的方案")
    # 两条路都是 6 步：一条登梯 2，一条登梯 0；total 目标应并列取登梯 0。
    clamps = make_clamps([
        ("C1", [0], 0),
        ("C2", [0, 2], 2),
        ("C4", [1, 2], 1),       # 经梯链（夹/卸 1 各计一次梯）
        ("C6", [2, 3], 3),
        ("C5", [1], None),
        ("C7", [3], None),
    ])
    wet = {0, 1, 2, 3}
    ladder = {1}
    globals()["LADDER_GLOBAL"] = ladder
    rt = plan_clamp_return(clamps, wet, ladder, "C1", OBJECTIVE_TOTAL, n_positions=4)
    check("total 单可行且并列选登梯 0",
          rt.feasible and rt.total_actions == 6 and rt.ladder_actions == 0,
          f"got {(rt.total_actions, rt.ladder_actions)}")
    ok, why = replay_and_validate(rt, clamps, wet, "C1")
    check("复验通过", ok, why)
    check("oracle 一致",
          brute_force_optimum(clamps, wet, ladder, "C1") == (6, 0))


def test_target_on_ladder() -> None:
    print("[3] 目标夹本身在登梯板位：最后一卸必计登梯，登梯下界为 1")
    # C1 目标夹 0（登梯位）；C2 夹 1（可 0/1）；C3 空闲可夹 0，负责接替
    clamps = make_clamps([
        ("C1", [0], 0),
        ("C2", [0, 1], 1),
        ("C3", [0], None),
    ])
    wet = {0, 1}
    ladder = {0}
    globals()["LADDER_GLOBAL"] = ladder
    r = plan_clamp_return(clamps, wet, ladder, "C1", OBJECTIVE_LADDER, n_positions=2)
    check("feasible", r.feasible, r.diagnostics)
    check("total=2 (夹C3@0→卸C1)", r.total_actions == 2, str(r.total_actions))
    check("登梯=2（夹接替与末卸都在登梯位，均计登梯）",
          r.ladder_actions == 2, str(r.ladder_actions))
    ok, why = replay_and_validate(r, clamps, wet, "C1")
    check("复验通过", ok, why)
    check("oracle 一致", brute_force_ladder_optimum(clamps, wet, ladder, "C1") == (2, 2))


def test_only_target_covers_wet() -> None:
    print("[4] 无解：未干板只有目标夹能夹")
    clamps = make_clamps([
        ("C1", [0], 0),
        ("C2", [1], 1),
    ])
    wet = {0, 1}
    ladder = set()
    globals()["LADDER_GLOBAL"] = ladder
    r = plan_clamp_return(clamps, wet, ladder, "C1", OBJECTIVE_TOTAL)
    check("不可行", not r.feasible)
    check("诊断指出板位 0 只有目标夹能夹",
          any("板位 0" in d and "目标夹具" in d for d in r.diagnostics), str(r.diagnostics))


def test_dynamic_deadlock() -> None:
    print("[5] 无解：动态死锁（静态每板都有非目标夹可夹，但腾不出手）")
    # 板位 0/1 均未干；C1 目标夹 0；C2 夹 1，可夹 0/1；没有空闲夹具。
    # C2 想接 0 必须先卸，但它是板位 1 的唯一覆盖 -> 死锁。
    clamps = make_clamps([
        ("C1", [0, 1], 0),
        ("C2", [0, 1], 1),
    ])
    wet = {0, 1}
    ladder = set()
    globals()["LADDER_GLOBAL"] = ladder
    r = plan_clamp_return(clamps, wet, ladder, "C1", OBJECTIVE_TOTAL)
    check("不可行", not r.feasible)
    check("有中文诊断", bool(r.diagnostics), str(r.diagnostics))
    check("oracle 也判无解", brute_force_optimum(clamps, wet, ladder, "C1") is None)


def test_validation_errors() -> None:
    print("[6] 登记校验：目标空闲、超 8 把、可夹板位超 2、初始失保、同位两夹")
    globals()["LADDER_GLOBAL"] = set()
    d1 = validate_spec(make_clamps([("C1", [0], None)]), {0}, set(), "C1", n_positions=2)
    check("目标空闲被拒", any("空闲" in d for d in d1), str(d1))

    many = make_clamps([(f"C{i}", [0], 0 if i == 0 else None) for i in range(9)])
    d2 = validate_spec(many, {0}, set(), "C0", n_positions=2)
    check("超过 8 把被拒", any("1..8" in d for d in d2), str(d2))

    d3 = validate_spec(make_clamps([("C1", [0, 1, 2], 0)]), {0}, set(), "C1", n_positions=3)
    check("可夹板位超 2 被拒", any("至多登记两个" in d for d in d3), str(d3))

    d4 = validate_spec(make_clamps([("C1", [0], 0), ("C2", [1], None)]),
                       {0, 1}, set(), "C1", n_positions=2)
    check("初始未干板失保被拒", any("板位 [1]" in d for d in d4), str(d4))

    d5 = validate_spec(make_clamps([("C1", [0], 0), ("C2", [0], 0)]),
                       {0}, set(), "C1", n_positions=2)
    check("同板双夹作为合法瞬态不再被拒", not d5, str(d5))


def test_random_oracle(seed: int = 20261207, trials: int = 400) -> None:
    print(f"[7] 随机实例暴力 oracle 对比（{trials} 组，双目标）")
    rng = random.Random(seed)
    mismatches = 0
    invalid_plans = 0
    for t in range(trials):
        n = rng.randint(1, 5)
        m = rng.randint(1, min(6, 2 * n + 1))
        # 每把夹具随机 1..2 个可夹板位
        specs: list[tuple[str, list[int], int | None]] = []
        used_positions: set[int] = set()
        for i in range(m):
            k = rng.randint(1, min(2, n))
            comp = sorted(rng.sample(range(n), k))
            pos: int | None = None
            if rng.random() < 0.75:
                choices = [p for p in comp if p not in used_positions]
                if choices:
                    pos = rng.choice(choices)
                    used_positions.add(pos)
            specs.append((f"C{i}", comp, pos))
        clamps = make_clamps(specs)
        # 未干板位 = 初始被夹住板位的一个子集（保证初始覆盖）
        occupied = [c.position for c in clamps if c.position is not None]
        if not occupied:
            continue
        wet = set(rng.sample(occupied, rng.randint(1, len(occupied))))
        ladder = set(rng.sample(sorted(wet), rng.randint(0, len(wet))))
        globals()["LADDER_GLOBAL"] = ladder
        # 目标必须是在用夹具
        in_use = [c.clamp_id for c in clamps if c.position is not None]
        target = rng.choice(in_use)

        vdiag = validate_spec(clamps, wet, ladder, target, n_positions=n)
        oracle_t = brute_force_optimum(clamps, wet, ladder, target)
        if vdiag:
            # 校验不过的实例求解器必须判不可行
            rr = plan_clamp_return(clamps, wet, ladder, target, OBJECTIVE_TOTAL, n)
            if rr.feasible:
                mismatches += 1
                print("   校验报错但求解器可行", t, vdiag)
            continue

        rt = plan_clamp_return(clamps, wet, ladder, target, OBJECTIVE_TOTAL, n)
        rl = plan_clamp_return(clamps, wet, ladder, target, OBJECTIVE_LADDER, n)
        oracle_l = brute_force_ladder_optimum(clamps, wet, ladder, target)

        if oracle_t is None:
            if rt.feasible or rl.feasible:
                mismatches += 1
                print("   oracle 无解但求解器有解", t)
            continue
        if not rt.feasible or (rt.total_actions, rt.ladder_actions) != oracle_t:
            mismatches += 1
            print(f"   total mismatch t={t} oracle={oracle_t} "
                  f"got={None if not rt.feasible else (rt.total_actions, rt.ladder_actions)}")
            continue
        if not rl.feasible or (rl.ladder_actions, rl.total_actions) != (oracle_l[1], oracle_l[0]):
            mismatches += 1
            print(f"   ladder mismatch t={t} oracle={oracle_l} "
                  f"got={None if not rl.feasible else (rl.total_actions, rl.ladder_actions)}")
            continue
        ok1, w1 = replay_and_validate(rt, clamps, wet, target)
        ok2, w2 = replay_and_validate(rl, clamps, wet, target)
        if not (ok1 and ok2):
            invalid_plans += 1
            print("   清单复验失败", w1 or w2)
    check("双目标 oracle 全部一致", mismatches == 0, f"mismatches={mismatches}")
    check("随机清单全部合法", invalid_plans == 0, f"invalid={invalid_plans}")


def main() -> int:
    tests = [
        test_simple_swap,
        test_objective_tradeoff,
        test_tie_break_prefers_ladder,
        test_target_on_ladder,
        test_only_target_covers_wet,
        test_dynamic_deadlock,
        test_validation_errors,
        test_random_oracle,
    ]
    for t in tests:
        t()
    print("\n" + "=" * 60)
    if FAILURES:
        print(f"有 {len(FAILURES)} 项失败：{FAILURES}")
        return 1
    print("还夹求解器测试全部通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
