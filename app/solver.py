"""木饰板排铺求解器。

业务模型（与任务约定一致）：

* 一整排有 ``n`` 个等宽板位，从排首（左）到排尾（右）编号 ``0..n-1``，
  每个板位恰好铺一块板，每块板最多使用一次。
* 每块板有两端纹样号 ``pattern_a`` / ``pattern_b``。
* 朝向两种：
    - ``a_left``（正向，不掉头）：A 端朝排首（左），就位后左端纹样 = pattern_a；
    - ``b_left``（掉头）：      B 端朝排首（左），就位后左端纹样 = pattern_b。
* 整排首端（板位 0 的外侧）纹样必须等于 ``start_pattern``，
  尾端（板位 n-1 的外侧）纹样必须等于 ``end_pattern``。
* 每处接缝：左板右端纹样 == 右板左端纹样。
* 旧板额外带 ``original_position`` / ``original_orientation`` / ``removable``：
    - 不可揭（removable=False）的旧板必须保持原板位、原朝向（硬约束）；
    - 旧板最终若在原板位且原朝向 -> 不揭，计 0；
    - 旧板移位、掉头（含移位+掉头）-> 该板算揭 1 块；
    - 旧板最终未被采用（被换掉/揭下未再用）-> 也算揭 1 块。
  每块旧板至多计 1 块揭板。

求解方法：板数 M <= 10（接口层强制），使用按 ``(已用板集合 mask, 末块板, 朝向)``
的子集动态规划，在满足全部硬约束的前提下最小化揭板数，并回溯出一份最优铺法。
DP 是精确算法，不是启发式。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---- 朝向规范与别名 -------------------------------------------------------

ORIENT_A_LEFT = "a_left"   # A 端朝排首（左）= 正向
ORIENT_B_LEFT = "b_left"   # B 端朝排首（左）= 掉头

ORIENT_LABELS = {
    ORIENT_A_LEFT: "正向（A端朝左）",
    ORIENT_B_LEFT: "掉头（B端朝左）",
}

_ORIENT_ALIASES = {
    # 规范码
    "a_left": ORIENT_A_LEFT,
    "b_left": ORIENT_B_LEFT,
    "a-l": ORIENT_A_LEFT,
    "b-l": ORIENT_B_LEFT,
    # 英文
    "forward": ORIENT_A_LEFT,
    "normal": ORIENT_A_LEFT,
    "same": ORIENT_A_LEFT,
    "ab": ORIENT_A_LEFT,
    "a": ORIENT_A_LEFT,
    "aendleft": ORIENT_A_LEFT,
    "reverse": ORIENT_B_LEFT,
    "reversed": ORIENT_B_LEFT,
    "flip": ORIENT_B_LEFT,
    "flipped": ORIENT_B_LEFT,
    "swap": ORIENT_B_LEFT,
    "ba": ORIENT_B_LEFT,
    "b": ORIENT_B_LEFT,
    "bendleft": ORIENT_B_LEFT,
    # 中文
    "正向": ORIENT_A_LEFT,
    "正": ORIENT_A_LEFT,
    "顺向": ORIENT_A_LEFT,
    "原样": ORIENT_A_LEFT,
    "不掉头": ORIENT_A_LEFT,
    "a端朝左": ORIENT_A_LEFT,
    "a端朝排首": ORIENT_A_LEFT,
    "掉头": ORIENT_B_LEFT,
    "调頭": ORIENT_B_LEFT,
    "反向": ORIENT_B_LEFT,
    "反": ORIENT_B_LEFT,
    "翻转": ORIENT_B_LEFT,
    "对调": ORIENT_B_LEFT,
    "两端对调": ORIENT_B_LEFT,
    "b端朝左": ORIENT_B_LEFT,
    "b端朝排首": ORIENT_B_LEFT,
}


class OrientationError(ValueError):
    """朝向值无法识别。"""


def normalize_orientation(value: Any, *, default: str | None = None) -> str:
    """把各种朝向写法归一为 ``a_left`` / ``b_left``。"""
    if value is None or value == "":
        if default is not None:
            return default
        raise OrientationError("朝向不能为空，可选 a_left（正向）或 b_left（掉头）")
    key = str(value).strip().lower().replace(" ", "")
    if key in _ORIENT_ALIASES:
        return _ORIENT_ALIASES[key]
    # 中文别名经过 lower 不受影响；再直接查一次原始去空白形式
    raw = str(value).strip()
    if raw in _ORIENT_ALIASES:
        return _ORIENT_ALIASES[raw]
    raise OrientationError(
        f"无法识别的朝向 {value!r}，可选：{ORIENT_A_LEFT}（正向/A端朝左）、"
        f"{ORIENT_B_LEFT}（掉头/B端朝左），也接受“正向/掉头/forward/reverse”等写法"
    )


def canon_pattern(value: Any) -> str:
    """纹样号归一为字符串比较：数字 1 与字符串 "1" 视为同一纹样号。"""
    if isinstance(value, bool):
        # bool 是 int 子类，但纹样号不应是布尔
        return str(value)
    return str(value).strip()


# ---- 内部数据结构 ---------------------------------------------------------

@dataclass(frozen=True)
class Board:
    index: int
    board_id: str
    pattern_a: str
    pattern_b: str
    is_old: bool = False
    original_position: int | None = None
    original_orientation: str | None = None
    removable: bool = True  # 新板无旧板属性，不参与揭板计数

    def end_patterns(self, orientation: str) -> tuple[str, str]:
        """返回该板以指定朝向就位时的 (左端纹样, 右端纹样)。"""
        if orientation == ORIENT_A_LEFT:
            return self.pattern_a, self.pattern_b
        if orientation == ORIENT_B_LEFT:
            return self.pattern_b, self.pattern_a
        raise OrientationError(f"未知朝向 {orientation!r}")


@dataclass
class PlanStep:
    position: int
    board_index: int
    board_id: str
    orientation: str
    left_pattern: str
    right_pattern: str
    is_old: bool
    kept_as_installed: bool
    removal_count: int          # 该板在本铺法中贡献的揭板数（0/1）
    removal_reason: str | None  # 人读原因
    source: str                 # initial / fixed / immutable

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "board_id": self.board_id,
            "orientation": self.orientation,
            "orientation_label": ORIENT_LABELS[self.orientation],
            "left_pattern": self.left_pattern,
            "right_pattern": self.right_pattern,
            "is_old": self.is_old,
            "kept_as_installed": self.kept_as_installed,
            "removal_count": self.removal_count,
            "removal_reason": self.removal_reason,
            "source": self.source,
        }


@dataclass
class SolveResult:
    feasible: bool
    min_removals: int | None = None
    steps: list[PlanStep] | None = None
    removed_boards: list[dict[str, Any]] = field(default_factory=list)
    kept_old_boards: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    seams: list[dict[str, Any]] = field(default_factory=list)

    def to_plan(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in (self.steps or [])]


# ---- 成本与原因 -----------------------------------------------------------

def placement_removal_cost(board: Board, position: int, orientation: str) -> int:
    """该旧板以 (position, orientation) 进入铺法时贡献的揭板数。"""
    if not board.is_old:
        return 0
    if (
        board.original_position == position
        and board.original_orientation == orientation
    ):
        return 0
    return 1


def removal_reason(board: Board, position: int, orientation: str) -> str | None:
    """描述一块被扰动的旧板为何算揭一块；保持原样返回 None。"""
    if not board.is_old:
        return None
    moved = board.original_position != position
    flipped = board.original_orientation != orientation
    if not moved and not flipped:
        return None
    parts: list[str] = []
    if moved:
        parts.append(f"移位（原板位 {board.original_position} → 板位 {position}）")
    if flipped:
        parts.append(
            f"掉头（原朝向 {ORIENT_LABELS.get(board.original_orientation or '', board.original_orientation)}"
            f" → {ORIENT_LABELS[orientation]}）"
        )
    return "；".join(parts)


# ---- 无解诊断 -------------------------------------------------------------

def _conflict_diagnostics(
    n: int,
    start: str,
    end: str,
    boards: list[Board],
    slot_lock: dict[int, tuple[int, str]],
    board_lock: dict[int, tuple[int, str]],
    failure_layer: tuple[int, set[str], set[str]] | None = None,
) -> list[str]:
    """在 DP 失败后生成可读的原因列表。"""
    diags: list[str] = []
    m = len(boards)
    if n > m:
        diags.append(
            f"板位数为 {n}，但可用板只有 {m} 块；每块板限用一次且等宽板一板一位，"
            f"无法铺满整排（至少需要 {n} 块板）。"
        )
        return diags

    # 首端约束
    if 0 in slot_lock:
        bi, o = slot_lock[0]
        left, _ = boards[bi].end_patterns(o)
        if left != start:
            diags.append(
                f"排首板位 0 被固定为板 {boards[bi].board_id}（{ORIENT_LABELS[o]}），"
                f"其左端纹样号为 {left}，与整排首接纹样号 {start} 不一致。"
            )
    elif not any(
        boards[b].end_patterns(o)[0] == start
        for b in range(m)
        for o in (ORIENT_A_LEFT, ORIENT_B_LEFT)
    ):
        diags.append(f"没有任何一块板的任一端纹样号等于首接纹样号 {start}，排首无法相接。")

    # 尾端约束
    if n - 1 in slot_lock:
        bi, o = slot_lock[n - 1]
        _, right = boards[bi].end_patterns(o)
        if right != end:
            diags.append(
                f"排尾板位 {n - 1} 被固定为板 {boards[bi].board_id}（{ORIENT_LABELS[o]}），"
                f"其右端纹样号为 {right}，与整排尾接纹样号 {end} 不一致。"
            )
    elif not any(
        boards[b].end_patterns(o)[1] == end
        for b in range(m)
        for o in (ORIENT_A_LEFT, ORIENT_B_LEFT)
    ):
        diags.append(f"没有任何一块板的任一端纹样号等于尾接纹样号 {end}，排尾无法相接。")

    # 相邻两个都已固定的接缝
    for i in range(n - 1):
        if i in slot_lock and i + 1 in slot_lock:
            bi_l, o_l = slot_lock[i]
            bi_r, o_r = slot_lock[i + 1]
            right_l = boards[bi_l].end_patterns(o_l)[1]
            left_r = boards[bi_r].end_patterns(o_r)[0]
            if right_l != left_r:
                diags.append(
                    f"接缝位于板位 {i} 与 {i + 1} 之间：左板 {boards[bi_l].board_id} "
                    f"右端纹样 {right_l}，右板 {boards[bi_r].board_id} 左端纹样 {left_r}，"
                    f"纹样号不相同。"
                )

    # DP 层失败点（最常见：某道接缝走不通）
    if failure_layer is not None:
        slot_i, reachable_rights, candidate_lefts = failure_layer
        seam_index = slot_i - 1
        if seam_index >= 0 and reachable_rights and candidate_lefts:
            common = sorted(reachable_rights & candidate_lefts)
            if not common:
                diags.append(
                    f"接缝（板位 {seam_index} → 板位 {slot_i}）无法接通："
                    f"左侧铺法可达的右端纹样号为 {sorted(reachable_rights)}，"
                    f"板位 {slot_i} 可选板的左端纹样号为 {sorted(candidate_lefts)}，"
                    f"两边没有相同纹样号；且每块板只能用一次、固定要求不可破坏。"
                )

    if not diags:
        diags.append(
            "在现有板件、首尾纹样与固定/不可揭约束下，不存在能铺满整排且所有接缝纹样相同的铺法；"
            "可能是某块板已被占用、朝向受限或多道接缝的纹样链无法同时闭合。"
        )
    # 去重保序
    seen: set[str] = set()
    uniq = [d for d in diags if not (d in seen or seen.add(d))]
    return uniq


# ---- 主求解入口 -----------------------------------------------------------

def solve_layout(
    n_positions: int,
    start_pattern: Any,
    end_pattern: Any,
    boards: list[Board],
    locks: dict[int, tuple[int, str]] | None = None,
) -> SolveResult:
    """求最小揭板铺法。

    :param n_positions: 整排板位数 N
    :param start_pattern: 排首外侧要接的纹样号
    :param end_pattern: 排尾外侧要接的纹样号
    :param boards: 全部可用板（含旧板元数据），顺序即板索引
    :param locks: 已受理固定的板位 -> (板索引, 朝向)
    """
    start = canon_pattern(start_pattern)
    end = canon_pattern(end_pattern)
    n = int(n_positions)
    m = len(boards)

    if n < 1:
        return SolveResult(False, diagnostics=["板位数必须至少为 1。"])
    if m == 0:
        return SolveResult(False, diagnostics=["没有任何可用板，无法铺排。"])
    if n > m:
        return SolveResult(
            False,
            diagnostics=[
                f"板位数为 {n}，可用板仅 {m} 块；每块板限用一次且一板一位，"
                f"板数少于板位数，无法铺满（至少需要 {n} 块）。"
            ],
        )

    # 1) 合并硬固定：不可揭旧板的原位原向 + 已受理的工人固定
    slot_lock: dict[int, tuple[int, str]] = {}
    board_lock: dict[int, tuple[int, str]] = {}

    def _add_lock(pos: int, bi: int, o: str, what: str) -> str | None:
        if not (0 <= pos < n):
            return f"{what}的板位 {pos} 超出范围 0..{n - 1}。"
        tup = (bi, o)
        if pos in slot_lock and slot_lock[pos] != tup:
            other_bi, other_o = slot_lock[pos]
            return (
                f"板位 {pos} 已被 {boards[other_bi].board_id}"
                f"（{ORIENT_LABELS[other_o]}）占用，与 {what}"
                f"（板 {boards[bi].board_id}，{ORIENT_LABELS[o]}）冲突。"
            )
        if bi in board_lock and board_lock[bi] != (pos, o):
            op, oo = board_lock[bi]
            return (
                f"板 {boards[bi].board_id} 已固定在板位 {op}"
                f"（{ORIENT_LABELS[oo]}），不能再固定到板位 {pos}。"
            )
        slot_lock[pos] = tup
        board_lock[bi] = (pos, o)
        return None

    for b in boards:
        if b.is_old and not b.removable:
            if b.original_position is None or b.original_orientation is None:
                return SolveResult(
                    False,
                    diagnostics=[
                        f"不可揭旧板 {b.board_id} 必须填写原板位与原朝向。"
                    ],
                )
            err = _add_lock(
                b.original_position, b.index, b.original_orientation,
                f"不可揭旧板 {b.board_id}",
            )
            if err:
                return SolveResult(False, diagnostics=[err])

    for pos, tup in (locks or {}).items():
        bi, o = tup
        if not (0 <= bi < m):
            return SolveResult(False, diagnostics=[f"固定记录引用了不存在的板索引 {bi}。"])
        err = _add_lock(int(pos), bi, o, f"已固定报板")
        if err:
            return SolveResult(False, diagnostics=[err])

    # 2) 每个板位的候选 (板, 朝向)
    def candidates_at(i: int) -> list[tuple[int, str, str, str]]:
        locked = slot_lock.get(i)
        out: list[tuple[int, str, str, str]] = []
        for b in boards:
            for o in (ORIENT_A_LEFT, ORIENT_B_LEFT):
                bl = board_lock.get(b.index)
                if bl is not None and bl != (i, o):
                    continue
                if locked is not None and (b.index, o) != locked:
                    continue
                left, right = b.end_patterns(o)
                if i == 0 and left != start:
                    continue
                if i == n - 1 and right != end:
                    continue
                out.append((b.index, o, left, right))
        return out

    # 3) 子集 DP
    # key = (mask, last_board_index, orientation) -> 最小已发生揭板成本
    dp: dict[tuple[int, int, str], int] = {}
    parent: dict[tuple[int, int, str], tuple[int, int, str] | None] = {}

    for bi, o, _l, _r in candidates_at(0):
        key = (1 << bi, bi, o)
        cost = placement_removal_cost(boards[bi], 0, o)
        if cost < dp.get(key, 10**9):
            dp[key] = cost
            parent[key] = None

    failure_layer: tuple[int, set[str], set[str]] | None = None
    completed = True

    for i in range(1, n):
        new_dp: dict[tuple[int, int, str], int] = {}
        for key, cost in dp.items():
            mask, pbi, po = key
            prev_right = boards[pbi].end_patterns(po)[1]
            for bi, o, left, _right in candidates_at(i):
                if mask & (1 << bi):
                    continue
                if left != prev_right:
                    continue
                nkey = (mask | (1 << bi), bi, o)
                ncost = cost + placement_removal_cost(boards[bi], i, o)
                if ncost < new_dp.get(nkey, 10**9):
                    new_dp[nkey] = ncost
                    parent[nkey] = key
        if not new_dp:
            reachable_rights = {
                boards[pbi].end_patterns(po)[1]
                for (_mask, pbi, po) in dp
            }
            candidate_lefts = {c[2] for c in candidates_at(i)}
            failure_layer = (i, reachable_rights, candidate_lefts)
            completed = False
            break
        dp = new_dp

    if not completed or not dp:
        diags = _conflict_diagnostics(
            n, start, end, boards, slot_lock, board_lock, failure_layer
        )
        return SolveResult(False, diagnostics=diags)

    # 4) 末层 + 未采用旧板的“换掉”成本
    best_key: tuple[int, int, str] | None = None
    best_total = 10**9
    best_unused: list[Board] = []
    for key, cost in dp.items():
        mask, _bi, _o = key
        unused_old = [b for b in boards if b.is_old and not (mask & (1 << b.index))]
        total = cost + len(unused_old)
        if total < best_total:
            best_total = total
            best_key = key
            best_unused = unused_old

    if best_key is None:  # 理论上不可达
        return SolveResult(False, diagnostics=["求解器未得到任何铺法。"])

    # 5) 回溯
    chain: list[tuple[int, str]] = []
    cur: tuple[int, int, str] | None = best_key
    while cur is not None:
        _mask, bi, o = cur
        chain.append((bi, o))
        cur = parent.get(cur)  # type: ignore[assignment]
    chain.reverse()

    if len(chain) != n:
        return SolveResult(False, diagnostics=["回溯铺法长度与板位数不符（内部错误）。"])

    steps: list[PlanStep] = []
    removed: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    seams: list[dict[str, Any]] = []

    for pos, (bi, o) in enumerate(chain):
        b = boards[bi]
        left, right = b.end_patterns(o)
        rc = placement_removal_cost(b, pos, o)
        reason = removal_reason(b, pos, o)
        if pos in slot_lock and slot_lock[pos] == (bi, o):
            src = "immutable" if (
                b.is_old and not b.removable
                and b.original_position == pos and b.original_orientation == o
            ) else "fixed"
        else:
            src = "initial"
        step = PlanStep(
            position=pos,
            board_index=bi,
            board_id=b.board_id,
            orientation=o,
            left_pattern=left,
            right_pattern=right,
            is_old=b.is_old,
            kept_as_installed=(b.is_old and rc == 0),
            removal_count=rc,
            removal_reason=reason,
            source=src,
        )
        steps.append(step)
        if b.is_old:
            if rc == 0:
                kept.append({
                    "board_id": b.board_id,
                    "original_position": b.original_position,
                    "original_orientation": b.original_orientation,
                    "position": pos,
                    "orientation": o,
                })
            else:
                removed.append({
                    "board_id": b.board_id,
                    "original_position": b.original_position,
                    "original_orientation": b.original_orientation,
                    "position": pos,
                    "orientation": o,
                    "reason": reason,
                })

    for b in best_unused:
        removed.append({
            "board_id": b.board_id,
            "original_position": b.original_position,
            "original_orientation": b.original_orientation,
            "position": None,
            "orientation": None,
            "reason": f"换掉/揭下后未再采用（原板位 {b.original_position}），算揭 1 块",
        })

    # 6) 独立校验整条链（防御性）
    assert steps[0].left_pattern == start, "首端纹样校验失败"
    assert steps[-1].right_pattern == end, "尾端纹样校验失败"
    for i in range(n - 1):
        if steps[i].right_pattern != steps[i + 1].left_pattern:
            return SolveResult(
                False,
                diagnostics=[f"内部校验失败：接缝 {i} 纹样不一致。"],
            )
        seams.append({
            "between_positions": [i, i + 1],
            "left_board_id": steps[i].board_id,
            "right_board_id": steps[i + 1].board_id,
            "pattern": steps[i].right_pattern,
        })

    assert sum(s.removal_count for s in steps) + len(best_unused) == best_total
    return SolveResult(
        feasible=True,
        min_removals=best_total,
        steps=steps,
        removed_boards=removed,
        kept_old_boards=kept,
        diagnostics=[],
        seams=seams,
    )
