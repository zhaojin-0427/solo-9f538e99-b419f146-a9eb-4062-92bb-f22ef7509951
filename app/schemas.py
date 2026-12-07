"""请求/响应模型与宽松字段归一化。

规范字段（/docs 示例以此为准）：

JobCreate
  positions: int                     整排板位数 N（>=1，且不能超过板数）
  start_pattern: int|str             整排首端要接的纹样号
  end_pattern: int|str               整排尾端要接的纹样号
  boards: list[BoardIn]              至多 10 块等宽板

BoardIn
  board_id: str                      板号（同一存单内唯一）
  pattern_a: int|str                 A 端纹样号
  pattern_b: int|str                 B 端纹样号
  以下三项仅旧板填写：
  original_position: int|null        原板位（从排首 0 开始）
  original_orientation: str          原朝向：a_left(正向) / b_left(掉头)
  removable: bool                     能否揭下（false=不可揭，必须原位原向）

ReportIn（工人报板/入账）
  position: int                      报的板位
  board_id: str                      板号
  orientation: str                   朝向：a_left / b_left（接受“正向/掉头”等别名）
  reporter: str|null                 报告人（如“左端工人”“右端工人”）

为方便直接按任务原文用中文键提交，before-validator 同时接受常见中文/别名键；
但所有持久化与计算都使用归一后的规范字段。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

PatternId = int | str


def _pick(data: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in data and data[k] is not None:
            return data[k]
    return None


def _normalize_board(raw: Any) -> dict[str, Any]:
    """把单块板的各种键名/两端写法归一为规范 BoardIn 字典。"""
    if not isinstance(raw, dict):
        # 允许 [board_id, a, b] 之类的位置写法？这里不做过度设计
        raise ValueError("board 必须是对象")
    out: dict[str, Any] = dict(raw)

    board_id = _pick(raw, "board_id", "boardId", "id", "板号", "编号", "板材编号")
    if board_id is not None:
        out["board_id"] = str(board_id)

    # 两端纹样：优先成对字段，其次 ends/patterns/两端纹样 数组
    pa = _pick(
        raw, "pattern_a", "patternA", "pattern_left", "left_pattern",
        "end_a", "a_pattern", "pa", "a", "纹样A", "A端纹样", "左端纹样", "首端纹样",
    )
    pb = _pick(
        raw, "pattern_b", "patternB", "pattern_right", "right_pattern",
        "end_b", "b_pattern", "pb", "b", "纹样B", "B端纹样", "右端纹样", "尾端纹样",
    )
    pair = _pick(raw, "ends", "patterns", "two_end_patterns", "两端纹样", "两端号", "纹样两端")
    if pair is not None and isinstance(pair, (list, tuple)) and len(pair) >= 2:
        pa = pa if pa is not None else pair[0]
        pb = pb if pb is not None else pair[1]
    if pa is not None:
        out["pattern_a"] = pa
    if pb is not None:
        out["pattern_b"] = pb

    op = _pick(
        raw, "original_position", "originalPosition", "orig_position",
        "old_position", "oldPosition", "原板位", "原始板位", "旧板位", "原位",
    )
    if op is not None:
        out["original_position"] = op

    oo = _pick(
        raw, "original_orientation", "originalOrientation", "orig_orientation",
        "old_orientation", "orientation", "朝向", "原朝向", "原始朝向", "当前朝向",
    )
    if oo is not None:
        out["original_orientation"] = oo

    rm = _pick(
        raw, "removable", "can_remove", "canRemove", "is_removable",
        "removable_flag", "能否揭下", "可揭", "可揭下", "是否可揭", "能不能揭下",
    )
    if rm is not None:
        if isinstance(rm, str):
            rm = rm.strip().lower() in {"true", "1", "yes", "y", "是", "可", "可以", "能"}
        out["removable"] = bool(rm)

    # 旧板标记：给了原板位即视为旧板
    if out.get("original_position") is not None and "is_old" not in out:
        out["is_old"] = True
    return out


class BoardIn(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    board_id: str = Field(
        ...,
        min_length=1,
        description="板号（同一存单内唯一），例如 B01 / 旧板-O1",
        examples=["B01"],
    )
    pattern_a: PatternId = Field(..., description="A 端纹样号（整数或字符串均可）", examples=[1])
    pattern_b: PatternId = Field(..., description="B 端纹样号", examples=[2])
    original_position: int | None = Field(
        None, ge=0, description="旧板原板位（从排首 0 开始）；新板留空", examples=[0]
    )
    original_orientation: str | None = Field(
        None,
        description="旧板当前朝向：a_left=正向(A端朝左)，b_left=掉头(B端朝左)；"
        "也接受 正向/掉头/forward/reverse",
        examples=["a_left"],
    )
    removable: bool | None = Field(
        None, description="旧板能否揭下：false=不可揭，必须保持原位原向；新板留空", examples=[True]
    )
    is_old: bool | None = Field(None, description="是否旧板（一般由 original_position 自动判定）")

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        return _normalize_board(data) if isinstance(data, dict) else data


class JobCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    positions: int = Field(
        ..., ge=1, le=200,
        description="整排板位数 N（等宽板一板一位；N 不能超过提交的板数）",
        examples=[3],
    )
    start_pattern: PatternId = Field(
        ..., description="整排首端（排首外侧）要接的纹样号", examples=[1]
    )
    end_pattern: PatternId = Field(
        ..., description="整排尾端（排尾外侧）要接的纹样号", examples=[9]
    )
    boards: list[BoardIn] = Field(
        ..., min_length=1, max_length=10,
        description="至多 10 块等宽板，每块给两端纹样号；旧板在同一条目上另填原板位/朝向/能否揭下",
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_top(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)

        positions = _pick(
            data, "positions", "position_count", "n_positions", "n", "count",
            "slots", "slot_count", "board_slots",
            "板位数", "板位数量", "槽位数", "排板位数",
        )
        if positions is not None:
            out["positions"] = positions

        start = _pick(
            data, "start_pattern", "startPattern", "start", "head", "head_pattern",
            "first_pattern", "left_outer_pattern", "pattern_start",
            "首接纹样号", "首端纹样号", "排首纹样", "起始纹样", "首部纹样", "首纹样",
        )
        if start is not None:
            out["start_pattern"] = start

        end = _pick(
            data, "end_pattern", "endPattern", "end", "tail", "tail_pattern",
            "last_pattern", "right_outer_pattern", "pattern_end",
            "尾接纹样号", "尾端纹样号", "排尾纹样", "结尾纹样", "尾部纹样", "尾纹样",
        )
        if end is not None:
            out["end_pattern"] = end

        boards = _pick(
            data, "boards", "board_list", "panels", "planks",
            "板", "板材", "木饰板", "饰板", "候选板", "板列表", "板材列表",
        )
        old_boards = _pick(
            data, "old_boards", "oldBoards", "existing_boards",
            "旧板", "旧板列表", "已贴板", "已贴好的板",
        )
        new_boards = _pick(
            data, "new_boards", "newBoards", "候选新板", "新板", "新板列表",
        )

        merged: list[Any] = []
        if isinstance(boards, list):
            merged.extend(boards)
        if isinstance(new_boards, list):
            merged.extend(new_boards)
        if isinstance(old_boards, list):
            # 独立旧板列表：逐条归一后确保带旧板标记
            for ob in old_boards:
                if isinstance(ob, dict):
                    ob = dict(ob)
                    ob.setdefault("is_old", True)
                    # 独立旧板列表若只给了 old_position 等，键名已在 _normalize_board 覆盖
                merged.append(ob)
        if merged:
            out["boards"] = merged
        return out


class ReportIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    position: int = Field(..., ge=0, description="报的板位（从排首 0 开始）", examples=[0])
    board_id: str = Field(..., min_length=1, description="所报板号", examples=["O1"])
    orientation: str = Field(
        "a_left",
        description="就位朝向：a_left=正向(A端朝左/不掉头)，b_left=掉头(B端朝左)；"
        "接受 正向/掉头/forward/reverse 等",
        examples=["a_left"],
    )
    reporter: str | None = Field(None, description="报告人/工位，如“左端工人”", examples=["左端工人"])

    @model_validator(mode="before")
    @classmethod
    def _normalize_report(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        pos = _pick(data, "position", "slot", "slot_index", "板位", "板位号", "位置")
        if pos is not None:
            out["position"] = pos
        bid = _pick(data, "board_id", "boardId", "id", "板号", "板材编号")
        if bid is not None:
            out["board_id"] = str(bid)
        ori = _pick(data, "orientation", "orient", "朝向", "方向")
        if ori is not None:
            out["orientation"] = ori
        rep = _pick(data, "reporter", "worker", "worker_name", "report_by", "报告人", "工人", "工位")
        if rep is not None:
            out["reporter"] = str(rep)
        return out


class DryRunIn(ReportIn):
    """试算请求与报板相同，只是不落任何记录。"""
