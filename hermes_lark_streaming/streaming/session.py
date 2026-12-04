"""Card session state shared by controller and card orchestration."""

from __future__ import annotations

import asyncio
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .flush import CARDKIT_MS, FlushController
from .segments import Segment, SegmentState
from .tooluse import ToolUseTracker
from .unavailable_guard import UnavailableGuard

if TYPE_CHECKING:
    from .image import ImageResolver


class SessionState(StrEnum):
    IDLE = "idle"
    CREATING = "creating"
    STREAMING = "streaming"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"

    @property
    def is_terminal(self) -> bool:
        return self in {
            SessionState.COMPLETED,
            SessionState.FAILED,
            SessionState.ABORTED,
        }


class CardSession:
    """单条消息的卡片会话状态."""

    __slots__ = (
        "anchor_id",
        "card_id",
        "card_msg_id",
        "chat_id",
        "created_at",
        "element_count",
        "flush",
        "footer",
        "guard",
        "image_resolver",
        "message_id",
        "process_panel_created",
        "process_panel_pending",
        "process_panel_ticker",
        "process_panel_title",
        "process_panel_title_pending",
        "segment_state",
        "sequence",
        "session_key",
        "split_disabled",
        "split_index",
        "state",
        "thread_id",
        "tool_use",
    )

    def __init__(
        self,
        message_id: str,
        chat_id: str,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.message_id = message_id
        self.anchor_id: str | None = None
        # 话题（omt_）ID；有值时所有卡片必须锚定在该话题内，不能退回主聊天
        self.thread_id: str | None = None
        self.chat_id = chat_id
        self.session_key: str | None = None
        self.state = SessionState.IDLE
        self.card_msg_id: str | None = None
        self.card_id: str | None = None
        self.tool_use = ToolUseTracker()
        self.flush = FlushController(throttle_ms=CARDKIT_MS, loop=loop)
        self.footer: dict[str, Any] = {}
        self.sequence = 1
        self.created_at = time.time()

        self.guard = UnavailableGuard(
            reply_to_message_id=message_id,
            get_card_message_id=lambda: self.card_msg_id,
            on_terminate=self.mark_failed,
        )

        self.image_resolver: ImageResolver | None = None
        self.segment_state = SegmentState()
        self.element_count: int = 0
        self.split_disabled = False
        self.split_index: int = 0
        # 当前卡上的外层过程面板状态
        self.process_panel_created = False
        self.process_panel_pending = False  # 本次 batch 里正在创建
        self.process_panel_title = ""  # 已成功发送的标题
        self.process_panel_title_pending: str | None = None
        self.process_panel_ticker: asyncio.Task[None] | None = None

    def stop_process_ticker(self) -> None:
        if self.process_panel_ticker is not None:
            self.process_panel_ticker.cancel()
            self.process_panel_ticker = None

    def reset_process_panel(self) -> None:
        self.process_panel_created = False
        self.process_panel_pending = False
        self.process_panel_title = ""
        self.process_panel_title_pending = None

    @property
    def has_card(self) -> bool:
        return bool(self.card_id or self.card_msg_id)

    def set_card(self, *, card_id: str, card_msg_id: str) -> None:
        self.card_id = card_id
        self.card_msg_id = card_msg_id

    def mark_failed(self) -> None:
        self.state = SessionState.FAILED

    def active_segments(self) -> list[Segment]:
        return self.segment_state.segments[self.split_index :]
