"""cardkit 包测试 — markdown 优化、表格处理、卡片构建."""

from __future__ import annotations

import pytest

from hermes_lark_streaming.cardkit.builder import (
    REASONING_TEXT_ELEMENT_ID,
    TOOL_PANEL_ELEMENT_ID,
    _build_footer_elements,
    _build_header,
    _build_reasoning_panel,
    _build_tool_panel,
    _build_tool_step_output,
    _compact,
    _escape_md,
    _format_elapsed,
    _longest_backtick_run,
    build_complete_card,
    build_streaming_card_v2,
)
from hermes_lark_streaming.cardkit.markdown import (
    _downgrade_tables,
    _find_tables_outside_code_blocks,
    _split_long_text,
    _strip_invalid_image_keys,
    optimize_markdown_style,
)
from hermes_lark_streaming.streaming.segments import Segment
from hermes_lark_streaming.streaming.tooluse import _fenced_block

# --- Markdown 优化 ---


class TestOptimizeMarkdownStyle:
    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("# Title", "#### Title"),
            ("## Sub", "##### Sub"),
            ("### Deep", "##### Deep"),
        ],
    )
    def test_headings_are_downgraded(self, source: str, expected: str) -> None:
        assert expected in optimize_markdown_style(source)

    def test_h4_h5_h6_unchanged(self) -> None:
        text = "#### H4\n##### H5\n###### H6"
        result = optimize_markdown_style(text)
        assert "#### H4" in result
        assert "##### H5" in result

    def test_heading_in_code_block_preserved(self) -> None:
        text = "```\n# Should not change\n```"
        assert "# Should not change" in optimize_markdown_style(text)

    def test_blank_line_compression(self) -> None:
        result = optimize_markdown_style("a\n\n\n\n\nb")
        assert "\n\n\n" not in result

    def test_invalid_image_key_removed(self) -> None:
        text = "![alt](not_img_key)"
        assert "not_img_key" not in optimize_markdown_style(text)

    def test_valid_img_key_preserved(self) -> None:
        text = "![alt](img_v3_abc123)"
        assert "img_v3_abc123" in optimize_markdown_style(text)

    def test_no_headings_unchanged(self) -> None:
        text = "plain text\nanother line"
        assert optimize_markdown_style(text) == text

    def test_mixed_headings_and_code(self) -> None:
        text = "# Title\n```\n# Code heading\n```\n## Sub"
        result = optimize_markdown_style(text)
        assert "#### Title" in result
        assert "# Code heading" in result


class TestStripInvalidImageKeys:
    def test_no_images_unchanged(self) -> None:
        assert _strip_invalid_image_keys("no images") == "no images"

    def test_img_prefix_kept(self) -> None:
        assert "img_v3_test" in _strip_invalid_image_keys("![a](img_v3_test)")

    def test_non_img_removed(self) -> None:
        assert "http://example.com/img.png" not in _strip_invalid_image_keys("![a](http://example.com/img.png)")


# --- 表格处理 ---


class TestFindTablesOutsideCodeBlocks:
    def test_no_tables(self) -> None:
        assert _find_tables_outside_code_blocks("no tables here") == []

    def test_single_table(self) -> None:
        text = "| A | B |\n|---|---|\n| 1 | 2 |"
        results = _find_tables_outside_code_blocks(text)
        assert len(results) == 1

    def test_table_inside_code_block_ignored(self) -> None:
        text = "```\n| A | B |\n|---|---|\n| 1 | 2 |\n```"
        assert _find_tables_outside_code_blocks(text) == []

    def test_mixed(self) -> None:
        table = "| A | B |\n|---|---|\n| 1 | 2 |"
        text = f"{table}\n\n```\n{table}\n```"
        results = _find_tables_outside_code_blocks(text)
        assert len(results) == 1


class TestDowngradeTables:
    def test_within_limit_unchanged(self) -> None:
        table = "| A | B |\n|---|---|\n| 1 | 2 |"
        text = f"{table}\n\n{table}\n\n{table}"
        assert _downgrade_tables(text) == text

    def test_over_limit_downgraded(self) -> None:
        table = "| A | B |\n|---|---|\n| 1 | 2 |"
        text = "\n\n".join([table] * 6)
        result = _downgrade_tables(text)
        assert result.count("```") >= 2  # 超限表格被包装为代码块


# --- 文本拆分 ---


class TestSplitLongText:
    def test_short_text_not_split(self) -> None:
        assert _split_long_text("short") == ["short"]

    def test_long_text_split_at_paragraph(self) -> None:
        chunk = "x" * 1200
        text = f"{chunk}\n\n{chunk}\n\n{chunk}"
        parts = _split_long_text(text, limit=2000)
        assert len(parts) > 1

    def test_no_paragraph_break_falls_back_to_newline(self) -> None:
        lines = ["word " * 100 for _ in range(30)]
        text = "\n".join(lines)
        parts = _split_long_text(text, limit=500)
        assert len(parts) > 1

    def test_exact_limit_not_split(self) -> None:
        text = "a" * 2400
        assert len(_split_long_text(text)) == 1


# --- 工具面板 ---

_STEP_RUNNING = {
    "name": "read",
    "title": "Read",
    "status": "running",
    "detail": "",
    "output": "",
    "error": "",
    "icon": "icon",
    "elapsed_ms": 0,
    "result_block": None,
    "error_block": None,
}
_STEP_SUCCESS = {**_STEP_RUNNING, "status": "success", "output": "ok", "elapsed_ms": 100}


class TestBuildToolPanel:
    def test_empty_steps(self) -> None:
        panel = _build_tool_panel([])
        assert panel["element_id"] == TOOL_PANEL_ELEMENT_ID
        assert "Tool use" in panel["header"]["title"]["content"]

    def test_with_steps(self) -> None:
        panel = _build_tool_panel([_STEP_SUCCESS], elapsed_ms=500)
        assert panel["element_id"] == TOOL_PANEL_ELEMENT_ID

    def test_with_elapsed(self) -> None:
        panel = _build_tool_panel([_STEP_RUNNING], elapsed_ms=3000)
        title = panel["header"]["title"]["content"]
        assert "3.0s" in title


# --- Footer ---


class TestBuildFooterElements:
    def test_empty_data_renders_default_status(self) -> None:
        # 默认字段包含 "status"，总是会渲染
        result = _build_footer_elements({})
        assert len(result) >= 2
        assert "Completed" in result[1]["content"]

    def test_status_error(self) -> None:
        result = _build_footer_elements({}, is_error=True)
        assert "red" in result[1]["content"]

    def test_status_aborted(self) -> None:
        result = _build_footer_elements({}, is_aborted=True)
        assert "Stopped" in result[1]["content"]

    def test_elapsed_displayed(self) -> None:
        result = _build_footer_elements({"duration": 12.5}, fields=[["elapsed"]])
        assert "12.5s" in result[1]["content"]

    def test_model_displayed(self) -> None:
        result = _build_footer_elements({"model": "claude-3"}, fields=[["model"]])
        assert "claude-3" in result[1]["content"]

    def test_tokens_displayed(self) -> None:
        result = _build_footer_elements(
            {"input_tokens": 1000, "output_tokens": 500},
            fields=[["tokens"]],
        )
        assert "↑" in result[1]["content"]
        assert "↓" in result[1]["content"]

    def test_default_footer_has_single_row_with_context(self) -> None:
        result = _build_footer_elements({
            "duration": 5, "prompt_tokens": 20000, "context_length": 80000,
            "input_tokens": 3000, "output_tokens": 150, "model": "test-model",
        })
        assert result[1]["content"] == "✅ Completed · 5.0s · 20.0K/80.0K (25%) · test-model"

    @pytest.mark.parametrize("show_label", [False, True])
    def test_context_labels(self, show_label: bool) -> None:
        result = _build_footer_elements(
            {"prompt_tokens": 20000, "context_length": 80000},
            fields=[["context"]], show_label=show_label,
        )
        text = result[1]["i18n_content"]
        assert "20.0K" in text["en_us"]
        assert ("Context" in text["en_us"]) == show_label
        assert ("上下文" in text["zh_cn"]) == show_label

    @pytest.mark.parametrize("data", [
        {}, {"context_length": 80000}, {"prompt_tokens": 20000},
        {"prompt_tokens": 20000, "context_length": 0},
        {"prompt_tokens": -1, "context_length": 80000},
    ])
    def test_context_without_valid_pair_is_omitted(self, data: dict) -> None:
        assert _build_footer_elements(data, fields=[["context"]]) == []

    def test_zero_prompt_and_context_limit(self) -> None:
        zero = _build_footer_elements({"prompt_tokens": 0, "context_length": 80000}, fields=[["context"]])
        assert zero[1]["content"] == "0/80.0K (0%)"
        full = _build_footer_elements({"prompt_tokens": 90000, "context_length": 80000}, fields=[["context"]])
        assert full[1]["content"] == "80.0K/80.0K (100%)"

    def test_show_label(self) -> None:
        result = _build_footer_elements(
            {"duration": 5},
            fields=[["elapsed"]],
            show_label=True,
        )
        assert "Elapsed" in result[1]["content"]

    def test_multi_row_fields(self) -> None:
        result = _build_footer_elements(
            {"duration": 5, "model": "gpt"},
            fields=[["elapsed"], ["model"]],
        )
        assert "\n" in result[1]["content"]

    def test_no_matching_fields(self) -> None:
        assert _build_footer_elements({}, fields=[["tokens"]]) == []


# --- 推理面板 ---


class TestBuildReasoningPanel:
    def test_without_elapsed(self) -> None:
        panel = _build_reasoning_panel("thinking content")
        assert "Thought" in panel["header"]["title"]["content"]
        assert not panel["expanded"]

    def test_with_elapsed(self) -> None:
        panel = _build_reasoning_panel("thoughts", elapsed_ms=5000)
        title = panel["header"]["title"]["content"]
        assert "5.0s" in title

    def test_expanded_true(self) -> None:
        panel = _build_reasoning_panel("text", expanded=True)
        assert panel["expanded"] is True

    def test_element_id_default_none(self) -> None:
        panel = _build_reasoning_panel("text")
        assert "element_id" not in panel

    def test_inner_markdown_has_element_id(self) -> None:
        panel = _build_reasoning_panel("text")
        inner = panel["elements"][0]
        assert inner["element_id"] == REASONING_TEXT_ELEMENT_ID

    def test_title_is_plain_text_grey(self) -> None:
        panel = _build_reasoning_panel("text")
        title = panel["header"]["title"]
        assert title["tag"] == "plain_text"
        assert title["text_color"] == "grey"
        assert title["text_size"] == "notation"

    def test_empty_text_shows_thinking_title(self) -> None:
        panel = _build_reasoning_panel(" ")
        assert "Thinking" in panel["header"]["title"]["content"]

    def test_with_content_shows_thought_title(self) -> None:
        panel = _build_reasoning_panel("reasoning here")
        assert "Thought" in panel["header"]["title"]["content"]
        assert "Thinking" not in panel["header"]["title"]["content"]


# --- 数字格式化 ---


class TestCompact:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (42, "42"),
            (1_500, "1.5K"),
            (2_500_000, "2.5M"),
            (1_000, "1.0K"),
            (250_000_000, "250M"),
        ],
    )
    def test_compacts_numbers(self, value: int, expected: str) -> None:
        assert _compact(value) == expected


class TestFormatElapsed:
    @pytest.mark.parametrize(
        ("milliseconds", "expected"),
        [(3_500, "3.5s"), (125_000, "2m 5s"), (60_000, "1m 0s")],
    )
    def test_formats_elapsed_time(self, milliseconds: float, expected: str) -> None:
        assert _format_elapsed(milliseconds) == expected


# --- 工具函数 ---


class TestEscapeMd:
    def test_escapes_special_chars(self) -> None:
        result = _escape_md("a`b*c{d}e[f]g<h>i")
        assert "\\" in result

    def test_plain_text_unchanged(self) -> None:
        assert _escape_md("hello world") == "hello world"


class TestLongestBacktickRun:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [("no backticks", 0), ("a `b` c", 1), ("```code```", 3)],
    )
    def test_finds_longest_run(self, text: str, expected: int) -> None:
        assert _longest_backtick_run(text) == expected


# --- 完整卡片构建 ---


class TestBuildStreamingCardV2:
    def test_structure(self) -> None:
        card = build_streaming_card_v2()
        assert card["schema"] == "2.0"
        assert card["config"]["streaming_mode"] is True
        assert [e["element_id"] for e in card["body"]["elements"]] == ["loading_icon"]

    def test_width_mode_default(self) -> None:
        card = build_streaming_card_v2()
        assert card["config"]["width_mode"] == "default"

    def test_width_mode_custom(self) -> None:
        card = build_streaming_card_v2(width_mode="compact")
        assert card["config"]["width_mode"] == "compact"


# --- 分段完成态卡片 ---


def _seg(seg_type: str, text: str = "", **kwargs: int | float) -> Segment:
    """创建测试用 Segment mock."""
    seg = Segment(seg_type, f"{seg_type}_0")
    seg.text = text
    if seg_type == "reasoning":
        seg.text_el_id = f"{seg_type}_0_text"
    seg.tool_offset = int(kwargs.get("tool_offset", 0))
    seg.tool_end_offset = int(kwargs.get("tool_end_offset", 0))
    seg.elapsed_ms = float(kwargs.get("elapsed_ms", 0.0))
    seg.start_time = float(kwargs.get("start_time", 0.0))
    seg.created = True
    seg.dirty = False
    return seg


def _outer(card: dict) -> dict:
    """本地补丁：完成态卡片顶层第一个元素是过程外层面板."""
    first = card["body"]["elements"][0]
    assert first.get("tag") == "collapsible_panel", first
    return first


def _step(status: str = "success", name: str = "terminal") -> dict:
    return {**_STEP_RUNNING, "name": name, "title": name, "status": status, "input_block": None}


def _title(panel: dict) -> str:
    title = panel["header"]["title"]
    return str(title.get("i18n_content") or "") + title.get("content", "")


class TestBuildSegmentCompleteCard:
    def test_empty_segments_and_skipped_reasoning(self) -> None:
        """空 segments 渲染 Done；空 reasoning 被跳过."""
        card = build_complete_card(segments=[], all_tool_steps=[])
        assert card["schema"] == "2.0"
        assert any("Done" in str(e) or "完成" in str(e) for e in card["body"]["elements"])

        card2 = build_complete_card(segments=[_seg("reasoning", "")], all_tool_steps=[])
        assert any("Done" in str(e) or "完成" in str(e) for e in card2["body"]["elements"])

    def test_answer_only_no_done(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hello world")],
            all_tool_steps=[],
        )
        elements = card["body"]["elements"]
        assert any("hello world" in str(e) for e in elements)
        assert not any("Done" in str(e) for e in elements)

    def test_reasoning_before_answer(self) -> None:
        card = build_complete_card(
            segments=[_seg("reasoning", "think"), _seg("answer", "reply")],
            all_tool_steps=[],
        )
        contents = [str(e) for e in card["body"]["elements"]]
        r_idx = next(i for i, c in enumerate(contents) if "think" in c)
        a_idx = next(i for i, c in enumerate(contents) if "reply" in c)
        assert r_idx < a_idx

    def test_tool_segment_uses_steps_slice(self) -> None:
        steps = [_STEP_RUNNING, _STEP_SUCCESS, _STEP_RUNNING]
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=1, tool_end_offset=3)],
            all_tool_steps=steps,
        )
        outer = _outer(card)
        tool_elements = [e for e in outer["elements"] if e.get("tag") == "collapsible_panel"]
        assert len(tool_elements) == 1
        assert len(tool_elements[0].get("elements", [])) == 2  # steps[1:3]

    def test_three_round_ordering(self) -> None:
        card = build_complete_card(
            segments=[
                _seg("reasoning", "r1"),
                _seg("answer", "a1"),
                _seg("tool", tool_offset=0, tool_end_offset=2),
                _seg("reasoning", "r2"),
                _seg("answer", "a2"),
            ],
            all_tool_steps=[_STEP_SUCCESS, _STEP_RUNNING],
        )
        # 本地补丁：r1/a1/工具/r2 进外层面板（保持时间顺序），只有最终回答 a2 在顶层
        inner = [str(e) for e in _outer(card)["elements"]]
        r1 = next(i for i, c in enumerate(inner) if "r1" in c)
        a1 = next(i for i, c in enumerate(inner) if "a1" in c)
        r2 = next(i for i, c in enumerate(inner) if "r2" in c)
        assert r1 < a1 < r2
        top = card["body"]["elements"]
        assert top[1].get("tag") == "markdown" and top[1]["content"] == "a2"

    def test_tool_end_offset_zero_uses_all_steps(self) -> None:
        steps = [_STEP_SUCCESS, _STEP_RUNNING]
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=0)],
            all_tool_steps=steps,
        )
        tool_panel = _outer(card)["elements"][0]
        assert len(tool_panel["elements"]) == 2

    def test_complete_card_width_mode_default(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
        )
        assert card["config"]["width_mode"] == "default"

    def test_complete_card_width_mode_custom(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            width_mode="fill",
        )
        assert card["config"]["width_mode"] == "fill"

    def test_tool_empty_steps_skipped(self) -> None:
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=5, tool_end_offset=5)],
            all_tool_steps=[_STEP_SUCCESS],
        )
        assert not any(e.get("tag") == "collapsible_panel" for e in card["body"]["elements"])

    def test_show_tool_use_false_hides_tool_panel(self) -> None:
        """show_tool_use=False → TOOL segment rendered as nothing (无工具面板)."""
        steps = [_STEP_RUNNING, _STEP_SUCCESS]
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=2), _seg("answer", "hello")],
            all_tool_steps=steps,
            show_tool_use=False,
        )
        # 无 collapsible_panel（工具面板）
        assert not any(e.get("tag") == "collapsible_panel" for e in card["body"]["elements"])
        # 但 answer 依然在
        assert any(e.get("tag") == "markdown" and "hello" in str(e.get("content", ""))
                   for e in card["body"]["elements"])

    def test_show_tool_use_true_default_shows_panel(self) -> None:
        """show_tool_use 默认 True → 工具面板保留（向后兼容）."""
        steps = [_STEP_RUNNING, _STEP_SUCCESS]
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=2)],
            all_tool_steps=steps,
        )
        assert any(e.get("tag") == "collapsible_panel" for e in card["body"]["elements"])

    def test_summary_truncated_from_last_answer(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "short"), _seg("answer", "x" * 200)],
            all_tool_steps=[],
        )
        summary = card["config"].get("summary", {}).get("content", "")
        assert len(summary) <= 120


class TestBuildStaticCard:
    def test_basic_card_structure(self) -> None:
        from hermes_lark_streaming.cardkit.builder import build_static_card

        card = build_static_card("Hello **world**")
        assert card["schema"] == "2.0"
        assert card["body"]["elements"][0]["tag"] == "markdown"
        assert "Hello **world**" in card["body"]["elements"][0]["content"]

    def test_summary_from_content(self) -> None:
        from hermes_lark_streaming.cardkit.builder import build_static_card

        card = build_static_card("Line 1\nLine 2\n" + "x" * 200)
        summary = card["config"]["summary"]["content"]
        assert summary.startswith("Line 1 Line 2")
        assert len(summary) <= 120

    def test_empty_content(self) -> None:
        from hermes_lark_streaming.cardkit.builder import build_static_card

        card = build_static_card("")
        assert card["body"]["elements"] == []

    def test_table_content_preserved(self) -> None:
        from hermes_lark_streaming.cardkit.builder import build_static_card

        content = "| A | B |\n|---|---|\n| 1 | 2 |"
        card = build_static_card(content)
        assert "| A | B |" in card["body"]["elements"][0]["content"]

    def test_no_header(self) -> None:
        from hermes_lark_streaming.cardkit.builder import build_static_card

        assert "header" not in build_static_card("Hello")


# --- Header ---


class TestBuildHeader:
    @pytest.mark.parametrize(
        ("status", "template", "title"),
        [
            ("streaming", "blue", "Processing"),
            ("completed", "green", "Completed"),
            ("error", "red", "Error"),
            ("stopped", "red", "Stopped"),
            ("unknown", "green", "Completed"),
        ],
    )
    def test_status_header(self, status: str, template: str, title: str) -> None:
        header = _build_header(status)
        assert header is not None
        assert header["template"] == template
        assert title in header["title"]["content"]

    def test_title_has_i18n(self) -> None:
        header = _build_header("streaming")
        assert "i18n_content" in header["title"]
        assert "zh_cn" in header["title"]["i18n_content"]
        assert "en_us" in header["title"]["i18n_content"]

class TestStreamingCardHeader:
    def test_header_absent_by_default(self) -> None:
        card = build_streaming_card_v2()
        assert "header" not in card

    def test_header_present_when_enabled(self) -> None:
        card = build_streaming_card_v2(header_enabled=True)
        assert "header" in card
        assert card["header"]["template"] == "blue"


class TestCompleteCardHeader:
    def test_completed_has_green_header(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            header_enabled=True,
        )
        assert "header" in card
        assert card["header"]["template"] == "green"

    def test_aborted_has_red_header(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            is_aborted=True,
            header_enabled=True,
        )
        assert "header" in card
        assert card["header"]["template"] == "red"

    def test_error_has_red_header(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            is_error=True,
            header_enabled=True,
        )
        assert "header" in card
        assert card["header"]["template"] == "red"
        assert "Error" in card["header"]["title"]["content"]

    def test_header_disabled(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            header_enabled=False,
        )
        assert "header" not in card


class TestCompleteCardFooter:
    def test_footer_present_by_default(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
        )
        tags = [e.get("tag") for e in card["body"]["elements"]]
        assert "hr" in tags

    def test_footer_disabled(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            footer_enabled=False,
        )
        tags = [e.get("tag") for e in card["body"]["elements"]]
        assert "hr" not in tags


class TestToolStepInputBlock:
    """本地补丁：工具步骤 Input 块."""

    @staticmethod
    def _step(**blocks):
        base = {"name": "terminal", "title": "Terminal", "status": "success", "detail": "", "output": "",
                "error": "", "icon": "tool", "elapsed_ms": 0,
                "input_block": None, "result_block": None, "error_block": None}
        base.update(blocks)
        return base

    def test_input_only(self) -> None:
        out = _build_tool_step_output(self._step(input_block=_fenced_block("json", '{"a": 1}')))
        assert out is not None
        assert "**Input**" in out["text"]["content"]

    def test_input_before_result(self) -> None:
        out = _build_tool_step_output(self._step(
            input_block=_fenced_block("json", '{"a": 1}'), result_block=_fenced_block("text", "ok")))
        content = out["text"]["content"]
        assert content.index("**Input**") < content.index("**Result**")

    def test_input_before_error(self) -> None:
        out = _build_tool_step_output(self._step(
            input_block=_fenced_block("json", '{"a": 1}'), error_block=_fenced_block("text", "boom")))
        content = out["text"]["content"]
        assert content.index("**Input**") < content.index("**Error**")

    def test_no_blocks_returns_none(self) -> None:
        assert _build_tool_step_output(self._step()) is None


class TestProcessOuterPanel:
    """本地补丁：完成态把最终回答以外的过程收进外层统一折叠面板."""

    def test_process_wrapped_in_outer_panel(self) -> None:
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=1), _seg("reasoning", "think"),
                      _seg("answer", "final")],
            all_tool_steps=[_step()], footer_enabled=False,
        )
        els = card["body"]["elements"]
        assert els[0]["tag"] == "collapsible_panel" and els[0]["expanded"] is False
        inner = [e["tag"] for e in els[0]["elements"]]
        assert inner == ["collapsible_panel", "collapsible_panel"]
        assert "think" not in str(els[0]["elements"][0]) and "think" in str(els[0]["elements"][1])
        assert els[1]["tag"] == "markdown" and els[1]["content"] == "final"
        assert len(els) == 2

    def test_interim_answer_goes_into_outer_panel(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "我先查一下"), _seg("tool", tool_offset=0, tool_end_offset=1),
                      _seg("answer", "最终")],
            all_tool_steps=[_step()], footer_enabled=False,
        )
        outer = _outer(card)
        assert "我先查一下" in str(outer)
        top_md = [e["content"] for e in card["body"]["elements"] if e.get("tag") == "markdown"]
        assert top_md == ["最终"]

    def test_answer_only_has_no_outer_panel(self) -> None:
        card = build_complete_card(segments=[_seg("answer", "hello")], all_tool_steps=[], footer_enabled=False)
        assert not any(e.get("tag") == "collapsible_panel" for e in card["body"]["elements"])

    def test_outer_title_counts_and_elapsed(self) -> None:
        steps = [_step(), _step(), _step("error"), _step()]
        card = build_complete_card(
            segments=[_seg("reasoning", "r1"), _seg("tool", tool_offset=0, tool_end_offset=2),
                      _seg("reasoning", "r2"), _seg("tool", tool_offset=2, tool_end_offset=4),
                      _seg("answer", "done")],
            all_tool_steps=steps, footer_data={"duration": 60.7}, footer_enabled=False,
        )
        title = _title(_outer(card))
        assert "💭 2" in title and "🔧 4" in title and "❌ 1" in title
        assert _format_elapsed(60700) in title

    def test_outer_title_omits_zero_failures(self) -> None:
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=1), _seg("answer", "ok")],
            all_tool_steps=[_step()], footer_enabled=False,
        )
        title = _title(_outer(card))
        assert "❌" not in title and "💭" not in title and "🔧 1" in title

    def test_outer_panel_expanded_follows_config(self) -> None:
        card = build_complete_card(
            segments=[_seg("reasoning", "r"), _seg("answer", "a")],
            all_tool_steps=[], panel_expanded=True, footer_enabled=False,
        )
        outer = _outer(card)
        assert outer["expanded"] is True
        assert outer["elements"][0]["expanded"] is True

    def test_trailing_tool_without_answer_has_no_done(self) -> None:
        # 终审修复：有外层面板但没有最终回答（拆卡封存、审批中）时不写误导性的 "Done."
        card = build_complete_card(
            segments=[_seg("answer", "我先查一下"), _seg("tool", tool_offset=0, tool_end_offset=1)],
            all_tool_steps=[_step()], footer_enabled=False,
        )
        outer = _outer(card)
        assert "我先查一下" in str(outer)
        top = card["body"]["elements"][1:]
        assert not any("Done" in str(e) or "完成" in str(e) for e in top)
        assert not any("我先查一下" in str(e) for e in top)

    def test_seal_card_without_footer_data(self) -> None:
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=1)],
            all_tool_steps=[_step()], footer_data=None, footer_enabled=False,
        )
        title = _title(_outer(card))
        assert "🔧 1" in title and "s)" not in title and not title.rstrip().endswith("s")

    def test_hidden_tools_only_no_outer_panel(self) -> None:
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=1)],
            all_tool_steps=[_step()], show_tool_use=False, footer_enabled=False,
        )
        assert not any(e.get("tag") == "collapsible_panel" for e in card["body"]["elements"])

    def test_hidden_tools_not_counted(self) -> None:
        card = build_complete_card(
            segments=[_seg("reasoning", "r"), _seg("tool", tool_offset=0, tool_end_offset=1),
                      _seg("answer", "a")],
            all_tool_steps=[_step()], show_tool_use=False, footer_enabled=False,
        )
        title = _title(_outer(card))
        assert "💭 1" in title and "🔧" not in title


class TestFinalReviewFixes:
    """终审修复：隐藏工具不作分界、卡片字节预算."""

    def test_hidden_trailing_tool_does_not_hide_answer(self) -> None:
        card = build_complete_card(
            segments=[_seg("reasoning", "think"), _seg("answer", "FULL ANSWER"),
                      _seg("tool", tool_offset=0, tool_end_offset=1)],
            all_tool_steps=[_step()], show_tool_use=False, footer_enabled=False,
        )
        top_md = [e["content"] for e in card["body"]["elements"] if e.get("tag") == "markdown"]
        assert top_md == ["FULL ANSWER"]
        assert "FULL ANSWER" not in str(_outer(card))

    def test_empty_tool_slice_is_not_a_boundary(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "A"), _seg("tool", tool_offset=5, tool_end_offset=5)],
            all_tool_steps=[_step()], footer_enabled=False,
        )
        top_md = [e["content"] for e in card["body"]["elements"] if e.get("tag") == "markdown"]
        assert top_md == ["A"]

    def test_many_chinese_tool_steps_fit_card_size_limit(self) -> None:
        import json

        from hermes_lark_streaming.streaming.tooluse import ToolUseTracker

        tracker = ToolUseTracker()
        for _ in range(24):  # 约 24 步后流式阶段会按元素数拆卡
            step = tracker.record_start("terminal", "kubectl get pods", input_text="参" * 500)
            tracker.record_end("terminal", target=step, output="果" * 500)
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=24), _seg("answer", "结论" * 200)],
            all_tool_steps=tracker.build_display_steps(), footer_data={"duration": 30.0},
        )
        assert len(json.dumps(card, ensure_ascii=False).encode()) <= 30 * 1024

    def test_omitted_blocks_render_a_note(self) -> None:
        out = _build_tool_step_output({**_step(), "blocks_omitted": True})
        assert out is not None and "已省略" in out["text"]["content"]


class TestDetailNotDuplicatedWithInput:
    """用户反馈：有 Input 块时不再重复显示一行 detail 摘要."""

    def test_detail_hidden_when_input_block_present(self) -> None:
        from hermes_lark_streaming.cardkit.builder import _build_tool_step_elements

        step = {**_step(), "detail": "ls -la", "input_block": _fenced_block("json", '{"command": "ls -la"}')}
        els = _build_tool_step_elements(step)
        assert sum("ls -la" in str(e) for e in els) == 1  # 只在 Input 块里出现一次

    def test_detail_kept_without_input_block(self) -> None:
        from hermes_lark_streaming.cardkit.builder import _build_tool_step_elements

        els = _build_tool_step_elements({**_step(), "detail": "ls -la"})
        assert any("ls -la" in str(e) for e in els)


class TestFinalAnswerBoundaryIsLastTool:
    """线上复现：思考整段晚于正文到达（段序 [正文, 思考]），完成态不能把整段正文折叠进面板."""

    def test_reasoning_arriving_after_answer_keeps_answer_on_top(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "FULL ANSWER"), _seg("reasoning", "think")],
            all_tool_steps=[], footer_enabled=False,
        )
        outer = _outer(card)
        assert "think" in str(outer) and "FULL ANSWER" not in str(outer)
        top_md = [e["content"] for e in card["body"]["elements"] if e.get("tag") == "markdown"]
        assert top_md == ["FULL ANSWER"]

    def test_late_reasoning_after_final_answer_with_tools(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "我先查一下"), _seg("tool", tool_offset=0, tool_end_offset=1),
                      _seg("answer", "最终"), _seg("reasoning", "晚到的思考")],
            all_tool_steps=[_step()], footer_enabled=False,
        )
        outer = _outer(card)
        assert "我先查一下" in str(outer) and "晚到的思考" in str(outer)
        top_md = [e["content"] for e in card["body"]["elements"] if e.get("tag") == "markdown"]
        assert top_md == ["最终"]


def test_running_process_title_uses_whole_seconds() -> None:
    from hermes_lark_streaming.cardkit.builder import _process_title

    assert _process_title(1, 2, 0, 5400, running=True) == "💭 1 · 🔧 2 · ⏳ 5s"
    assert _process_title(0, 0, 0, 0, running=True) == "⏳"
