"""求解器单元测试 + 暴力枚举 oracle。

直接运行：
    PYTHONPATH=/workspace /tmp/booth-venv... 或任意装有依赖的 python：
    python3 tests/test_solver.py
（本测试只依赖标准库与 app.solver，不需要 fastapi。）
"""

from __future__ import annotations

import itertools
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.solver import (  # noqa: E402
    ORIENT_A_LEFT,
    ORIENT_B_LEFT,
    Board,
    normalize_orientation,
    solve_layout,
)

FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}  {detail}")
        FAILURES.append(name)


def make_board(i, bid, a, b, **kw) -> Board:
    return Board(index=i, board_id=bid, pattern_a=str(a), pattern_b=str(b), **kw)


def brute_force_min(n, start, end, boards, extra_locks=None):
    """枚举所有 (有序板序列, 朝向) 组合的精确最小值，含未采用旧板成本。

    与求解器遵守同一组硬约束：不可揭旧板必须在原板位以原朝向就位；
    ``extra_locks`` 为已受理固定 {板位: (板索引, 朝向)}。
    """
    start, end = str(start), str(end)
    forced: dict[int, tuple[int, str]] = {}
    for b in boards:
        if b.is_old and not b.removable:
            forced[b.original_position] = (b.index, b.original_orientation)
    for p, tup in (extra_locks or {}).items():
        if p in forced and forced[p] != tup:
            return None, None  # 固定锁与不可揭约束硬冲突
        forced[int(p)] = tup
    best = None
    best_seq = None
    for perm in itertools.permutations(range(len(boards)), n):
        for ori_tuple in itertools.product((ORIENT_A_LEFT, ORIENT_B_LEFT), repeat=n):
            ok = True
            placed = []
            for pos, bi in enumerate(perm):
                b = boards[bi]
                o = ori_tuple[pos]
                if pos in forced and forced[pos] != (bi, o):
                    ok = False
                    break
                left, right = b.end_patterns(o)
                if pos == 0 and left != start:
                    ok = False
                    break
                if pos == n - 1 and right != end:
                    ok = False
                    break
                if pos > 0:
                    prev_right = placed[pos - 1][2]
                    if prev_right != left:
                        ok = False
                        break
                placed.append((bi, o, right))
            if not ok:
                continue
            cost = 0
            used = set(perm)
            for pos, (bi, o, _r) in enumerate(placed):
                b = boards[bi]
                if b.is_old and not (b.original_position == pos
                                     and b.original_orientation == o):
                    cost += 1
            for b in boards:
                if b.is_old and b.index not in used:
                    cost += 1
            if best is None or cost < best:
                best = cost
                best_seq = (perm, ori_tuple)
    return best, best_seq


def test_keep_all() -> None:
    print("[1] 留旧板场景：三块旧板原位原向，C*=0")
    boards = [
        make_board(0, "O1", 1, 2, is_old=True, original_position=0,
                   original_orientation=ORIENT_A_LEFT, removable=True),
        make_board(1, "O2", 2, 3, is_old=True, original_position=1,
                   original_orientation=ORIENT_A_LEFT, removable=False),
        make_board(2, "O3", 3, 9, is_old=True, original_position=2,
                   original_orientation=ORIENT_A_LEFT, removable=True),
        make_board(3, "N9", 9, 100),
    ]
    r = solve_layout(3, 1, 9, boards)
    check("feasible", r.feasible, r.diagnostics)
    check("min_removals==0", r.min_removals == 0, f"got {r.min_removals}")
    ids = [(s.position, s.board_id, s.orientation) for s in r.steps]
    check("plan exactly O1/O2/O3 forward",
          ids == [(0, "O1", "a_left"), (1, "O2", "a_left"), (2, "O3", "a_left")], ids)
    check("all old kept", len(r.kept_old_boards) == 3, r.kept_old_boards)
    check("no removed", r.removed_boards == [], r.removed_boards)
    check("seams match", [s["pattern"] for s in r.seams] == ["2", "3"], r.seams)


def test_flip_one() -> None:
    print("[2] 旧板原位装反：原地掉头，C*=1")
    boards = [
        make_board(0, "O1", 1, 2, is_old=True, original_position=0,
                   original_orientation=ORIENT_A_LEFT, removable=True),
        make_board(1, "O2", 2, 3, is_old=True, original_position=1,
                   original_orientation=ORIENT_A_LEFT, removable=False),
        make_board(2, "O3", 3, 4, is_old=True, original_position=2,
                   original_orientation=ORIENT_B_LEFT, removable=True),
        make_board(3, "N4", 4, 9),
    ]
    r = solve_layout(4, 1, 9, boards)
    check("feasible", r.feasible, r.diagnostics)
    check("min_removals==1", r.min_removals == 1, f"got {r.min_removals}")
    o3 = next(s for s in r.steps if s.board_id == "O3")
    check("O3 flipped to a_left at pos2", o3.position == 2 and o3.orientation == "a_left", o3)
    check("O3 reason mentions 掉头", bool(o3.removal_reason and "掉头" in o3.removal_reason),
          o3.removal_reason)
    check("O1/O2 kept zero cost",
          all(s.removal_count == 0 for s in r.steps if s.board_id in ("O1", "O2")))


def test_move_and_replace() -> None:
    print("[3] 移位与换掉计数")
    # 4 位链 1-2-3-4-9；旧板 O1=(1,2) 原在板位 3（错位），可揭；
    # 旧板 OX=(5,6) 原在板位 0，与链无关 -> 最终不采用，算换掉 1；
    # 新板 A=(1,2)、B=(2,3)、C=(3,4)、D=(4,9) 凑链。
    boards = [
        make_board(0, "A", 1, 2),
        make_board(1, "B", 2, 3),
        make_board(2, "C", 3, 4),
        make_board(3, "D", 4, 9),
        make_board(4, "O1", 1, 2, is_old=True, original_position=3,
                   original_orientation=ORIENT_A_LEFT, removable=True),
        make_board(5, "OX", 5, 6, is_old=True, original_position=0,
                   original_orientation=ORIENT_A_LEFT, removable=True),
    ]
    r = solve_layout(4, 1, 9, boards)
    check("feasible", r.feasible, r.diagnostics)
    # 最优：用 A/B/C/D 新板则 O1 未用(1) + OX 未用(1) = 2；
    # 或用 O1 顶替 A（O1 从位3移到位0 -> 1），再弃 OX(1) = 2。
    # 不存在 0/1 的方案，因为 OX 无论如何都未被采用 -> 至少 1；
    # 但 OX 原在板位0，板位0必须铺链首板，OX 不可能留在原位（纹样 5/6 不接 1），
    # 且它也无法进入链 -> 必计 1。O1 可被采用（移位成本1）或不采用（成本1）。
    check("min_removals==2", r.min_removals == 2, f"got {r.min_removals}")
    removed_ids = sorted(x["board_id"] for x in r.removed_boards)
    check("O1 and OX both counted", removed_ids == ["O1", "OX"], removed_ids)


def test_immutable_conflict() -> None:
    print("[4] 不可揭板与首尾冲突 -> 无解且有原因")
    boards = [
        # 不可揭旧板锁在板位0 且朝向 b_left，其左端=2，但首接要求 1
        make_board(0, "O0", 1, 2, is_old=True, original_position=0,
                   original_orientation=ORIENT_B_LEFT, removable=False),
        make_board(1, "B", 2, 3),
        make_board(2, "C", 3, 9),
    ]
    r = solve_layout(3, 1, 9, boards)
    check("infeasible", not r.feasible)
    check("diagnostic mentions 首端", any("首端" in d or "首接" in d for d in r.diagnostics),
          r.diagnostics)


def test_seam_gap() -> None:
    print("[5] 接缝纹样断裂 -> 无解诊断")
    boards = [
        make_board(0, "A", 1, 2),
        make_board(1, "B", 3, 9),
    ]
    r = solve_layout(2, 1, 9, boards)
    check("infeasible", not r.feasible)
    check("reason mentions seam", any("接缝" in d for d in r.diagnostics), r.diagnostics)


def test_n_more_than_boards() -> None:
    print("[6] 板位数多于板数 -> 无解")
    boards = [make_board(0, "A", 1, 2)]
    r = solve_layout(3, 1, 2, boards)
    check("infeasible", not r.feasible)
    check("reason mentions 板数", any("板数" in d for d in r.diagnostics), r.diagnostics)


def test_locks_and_cstar_gate() -> None:
    print("[7] 固定锁参与求解：固定一块会改变/保持最优")
    boards = [
        make_board(0, "O1", 1, 2, is_old=True, original_position=0,
                   original_orientation=ORIENT_A_LEFT, removable=True),
        make_board(1, "O2", 2, 3, is_old=True, original_position=1,
                   original_orientation=ORIENT_A_LEFT, removable=False),
        make_board(2, "O3", 3, 9, is_old=True, original_position=2,
                   original_orientation=ORIENT_A_LEFT, removable=True),
        make_board(3, "DUP", 1, 2),  # 与 O1 同纹样的新板
    ]
    base = solve_layout(3, 1, 9, boards)
    check("C*=0", base.min_removals == 0, base.min_removals)
    # 把板位0 固定为新板 DUP -> 旧 O1 被换掉 -> 约束最优=1
    locked = solve_layout(3, 1, 9, boards, locks={0: (3, ORIENT_A_LEFT)})
    check("locked DUP raises min to 1", locked.feasible and locked.min_removals == 1,
          locked.min_removals)
    # 固定 O1 正确 -> 仍为 0
    locked_ok = solve_layout(3, 1, 9, boards, locks={0: (0, ORIENT_A_LEFT)})
    check("locked O1 keeps C*=0", locked_ok.min_removals == 0, locked_ok.min_removals)
    # 固定到错误板位/朝向冲突
    bad = solve_layout(3, 1, 9, boards, locks={0: (1, ORIENT_A_LEFT)})  # O2=(2,3) 首端 2 !=1
    check("wrong end lock infeasible", not bad.feasible, bad.diagnostics)


def test_orientation_aliases() -> None:
    print("[8] 朝向别名归一")
    cases = {
        "a_left": "a_left", "正向": "a_left", "forward": "a_left", "AB": "a_left",
        "b_left": "b_left", "掉头": "b_left", "reverse": "b_left", "ba": "b_left",
    }
    ok = all(normalize_orientation(k) == v for k, v in cases.items())
    check("aliases", ok)
    try:
        normalize_orientation("乱七八糟")
        check("bad orientation raises", False)
    except Exception:
        check("bad orientation raises", True)


def test_random_oracle(seed: int = 20261207, trials: int = 400) -> None:
    print(f"[9] 随机实例暴力 oracle 对比（{trials} 组）")
    rng = random.Random(seed)
    mismatches = 0
    invalid_plan = 0
    for t in range(trials):
        m = rng.randint(1, 7)
        n = rng.randint(1, m)
        # 纹样号从少量集合取，制造可连通性
        patterns = [str(x) for x in range(rng.randint(1, 5))]
        # 旧板数不超过板位数，且每块旧板的原板位互不相同（与 API 校验一致）
        old_total = rng.randint(0, min(m, n))
        old_indices = set(rng.sample(range(m), old_total))
        old_positions = rng.sample(range(n), old_total) if old_total else []
        old_pos_map = {bi: p for bi, p in zip(sorted(old_indices), old_positions)}

        boards = []
        for i in range(m):
            a = rng.choice(patterns)
            b = rng.choice(patterns)
            kw = {}
            if i in old_indices:
                kw.update(
                    is_old=True,
                    original_position=old_pos_map[i],
                    original_orientation=rng.choice([ORIENT_A_LEFT, ORIENT_B_LEFT]),
                    removable=rng.random() < 0.7,
                )
            boards.append(make_board(i, f"B{i}", a, b, **kw))
        start = rng.choice(patterns)
        end = rng.choice(patterns)

        brute, _seq = brute_force_min(n, start, end, boards)
        got = solve_layout(n, start, end, boards)
        if brute is None:
            if got.feasible:
                mismatches += 1
                print("   oracle 无解但 solver 有解", t)
            continue
        if not got.feasible or got.min_removals != brute:
            mismatches += 1
            print(f"   mismatch trial={t} n={n} m={m} start={start} end={end} "
                  f"brute={brute} solver={got.min_removals} diag={got.diagnostics}")
            continue
        # 校验返回铺法本身合法且成本一致
        steps = got.steps
        if len(steps) != n:
            invalid_plan += 1
            continue
        if steps[0].left_pattern != start or steps[-1].right_pattern != end:
            invalid_plan += 1
        for i in range(n - 1):
            if steps[i].right_pattern != steps[i + 1].left_pattern:
                invalid_plan += 1
        used = [s.board_id for s in steps]
        if len(set(used)) != n:
            invalid_plan += 1
        cost_check = sum(s.removal_count for s in steps) + len(
            [x for x in got.removed_boards if x.get("position") is None]
        )
        if cost_check != got.min_removals:
            invalid_plan += 1
    check("oracle min matches solver", mismatches == 0, f"mismatches={mismatches}")
    check("returned plans valid & cost consistent", invalid_plan == 0,
          f"invalid={invalid_plan}")


def test_random_locks_oracle(seed: int = 424242, trials: int = 300) -> None:
    print(f"[10] 随机固定锁暴力 oracle 对比（{trials} 组）")
    rng = random.Random(seed)
    mismatches = 0
    for t in range(trials):
        m = rng.randint(1, 6)
        n = rng.randint(1, m)
        patterns = [str(x) for x in range(rng.randint(1, 5))]
        old_total = rng.randint(0, min(m, n))
        old_indices = set(rng.sample(range(m), old_total))
        old_positions = rng.sample(range(n), old_total) if old_total else []
        old_pos_map = {bi: p for bi, p in zip(sorted(old_indices), old_positions)}
        boards = []
        for i in range(m):
            kw = {}
            if i in old_indices:
                kw.update(
                    is_old=True,
                    original_position=old_pos_map[i],
                    original_orientation=rng.choice([ORIENT_A_LEFT, ORIENT_B_LEFT]),
                    removable=rng.random() < 0.7,
                )
            boards.append(make_board(i, f"B{i}", rng.choice(patterns),
                                     rng.choice(patterns), **kw))
        start = rng.choice(patterns)
        end = rng.choice(patterns)

        locks = {}
        for _ in range(rng.randint(0, 2)):
            p = rng.randint(0, n - 1)
            bi = rng.randint(0, m - 1)
            o = rng.choice([ORIENT_A_LEFT, ORIENT_B_LEFT])
            locks[p] = (bi, o)

        brute, _seq = brute_force_min(n, start, end, boards, locks)
        got = solve_layout(n, start, end, boards, locks=locks)
        if brute is None:
            # brute 返回 None 既可能是无解，也可能是锁与不可揭冲突；solver 都应不可行
            if got.feasible:
                mismatches += 1
                print(f"   lock mismatch t={t}: brute None but solver feasible")
            continue
        if not got.feasible or got.min_removals != brute:
            mismatches += 1
            print(f"   lock mismatch t={t} n={n} m={m} locks={locks} "
                  f"brute={brute} solver={got.min_removals} diag={got.diagnostics}")
    check("locked oracle matches solver", mismatches == 0, f"mismatches={mismatches}")


def main() -> int:
    tests = [
        test_keep_all,
        test_flip_one,
        test_move_and_replace,
        test_immutable_conflict,
        test_seam_gap,
        test_n_more_than_boards,
        test_locks_and_cstar_gate,
        test_orientation_aliases,
        test_random_oracle,
        test_random_locks_oracle,
    ]
    for t in tests:
        t()
    print("\n" + ("=" * 60))
    if FAILURES:
        print(f"有 {len(FAILURES)} 项失败：{FAILURES}")
        return 1
    print("全部求解器测试通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
