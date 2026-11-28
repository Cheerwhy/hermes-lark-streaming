"""CardKit v2.0 卡片构建器 — i18n、元素构建、卡片组装."""

from __future__ import annotations

import re
from typing import Any

from ..streaming.segments import Segment, SegmentType
from ..streaming.tooluse import ToolDisplayStep
from .i18n import _LOCALES, _T, _i18n, _t
from .markdown import (
    _downgrade_tables,
    _split_long_text,
    optimize_markdown_style,
)

STREAMING_ELEMENT_ID = "streaming_content"
REASONING_TEXT_ELEMENT_ID = "reasoning_text"
TOOL_PANEL_ELEMENT_ID = "tool_panel"
_LOADING_ELEMENT_ID = "loading_icon"
_LOADING_IMG_KEY = "img_v3_02vb_496bec09-4b43-4773-ad6b-0cdd103cd2bg"


def _collapsible_panel(
    *,
    expanded: bool,
    title_el: dict,
    elements: list[dict],
    vertical_spacing: str = "4px",
    icon_position: str = "right",
) -> dict:
    icon_el = {
        "tag": "standard_icon",
        "token": "down-small-ccm_outlined",
        "size": "16px 16px",
    }
    if icon_position == "right":
        icon_el["color"] = "grey"
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": {
            "title": title_el,
            "vertical_align": "center",
            "icon": icon_el,
            "icon_position": icon_position,
            "icon_expanded_angle": -180,
        },
        "border": {"color": "grey", "corner_radius": "5px"},
        "vertical_spacing": vertical_spacing,
        "padding": "8px 8px 8px 8px",
        "elements": elements,
    }


def _streaming_element(
    content: str = "",
    *,
    element_id: str = STREAMING_ELEMENT_ID,
    text_size: str = "normal_v2",
) -> dict:
    return {
        "tag": "markdown",
        "content": content,
        "text_align": "left",
        "text_size": text_size,
        "margin": "0px 0px 0px 0px",
        "element_id": element_id,
    }


_HEADER_STATES: dict[str, dict[str, str]] = {
    "streaming": {"template": "blue", "i18n_key": "processing_prefix"},
    "completed": {"template": "green", "i18n_key": "status_completed"},
    "error": {"template": "red", "i18n_key": "status_error"},
    "stopped": {"template": "red", "i18n_key": "status_stopped"},
}


def _build_header(status: str) -> dict[str, Any]:
    """构建卡片级 header — 流式蓝 / 完成绿 / 停止红."""
    cfg = _HEADER_STATES.get(status, _HEADER_STATES["completed"])
    en_text, zh_text = _T[cfg["i18n_key"]]
    return {
        "title": {
            "tag": "plain_text",
            "content": en_text,
            "i18n_content": _i18n(en_text, zh_text),
        },
        "template": cfg["template"],
    }


def _loading_element() -> dict:
    return {
        "tag": "markdown",
        "content": " ",
        "icon": {
            "tag": "custom_icon",
            "img_key": _LOADING_IMG_KEY,
            "size": "16px 16px",
        },
        "element_id": _LOADING_ELEMENT_ID,
    }


def _build_tool_panel(
    steps: list[ToolDisplayStep],
    elapsed_ms: float = 0,
    *,
    expanded: bool = True,
    element_id: str | None = TOOL_PANEL_ELEMENT_ID,
) -> dict:
    en_t, zh_t = _T["tool_use"]
    en_parts, zh_parts = [en_t], [zh_t]
    if steps:
        tpl_en, tpl_zh = _T["steps"]
        en_parts.append(tpl_en.format(len(steps), "s" if len(steps) > 1 else ""))
        zh_parts.append(tpl_zh.format(len(steps), ""))
    if elapsed_ms > 0:
        en_parts.append(f"({_format_elapsed(elapsed_ms)})")
        zh_parts.append(f"({_format_elapsed(elapsed_ms)})")

    children: list[dict] = []
    for s in steps:
        children.extend(_build_tool_step_elements(s))

    panel = _collapsible_panel(
        expanded=expanded,
        title_el={
            "tag": "plain_text",
            "content": f"🛠️ {' · '.join(en_parts)}",
            "i18n_content": _i18n(f"🛠️ {' · '.join(en_parts)}", f"🛠️ {' · '.join(zh_parts)}"),
            "text_color": "grey",
            "text_size": "notation",
        },
        elements=children,
    )
    if element_id:
        panel["element_id"] = element_id
    return panel


def _build_tool_step_elements(step: ToolDisplayStep) -> list[dict]:
    elements: list[dict] = [_build_tool_step_title(step)]
    # 本地补丁：有 Input 块时一行 detail 摘要与之重复，不再显示
    detail = None if step.get("input_block") else _build_tool_step_detail(step)
    if detail:
        elements.append(detail)
    output = _build_tool_step_output(step)
    if output:
        elements.append(output)
    return elements


def _build_tool_step_title(step: ToolDisplayStep) -> dict:
    status = step.get("status", "running")
    status_info = _tool_status_info(status)
    title = step.get("title", step.get("name", "tool"))
    content = f"**{_escape_md(title)}** · <font color='{status_info['color']}'>{status_info['label']}</font>"
    return {
        "tag": "div",
        "icon": {
            "tag": "standard_icon",
            "token": step.get("icon", "tool_02"),
            "color": "grey",
        },
        "text": {
            "tag": "lark_md",
            "content": content,
            "text_size": "notation",
        },
    }


def _build_tool_step_detail(step: ToolDisplayStep) -> dict | None:
    detail = step.get("detail", "").strip()
    if not detail:
        return None
    return {
        "tag": "div",
        "margin": "0px 0px 0px 22px",
        "text": {
            "tag": "plain_text",
            "content": detail,
            "text_color": "grey",
            "text_size": "notation",
        },
    }


def _build_tool_step_output(step: ToolDisplayStep) -> dict | None:
    error_block = step.get("error_block")
    result_block = step.get("result_block")
    input_block = step.get("input_block")  # 本地补丁：工具输入参数

    lines: list[str] = []
    if input_block:
        lines.append("**Input**")
        lines.append(
            input_block.get("fenced")
            or _format_code_block(input_block.get("content", ""), input_block.get("language", "json"))
        )
    if error_block:
        lines.append("**Error**")
        lines.append(
            error_block.get("fenced")
            or _format_code_block(error_block.get("content", ""), error_block.get("language", "text"))
        )
    elif result_block:
        lines.append("**Result**")
        lines.append(
            result_block.get("fenced")
            or _format_code_block(result_block.get("content", ""), result_block.get("language", "json"))
        )

    if step.get("blocks_omitted"):
        lines.append("_Input/Result 已省略 (超出卡片大小预算)_")

    if not lines:
        return None

    return {
        "tag": "div",
        "margin": "0px 0px 0px 22px",
        "text": {
            "tag": "lark_md",
            "content": "\n".join(lines),
            "text_size": "notation",
        },
    }


def _tool_status_info(status: str) -> dict[str, str]:
    return {
        "running": {"label": "Running", "color": "turquoise"},
        "success": {"label": "Succeeded", "color": "green"},
        "error": {"label": "Failed", "color": "red"},
    }.get(status, {"label": status.capitalize(), "color": "grey"})


def _format_code_block(content: str, language: str) -> str:
    normalized = content.replace("\r\n", "\n").strip()
    fence = "`" * max(3, _longest_backtick_run(normalized) + 1)
    return f"{fence}{language}\n{normalized}\n{fence}"


def _longest_backtick_run(value: str) -> int:
    matches = re.findall(r"`+", value)
    return max((len(m) for m in matches), default=0)


def _escape_md(value: str) -> str:
    return re.sub(r"([`*_{}\[\]<>])", r"\\\1", value.replace("\\", "\\\\"))


def _build_reasoning_panel(
    text: str, elapsed_ms: float = 0, *, expanded: bool = False, element_id: str | None = None,
    text_element_id: str | None = REASONING_TEXT_ELEMENT_ID,
) -> dict:
    if elapsed_ms > 0:
        d = _format_elapsed(elapsed_ms)
        en_label, zh_label = _T["thought_for"][0].format(d), _T["thought_for"][1].format(d)
    elif not text.strip():
        en_label, zh_label = _T["thinking_panel"]
    else:
        en_label, zh_label = _T["thought"]
    panel = _collapsible_panel(
        expanded=expanded,
        title_el={
            "tag": "plain_text",
            "content": f"💭 {en_label}",
            "i18n_content": _i18n(f"💭 {en_label}", f"💭 {zh_label}"),
            "text_color": "grey",
            "text_size": "notation",
        },
        elements=[{
            "tag": "markdown",
            "content": text,
            "text_size": "notation",
            **({"element_id": text_element_id} if text_element_id else {}),
        }],
        vertical_spacing="8px",
    )
    if element_id:
        panel["element_id"] = element_id
    return panel


def _build_footer_elements(
    footer_data: dict | None,
    is_error: bool = False,
    is_aborted: bool = False,
    fields: list[list[str]] | None = None,
    show_label: bool = False,
    text_size: str = "notation",
) -> list[dict]:
    if fields is None:
        fields = [["status", "elapsed", "context", "model"]]

    data = footer_data or {}
    en_lines: list[str] = []
    zh_lines: list[str] = []
    for row in fields:
        en_parts: list[str] = []
        zh_parts: list[str] = []
        for field in row:
            en, zh = _render_footer_field(field, data, is_error, is_aborted, show_label)
            if en:
                en_parts.append(en)
                if zh:
                    zh_parts.append(zh)
        if en_parts:
            en_lines.append(" · ".join(en_parts))
            zh_lines.append(" · ".join(zh_parts))

    if not en_lines:
        return []

    en_content = "\n".join(en_lines)
    zh_content = "\n".join(zh_lines)
    if is_error:
        en_content = f"<font color='red'>{en_content}</font>"
        zh_content = f"<font color='red'>{zh_content}</font>"

    return [
        {"tag": "hr"},
        {
            "tag": "markdown",
            "content": en_content,
            "i18n_content": _i18n(en_content, zh_content),
            "text_size": text_size,
        },
    ]


def _render_footer_field(
    name: str,
    data: dict,
    is_error: bool,
    is_aborted: bool,
    show_label: bool,
) -> tuple[str | None, str | None]:
    if name == "status":
        if is_error:
            return _T["status_error"]
        if is_aborted:
            return _T["status_stopped"]
        return _T["status_completed"]

    if name == "elapsed":
        duration = data.get("duration", 0)
        if isinstance(duration, (int, float)) and duration > 0:
            val = _format_elapsed(duration * 1000)
            if show_label:
                return _T["elapsed"][0].format(val), _T["elapsed"][1].format(val)
            return val, val
        return None, None

    if name == "model":
        v = data.get("model") or None
        return v, v

    if name == "context":
        used = data.get("prompt_tokens")
        if type(used) is not int or used < 0:
            return None, None
        maximum = data.get("context_length")
        if type(maximum) is not int or maximum <= 0:
            return None, None
        used = min(used, maximum)
        val = f"{_compact(used)}/{_compact(maximum)} ({round(used / maximum * 100)}%)"
        if show_label:
            return _T[name][0].format(val), _T[name][1].format(val)
        return val, val

    if name == "tokens":
        input_t = data.get("input_tokens", 0) or 0
        output_t = data.get("output_tokens", 0) or 0
        if input_t or output_t:
            v = f"↑ {_compact(input_t)} ↓ {_compact(output_t)}"
            return v, v
        return None, None

    return None, None


def _compact(n: int) -> str:
    if n >= 1_000_000:
        m = n / 1_000_000
        return f"{int(m)}M" if m >= 100 else f"{m:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _format_elapsed(ms: float) -> str:
    seconds = ms / 1000
    return f"{seconds:.1f}s" if seconds < 60 else f"{int(seconds // 60)}m {int(seconds % 60)}s"


# ---- 本地补丁：过程外层统一面板 ----

def _tool_steps(seg: Segment, all_tool_steps: list[ToolDisplayStep]) -> list[ToolDisplayStep]:
    end = seg.tool_end_offset if seg.tool_end_offset else len(all_tool_steps)
    return all_tool_steps[seg.tool_offset:end]


def _split_process_and_final(
    segments: list[Segment], all_tool_steps: list[ToolDisplayStep], *, show_tool_use: bool = True,
) -> tuple[list[Segment], list[Segment]]:
    """拆成（过程段, 最终回答段）.

    最终回答 = 最后一个**会渲染**的工具段之后的回答段；思考段无论何时到达都算过程。
    同一次模型调用里思考必然先于正文，只有工具调用才开启下一轮，所以分界只看工具：
    思考经插件 hook 后台队列转发，可能整段晚于正文到达，不能拿它当分界。
    被隐藏（show_tool_use=False）或步骤为空的工具段不作分界。
    """
    last_tool = -1
    for i, seg in enumerate(segments):
        if seg.type == SegmentType.TOOL and show_tool_use and _tool_steps(seg, all_tool_steps):
            last_tool = i
    process = [s for i, s in enumerate(segments) if s.type != SegmentType.ANSWER or i < last_tool]
    final = [s for i, s in enumerate(segments) if s.type == SegmentType.ANSWER and i > last_tool]
    return process, final


def _answer_elements(text: str, body_text_size: str) -> list[dict]:
    content = _downgrade_tables(optimize_markdown_style(text))
    return [{"tag": "markdown", "content": chunk, "text_size": body_text_size} for chunk in _split_long_text(content)]


def _process_title(
    reasoning_count: int, tool_count: int, failed_count: int, elapsed_ms: float = 0, *, running: bool = False,
) -> str:
    """外层面板标题 `💭 N · 🔧 M · ❌ K · 耗时`（生成中末尾加 ⏳），缺数据的字段省略."""
    parts = []
    if reasoning_count:
        parts.append(f"💭 {reasoning_count}")
    if tool_count:
        parts.append(f"🔧 {tool_count}")
    if failed_count:
        parts.append(f"❌ {failed_count}")
    if elapsed_ms > 0:
        if running:
            # 生成中按整秒跳动，避免每次刷新都因小数位变化而重发标题
            seconds = int(elapsed_ms // 1000)
            parts.append(f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60}s")
        else:
            parts.append(_format_elapsed(elapsed_ms))
    title = " · ".join(parts)
    if running:
        title = f"{title} ⏳" if title else "⏳"
    return title


def _process_title_el(text: str) -> dict:
    return {
        "tag": "plain_text",
        "content": text,
        "i18n_content": _i18n(text, text),
        "text_color": "grey",
        "text_size": "notation",
    }


def _build_process_panel(
    children: list[dict],
    *,
    reasoning_count: int,
    tool_count: int,
    failed_count: int,
    elapsed_ms: float,
    expanded: bool,
) -> dict:
    """完成态外层面板."""
    title = _process_title(reasoning_count, tool_count, failed_count, elapsed_ms)
    return _collapsible_panel(expanded=expanded, title_el=_process_title_el(title), elements=children)


def build_streaming_card_v2(
    *,
    header_enabled: bool = False,
    width_mode: str = "default",
) -> dict[str, Any]:
    """Initial loading card; content elements are added in segment arrival order."""
    elements = [_loading_element()]

    card = {
        "schema": "2.0",
        "config": {
            "width_mode": width_mode,
            "streaming_mode": True,
            "streaming_config": {
                "print_frequency_ms": {"default": 15},
                "print_step": {"default": 1},
                "print_strategy": "fast",
            },
            "locales": _LOCALES,
            "summary": {
                "content": _T["processing"][0],
                "i18n_content": _t("processing"),
            },
        },
        "body": {"elements": elements},
    }
    if header_enabled:
        card["header"] = _build_header("streaming")
    return card


def build_complete_card(
    *,
    segments: list[Segment],
    all_tool_steps: list[ToolDisplayStep],
    footer_data: dict | None = None,
    is_error: bool = False,
    is_aborted: bool = False,
    footer_fields: list[list[str]] | None = None,
    footer_show_label: bool = True,
    footer_enabled: bool = True,
    footer_text_size: str = "notation",
    panel_expanded: bool = False,
    header_enabled: bool = False,
    body_text_size: str = "normal_v2",
    show_tool_use: bool = True,
    width_mode: str = "default",
) -> dict[str, Any]:
    """完成态流式卡片 — 按 segments 顺序渲染.

    本地补丁：最终回答以外的过程（思考、工具、过渡文字）按时间顺序收进一个外层折叠面板，
    面板内各项仍可单独折叠；没有过程时与上游一致平铺。
    """
    elements: list[dict] = []
    has_answer = False
    process, final = _split_process_and_final(segments, all_tool_steps, show_tool_use=show_tool_use)

    children: list[dict] = []
    reasoning_count = tool_count = failed_count = 0
    for seg in process:
        if seg.type == SegmentType.REASONING:
            if seg.text:
                reasoning_count += 1
                children.append(_build_reasoning_panel(
                    seg.text, seg.elapsed_ms, expanded=panel_expanded,
                    element_id=None, text_element_id=None,
                ))
        elif seg.type == SegmentType.TOOL:
            if not show_tool_use:
                continue
            steps = _tool_steps(seg, all_tool_steps)
            if steps:
                tool_count += len(steps)
                failed_count += sum(1 for s in steps if s.get("status") == "error")
                children.append(_build_tool_panel(steps, expanded=panel_expanded, element_id=None))
        elif seg.type == SegmentType.ANSWER and seg.text:
            children.extend(_answer_elements(seg.text, body_text_size))

    if reasoning_count or tool_count:
        duration = (footer_data or {}).get("duration", 0)
        elapsed_ms = duration * 1000 if isinstance(duration, (int, float)) and duration > 0 else 0
        elements.append(_build_process_panel(
            children, reasoning_count=reasoning_count, tool_count=tool_count,
            failed_count=failed_count, elapsed_ms=elapsed_ms, expanded=panel_expanded,
        ))
        # 没有最终回答时（拆卡封存、审批中）不写 "Done."，状态由页脚表达
        has_answer = True
    else:
        # 只有过渡文字而没有可展示的思考/工具（如工具被隐藏）：保持平铺
        elements.extend(children)
        has_answer = bool(children)

    for seg in final:
        if seg.text:
            has_answer = True
            elements.extend(_answer_elements(seg.text, body_text_size))

    if not has_answer:
        elements.append({"tag": "markdown", "content": _T["done"][0], "text_size": body_text_size})

    if footer_enabled:
        elements.extend(
            _build_footer_elements(
                footer_data,
                is_error,
                is_aborted,
                fields=footer_fields,
                show_label=footer_show_label,
                text_size=footer_text_size,
            )
        )

    summary_text = ""
    for seg in reversed(segments):
        if seg.type in (SegmentType.ANSWER, SegmentType.REASONING) and seg.text:
            summary_text = seg.text
            break
    summary = summary_text[:120].replace("\n", " ").replace("```", "").strip()

    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {
            "width_mode": width_mode,
            "wide_screen_mode": True,
            "update_multi": True,
            "locales": _LOCALES,
        },
    }
    if summary:
        card["config"]["summary"] = {"content": summary}
    card["body"] = {"elements": elements}
    if header_enabled:
        header_status = "error" if is_error else "stopped" if is_aborted else "completed"
        card["header"] = _build_header(header_status)
    return card


def build_static_card(content: str) -> dict[str, Any]:
    """普通回复、Cron 和后台通知共用的静态卡片."""
    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "locales": _LOCALES},
        "body": {"elements": []},
    }
    if not content.strip():
        return card
    summary = content[:120].replace("\n", " ").replace("```", "").strip()
    if summary:
        card["config"]["summary"] = {"content": summary}
    for chunk in _split_long_text(optimize_markdown_style(content)):
        if chunk.strip():
            card["body"]["elements"].append({"tag": "markdown", "content": chunk})
    return card
