"""streaming.tooluse 测试 — 脱敏、清洗、显示块构建、工具调用追踪."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from hermes_lark_streaming.streaming.tooluse import (
    ToolUseTracker,
    _basename_only,
    _build_display_block,
    _fenced_block,
    _format_duration_label,
    _humanize_tool_name,
    _resolve_tool_descriptor,
    _sanitize_detail,
    redact_inline_secrets,
)


class TestRedactInlineSecrets:
    def test_sensitive_key_value(self) -> None:
        assert "token=xxx" not in redact_inline_secrets("token=xxx")
        assert "token=[redacted]" in redact_inline_secrets("token=xxx")

    def test_sensitive_key_quoted_value(self) -> None:
        result = redact_inline_secrets('password="my secret"')
        assert "my secret" not in result
        assert "password=[redacted]" in result

    def test_sensitive_key_single_quoted(self) -> None:
        result = redact_inline_secrets("api_key='secret'")
        assert "secret" not in result

    def test_nonsensitive_key_unchanged(self) -> None:
        text = "name=value count=42"
        assert redact_inline_secrets(text) == text

    def test_authorization_bearer(self) -> None:
        result = redact_inline_secrets("Authorization: Bearer sk-abc123")
        assert "sk-abc123" not in result
        assert "[redacted]" in result

    def test_authorization_basic(self) -> None:
        result = redact_inline_secrets("Authorization: Basic dXNlcjpwYXNz")
        assert "[redacted]" in result

    def test_flag_secret_redacted(self) -> None:
        result = redact_inline_secrets("--api-key mykey123")
        assert result == "--api-key [redacted]"

    def test_flag_equals_redacted(self) -> None:
        result = redact_inline_secrets("--secret=value")
        assert result == "--secret=[redacted]"

    def test_nonsensitive_flag_unchanged(self) -> None:
        text = "--output result.txt"
        assert redact_inline_secrets(text) == text

    def test_inline_assignment_and_header(self) -> None:
        result = redact_inline_secrets("token=abc Authorization: Bearer xyz")
        assert "abc" not in result
        assert "xyz" not in result


class TestSanitizeDetail:
    def test_empty_text(self) -> None:
        assert _sanitize_detail("", "command") == ""

    def test_none_sanitizer_passthrough(self) -> None:
        text = "<tag>content</tag>"
        assert _sanitize_detail(text, None) == text

    def test_command_sanitizer_strips_html(self) -> None:
        result = _sanitize_detail("<b>bold</b> text", "command")
        assert "<b>" not in result
        assert result == "bold text"

    def test_command_sanitizer_redacts_secrets(self) -> None:
        result = _sanitize_detail("run with token=secret", "command")
        assert "secret" not in result

    def test_path_sanitizer_basename_only(self) -> None:
        result = _sanitize_detail("/home/user/project/file.py", "path")
        assert result == "file.py"

    def test_path_sanitizer_strips_from_prefix(self) -> None:
        result = _sanitize_detail("from /some/deep/path.py", "path")
        assert result == "path.py"

    def test_search_sanitizer_strips_quotes(self) -> None:
        assert _sanitize_detail('"search term"', "search") == "search term"
        assert _sanitize_detail("'search term'", "search") == "search term"

    def test_url_sanitizer_strips_quotes(self) -> None:
        result = _sanitize_detail('"https://example.com"', "url")
        assert result == "https://example.com"

    def test_url_sanitizer_strips_from_prefix(self) -> None:
        result = _sanitize_detail("from https://example.com", "url")
        assert result == "https://example.com"

    def test_unknown_sanitizer_returns_cleaned(self) -> None:
        result = _sanitize_detail("<b>text</b>", "unknown_type")
        assert "<b>" not in result

    def test_empty_after_strip_returns_original(self) -> None:
        result = _sanitize_detail("<>", "command")
        assert result == "<>"


class TestBasenameOnly:
    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/home/user/file.py", "file.py"),
            ("C:\\Users\\file.py", "file.py"),
            ("/home/user/dir/", "dir"),
            ("", ""),
            ("file.py", "file.py"),
        ],
    )
    def test_returns_basename(self, path: str, expected: str) -> None:
        assert _basename_only(path) == expected


class TestFormatDurationLabel:
    @pytest.mark.parametrize(
        ("milliseconds", "expected"),
        [(500, "500 ms"), (1_000, "1.0 s"), (2_500, "2.5 s"), (0, "0 ms")],
    )
    def test_formats_duration(self, milliseconds: float, expected: str) -> None:
        assert _format_duration_label(milliseconds) == expected


class TestResolveToolDescriptor:
    def test_known_tool(self) -> None:
        desc = _resolve_tool_descriptor("read")
        assert desc is not None
        assert desc["title"] == "Read"

    def test_alias_with_dash(self) -> None:
        desc = _resolve_tool_descriptor("web-search")
        assert desc is not None
        assert desc["title"] == "Search"

    def test_alias_with_underscore(self) -> None:
        desc = _resolve_tool_descriptor("web_search")
        assert desc is not None

    def test_unknown_tool_returns_none(self) -> None:
        assert _resolve_tool_descriptor("nonexistent_tool_xyz") is None

    def test_none_returns_none(self) -> None:
        assert _resolve_tool_descriptor(None) is None

    def test_prefix_match(self) -> None:
        desc = _resolve_tool_descriptor("read_file")
        assert desc is not None
        assert desc["title"] == "Read"


class TestHumanizeToolName:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("web-search", "Web search"),
            ("web_search", "Web search"),
            ("read", "Read"),
            ("", "Tool"),
            ("x", "X"),
        ],
    )
    def test_humanizes_name(self, name: str, expected: str) -> None:
        assert _humanize_tool_name(name) == expected


class TestBuildDisplayBlock:
    @pytest.mark.parametrize("content", [None, "", "   \n  "])
    def test_empty_content_returns_none(self, content: str | None) -> None:
        assert _build_display_block(content) is None

    def test_json_string_pretty_printed(self) -> None:
        result = _build_display_block('{"key": "value"}')
        assert result is not None
        assert result["language"] == "json"
        assert '"key"' in result["content"]

    def test_json_array_string(self) -> None:
        result = _build_display_block("[1, 2, 3]")
        assert result is not None
        assert result["language"] == "json"

    def test_invalid_json_as_text(self) -> None:
        result = _build_display_block("{invalid json")
        assert result is not None
        assert result["language"] == "text"

    def test_plain_text(self) -> None:
        result = _build_display_block("hello world")
        assert result is not None
        assert result["language"] == "text"
        assert result["content"] == "hello world"

    def test_command_sanitizer_redacts(self) -> None:
        result = _build_display_block("token=secret", sanitizer="command")
        assert "secret" not in result["content"]

    def test_dict_input(self) -> None:
        result = _build_display_block({"key": "value"})
        assert result is not None
        assert result["language"] == "json"

    def test_list_input(self) -> None:
        result = _build_display_block([1, 2, 3])
        assert result is not None
        assert result["language"] == "json"

    def test_fenced_block_has_fences(self) -> None:
        result = _build_display_block("some text")
        assert result is not None
        assert "```" in result["fenced"]


class TestFencedBlock:
    def test_basic_fence(self) -> None:
        result = _fenced_block("python", "print('hi')")
        assert result["language"] == "python"
        assert result["content"] == "print('hi')"
        assert result["fenced"].startswith("```python")

    def test_fence_uses_minimum_triple(self) -> None:
        # 内容中单反引号 → 最长连续 = 1, max(3, 1+1) = 3
        result = _fenced_block("text", "some `code` here")
        assert result["fenced"].startswith("```")

    def test_fence_escalates_for_triple_backticks(self) -> None:
        content = "```existing fence```"
        result = _fenced_block("text", content)
        assert result["fenced"].startswith("````")


class TestToolUseTracker:
    def test_empty_tracker(self) -> None:
        tracker = ToolUseTracker()
        assert tracker.build_display_steps() == []

    def test_record_start_creates_running_step(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("read", "file.py")
        steps = tracker.build_display_steps()
        assert len(steps) == 1
        assert steps[0]["status"] == "running"
        assert steps[0]["name"] == "read"

    def test_record_end_matches_by_name(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("read", "file.py")
        tracker.record_end("read", output="contents")
        steps = tracker.build_display_steps()
        assert steps[0]["status"] == "success"
        assert steps[0]["output"] == "contents"

    def test_record_end_with_error(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("exec", "bad command")
        tracker.record_end("exec", error="command failed")
        steps = tracker.build_display_steps()
        assert steps[0]["status"] == "error"
        assert steps[0]["error"] == "command failed"

    def test_record_end_without_start_skipped(self) -> None:
        # 无 session 存在，record_end 直接返回
        tracker = ToolUseTracker()
        tracker.record_end("orphan", output="late result")
        assert tracker.build_display_steps() == []

    def test_multiple_steps(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("read", "a.py")
        tracker.record_start("exec", "cmd")
        tracker.record_end("read", output="content")
        tracker.record_end("exec", error="fail")
        steps = tracker.build_display_steps()
        assert len(steps) == 2
        assert steps[0]["status"] == "success"
        assert steps[1]["status"] == "error"

    def test_max_steps_limit(self) -> None:
        tracker = ToolUseTracker(max_steps=2)
        tracker.record_start("a", "")
        tracker.record_start("b", "")
        tracker.record_start("c", "")  # 应被丢弃
        steps = tracker.build_display_steps()
        assert len(steps) == 2

    def test_display_steps_have_icon(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("read", "file.py")
        steps = tracker.build_display_steps()
        assert steps[0]["icon"] == "file-link-text_outlined"

    def test_unknown_tool_gets_default_icon(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("custom_tool_xyz", "")
        steps = tracker.build_display_steps()
        assert steps[0]["icon"] == "setting-inter_outlined"

    def test_no_result_tools_skip_result_block(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("read", "file.py")
        tracker.record_end("read", output="file contents")
        steps = tracker.build_display_steps()
        assert steps[0]["result_block"] is None

    def test_result_tools_have_result_block(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("exec", "cmd")
        tracker.record_end("exec", output="output data")
        steps = tracker.build_display_steps()
        assert steps[0]["result_block"] is not None

    def test_detail_sanitized(self) -> None:
        tracker = ToolUseTracker()
        tracker.record_start("exec", "token=secret_value")
        steps = tracker.build_display_steps()
        assert "secret_value" not in steps[0]["detail"]

    @patch("hermes_lark_streaming.streaming.tooluse.time")
    def test_step_elapsed_ms_recorded(self, mock_time: object) -> None:
        mock_time.time.side_effect = [100.0, 102.5]
        tracker = ToolUseTracker()
        tracker.record_start("read", "f")
        tracker.record_end("read", output="ok")
        steps = tracker.build_display_steps()
        assert steps[0]["elapsed_ms"] == pytest.approx(2500.0)


# ---- 终审修复：工具块字节预算 ----
from hermes_lark_streaming.streaming.tooluse import TOOL_BLOCK_BYTES_BUDGET  # noqa: E402


def _block_bytes(step) -> int:
    return sum(len((step.get(k) or {}).get("content", "").encode()) for k in ("input_block", "result_block"))


def _run(costs):
    """costs: [(input_text, output_text)] → display steps."""
    tracker = ToolUseTracker()
    for inp, out in costs:
        step = tracker.record_start("terminal", "cmd", input_text=inp)
        tracker.record_end("terminal", target=step, output=out)
    return tracker.build_display_steps()


def test_budget_shared_evenly_across_steps():
    """用户要求：按工具数平均分配，每个工具都显示一部分，总量不超预算."""
    steps = _run([("参" * 500, "果" * 2000)] * 30)
    assert sum(_block_bytes(s) for s in steps) <= TOOL_BLOCK_BYTES_BUDGET
    assert all(s["result_block"] is not None and s["input_block"] is not None for s in steps)
    assert not any(s["blocks_omitted"] for s in steps)
    sizes = [_block_bytes(s) for s in steps]
    assert max(sizes) - min(sizes) <= 64  # 份额基本相等


def test_unused_share_goes_to_larger_steps():
    steps = _run([("a", "small"), ("b", "x" * 20000)])
    assert "small" in steps[0]["result_block"]["content"]
    big = _block_bytes(steps[1])
    assert TOOL_BLOCK_BYTES_BUDGET - 200 <= big + _block_bytes(steps[0]) <= TOOL_BLOCK_BYTES_BUDGET


def test_short_input_kept_whole_when_output_is_huge():
    steps = _run([('{"command": "cat big.log"}', "x" * 50000)])
    content = steps[0]["input_block"]["content"]
    assert '"command": "cat big.log"' in content and "已截断" not in content
    assert _block_bytes(steps[0]) <= TOOL_BLOCK_BYTES_BUDGET


def test_shrunk_block_marks_truncation_and_stays_valid_utf8():
    steps = _run([("参" * 10, "果" * 9000)])
    content = steps[0]["result_block"]["content"]
    assert "已截断" in content
    content.encode("utf-8")  # 不能切出半个字符
    assert steps[0]["result_block"]["fenced"].endswith("```")


def test_steps_fitting_budget_untouched():
    steps = _run([("in", "out")] * 3)
    assert all(s["result_block"]["content"] == "out" for s in steps)


def test_error_block_exempt_from_budget():
    tracker = ToolUseTracker()
    for _ in range(30):
        step = tracker.record_start("terminal", "cmd", input_text="参" * 500)
        tracker.record_end("terminal", target=step, output="果" * 500)
    failing = tracker.record_start("terminal", "cmd")
    tracker.record_end("terminal", target=failing, error="boom")
    assert tracker.build_display_steps()[-1]["error_block"] is not None
