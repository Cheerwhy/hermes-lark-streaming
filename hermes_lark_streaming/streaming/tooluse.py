"""工具调用追踪与可视化."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, TypedDict


class ToolStatus(StrEnum):
    RUNNING = "running"
    SUCCESS = "success"
    ERROR = "error"


class ToolBlock(TypedDict):
    language: str
    content: str
    fenced: str


class ToolDisplayStep(TypedDict):
    name: str
    title: str
    status: str
    detail: str
    output: str
    error: str
    icon: str
    elapsed_ms: float
    result_block: ToolBlock | None
    error_block: ToolBlock | None
    input_block: ToolBlock | None  # 本地补丁：工具输入参数
    blocks_omitted: bool  # 本地补丁：超出字节预算，Input/Result 已省略


@dataclass
class ToolStep:
    name: str
    status: ToolStatus
    detail: str = ""
    output: str = ""
    error: str = ""
    result_block: ToolBlock | None = None
    error_block: ToolBlock | None = None
    input_block: ToolBlock | None = None  # 本地补丁：工具输入参数
    started_at: float = 0.0
    elapsed_ms: float = 0.0


@dataclass
class ToolSession:
    steps: list[ToolStep] = field(default_factory=list)


_SENSITIVE_NAME_RE = re.compile(
    r"token|secret|password|api[_-]?key|authorization|cookie|credential"
    r"|bearer|session[_-]?id|client[_-]?secret|access[_-]?key"
    r"|\bak\b|\bsk\b|passwd|\bpwd\b",  # 本地补丁：--ak/--sk、passwd/pwd
    re.IGNORECASE,
)

_INLINE_ASSIGNMENT_RE = re.compile(r'(^|[\s"\'`])([A-Za-z_][A-Za-z0-9_]*)(=(?:"[^"]*"|\'[^\']*\'|[^\s"\'`]+))')
_AUTH_HEADER_RE = re.compile(
    r"(Authorization\s*:\s*(?:Bearer|Basic|Token)\s+)([^\'\"\s]+)",
    re.IGNORECASE,
)
_SECRET_FLAG_RE = re.compile(
    r'(^|[\s"\'`])(--?[A-Za-z0-9][A-Za-z0-9-]*)(=|\s+)("(?:[^"]*)"|\'(?:[^\']*)\'|[^\s"\'`]+)'
)


def redact_inline_secrets(value: str) -> str:
    """脱敏 key=secret、Authorization header、--flag secret 模式."""

    def _redact_assign(m: re.Match) -> str:
        key = str(m.group(2))
        if _SENSITIVE_NAME_RE.search(key):
            return f"{m.group(1)}{key}=[redacted]"
        return str(m.group(0))

    def _redact_flag(m: re.Match) -> str:
        flag = re.sub(r"^-+", "", str(m.group(2)))
        if _SENSITIVE_NAME_RE.search(flag):
            return f"{m.group(1)}{m.group(2)}{m.group(3)}[redacted]"
        return str(m.group(0))

    return _SECRET_FLAG_RE.sub(
        _redact_flag,
        _AUTH_HEADER_RE.sub(r"\1[redacted]", _INLINE_ASSIGNMENT_RE.sub(_redact_assign, value)),
    )


def _sanitize_detail(text: str, sanitizer: str | None) -> str:
    """根据 sanitizer 类型清洗 detail 文本."""
    if not text or not sanitizer:
        return text
    cleaned = re.sub(r"<[^>]+>", "", text).strip()
    if not cleaned:
        return text
    if sanitizer == "command":
        cleaned = redact_inline_secrets(cleaned)
        return _redact_paths(cleaned)
    if sanitizer == "path":
        return _basename_only(re.sub(r"^(?:from|file|path)\s+", "", cleaned, flags=re.IGNORECASE).strip())
    if sanitizer == "search":
        return cleaned.strip("'\"")
    if sanitizer == "url":
        if cleaned.lower().startswith("from "):
            return cleaned.strip("'\"").replace("from ", "", 1)
        return cleaned.strip("'\"")
    return cleaned


def _redact_paths(text: str) -> str:
    """命令中路径只保留 basename."""
    return re.sub(
        r'(^|[\s=\'"()])([~./][^\s\'"()]+)',
        lambda m: f"{m.group(1)}{os.path.basename(m.group(2))}",
        text,
    )


def _basename_only(text: str) -> str:
    if not text:
        return text
    return os.path.basename(text.replace("\\", "/").rstrip("/"))


_TOOL_DESCRIPTORS: list[dict[str, Any]] = [
    {"aliases": ["skill"], "icon": "app-default_outlined", "title": "Load skill", "sanitizer": None},
    {
        "aliases": ["read", "open"],
        "icon": "file-link-text_outlined",
        "title": "Read",
        "sanitizer": "path",
        "no_result": True,
    },
    {
        "aliases": ["write", "edit"],
        "icon": "edit_outlined",
        "title": "Edit",
        "sanitizer": "path",
        "no_result": True,
    },
    {
        "aliases": ["web_search", "web-search", "search"],
        "icon": "search_outlined",
        "title": "Search",
        "sanitizer": "search",
    },
    {
        "aliases": ["web_fetch", "web-fetch", "fetch"],
        "icon": "language_outlined",
        "title": "Fetch web page",
        "sanitizer": "url",
        "no_result": True,
    },
    {"aliases": ["grep"], "icon": "doc-search_outlined", "title": "Search text", "sanitizer": "search"},
    {"aliases": ["glob"], "icon": "folder_outlined", "title": "Search files", "sanitizer": "path"},
    {
        "aliases": ["exec", "bash", "command", "run"],
        "icon": "setting_outlined",
        "title": "Run command",
        "sanitizer": "command",
    },
    {
        "aliases": ["browser", "playwright", "navigate"],
        "icon": "browser-mac_outlined",
        "title": "Browser",
        "no_result": True,
    },
    {"aliases": ["agent", "task", "spawn"], "icon": "robot_outlined", "title": "Run sub-agent"},
    {"aliases": ["check", "determine", "verify"], "icon": "list-check_outlined", "title": "Check"},
    {"aliases": ["summarize", "analyze", "prepare"], "icon": "report_outlined", "title": "Analyze"},
    {"aliases": ["clarify"], "icon": "chat_outlined", "title": "Clarify", "no_result": True},
]


def _resolve_tool_descriptor(name: str | None) -> dict[str, Any] | None:
    if not name:
        return None
    normalized = name.strip().lower().replace("-", "_")
    for desc in _TOOL_DESCRIPTORS:
        for alias in desc["aliases"]:
            if normalized == alias or normalized.startswith(f"{alias}_"):
                return desc
    return None


def _humanize_tool_name(name: str) -> str:
    cleaned = name.replace("-", " ").replace("_", " ").strip()
    if not cleaned:
        return "Tool"
    return cleaned[0].upper() + cleaned[1:]


def _format_duration_label(ms: float) -> str:
    return f"{ms:.0f} ms" if ms < 1000 else f"{(ms / 1000):.1f} s"


def _build_display_block(
    value: Any,
    fallback_lang: str = "json",
    *,
    sanitizer: str | None = None,
) -> ToolBlock | None:
    """构建结果/错误的显示块 — 返回 {language, content, fenced} 含 markdown 代码围栏."""
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.replace("\r\n", "\n").strip()
        if not normalized:
            return None
        if sanitizer == "command":
            normalized = redact_inline_secrets(normalized)
        if normalized.startswith("{") or normalized.startswith("["):
            try:
                parsed = json.loads(normalized)
                pretty = json.dumps(parsed, ensure_ascii=False, indent=2)
                return _fenced_block("json", pretty)
            except json.JSONDecodeError:
                pass
        return _fenced_block("text" if fallback_lang == "json" else fallback_lang, normalized)
    if isinstance(value, (dict, list)):
        try:
            return _fenced_block("json", json.dumps(value, ensure_ascii=False, indent=2))
        except (TypeError, ValueError):
            pass
    normalized = str(value).strip()
    return _fenced_block("text", normalized) if normalized else None


def _fenced_block(language: str, content: str) -> ToolBlock:
    fence = "`" * max(3, max((len(m) for m in re.findall(r"`+", content)), default=0) + 1)
    return {"language": language, "content": content, "fenced": f"{fence}{language}\n{content}\n{fence}"}


# 本地补丁：一个回合内 Input/Result 块内容的 UTF-8 字节总预算。飞书卡片 JSON 上限 30KB，
# 还要留给正文、思考、面板结构；按工具数公平分配后截断（见 build_display_steps）。Error 块不计入。
TOOL_BLOCK_BYTES_BUDGET = 9000


_TRUNC_MARK = "\n… (已截断以适应卡片大小)"
_MIN_BLOCK_BYTES = 32  # 份额小于这个字节数的块直接省略


def _block_bytes(block: ToolBlock | None) -> int:
    return len(block["content"].encode()) if block else 0


def _fair_shares(costs: list[int], budget: int) -> list[int]:
    """最大最小公平分配：需求不超过平均份额的拿满，余量平分给其余项."""
    shares = [0] * len(costs)
    remaining = budget
    pending = sorted(range(len(costs)), key=lambda i: costs[i])
    while pending:
        fair = remaining // len(pending)
        first = pending[0]
        if costs[first] > fair:
            for i in pending:
                shares[i] = fair
            break
        shares[first] = costs[first]
        remaining -= costs[first]
        pending.pop(0)
    return shares


def _shrink_block(block: ToolBlock | None, limit: int) -> ToolBlock | None:
    """把块内容按 UTF-8 字节截到 limit 以内并注明已截断；放不下最小内容时返回 None."""
    if block is None or _block_bytes(block) <= limit:
        return block
    room = limit - len(_TRUNC_MARK.encode())
    if room < _MIN_BLOCK_BYTES:
        return None
    content = block["content"].encode()[:room].decode("utf-8", "ignore") + _TRUNC_MARK
    return _fenced_block(block["language"], content)


class ToolUseTracker:
    """追踪当前消息中的工具调用步骤.

    按 session 隔离，每个会话独立生命周期.
    """

    def __init__(self, max_steps: int = 128) -> None:
        self._session: ToolSession | None = None
        self._max_steps = max_steps

    def record_start(self, name: str, detail: str = "", input_text: str = "") -> ToolStep | None:
        if self._session is None:
            self._session = ToolSession()
        if len(self._session.steps) >= self._max_steps:
            return None
        desc = _resolve_tool_descriptor(name)
        sanitizer = desc.get("sanitizer") if desc else None
        step = ToolStep(
            name=name, status=ToolStatus.RUNNING, detail=detail, started_at=time.time(),
            input_block=_build_display_block(input_text, "json", sanitizer=sanitizer) if input_text else None,
        )
        self._session.steps.append(step)
        return step

    def record_end(self, name: str, *, error: str = "", output: str = "", target: ToolStep | None = None) -> None:
        """优先结束指定步骤，未指定时匹配最近的同名 running 步骤."""
        if self._session is None:
            return
        desc = _resolve_tool_descriptor(name)
        sanitizer = desc.get("sanitizer") if desc else None
        for step in ([target] if target is not None else reversed(self._session.steps)):
            if step.name == name and step.status == ToolStatus.RUNNING:
                step.status = ToolStatus.ERROR if error else ToolStatus.SUCCESS
                step.error = error
                step.output = output
                step.elapsed_ms = (time.time() - step.started_at) * 1000
                if error:
                    step.error_block = _build_display_block(error, "text", sanitizer=sanitizer)
                elif output:
                    step.result_block = _build_display_block(output, "json", sanitizer=sanitizer)
                return
        self._session.steps.append(
            ToolStep(
                name=name,
                status=ToolStatus.ERROR if error else ToolStatus.SUCCESS,
                detail=error or output,
                output=output,
                error=error,
                started_at=time.time(),
                error_block=_build_display_block(error, "text", sanitizer=sanitizer) if error else None,
                result_block=_build_display_block(output, "json", sanitizer=sanitizer) if output else None,
            )
        )

    def build_display_steps(self) -> list[ToolDisplayStep]:
        """构建用于卡片渲染的步骤列表."""
        if self._session is None:
            return []
        steps: list[ToolDisplayStep] = []
        # 本地补丁：Input/Result 预算按工具数公平分配（每个工具都显示一部分），再在 Input 与 Result 间分配
        pairs = []
        for s in self._session.steps:
            no_result = (_resolve_tool_descriptor(s.name) or {}).get("no_result")
            pairs.append((s.input_block, None if no_result else s.result_block))
        shares = _fair_shares([_block_bytes(i) + _block_bytes(r) for i, r in pairs], TOOL_BLOCK_BYTES_BUDGET)
        for s, (input_full, result_full), share in zip(self._session.steps, pairs, shares, strict=True):
            input_share, result_share = _fair_shares([_block_bytes(input_full), _block_bytes(result_full)], share)
            input_block = _shrink_block(input_full, input_share)
            result_block = _shrink_block(result_full, result_share)
            omitted = bool(input_full or result_full) and not (input_block or result_block)
            desc = _resolve_tool_descriptor(s.name)
            base_title = desc["title"] if desc else _humanize_tool_name(s.name)
            if s.elapsed_ms > 0:
                base_title = f"{base_title} ({_format_duration_label(s.elapsed_ms)})"
            sanitizer = desc.get("sanitizer") if desc else None
            detail = _sanitize_detail(s.detail, sanitizer)
            steps.append(
                {
                    "name": s.name,
                    "title": base_title,
                    "status": s.status.value,
                    "detail": detail,
                    "output": s.output,
                    "error": s.error,
                    "icon": desc["icon"] if desc else "setting-inter_outlined",
                    "elapsed_ms": s.elapsed_ms,
                    "result_block": result_block,
                    "error_block": s.error_block,
                    "input_block": input_block,
                    "blocks_omitted": omitted,
                }
            )
        return steps
