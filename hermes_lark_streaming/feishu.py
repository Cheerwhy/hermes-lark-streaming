"""飞书 Open API 客户端 — 基于 lark-oapi SDK."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

import lark_oapi as lark
from lark_oapi.api.cardkit.v1 import (
    BatchUpdateCardRequest,
    BatchUpdateCardRequestBody,
    Card,
    ContentCardElementRequest,
    ContentCardElementRequestBody,
    CreateCardRequest,
    CreateCardRequestBody,
    SettingsCardRequest,
    SettingsCardRequestBody,
    UpdateCardRequest,
    UpdateCardRequestBody,
)
from lark_oapi.api.im.v1 import (
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    ListMessageRequest,
    PatchMessageRequest,
    PatchMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

from . import __version__
from .config import DEFAULT_DOMAIN

_logger = logging.getLogger("hermes_lark_streaming")

_OPEN_APIS_SUFFIX = "/open-apis"

CARDKIT_GATEWAY_TIMEOUT = 2200
CARDKIT_INTERNAL_ERROR = 1663
CARDKIT_SERVER_INTERNAL_ERROR = 300000
CARDKIT_TRANSIENT_ERROR_CODES = frozenset(
    {
        CARDKIT_GATEWAY_TIMEOUT,
        CARDKIT_INTERNAL_ERROR,
        CARDKIT_SERVER_INTERNAL_ERROR,
    }
)
_TRANSIENT_RETRY_DELAYS_SEC = (0.15, 0.5, 1.0)


def is_topic_id(value: str | None) -> bool:
    """``omt_`` 是话题 ID，不是消息 ID，不能用作 reply 的 message_id。"""
    return bool(value) and str(value).startswith("omt_")


def _sanitize_message(msg: str) -> str:
    """从错误消息中移除 token 和 secret."""
    msg = re.sub(r'(tenant_access_token["\s:=]+)([A-Za-z0-9_-]{10,})', r"\1***", msg)
    msg = re.sub(r'(app_secret["\s:=]+)([A-Za-z0-9]{10,})', r"\1***", msg)
    msg = re.sub(r"(Bearer\s+)([A-Za-z0-9_-]{10,})", r"\1***", msg)
    return msg


class FeishuAPIError(RuntimeError):
    """飞书 API 错误，携带 API 错误码."""

    def __init__(self, message: str, code: int = 0) -> None:
        super().__init__(message)
        self.code = code

    def extract_sub_code(self) -> int | None:
        """从 msg 字符串中提取子错误码.

        格式: "Failed to create card content, ext=ErrCode: 11310; ..."
        """
        m = re.search(r"ErrCode:\s*(\d+)", str(self))
        if m:
            return int(m.group(1))
        return None


CARDKIT_RATE_LIMITED = 230020  # 频控
CARDKIT_CONTENT_FAILED = 230099  # 卡片内容创建失败（通用码，需检查子错误）
CARDKIT_ELEMENT_LIMIT = 11310  # 子码: 卡片元素数量超限
CARDKIT_SEQUENCE_CONFLICT = 300317  # 操作序号未递增
CARDKIT_STREAMING_CLOSED = 300309  # 卡片流式模式已关闭
MSG_NOT_FOUND = 1000023  # 消息不存在/已删除


@dataclass(frozen=True)
class FeishuClientConfig:
    app_id: str
    app_secret: str
    base_url: str = DEFAULT_DOMAIN

    def __post_init__(self) -> None:
        if not isinstance(self.app_id, str) or not self.app_id.strip():
            raise ValueError("app_id is required")
        if not isinstance(self.app_secret, str) or not self.app_secret.strip():
            raise ValueError("app_secret is required")


class FeishuClient:
    """飞书 REST API 封装 — 基于 lark-oapi SDK.

    SDK 自动管理 tenant_access_token 的获取和刷新.
    """

    def __init__(self, config: FeishuClientConfig) -> None:
        self.config = config
        domain = config.base_url.strip().rstrip("/").removesuffix(_OPEN_APIS_SUFFIX) or DEFAULT_DOMAIN
        builder = (
            lark.Client.builder()
            .app_id(config.app_id)
            .app_secret(config.app_secret)
            .domain(domain)
        )
        self._client = builder.build()

    @staticmethod
    def _check(response: Any, operation: str) -> None:
        """检查 SDK 响应，失败时抛出 FeishuAPIError."""
        if not response.success():
            code = response.code or 0
            msg = response.msg or ""
            raise FeishuAPIError(
                _sanitize_message(f"{operation}: code={code}, msg={msg}"),
                code,
            )

    @staticmethod
    def _dumps(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False)

    async def _checked_call(self, operation: str, call: Any) -> Any:
        """Run a Feishu SDK call and retry transient CardKit/Lark server errors."""
        attempts = len(_TRANSIENT_RETRY_DELAYS_SEC) + 1
        last_error: FeishuAPIError | None = None
        for attempt in range(attempts):
            resp = await call()
            try:
                self._check(resp, operation)
                return resp
            except FeishuAPIError as exc:
                last_error = exc
                if exc.code not in CARDKIT_TRANSIENT_ERROR_CODES or attempt >= attempts - 1:
                    raise
                delay = _TRANSIENT_RETRY_DELAYS_SEC[attempt]
                _logger.warning(
                    "%s transient Feishu API error code=%s, retrying attempt=%d/%d delay=%.2fs",
                    operation,
                    exc.code,
                    attempt + 2,
                    attempts,
                    delay,
                )
                await asyncio.sleep(delay)
        assert last_error is not None
        raise last_error

    async def update_card_message(self, message_id: str, card: dict[str, Any]) -> None:
        """通过卡片专用 PATCH 接口更新消息，不能使用文本消息的 PUT 接口."""
        request = (
            PatchMessageRequest.builder().message_id(message_id)
            .request_body(PatchMessageRequestBody.builder().content(self._dumps(card)).build()).build()
        )
        await self._checked_call("update_card_message", lambda: self._client.im.v1.message.apatch(request))

    async def last_message_in_thread(self, thread_id: str) -> str | None:
        """取话题内最后一条真实消息 ID（``om_``），用于把卡片回复锚定在话题里.

        飞书 create 接口的 ``receive_id_type`` 不接受 ``thread_id``，回复接口也不接受
        ``omt_`` 话题 ID，只能先拿到话题内某条消息的真实 ID 再 ``reply_in_thread``。
        """
        if not thread_id or self._client is None:
            return None
        try:
            request = (
                ListMessageRequest.builder()
                .container_id_type("thread")
                .container_id(thread_id)
                .page_size(1)
                .build()
            )
            resp = await self._checked_call(
                "last_message_in_thread",
                lambda: self._client.im.v1.message.alist(request),
            )
        except Exception:  # noqa: BLE001 - 调用方会将无锚点视为投递失败
            _logger.debug("last_message_in_thread failed for %s", thread_id, exc_info=True)
            return None
        items = getattr(getattr(resp, "data", None), "items", None) or []
        if items and getattr(items[0], "message_id", None):
            return str(items[0].message_id)
        return None

    async def send_card_to_chat(
        self,
        chat_id: str,
        card: dict[str, Any],
        *,
        reply_to_message_id: str | None = None,
        thread_id: str | None = None,
    ) -> str:
        """向指定聊天发送卡片，可通过消息 ID 定位回复，返回 message_id.

        话题（topic）场景：``thread_id`` 或 ``reply_to_message_id`` 为 ``omt_`` 话题 ID 时，
        绝不能当 ``open_message_id`` 用，也不能当 ``receive_id``（飞书 create 接口不接受 ``thread_id``）。
        做法：没有真实 ``om_`` 锚点时先取该话题内最后一条消息 ID，再用 ``reply_in_thread`` 回复。
        话题无法定位时直接抛错，绝不退回主聊天发送。
        """
        request_uuid = uuid.uuid4().hex
        topic_id = thread_id or (reply_to_message_id if is_topic_id(reply_to_message_id) else None)
        if topic_id:
            if not reply_to_message_id or is_topic_id(reply_to_message_id):
                reply_to_message_id = await self.last_message_in_thread(topic_id)
                if not reply_to_message_id:
                    raise FeishuAPIError(f"send_card_to_chat: cannot locate message in topic {topic_id}")
        if reply_to_message_id:
            request = (
                ReplyMessageRequest.builder()
                .message_id(reply_to_message_id)
                .request_body(
                    ReplyMessageRequestBody.builder()
                    .msg_type("interactive")
                    .content(self._dumps(card))
                    .reply_in_thread(bool(topic_id))
                    .uuid(request_uuid)
                    .build()
                )
                .build()
            )
            resp = await self._checked_call(
                "send_card_to_chat",
                lambda: self._client.im.v1.message.areply(request),
            )
        else:
            request = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type("interactive")
                    .content(self._dumps(card))
                    .uuid(request_uuid)
                    .build()
                )
                .build()
            )
            resp = await self._checked_call(
                "send_card_to_chat",
                lambda: self._client.im.v1.message.acreate(request),
            )
        if resp.data and resp.data.message_id:
            return str(resp.data.message_id)
        raise FeishuAPIError("send_card_to_chat: response missing message_id")

    async def reply_card_by_id(self, message_id: str, card_id: str, *, reply_in_thread: bool = False) -> str:
        """通过 card_id 回复 CardKit 卡片消息，返回 message_id.

        ``reply_in_thread`` 为真时卡片落在 ``message_id`` 所在的话题内。
        """
        request_uuid = uuid.uuid4().hex
        request = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("interactive")
                .content(self._dumps({"type": "card", "data": {"card_id": card_id}}))
                .reply_in_thread(reply_in_thread)
                .uuid(request_uuid)
                .build()
            )
            .build()
        )
        resp = await self._checked_call(
            "reply_card_by_id",
            lambda: self._client.im.v1.message.areply(request),
        )
        if resp.data and resp.data.message_id:
            return str(resp.data.message_id)
        raise FeishuAPIError("reply_card_by_id: response missing message_id")

    async def cardkit_create(self, card: dict[str, Any]) -> str:
        """创建 CardKit 实体，返回 card_id."""
        request = (
            CreateCardRequest.builder()
            .request_body(CreateCardRequestBody.builder().type("card_json").data(self._dumps(card)).build())
            .build()
        )
        resp = await self._checked_call(
            "cardkit_create",
            lambda: self._client.cardkit.v1.card.acreate(request),
        )
        if resp.data and resp.data.card_id:
            return str(resp.data.card_id)
        raise FeishuAPIError("cardkit_create: response missing card_id")

    async def cardkit_stream_element(
        self,
        card_id: str,
        element_id: str,
        content: str,
        *,
        sequence: int = 0,
        request_id: str | None = None,
    ) -> None:
        """流式更新卡片内指定 element 的内容（打字机效果）."""
        body_builder = ContentCardElementRequestBody.builder().content(content)
        body_builder = body_builder.sequence(sequence).uuid(request_id or uuid.uuid4().hex)
        request = (
            ContentCardElementRequest.builder()
            .card_id(card_id)
            .element_id(element_id)
            .request_body(body_builder.build())
            .build()
        )
        await self._checked_call(
            "cardkit_stream_element",
            lambda: asyncio.to_thread(self._client.cardkit.v1.card_element.content, request),
        )

    async def cardkit_update(
        self,
        card_id: str,
        card: dict[str, Any],
        sequence: int = 0,
        *,
        request_id: str | None = None,
    ) -> None:
        """全量更新 CardKit 卡片."""
        body_builder = UpdateCardRequestBody.builder().card(
            Card.builder().type("card_json").data(self._dumps(card)).build()
        )
        body_builder = body_builder.sequence(sequence).uuid(request_id or uuid.uuid4().hex)
        request = UpdateCardRequest.builder().card_id(card_id).request_body(body_builder.build()).build()
        await self._checked_call(
            "cardkit_update",
            lambda: self._client.cardkit.v1.card.aupdate(request),
        )

    async def cardkit_batch_update(
        self,
        card_id: str,
        actions: list[dict[str, Any]],
        *,
        sequence: int = 0,
        request_id: str | None = None,
    ) -> None:
        """局部更新 CardKit 卡片（增删改组件）."""
        body_builder = (
            BatchUpdateCardRequestBody.builder().sequence(sequence)
            .uuid(request_id or uuid.uuid4().hex).actions(self._dumps(actions))
        )
        request = BatchUpdateCardRequest.builder().card_id(card_id).request_body(body_builder.build()).build()
        await self._checked_call(
            "cardkit_batch_update",
            lambda: self._client.cardkit.v1.card.abatch_update(request),
        )

    async def cardkit_close_streaming(
        self, card_id: str, sequence: int = 0, *, request_id: str | None = None,
    ) -> None:
        """关闭 CardKit 卡片的流式模式."""
        body_builder = SettingsCardRequestBody.builder().settings(self._dumps({"streaming_mode": False}))
        body_builder = body_builder.sequence(sequence).uuid(request_id or uuid.uuid4().hex)
        request = SettingsCardRequest.builder().card_id(card_id).request_body(body_builder.build()).build()
        await self._checked_call(
            "cardkit_close_streaming",
            lambda: self._client.cardkit.v1.card.asettings(request),
        )

    async def upload_image(self, image_url: str) -> str | None:
        """下载远程图片并上传到飞书，返回 img_key."""
        try:
            loop = asyncio.get_running_loop()
            data = await loop.run_in_executor(
                None,
                self._download_image,
                image_url,
            )
        except Exception:
            _logger.debug("image upload failed for %s", image_url, exc_info=True)
            return None

        if data is None:
            return None

        file = io.BytesIO(data)
        request = (
            CreateImageRequest.builder()
            .request_body(CreateImageRequestBody.builder().image_type("message").image(file).build())
            .build()
        )
        resp = await self._client.im.v1.image.acreate(request)
        if resp.success() and resp.data and resp.data.image_key:
            return str(resp.data.image_key)
        return None

    @staticmethod
    def _download_image(url: str, timeout: int = 15) -> bytes | None:
        """同步下载图片（在线程池中运行）."""
        try:
            req = Request(url, headers={"User-Agent": f"hermes-lark-streaming/{__version__}"})
            with urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                return bytes(resp.read())
        except (URLError, OSError):
            _logger.debug("image download failed: %s", url)
            return None
