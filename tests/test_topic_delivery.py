"""话题（topic）路由：流式占位、拆卡、重试和普通发送都必须留在话题内.

网络层用假 SDK 替代：真实的 FeishuClient / StreamCardController / FeishuStreamingAdapter 都参与调用，
请求对象由 lark_oapi 的 builder 生成，断言直接读取其中的字段。
测试使用同步函数 + asyncio.run，不依赖 pytest-asyncio。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from gateway.config import PlatformConfig
from gateway.session_context import clear_session_vars, set_session_vars

from hermes_lark_streaming.adapter import ACTIVE, FeishuStreamingAdapter
from hermes_lark_streaming.feishu import (
    CARDKIT_CONTENT_FAILED,
    FeishuAPIError,
    FeishuClient,
    FeishuClientConfig,
)


class _Resp:
    def __init__(self, *, ok: bool = True, code: int = 0, msg: str = "", data: Any = None) -> None:
        self._ok = ok
        self.code = code
        self.msg = msg
        self.data = data

    def success(self) -> bool:
        return self._ok


class FakeLark:
    """模拟飞书 SDK 的异步接口，记录收到的请求对象。"""

    def __init__(
        self,
        *,
        topic_last: str | None = "om_last",
        list_ok: bool = True,
        reply_code: int | None = None,
    ) -> None:
        self.topic_last = topic_last
        self.list_ok = list_ok
        self.reply_code = reply_code
        self.list_requests: list[Any] = []
        self.reply_requests: list[Any] = []
        self.create_requests: list[Any] = []
        self.card_creates = 0
        self.im = SimpleNamespace(
            v1=SimpleNamespace(
                message=SimpleNamespace(
                    alist=self._alist,
                    areply=self._areply,
                    acreate=self._acreate,
                    apatch=self._ok,
                ),
            ),
        )
        self.cardkit = SimpleNamespace(
            v1=SimpleNamespace(
                card=SimpleNamespace(
                    acreate=self._card_acreate,
                    aupdate=self._ok,
                    abatch_update=self._ok,
                    asettings=self._ok,
                ),
                card_element=SimpleNamespace(content=self._element_content),
            ),
        )

    async def _ok(self, *_args: Any, **_kwargs: Any) -> _Resp:
        return _Resp()

    async def _alist(self, request: Any) -> _Resp:
        self.list_requests.append(request)
        if not self.list_ok:
            return _Resp(ok=False, code=99, msg="list failed")
        items = [SimpleNamespace(message_id=self.topic_last)] if self.topic_last else []
        return _Resp(data=SimpleNamespace(items=items))

    async def _areply(self, request: Any) -> _Resp:
        self.reply_requests.append(request)
        if self.reply_code:
            return _Resp(
                ok=False,
                code=self.reply_code,
                msg="Failed to create card content, ext=ErrCode: 11310; fake",
            )
        return _Resp(data=SimpleNamespace(message_id=f"om_reply_{len(self.reply_requests)}"))

    async def _acreate(self, request: Any) -> _Resp:
        self.create_requests.append(request)
        return _Resp(data=SimpleNamespace(message_id="om_chat"))

    async def _card_acreate(self, request: Any) -> _Resp:
        self.card_creates += 1
        return _Resp(data=SimpleNamespace(card_id=f"card_{self.card_creates}"))

    def _element_content(self, request: Any) -> _Resp:
        return _Resp()


def _client(fake: FakeLark) -> FeishuClient:
    client = FeishuClient(FeishuClientConfig("app", "secret"))
    client._client = fake  # type: ignore[assignment]
    return client


def _adapter(fake: FakeLark) -> FeishuStreamingAdapter:
    adapter = FeishuStreamingAdapter(
        PlatformConfig(enabled=True, extra={"app_id": "app", "app_secret": "secret"}),
    )
    adapter.cards._client = _client(fake)
    return adapter


def _cleanup(adapter: FeishuStreamingAdapter) -> None:
    ACTIVE.discard(adapter)


def _run(make: Any) -> Any:
    return asyncio.run(make())


def _reply_thread_flags(fake: FakeLark) -> list[Any]:
    return [r.request_body.reply_in_thread for r in fake.reply_requests]


def test_frame_thread_from_session_env_replies_inside_topic():
    fake = FakeLark(topic_last="om_last")
    adapter = _adapter(fake)
    tokens = set_session_vars(thread_id="omt_topic")
    try:
        ok = _run(lambda: adapter.send_stream_frame(
            "hello", finalize=True, chat_id="oc_chat", reply_to=None, turn_id="turn-1",
        ))
    finally:
        clear_session_vars(tokens)
        _cleanup(adapter)
    assert ok is True
    assert [r.container_id for r in fake.list_requests] == ["omt_topic"]
    assert [r.message_id for r in fake.reply_requests] == ["om_last"]
    assert _reply_thread_flags(fake) == [True]
    assert fake.create_requests == []


def test_frame_thread_from_metadata_replies_inside_topic():
    fake = FakeLark(topic_last="om_last")
    adapter = _adapter(fake)
    try:
        ok = _run(lambda: adapter.send_stream_frame(
            "hello", finalize=True, chat_id="oc_chat", reply_to=None, turn_id="turn-2",
            metadata={"thread_id": "omt_topic"},
        ))
    finally:
        _cleanup(adapter)
    assert ok is True
    assert [r.container_id for r in fake.list_requests] == ["omt_topic"]
    assert [r.message_id for r in fake.reply_requests] == ["om_last"]
    assert _reply_thread_flags(fake) == [True]
    assert fake.create_requests == []


def test_topic_id_is_never_sent_as_message_anchor():
    fake = FakeLark(topic_last="om_last")
    adapter = _adapter(fake)
    tokens = set_session_vars(thread_id="omt_topic")
    try:
        ok = _run(lambda: adapter.send_stream_frame(
            "hello", finalize=True, chat_id="oc_chat", reply_to="omt_topic", turn_id="turn-3",
        ))
    finally:
        clear_session_vars(tokens)
        _cleanup(adapter)
    assert ok is True
    message_ids = [r.message_id for r in fake.reply_requests]
    assert message_ids == ["om_last"]
    assert not any(str(m).startswith("omt_") for m in message_ids)


def test_topic_without_message_fails_and_never_posts_to_chat():
    fake = FakeLark(list_ok=False)
    adapter = _adapter(fake)
    tokens = set_session_vars(thread_id="omt_topic")
    try:
        ok = _run(lambda: adapter.send_stream_frame(
            "hello", finalize=True, chat_id="oc_chat", reply_to=None, turn_id="turn-4",
        ))
    finally:
        clear_session_vars(tokens)
        _cleanup(adapter)
    assert ok is False
    assert fake.create_requests == []
    assert fake.reply_requests == []


def test_content_failed_twice_in_topic_does_not_fall_back_to_chat():
    fake = FakeLark(topic_last="om_last", reply_code=CARDKIT_CONTENT_FAILED)
    adapter = _adapter(fake)
    tokens = set_session_vars(thread_id="omt_topic")
    try:
        ok = _run(lambda: adapter.send_stream_frame(
            "hello", finalize=True, chat_id="oc_chat", reply_to=None, turn_id="turn-5",
        ))
    finally:
        clear_session_vars(tokens)
        _cleanup(adapter)
    assert ok is False
    assert fake.card_creates == 2
    assert fake.create_requests == []
    assert all(r.message_id == "om_last" for r in fake.reply_requests)
    assert _reply_thread_flags(fake) == [True, True]


def test_split_card_creation_keeps_topic_reply():
    fake = FakeLark(topic_last="om_last")
    adapter = _adapter(fake)
    tokens = set_session_vars(thread_id="omt_topic")

    async def scenario() -> tuple[tuple[str, str] | None, int]:
        await adapter.send_stream_frame(
            "first", chat_id="oc_chat", reply_to=None, turn_id="turn-split",
        )
        turn = next(iter(adapter.cards.turns.values()))
        before = len(fake.reply_requests)
        created = await adapter.cards._create_streaming_card(turn.session)
        return created, before

    try:
        created, before = _run(scenario)
    finally:
        clear_session_vars(tokens)
        _cleanup(adapter)
    assert created is not None
    assert created[0] == "card_2"
    assert len(fake.reply_requests) == before + 1
    assert [r.message_id for r in fake.reply_requests] == ["om_last", "om_last"]
    assert _reply_thread_flags(fake) == [True, True]
    assert fake.create_requests == []


def test_send_card_to_chat_topic_lookup_failure_raises_not_chat():
    fake = FakeLark(list_ok=False)
    client = _client(fake)

    async def scenario() -> None:
        await client.send_card_to_chat("oc_chat", {"type": "card"}, thread_id="omt_topic")

    try:
        _run(scenario)
    except FeishuAPIError:
        pass
    else:
        raise AssertionError("topic send without an anchor must raise")
    assert fake.create_requests == []
    assert fake.reply_requests == []


def test_send_card_to_chat_treats_omt_reply_to_as_topic():
    fake = FakeLark(topic_last="om_last")
    client = _client(fake)

    async def scenario() -> str:
        return await client.send_card_to_chat("oc_chat", {"type": "card"}, reply_to_message_id="omt_topic")

    message_id = _run(scenario)
    assert message_id == "om_reply_1"
    assert [r.container_id for r in fake.list_requests] == ["omt_topic"]
    assert [r.message_id for r in fake.reply_requests] == ["om_last"]
    assert _reply_thread_flags(fake) == [True]
    assert fake.create_requests == []


def test_static_send_in_topic_replies_inside_topic():
    fake = FakeLark(topic_last="om_last")
    adapter = _adapter(fake)

    async def scenario() -> Any:
        return await adapter.send("oc_chat", "static text", metadata={"thread_id": "omt_topic"})

    try:
        result = _run(scenario)
    finally:
        _cleanup(adapter)
    assert result.success is True
    assert [r.message_id for r in fake.reply_requests] == ["om_last"]
    assert _reply_thread_flags(fake) == [True]
    assert fake.create_requests == []


def test_anchored_reply_without_topic_is_unchanged():
    fake = FakeLark(topic_last="om_last")
    adapter = _adapter(fake)
    try:
        ok = _run(lambda: adapter.send_stream_frame(
            "hello", finalize=True, chat_id="oc_chat", reply_to="om_in", turn_id="turn-6",
        ))
    finally:
        _cleanup(adapter)
    assert ok is True
    assert fake.list_requests == []
    assert [r.message_id for r in fake.reply_requests] == ["om_in"]
    assert not any(_reply_thread_flags(fake))
    assert fake.create_requests == []


def _tmp_home() -> Any:
    import tempfile
    from pathlib import Path

    return Path(tempfile.mkdtemp(prefix="topic-delivery-"))


def test_static_fallback_never_passes_topic_id_as_message_anchor():
    fake = FakeLark(list_ok=False)
    adapter = _adapter(fake)
    sent: list[dict[str, Any]] = []

    async def builtin_send(self: Any, chat_id: str, content: str, reply_to: Any = None, metadata: Any = None) -> Any:
        sent.append({"reply_to": reply_to, "metadata": metadata})
        return SimpleNamespace(success=True, message_id="om_builtin")

    async def scenario() -> Any:
        return await adapter.send("oc_chat", "static text", reply_to="omt_topic", metadata={"thread_id": "omt_topic"})

    original = FeishuStreamingAdapter.__mro__[1].send
    FeishuStreamingAdapter.__mro__[1].send = builtin_send  # type: ignore[assignment]
    try:
        _run(scenario)
    finally:
        FeishuStreamingAdapter.__mro__[1].send = original  # type: ignore[assignment]
        _cleanup(adapter)
    assert sent == []  # An unverified built-in fallback could post outside the topic.
