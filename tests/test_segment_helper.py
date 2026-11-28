"""streaming.segment_helper 测试 — CardKit 元素容量估算与 tool 拆分点."""

from __future__ import annotations

from hermes_lark_streaming.streaming.segment_helper import (
    ELEMENT_THRESHOLD,
    FOOTER_RESERVE,
    estimate_segment_elements,
    estimate_tool_elements,
    find_tool_split_offset,
    tool_segment_end,
)
from hermes_lark_streaming.streaming.segments import Segment, SegmentType
from hermes_lark_streaming.streaming.tooluse import ToolDisplayStep


def _step(*, detail: str = "", result: bool = False, error: bool = False, inp: bool = False) -> ToolDisplayStep:
    return {
        "name": "read",
        "title": "Read",
        "status": "running",
        "detail": detail,
        "output": "",
        "error": "",
        "icon": "tool",
        "elapsed_ms": 0,
        "result_block": {"language": "text", "content": "ok", "fenced": "ok"} if result else None,
        "error_block": {"language": "text", "content": "boom", "fenced": "boom"} if error else None,
        "input_block": {"language": "json", "content": "{}", "fenced": "{}"} if inp else None,
    }


def test_estimate_segment_elements_for_basic_types() -> None:
    reasoning = Segment(SegmentType.REASONING, "reasoning")
    answer = Segment(SegmentType.ANSWER, "answer")
    tool = Segment(SegmentType.TOOL, "tool")
    steps = [_step()]

    assert estimate_segment_elements(reasoning, steps) == 4
    assert estimate_segment_elements(answer, steps) == 1
    assert estimate_segment_elements(tool, steps) == 6


def test_estimate_tool_elements_counts_optional_detail_and_output_blocks() -> None:
    steps = [
        _step(),
        _step(detail="path"),
        _step(result=True),
        _step(error=True),
    ]

    assert estimate_tool_elements(0, len(steps), steps) == 21


def test_tool_segment_end_uses_open_segment_step_count() -> None:
    seg = Segment(SegmentType.TOOL, "tool")
    steps = [_step(), _step()]

    assert tool_segment_end(seg, steps) == 2

    seg.tool_end_offset = 1
    assert tool_segment_end(seg, steps) == 1


def test_find_tool_split_offset_keeps_largest_fitting_prefix() -> None:
    seg = Segment(SegmentType.TOOL, "tool")
    steps = [_step() for _ in range(4)]

    split_offset = find_tool_split_offset(
        base_count=ELEMENT_THRESHOLD - FOOTER_RESERVE - 7,
        seg=seg,
        all_steps=steps,
    )

    assert split_offset == 1


def test_find_tool_split_offset_returns_none_for_single_step() -> None:
    seg = Segment(SegmentType.TOOL, "tool")

    assert find_tool_split_offset(base_count=1, seg=seg, all_steps=[_step()]) is None


def test_estimate_tool_elements_counts_input_block() -> None:
    """本地补丁：只有 Input 块的步骤也要计入输出 div 的 2 个元素."""
    assert estimate_tool_elements(0, 1, [_step(inp=True)]) == estimate_tool_elements(0, 1, [_step()]) + 2
    # Input 与 Result 共用同一个 div，不重复计数
    with_input = estimate_tool_elements(0, 1, [_step(inp=True, result=True)])
    assert with_input == estimate_tool_elements(0, 1, [_step(result=True)])


def test_estimate_skips_detail_when_input_block_present() -> None:
    """detail 在有 Input 块时不渲染，估算也不再计入."""
    with_detail = estimate_tool_elements(0, 1, [_step(detail="ls", inp=True)])
    assert with_detail == estimate_tool_elements(0, 1, [_step(inp=True)])


# ---- 用户要求：发送后思考、工具面板默认折叠，手动点开才展示 ----
from hermes_lark_streaming.streaming.segment_helper import build_add_segment_action  # noqa: E402


def _added_element(seg: Segment, steps: list, **kwargs) -> dict:
    return build_add_segment_action(seg, steps, **kwargs)["params"]["elements"][0]


def test_streaming_reasoning_panel_collapsed_by_default() -> None:
    seg = Segment(SegmentType.REASONING, "reasoning_0")
    seg.text_el_id = "reasoning_0_text"
    assert _added_element(seg, [])["expanded"] is False


def test_streaming_tool_panel_collapsed_by_default() -> None:
    seg = Segment(SegmentType.TOOL, "tool_0")
    assert _added_element(seg, [_step()])["expanded"] is False


def test_streaming_panels_follow_panel_expanded() -> None:
    reasoning = Segment(SegmentType.REASONING, "reasoning_0")
    reasoning.text_el_id = "reasoning_0_text"
    tool = Segment(SegmentType.TOOL, "tool_0")
    assert _added_element(reasoning, [], panel_expanded=True)["expanded"] is True
    assert _added_element(tool, [_step()], panel_expanded=True)["expanded"] is True
