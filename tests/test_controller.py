"""回合状态、并发和终态的场景测试."""

from __future__ import annotations

import asyncio
from unittest.mock import create_autospec

import pytest

from hermes_lark_streaming.config import Config
from hermes_lark_streaming.controller import StreamCardController
from hermes_lark_streaming.feishu import FeishuAPIError, FeishuClient
from hermes_lark_streaming.streaming.segments import SegmentType
from hermes_lark_streaming.streaming.tooluse import ToolStatus


@pytest.fixture
def controller(tmp_path):
    cfg = Config(tmp_path)
    client = create_autospec(FeishuClient, instance=True)
    client.cardkit_create.return_value = "card"
    client.reply_card_by_id.return_value = "message"
    client.send_card_to_chat.return_value = "message"
    return StreamCardController(cfg, client)


@pytest.mark.asyncio
async def test_cumulative_frames_and_final_are_not_duplicated(controller):
    for text in ["", "你好", "你好世界"]:
        assert await controller.frame("turn", "chat", text, reply_to="in", source_id="in")
    assert await controller.frame("turn", "chat", "你好世界", reply_to="in", source_id="in", finalize=True)
    card = controller._client.cardkit_update.call_args.args[1]
    assert "你好世界" in str(card)
    assert not controller.turns
    calls = controller._client.cardkit_update.call_count
    assert await controller.frame("turn", "chat", "你好世界", reply_to="in", source_id="in", finalize=True)
    assert controller._client.cardkit_update.call_count == calls


@pytest.mark.asyncio
async def test_authoritative_final_replaces_preamble(controller):
    await controller.frame("t", "chat", "我查一下", reply_to="in", source_id="in")
    await controller.frame("t", "chat", "最终答案", reply_to="in", source_id="in", finalize=True)
    card = str(controller._client.cardkit_update.call_args.args[1])
    assert "最终答案" in card and "我查一下" not in card


@pytest.mark.asyncio
async def test_same_chat_turns_are_isolated_and_stop_is_precise(controller):
    await controller.frame("a", "chat", "A", reply_to="quote", source_id="user-a", session_key="session-a")
    await controller.frame("b", "chat", "B", reply_to="quote", source_id="user-b", session_key="session-b")
    await controller.close_source("user-a")
    assert "a" not in controller.turns and "b" in controller.turns
    assert controller.turns["b"].text == "B"
    await controller.close()


@pytest.mark.asyncio
async def test_failed_create_does_not_ack_delivery(controller):
    controller._client.cardkit_create.side_effect = FeishuAPIError("no permission")
    assert not await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    assert not controller.turns


@pytest.mark.asyncio
async def test_anchorless_frame_sends_to_chat(controller):
    assert await controller.frame("t", "chat", "answer", reply_to=None, source_id="synthetic", finalize=True)
    controller._client.reply_card_by_id.assert_not_called()
    controller._client.send_card_to_chat.assert_awaited_once()


@pytest.mark.asyncio
async def test_parallel_same_name_tools_use_call_identity(controller):
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    for call_id in ("one", "two"):
        await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": call_id})
    await controller.observe(
        "in",
        "tool_end",
        {
            "tool_name": "terminal",
            "tool_call_id": "one",
            "duration_ms": 42,
            "status": "error",
        },
    )
    turn = controller.turns["t"]
    assert turn.tools["one"].status == ToolStatus.ERROR
    assert turn.tools["two"].status == ToolStatus.RUNNING
    await controller.close()


@pytest.mark.asyncio
async def test_late_tool_result_updates_original_panel_without_duplicating(controller):
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    payload = {"tool_name": "terminal", "tool_call_id": "one"}
    await controller.observe("in", "tool_start", payload)
    await controller.frame("t", "chat", "answer", reply_to="in", source_id="in")
    session = controller.turns["t"].session
    await session.flush.flush_now(lambda: controller._do_flush(session))
    assert not session.segment_state.has_dirty
    await controller.observe("in", "tool_end", payload)
    await controller.observe("in", "tool_start", payload)  # 重放已结束工具的开始事件
    assert len(session.tool_use.build_display_steps()) == 1
    assert controller.turns["t"].tools["one"].status == ToolStatus.SUCCESS
    tool_segments = [s for s in session.segment_state.segments if s.type == SegmentType.TOOL]
    assert len(tool_segments) == 1 and tool_segments[0].dirty
    await controller.frame("t", "chat", "answer", reply_to="in", source_id="in", finalize=True)
    elements = controller._client.cardkit_update.call_args.args[1]["body"]["elements"]
    assert len([e for e in elements if e["tag"] == "collapsible_panel"]) == 1


@pytest.mark.asyncio
async def test_usage_dedup_and_child_turn_does_not_pollute(controller):
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "start", {"turn_id": "root"})
    payload = {"turn_id": "root", "api_request_id": "r", "usage": {"input_tokens": 10, "output_tokens": 2}}
    await controller.observe("in", "usage", payload)
    await controller.observe("in", "usage", payload)
    await controller.observe("in", "usage", {**payload, "turn_id": "child", "api_request_id": "other"})
    assert controller.turns["t"].session.footer["input_tokens"] == 10
    await controller.close()


@pytest.mark.asyncio
async def test_stop_and_late_frame_do_not_reopen_card(controller):
    await controller.frame("t", "chat", "partial", reply_to="in", source_id="in")
    await controller.observe("in", "end", {"interrupted": True, "completed": False})
    assert await controller.frame("t", "chat", "late", reply_to="in", source_id="in")
    assert await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    assert controller._client.cardkit_create.call_count == 1
    assert not controller.turns


@pytest.mark.asyncio
async def test_explicit_seed_reopens_after_approval_boundary(controller):
    await controller.frame("t", "chat", "等待确认", reply_to="in", source_id="in", finalize=True)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.frame("t", "chat", "继续回答", reply_to="in", source_id="in", finalize=True)
    assert controller._client.cardkit_create.call_count == 2


@pytest.mark.asyncio
async def test_reasoning_visibility_and_order(controller, tmp_path):
    (tmp_path / "config.yaml").write_text("display:\n  show_reasoning: true\n")
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "reasoning", {"delta": "思考"})
    await controller.frame("t", "chat", "正文", reply_to="in", source_id="in")
    segments = controller.turns["t"].session.segment_state.segments
    assert [s.type for s in segments] == [SegmentType.REASONING, SegmentType.ANSWER]
    await controller.close()


@pytest.mark.asyncio
async def test_concurrent_finalizers_only_send_one_final(controller):
    await controller.frame("t", "chat", "a", reply_to="in", source_id="in")
    await asyncio.gather(
        *[controller.frame("t", "chat", "answer", reply_to="in", source_id="in", finalize=True) for _ in range(3)]
    )
    assert controller._client.cardkit_update.call_count == 1


@pytest.mark.asyncio
async def test_tool_budget_does_not_reassign_the_last_step(controller):
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    controller.turns["t"].session.tool_use._max_steps = 1
    for call_id in ("one", "two"):
        await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": call_id})
    await controller.observe("in", "tool_end", {"tool_name": "terminal", "tool_call_id": "two", "status": "error"})
    assert controller.turns["t"].tools["one"].status == ToolStatus.RUNNING
    assert "two" not in controller.turns["t"].tools
    await controller.close()


@pytest.mark.asyncio
async def test_hidden_interim_reasoning_does_not_enter_answer(controller):
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    assert await controller.interim("in", "<thinking>private</thinking>visible")
    await controller.frame("t", "chat", "final", reply_to="in", source_id="in", finalize=True)
    body = str(controller._client.cardkit_update.call_args.args[1])
    assert "private" not in body and "visible" in body and "final" in body


@pytest.mark.asyncio
async def test_failed_interim_flush_does_not_ack_delivery(controller):
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    controller._client.cardkit_batch_update.side_effect = FeishuAPIError("unavailable", code=1664)
    assert await controller.interim("in", "checking") is None
    controller._client.cardkit_batch_update.side_effect = None
    await controller.close()


@pytest.mark.asyncio
async def test_deleted_card_stops_future_flushes(controller):
    await controller.frame("t", "chat", "partial", reply_to="in", source_id="in")
    session = controller.turns["t"].session
    controller._client.cardkit_batch_update.side_effect = FeishuAPIError("deleted", code=231003)
    await session.flush.flush_now(lambda: controller._do_flush(session))
    assert session.state.is_terminal
    calls = controller._client.cardkit_batch_update.call_count
    assert await controller.frame("t", "chat", "late", reply_to="in", source_id="in")
    assert controller._client.cardkit_batch_update.call_count == calls
    assert not controller.turns


@pytest.mark.asyncio
async def test_commentary_already_streamed_is_not_appended_again(controller):
    text = "我会先检查相关文件"
    await controller.frame("t", "chat", text, reply_to="in", source_id="in")
    assert await controller.interim("in", text)
    await controller.frame("t", "chat", text, reply_to="in", source_id="in", finalize=True)
    card = controller._client.cardkit_update.call_args.args[1]
    answers = [e["content"] for e in card["body"]["elements"] if e.get("tag") == "markdown"]
    assert answers.count(text) == 1


@pytest.mark.asyncio
async def test_successful_tool_result_is_hidden_but_error_is_short(tmp_path):
    # 本地补丁：tool_result_chars=0 时保持上游行为（成功结果不入卡）
    cfg = Config(tmp_path, extra={"card": {"tool_result_chars": 0}})
    client = create_autospec(FeishuClient, instance=True)
    client.cardkit_create.return_value = "card"
    client.reply_card_by_id.return_value = "message"
    controller = StreamCardController(cfg, client)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "ok"})
    await controller.observe(
        "in", "tool_end", {"tool_name": "terminal", "tool_call_id": "ok", "result": "long result" * 1000},
    )
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "fail"})
    await controller.observe(
        "in", "tool_end",
        {"tool_name": "terminal", "tool_call_id": "fail", "is_error": True, "error_message": "error line\n" * 100},
    )
    steps = controller.turns["t"].session.tool_use.build_display_steps()
    assert steps[0]["status"] == "success" and steps[0]["result_block"] is None
    assert steps[0]["output"] == ""
    assert steps[1]["status"] == "error"
    assert len(steps[1]["error"]) <= 201 and "\n" not in steps[1]["error"]
    await controller.close()


@pytest.mark.asyncio
async def test_rewritten_snapshot_reuses_remote_answer_element(controller):
    await controller.frame("t", "chat", "old content", reply_to="in", source_id="in")
    session = controller.turns["t"].session
    await session.flush.flush_now(lambda: controller._do_flush(session))
    old_id = session.segment_state.segments[0].el_id
    await controller.frame("t", "chat", "corrected content", reply_to="in", source_id="in")
    await session.flush.flush_now(lambda: controller._do_flush(session))
    assert len(session.segment_state.segments) == 1
    assert session.segment_state.segments[0].el_id == old_id
    assert controller._client.cardkit_batch_update.await_count == 1
    assert controller._client.cardkit_stream_element.call_args.args[2] == "corrected content"
    await controller.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["answer", "reasoning", "image"])
async def test_updates_during_stream_request_remain_dirty(controller, kind):
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    session = controller.turns["t"].session
    state = session.segment_state
    if kind == "reasoning":
        state.on_reasoning_delta("first")
    else:
        state.on_answer_delta("first" if kind == "answer" else "![image](https://example.com/image.png)")

    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_request(*args, **kwargs):
        entered.set()
        await release.wait()

    controller._client.cardkit_stream_element.side_effect = hold_request
    if kind == "image":
        controller._client.upload_image.side_effect = hold_request
    flush = asyncio.create_task(session.flush.flush_now(lambda: controller._do_flush(session)))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if kind == "image":
            session.image_resolver._cache["https://example.com/image.png"] = "img_uploaded"
            session.image_resolver._on_image_resolved()
        elif kind == "reasoning":
            state.on_reasoning_delta(" second")
        else:
            await controller.frame("t", "chat", "first second", reply_to="in", source_id="in")
        release.set()
        await asyncio.wait_for(flush, 2)
        assert state.has_dirty
        await session.flush.flush_now(lambda: controller._do_flush(session))
        assert not state.has_dirty
        content = controller._client.cardkit_stream_element.call_args.args[2]
        assert ("img_uploaded" if kind == "image" else "first second") in content
    finally:
        release.set()
        await flush
        await controller.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("method,args", [
    ("cardkit_stream_element", ("card", "answer", "text")),
    ("cardkit_batch_update", ("card", [{"type": "add_elements"}])),
    ("cardkit_update", ("card", {"schema": "2.0"})),
    ("cardkit_close_streaming", ("card",)),
])
async def test_sequence_recovery_preserves_operation_and_next_sequence(controller, method, args):
    from hermes_lark_streaming.streaming.session import CardSession

    session = CardSession("in", "chat", asyncio.get_running_loop())
    operation = getattr(controller._client, method)
    operation.side_effect = [FeishuAPIError("sequence conflict", code=300317), None, None]
    await controller._cardkit_call(session, operation, *args)
    await controller._cardkit_call(session, operation, *args)
    calls = operation.await_args_list
    assert [c.kwargs["sequence"] for c in calls] == [2, 3, 4]
    assert session.sequence == 4
    assert all(c.args == args for c in calls)
    assert calls[0].kwargs["request_id"] == calls[1].kwargs["request_id"]
    assert calls[2].kwargs["request_id"] != calls[1].kwargs["request_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("code,attempts", [(300317, 3), (230099, 1), (231003, 1)])
async def test_sequence_recovery_is_bounded_and_only_handles_conflicts(controller, code, attempts):
    from hermes_lark_streaming.streaming.session import CardSession

    session = CardSession("in", "chat", asyncio.get_running_loop())
    operation = controller._client.cardkit_update
    operation.side_effect = FeishuAPIError("failed", code=code)
    with pytest.raises(FeishuAPIError) as error:
        await controller._cardkit_call(session, operation, "card", {})
    assert error.value.code == code
    assert operation.await_count == attempts
    assert len({c.kwargs["request_id"] for c in operation.await_args_list}) == 1


# ---- 本地补丁：工具结果截断预览入卡 ----

async def _run_tool(controller, result, call_id="c1", name="terminal"):
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "tool_start", {"tool_name": name, "tool_call_id": call_id})
    await controller.observe("in", "tool_end", {"tool_name": name, "tool_call_id": call_id, "result": result})
    return controller.turns["t"].session.tool_use.build_display_steps()


@pytest.mark.asyncio
async def test_tool_result_preview_shown_by_default(controller):
    steps = await _run_tool(controller, "file_a.py\nfile_b.py")
    assert steps[0]["status"] == "success"
    assert steps[0]["result_block"] is not None
    assert "file_a.py\nfile_b.py" in steps[0]["result_block"]["content"]
    await controller.close()


@pytest.mark.asyncio
async def test_tool_result_preview_is_truncated_with_total_length(controller):
    steps = await _run_tool(controller, "x" * 2000)
    content = steps[0]["result_block"]["content"]
    assert content.startswith("x" * 500)
    assert "x" * 501 not in content
    assert "2000" in content
    await controller.close()


@pytest.mark.asyncio
async def test_tool_result_json_is_pretty_printed(controller):
    steps = await _run_tool(controller, '{"rows": [1, 2], "ok": true}')
    content = steps[0]["result_block"]["content"]
    assert '"rows": [\n' in content
    await controller.close()


@pytest.mark.asyncio
async def test_tool_result_dict_payload_is_supported(controller):
    steps = await _run_tool(controller, {"exit_code": 0, "output": "done"})
    assert '"exit_code": 0' in steps[0]["result_block"]["content"]
    await controller.close()


@pytest.mark.asyncio
async def test_tool_result_secrets_are_redacted(controller):
    steps = await _run_tool(
        controller, '{"api_key": "sk-abcdef1234567890abcdef", "token=ghp_abcdefghijklmnopqrstuvwxyz0123456789": 1}',
    )
    content = steps[0]["result_block"]["content"]
    assert "sk-abcdef1234567890abcdef" not in content
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in content
    await controller.close()


@pytest.mark.asyncio
async def test_empty_tool_result_shows_no_block(controller):
    steps = await _run_tool(controller, "   ")
    assert steps[0]["result_block"] is None
    await controller.close()


# ---- 本地补丁：工具 Input 块 ----

async def _start_tool(controller, args, call_id="a"):
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    payload = {"tool_name": "terminal", "tool_call_id": call_id}
    if args is not None:
        payload["args"] = args
    await controller.observe("in", "tool_start", payload)
    return controller.turns["t"].session.tool_use.build_display_steps()[0]


@pytest.mark.asyncio
async def test_tool_input_block_shows_redacted_args(controller):
    step = await _start_tool(controller, {"command": "ls -la", "api_key": "sk-abcdef1234567890abcdef"})
    content = step["input_block"]["content"]
    assert '"command": "ls -la"' in content
    assert "sk-abcdef1234567890abcdef" not in content
    assert step["detail"] == "ls -la"  # 原有一行摘要保留
    await controller.close()


@pytest.mark.asyncio
async def test_tool_input_block_truncated(controller):
    step = await _start_tool(controller, {"code": "y" * 2000})
    content = step["input_block"]["content"]
    assert "y" * 400 in content and "y" * 2000 not in content
    assert "已截断" in content
    await controller.close()


@pytest.mark.asyncio
async def test_tool_input_block_absent_without_args(controller):
    step = await _start_tool(controller, None)
    assert step["input_block"] is None
    await controller.close()


@pytest.mark.asyncio
async def test_tool_input_block_absent_for_empty_args(controller):
    step = await _start_tool(controller, {})
    assert step["input_block"] is None
    await controller.close()


@pytest.mark.asyncio
async def test_tool_input_hidden_when_chars_zero(tmp_path):
    cfg = Config(tmp_path, extra={"card": {"tool_result_chars": 0}})
    client = create_autospec(FeishuClient, instance=True)
    client.cardkit_create.return_value = "card"
    client.reply_card_by_id.return_value = "message"
    controller = StreamCardController(cfg, client)
    step = await _start_tool(controller, {"command": "ls"})
    assert step["input_block"] is None
    await controller.close()


# ---- 终审修复：脱敏加强 / 大结果性能 ----
import time as _time  # noqa: E402

from hermes_lark_streaming.controller import _payload_preview  # noqa: E402


def test_preview_redacts_url_query_token():
    out = _payload_preview("GET https://api.example.com/v1/items?access_token=abcd1234efgh5678ijkl&x=1", 500)
    assert "abcd1234efgh5678ijkl" not in out
    assert "api.example.com" in out


def test_preview_redacts_ak_sk_flags():
    out = _payload_preview("ve configure --ak AKLTabcdef123456 --sk WVdGabcdef123456", 500)
    assert "AKLTabcdef123456" not in out and "WVdGabcdef123456" not in out


def test_preview_redacts_attached_mysql_password_only():
    assert "MyS3cret" not in _payload_preview("mysql -uroot -pMyS3cret db", 500)
    assert _payload_preview("mkdir -p /tmp/x", 500) == "mkdir -p /tmp/x"


def test_preview_redacts_name_value_header_pairs():
    out = _payload_preview('{"headers": [{"name": "X-Api-Key", "value": "plainvalue123456"}]}', 500)
    assert "plainvalue123456" not in out
    assert "X-Api-Key" in out


def test_preview_of_huge_payload_is_fast_and_bounded():
    big = '{"rows": [' + ",".join(f'{{"id": {i}, "v": "{"x" * 40}"}}' for i in range(100_000)) + "]}"
    start = _time.perf_counter()
    out = _payload_preview(big, 500)
    assert _time.perf_counter() - start < 0.5
    assert len(out) < 600 and "已截断" in out


@pytest.mark.asyncio
async def test_error_text_uses_card_redaction(controller):
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "e"})
    await controller.observe("in", "tool_end", {"tool_name": "terminal", "tool_call_id": "e", "is_error": True,
                                                "result": "curl https://x.io/a?token=abcd1234efgh5678ijkl failed"})
    step = controller.turns["t"].session.tool_use.build_display_steps()[0]
    assert "abcd1234efgh5678ijkl" not in step["error"]
    await controller.close()


def test_preview_keeps_combined_short_flags():
    assert _payload_preview("mkdir -pv /tmp/x && cp -pr a b", 500) == "mkdir -pv /tmp/x && cp -pr a b"



async def _three_tool_segments(tmp_path):
    cfg = Config(tmp_path, extra={"card": {"show_reasoning": True}})
    client = create_autospec(FeishuClient, instance=True)
    client.cardkit_create.return_value = "card"
    client.reply_card_by_id.return_value = "message"
    controller = StreamCardController(cfg, client)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    controller._schedule_flush = lambda session: None  # 只看 dirty 标记，不触发真实刷新
    for call_id in ("1", "2"):
        await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": call_id})
        await controller.observe("in", "reasoning", {"kind": "reasoning", "delta": "think"})
    segs = controller.turns["t"].session.segment_state.segments
    for seg in segs:
        seg.dirty = False
    return controller, segs


@pytest.mark.asyncio
async def test_new_tool_marks_all_tool_panels_dirty(tmp_path):
    controller, segs = await _three_tool_segments(tmp_path)
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "3"})
    tool_segs = [seg for seg in segs if seg.type.value == "tool"]
    assert len(tool_segs) == 3 and all(seg.dirty for seg in tool_segs)
    await controller.close()


@pytest.mark.asyncio
async def test_tool_result_marks_all_tool_panels_dirty(tmp_path):
    controller, segs = await _three_tool_segments(tmp_path)
    await controller.observe("in", "tool_end", {"tool_name": "terminal", "tool_call_id": "2", "result": "x" * 100})
    tool_segs = [seg for seg in segs if seg.type.value == "tool"]
    assert len(tool_segs) == 2 and all(seg.dirty for seg in tool_segs)
    await controller.close()


@pytest.mark.asyncio
async def test_late_reasoning_tail_does_not_fold_answer(tmp_path):
    """用户反馈复现：思考尾巴晚于正文第一帧到达，完成态正文不能被收进折叠面板."""
    cfg = Config(tmp_path, extra={"card": {"show_reasoning": True}})
    client = create_autospec(FeishuClient, instance=True)
    client.cardkit_create.return_value = "card"
    client.reply_card_by_id.return_value = "message"
    controller = StreamCardController(cfg, client)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "reasoning", {"kind": "reasoning", "delta": "想了很多", "iteration": 1})
    await controller.frame("t", "chat", "正文开头", reply_to="in", source_id="in")
    await controller.observe("in", "reasoning", {"kind": "reasoning", "delta": "尾巴", "iteration": 1})
    await controller.frame("t", "chat", "正文开头正文后续", reply_to="in", source_id="in", finalize=True)
    card = client.cardkit_update.call_args.args[1]
    top_md = [e["content"] for e in card["body"]["elements"] if e.get("tag") == "markdown"]
    assert top_md[0] == "正文开头正文后续"
    outer = card["body"]["elements"][0]
    assert outer["tag"] == "collapsible_panel" and "正文" not in str(outer)
    assert "想了很多尾巴" in str(outer)


@pytest.mark.asyncio
async def test_streaming_panels_sent_collapsed(tmp_path):
    """用户要求：生成过程中新增的思考、工具面板默认折叠."""
    cfg = Config(tmp_path, extra={"card": {"show_reasoning": True}})
    client = create_autospec(FeishuClient, instance=True)
    client.cardkit_create.return_value = "card"
    client.reply_card_by_id.return_value = "message"
    controller = StreamCardController(cfg, client)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    session = controller.turns["t"].session
    await controller.observe("in", "reasoning", {"kind": "reasoning", "delta": "think", "iteration": 1})
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "1"})
    await session.flush.flush_now(lambda: controller._do_flush(session))
    added = [a["params"]["elements"][0] for call in client.cardkit_batch_update.call_args_list
             for a in call.args[1] if a.get("action") == "add_elements"]
    panels = [e for e in added if e.get("tag") == "collapsible_panel"]
    assert len(panels) == 2 and all(p["expanded"] is False for p in panels)
    await controller.close()


# ---- 方案 B：生成过程中思考、工具收进外层面板 ----
from hermes_lark_streaming.streaming.segment_helper import PROCESS_PANEL_ELEMENT_ID, PROCESS_PANEL_OVERHEAD  # noqa: E402


def _stream_controller(tmp_path):
    cfg = Config(tmp_path, extra={"card": {"show_reasoning": True}})
    client = create_autospec(FeishuClient, instance=True)
    client.cardkit_create.return_value = "card"
    client.reply_card_by_id.return_value = "message"
    return StreamCardController(cfg, client), client


async def _flush(controller):
    session = controller.turns["t"].session
    await session.flush.flush_now(lambda: controller._do_flush(session))
    return session


def _batch_actions(client):
    return [a for call in client.cardkit_batch_update.call_args_list for a in call.args[1]]


@pytest.mark.asyncio
async def test_stream_process_segments_go_into_outer_panel(tmp_path):
    controller, client = _stream_controller(tmp_path)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "reasoning", {"kind": "reasoning", "delta": "think", "iteration": 1})
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "1"})
    await _flush(controller)
    adds = [a for a in _batch_actions(client) if a["action"] == "add_elements"]
    first = adds[0]["params"]
    panel = first["elements"][0]
    assert panel["element_id"] == PROCESS_PANEL_ELEMENT_ID and panel["expanded"] is False
    assert panel["elements"][0]["element_id"].startswith("reasoning")
    assert adds[1]["params"]["type"] == "append"
    assert adds[1]["params"]["target_element_id"] == PROCESS_PANEL_ELEMENT_ID
    assert len(adds) == 2  # 思考、工具都没有作为顶层元素插入
    await controller.close()


@pytest.mark.asyncio
async def test_stream_panel_inserted_before_existing_answer(tmp_path):
    controller, client = _stream_controller(tmp_path)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.frame("t", "chat", "我先查一下", reply_to="in", source_id="in")
    session = await _flush(controller)
    answer_id = next(s.el_id for s in session.segment_state.segments if s.type.value == "answer")
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "1"})
    await _flush(controller)
    panel_add = next(a for a in _batch_actions(client) if a["action"] == "add_elements"
                     and a["params"]["elements"][0].get("element_id") == PROCESS_PANEL_ELEMENT_ID)
    assert panel_add["params"]["type"] == "insert_before"
    assert panel_add["params"]["target_element_id"] == answer_id
    await controller.close()


@pytest.mark.asyncio
async def test_stream_answer_only_has_no_outer_panel(tmp_path):
    controller, client = _stream_controller(tmp_path)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.frame("t", "chat", "直接回答", reply_to="in", source_id="in")
    await _flush(controller)
    assert PROCESS_PANEL_ELEMENT_ID not in str(_batch_actions(client))
    await controller.close()


@pytest.mark.asyncio
async def test_stream_panel_title_updates_when_tools_added(tmp_path):
    controller, client = _stream_controller(tmp_path)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "1"})
    await _flush(controller)
    await controller.observe("in", "reasoning", {"kind": "reasoning", "delta": "think", "iteration": 2})
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "2"})
    await _flush(controller)
    title_updates = [a for a in _batch_actions(client) if a["action"] == "partial_update_element"
                     and a["params"]["element_id"] == PROCESS_PANEL_ELEMENT_ID]
    assert title_updates
    last = title_updates[-1]["params"]["partial_element"]["header"]["title"]["content"]
    assert "🔧 2" in last and "💭 1" in last
    await controller.close()


@pytest.mark.asyncio
async def test_stream_element_count_includes_panel_overhead_once(tmp_path):
    controller, _client = _stream_controller(tmp_path)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    for i in range(3):
        await controller.observe("in", "reasoning", {"kind": "reasoning", "delta": "r", "iteration": i + 1})
        await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": str(i)})
        await controller.observe("in", "tool_end", {"tool_name": "terminal", "tool_call_id": str(i), "result": "ok"})
        session = await _flush(controller)
    created = sum(s.element_estimate for s in session.segment_state.segments if s.created)
    assert session.element_count == 1 + created + PROCESS_PANEL_OVERHEAD
    await controller.close()


@pytest.mark.asyncio
async def test_stream_split_card_builds_its_own_outer_panel(tmp_path):
    controller, client = _stream_controller(tmp_path)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "1"})
    session = await _flush(controller)
    assert session.process_panel_created is True
    client.cardkit_create.return_value = "card2"
    client.reply_card_by_id.return_value = "message2"
    assert await controller._do_split_card(session, len(session.segment_state.segments), [], set(), {}, [])
    assert session.card_id == "card2" and session.process_panel_created is False
    client.cardkit_batch_update.reset_mock()
    await controller.observe("in", "reasoning", {"kind": "reasoning", "delta": "next", "iteration": 2})
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "2"})
    await _flush(controller)
    adds = [a for a in _batch_actions(client) if a["action"] == "add_elements"]
    assert adds[0]["params"]["elements"][0]["element_id"] == PROCESS_PANEL_ELEMENT_ID
    assert session.process_panel_created is True
    await controller.close()


@pytest.mark.asyncio
async def test_stream_missing_outer_panel_is_rebuilt(tmp_path):
    controller, client = _stream_controller(tmp_path)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "1"})
    session = await _flush(controller)
    client.cardkit_batch_update.side_effect = [
        FeishuAPIError(
            f"cardkit_batch_update: code=300313, msg=ErrMsg: not find elementID : {PROCESS_PANEL_ELEMENT_ID};",
            300313,
        ),
        None,
    ]
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "2"})
    await _flush(controller)
    assert session.process_panel_created is False
    assert all(not s.created for s in session.segment_state.segments if s.type.value == "tool")
    assert session.element_count == 1
    await _flush(controller)
    assert session.process_panel_created is True
    created = sum(s.element_estimate for s in session.segment_state.segments if s.created)
    assert session.element_count == 1 + created + PROCESS_PANEL_OVERHEAD
    await controller.close()


# ---- 用户反馈：生成中外层面板标题要有跳动的耗时 ----
def _last_panel_title(client):
    updates = [a for a in _batch_actions(client)
               if a["action"] == "partial_update_element" and a["params"]["element_id"] == PROCESS_PANEL_ELEMENT_ID]
    adds = [a["params"]["elements"][0] for a in _batch_actions(client) if a["action"] == "add_elements"
            and a["params"]["elements"][0].get("element_id") == PROCESS_PANEL_ELEMENT_ID]
    if updates:
        return updates[-1]["params"]["partial_element"]["header"]["title"]["content"]
    return adds[-1]["header"]["title"]["content"]


@pytest.mark.asyncio
async def test_stream_panel_title_shows_running_elapsed(tmp_path):
    controller, client = _stream_controller(tmp_path)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    controller.turns["t"].session.created_at -= 65
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "1"})
    await _flush(controller)
    assert _last_panel_title(client) == "🔧 1 · 1m 5s ⏳"
    await controller.close()


@pytest.mark.asyncio
async def test_stream_panel_title_ticks_without_new_events(tmp_path, monkeypatch):
    from hermes_lark_streaming.streaming import controller as streaming_controller

    monkeypatch.setattr(streaming_controller, "PROCESS_TITLE_TICK_S", 0.05)
    controller, client = _stream_controller(tmp_path)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.observe("in", "tool_start", {"tool_name": "terminal", "tool_call_id": "1"})
    session = await _flush(controller)
    calls = client.cardkit_batch_update.await_count
    session.created_at -= 3  # 秒数变化才会产生标题更新
    await asyncio.sleep(0.3)
    assert client.cardkit_batch_update.await_count > calls
    assert _last_panel_title(client).endswith("⏳")
    await controller.close()
    after_close = client.cardkit_batch_update.await_count
    await asyncio.sleep(0.2)
    assert client.cardkit_batch_update.await_count == after_close  # 关闭后不再跳动


@pytest.mark.asyncio
async def test_stream_no_ticker_without_process_panel(tmp_path, monkeypatch):
    from hermes_lark_streaming.streaming import controller as streaming_controller

    monkeypatch.setattr(streaming_controller, "PROCESS_TITLE_TICK_S", 0.05)
    controller, client = _stream_controller(tmp_path)
    await controller.frame("t", "chat", "", reply_to="in", source_id="in")
    await controller.frame("t", "chat", "直接回答", reply_to="in", source_id="in")
    await _flush(controller)
    calls = client.cardkit_batch_update.await_count
    await asyncio.sleep(0.2)
    assert client.cardkit_batch_update.await_count == calls
    await controller.close()
