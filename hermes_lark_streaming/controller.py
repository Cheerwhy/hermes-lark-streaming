"""实例作用域的卡片生命周期，与 Hermes 源码及投递内部变量无关."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from agent.i18n import get_language, t

from .cardkit.i18n import _t
from .config import Config
from .feishu import FeishuClient
from .streaming.controller import StreamingController
from .streaming.segments import Segment, SegmentType
from .streaming.session import CardSession, SessionState
from .streaming.tooluse import ToolStatus, ToolStep, redact_inline_secrets

_logger = logging.getLogger(__name__)


# 插件与宿主规则都覆盖不到的凭证写法
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:access_token|token|api_?key|key|secret|sig|signature|password|passwd|ak|sk|auth)=)[^&#\s\"']+",
    re.IGNORECASE,
)
# -p<密码>（mysql 风格）：至少 4 个字符且含数字/大写/符号，避免误伤 -pv、-pr 这类组合参数
_ATTACHED_PASSWORD_RE = re.compile(r"(^|\s)(-p)(?=[^\s/.~-])(?=\S*[A-Z0-9!@#$%^&*])\S{4,}")
_NAME_VALUE_SECRET_RE = re.compile(
    r'("name"\s*:\s*"[^"]*(?:key|token|secret|password|auth|cookie)[^"]*"\s*,\s*"value"\s*:\s*")[^"]*(")',
    re.IGNORECASE,
)
# 超过这个长度的原文先粗截断，再做 JSON 美化和正则脱敏，避免在网关事件循环上处理整份大结果
_PREVIEW_PRETTY_MAX = 64 * 1024


def _redact_for_card(text: str) -> str:
    """发到飞书前的统一脱敏：Hermes 核心规则（强制、含 URL 凭证）+ 插件规则 + 补充规则."""
    try:
        from agent.redact import redact_sensitive_text

        text = redact_sensitive_text(text, force=True, redact_url_credentials=True)
    except Exception:  # 宿主脱敏不可用时退回插件自带规则
        _logger.debug("core redaction unavailable", exc_info=True)
    text = redact_inline_secrets(text)
    text = _QUERY_SECRET_RE.sub(r"\1[redacted]", text)
    text = _ATTACHED_PASSWORD_RE.sub(r"\1\2[redacted]", text)
    return _NAME_VALUE_SECRET_RE.sub(r"\1[redacted]\2", text)


def _payload_preview(result: Any, limit: int) -> str:
    """工具输入参数 / 成功结果的卡片预览——JSON 美化、统一脱敏、按字数截断并注明总长."""
    if limit <= 0 or result is None:
        return ""
    if isinstance(result, (dict, list)):
        raw = json.dumps(result, ensure_ascii=False, indent=2, default=str)
    else:
        raw = str(result).replace("\r\n", "\n").strip()
    total = len(raw)
    if total > _PREVIEW_PRETTY_MAX:
        text = raw[: limit * 4 + 4096]
    else:
        text = raw
        if text[:1] in "{[" and not isinstance(result, (dict, list)):
            with contextlib.suppress(ValueError):
                text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
            total = len(text)
    if not text.strip():
        return ""
    text = _redact_for_card(text)
    if len(text) > limit or total > len(text):
        text = f"{text[:limit]}\n… (共 {max(total, len(text))} 字, 已截断)"
    return text


@dataclass
class Turn:
    session: CardSession
    source_id: str
    text: str = ""
    closing: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tools: dict[str, ToolStep] = field(default_factory=dict)
    observer_turn_id: str = ""
    usage_ids: set[str] = field(default_factory=set)
    clarify_prompt: Segment | None = None


class StreamCardController(StreamingController):
    """一个适配器持有一个控制器，所有状态只能在所属事件循环访问."""

    def __init__(self, config: Config, client: FeishuClient) -> None:
        self._cfg = config
        self._client = client
        self.turns: dict[str, Turn] = {}
        self._finished: OrderedDict[str, tuple[bool, bool]] = OrderedDict()
        self._pending_tools: OrderedDict[int, Turn] = OrderedDict()

    def _cleanup_session(self, session: CardSession) -> None:
        session.stop_process_ticker()
        session.flush.mark_completed()
        if session.image_resolver:
            session.image_resolver.cancel_pending()

    async def frame(
        self,
        key: str,
        chat_id: str,
        text: str,
        *,
        reply_to: str | None,
        source_id: str,
        finalize: bool = False,
        session_key: str = "",
        thread_id: str | None = None,
    ) -> bool:
        """消费累计正文；只有成功落地才向宿主确认投递."""
        if key in self._finished:
            if not text and not finalize and self._finished[key][1]:
                del self._finished[key]  # 宿主在审批边界后显式重新开流
            else:
                return self._finished[key][0]
        turn = self.turns.get(key)
        if turn is None:
            session = CardSession(source_id, chat_id, asyncio.get_running_loop())
            session.session_key = session_key
            session.anchor_id = reply_to
            session.thread_id = thread_id or None
            turn = self.turns[key] = Turn(session, source_id)
        async with turn.lock:
            if turn.closing:
                return self._finished.get(key, (False, False))[0]
            session = turn.session
            if session.state == SessionState.IDLE:
                await self._do_create_card(session)
            if session.guard.should_skip("frame"):
                self._retire(key, True)
                return True
            if not session.has_card or session.state == SessionState.FAILED:
                self._retire(key, False)
                return False
            if text != turn.text:
                is_clarify_prompt = (
                    finalize and not turn.text
                    and text == t("gateway.clarify.native_stream_placeholder")
                    and any(s.name == "clarify" and s.status == ToolStatus.RUNNING for s in turn.tools.values())
                )
                self._replace_text(turn, text)
                if is_clarify_prompt:
                    # 仅绑定宿主在空正文边界补入的提示，不替换模型正文
                    turn.clarify_prompt = session.segment_state.segments[-1]
                self._schedule_flush(session)
            if not finalize:
                return True
            return await self._finish_locked(key, turn)

    async def interim(self, source_id: str, text: str) -> str | None:
        matches = self.find_source(source_id)
        if len(matches) != 1:
            return None
        _, turn = matches[0]
        async with turn.lock:
            if turn.closing or turn.session.guard.should_skip("interim"):
                return None
            # 完整 commentary 可能是刚流过的同一段前奏，不重复追加
            if not text.strip() or not turn.text.rstrip().endswith(text.strip()):
                self._on_thinking_segment(turn.session, "\n\n" + text + "\n\n")
            await turn.session.flush.flush_now(lambda: self._do_flush(turn.session))
            if turn.session.state.is_terminal or turn.session.segment_state.has_dirty:
                return None
            return turn.session.card_msg_id

    def _replace_text(self, turn: Turn, text: str) -> None:
        session = turn.session
        if text.startswith(turn.text):
            session.segment_state.on_answer_delta(text[len(turn.text) :])
        else:
            # 改写已存在的元素；删除本地对象会让远端旧元素残留并重复展示
            for seg in session.active_segments():
                if seg.type == SegmentType.ANSWER:
                    seg.text = ""
                    seg.dirty = True
            if text:
                session.segment_state.on_answer_delta(text)
        turn.text = text

    async def _finish_locked(self, key: str, turn: Turn, *, aborted: bool = False, failed: bool = False) -> bool:
        turn.closing = True
        session = turn.session
        session.footer.setdefault("duration", time.time() - session.created_at)
        if aborted or failed:
            session.state = SessionState.ABORTED if aborted else SessionState.FAILED
        try:
            success = await self._do_complete_card(session)
        except Exception:
            _logger.exception("Card completion failed")
            success = False
        if success and not (aborted or failed) and any(s.status == ToolStatus.RUNNING for s in turn.tools.values()):
            # clarify / 审批先封卡，工具结果稍后才到；仍需更新原卡片
            self._pending_tools[id(turn)] = turn
            while len(self._pending_tools) > 256:
                self._pending_tools.popitem(last=False)
        self._retire(key, success, allow_reopen=not (aborted or failed))
        return success

    def _retire(self, key: str, success: bool, *, allow_reopen: bool = False) -> None:
        turn = self.turns.pop(key, None)
        if turn:
            self._cleanup_session(turn.session)
        self._finished[key] = (success, allow_reopen)
        while len(self._finished) > 256:
            self._finished.popitem(last=False)

    def find_source(self, source_id: str) -> list[tuple[str, Turn]]:
        return [(key, turn) for key, turn in self.turns.items() if turn.source_id == source_id and not turn.closing]

    async def observe(self, source_id: str, kind: str, payload: dict[str, Any]) -> None:
        """官方 Hook 补充内容；缺少精确入站身份时不猜测当前聊天回合."""
        if kind == "tool_end":
            call_id = str(payload.get("tool_call_id") or payload.get("call_id") or "")
            observer_id = str(payload.get("turn_id") or "")
            for pending_id, pending in list(self._pending_tools.items()):
                if pending.source_id != source_id or call_id not in pending.tools:
                    continue
                if observer_id and pending.observer_turn_id and observer_id != pending.observer_turn_id:
                    return
                async with pending.lock:
                    if pending.tools[call_id].status == ToolStatus.RUNNING:
                        self._tool_event(pending, kind, payload)
                        await self._do_complete_card(pending.session)
                    if all(s.status != ToolStatus.RUNNING for s in pending.tools.values()):
                        self._pending_tools.pop(pending_id, None)
                return
        matches = self.find_source(source_id)
        if len(matches) != 1:
            return
        key, turn = matches[0]
        async with turn.lock:
            if turn.closing:
                return
            session = turn.session
            observer_id = str(payload.get("turn_id") or "")
            if observer_id:
                if turn.observer_turn_id and turn.observer_turn_id != observer_id:
                    return
                turn.observer_turn_id = observer_id
            if kind == "end":
                if payload.get("interrupted") or payload.get("failed") or not payload.get("completed", True):
                    await self._finish_locked(
                        key,
                        turn,
                        aborted=bool(payload.get("interrupted")),
                        failed=not payload.get("interrupted"),
                    )
                return
            if session.state.is_terminal:
                return
            if kind == "reasoning" and self._cfg.show_reasoning:
                iteration = payload.get("iteration")
                session.segment_state.on_reasoning_delta(
                    str(payload.get("delta", "")),
                    iteration=iteration if type(iteration) is int else None,
                )
            elif kind in {"tool_start", "tool_end"}:
                self._tool_event(turn, kind, payload)
            elif kind == "usage":
                session.footer["model"] = str(payload.get("response_model") or payload.get("model") or "")
                request_id = str(payload.get("api_request_id") or "")
                if not request_id or request_id in turn.usage_ids:
                    return
                turn.usage_ids.add(request_id)
                usage = payload.get("usage") or {}
                # 上下文取最近一次完整输入（含缓存），不能使用整回合累计用量
                for name, value in {
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "context_length": payload.get("context_length"),
                }.items():
                    session.footer.pop(name, None)
                    if type(value) is int and value >= 0:
                        session.footer[name] = value
                for target, candidates in {
                    "input_tokens": ("input_tokens", "prompt_tokens"),
                    "output_tokens": ("output_tokens", "completion_tokens"),
                }.items():
                    value = next((usage[k] for k in candidates if isinstance(usage.get(k), (int, float))), None)
                    if value is not None:
                        session.footer[target] = session.footer.get(target, 0) + value
            self._schedule_flush(session)

    def _tool_event(self, turn: Turn, kind: str, payload: dict[str, Any]) -> None:
        name = str(payload.get("tool_name", ""))
        call_id = str(payload.get("tool_call_id") or payload.get("call_id") or "")
        if not call_id:
            return
        tracker = turn.session.tool_use
        step = turn.tools.get(call_id)
        new_step = step is None
        if kind == "tool_start":
            if step is not None:
                return
            args = payload.get("args") or {}
            detail = next((str(args[k]) for k in ("command", "path", "query", "url") if args.get(k)), "")
            detail = " ".join(redact_inline_secrets(detail).split())
            # 完整参数脱敏截断后作为 Input 块（tool_result_chars=0 时不展示）
            input_text = _payload_preview(args, self._cfg.tool_result_chars) if args else ""
            step = tracker.record_start(
                name, detail[:200] + ("…" if len(detail) > 200 else ""), input_text=input_text,
            )
            if step is not None:
                turn.tools[call_id] = step
        else:
            if step is None:
                step = tracker.record_start(name)
                if step is None:
                    return
                turn.tools[call_id] = step
            if step.status != ToolStatus.RUNNING:
                return
            error = bool(payload.get("is_error")) or payload.get("status") in {"error", "failed"}
            error_text = ""
            if error:
                error_text = _redact_for_card(
                    str(payload.get("error_message") or payload.get("result") or "Tool failed")
                )
                error_text = " ".join(error_text.split())
                if len(error_text) > 200:
                    error_text = error_text[:200] + "…"
            # 成功结果脱敏后截断预览入卡（tool_result_chars=0 时保持上游的不展示）
            output = "" if error else _payload_preview(payload.get("result"), self._cfg.tool_result_chars)
            tracker.record_end(name, target=step, error=error_text, output=output)
            step.elapsed_ms = float(payload.get("duration_ms") or (time.time() - step.started_at) * 1000)
            if step.name == "clarify" and turn.clarify_prompt is not None:
                result = payload.get("result")
                if isinstance(result, str):
                    try:
                        result = json.loads(result)
                    except ValueError:
                        result = None
                answered = (
                    not error and isinstance(result, dict) and result.get("outcome") == "submitted"
                    and any(isinstance(r, dict) and r.get("status") == "answered"
                            for r in (result.get("responses") or []))
                )
                labels = _t("clarify_answered" if answered else "clarify_ended")
                turn.clarify_prompt.text = labels["zh_cn" if get_language().startswith("zh") else "en_us"]
                turn.clarify_prompt.dirty = True
        if not turn.closing:
            segments = turn.session.segment_state
            # 任一工具开始/结束都会改变公平份额，所有工具面板一起重画，保证流式阶段总量也不超预算
            segments.mark_tool_segments_dirty()
            if new_step:
                segments.on_tool_event(len(turn.tools))
            else:
                # 工具结果可能晚于下一段正文，只刷新所属面板，不另建重复步骤。
                index = list(turn.tools).index(call_id)
                for seg in segments.segments:
                    if (
                        seg.type == SegmentType.TOOL
                        and seg.tool_offset <= index < (seg.tool_end_offset or len(turn.tools))
                    ):
                        seg.dirty = True

    async def close_source(self, source_id: str) -> None:
        for key, turn in self.find_source(source_id):
            async with turn.lock:
                if not turn.closing:
                    await self._finish_locked(key, turn, aborted=True)

    async def close(self) -> None:
        for source_id in {turn.source_id for turn in self.turns.values()}:
            await self.close_source(source_id)
        self._pending_tools.clear()
