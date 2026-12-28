import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import task_results
from relay import batches, spawning, tasks


def test_owner_and_terminal_idempotency():
    task_results.begin(thread_id="omt_1", profile="spx", user_id="ou_owner", title="sample", chat_id="oc_child")
    with pytest.raises(PermissionError):
        task_results.get("omt_1", profile="regtank", user_id="ou_owner")
    with pytest.raises(PermissionError):
        task_results.get("omt_1", profile="spx", user_id="ou_other")
    task_results.finish("omt_1", ok=True, text="real result")
    task_results.finish("omt_1", ok=False, text="duplicate must not overwrite")
    result = task_results.get("omt_1", profile="spx", user_id="ou_owner")
    assert result["status"] == "completed" and result["result"] == "real result"
    assert "user_id" not in result
    assert task_results._path("omt_1").stat().st_mode & 0o077 == 0


def test_missing_record_does_not_claim_completion():
    assert task_results.get("unknown", profile="x", user_id="u")["status"] == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome,status,text",
    [
        ((True, "done"), "completed", "done"),
        ((False, "failed reason"), "failed", "failed reason"),
        (RuntimeError("crash"), "failed", "RuntimeError: crash"),
        ("cancel", "cancelled", "子任务已取消"),
    ],
)
async def test_dispatch_callback_without_parent_notifications(monkeypatch, outcome, status, text):

    bot = NS(
        profile=NS(name="spx", runner="claude", dispatch_model="", default_cwd="/tmp", default_model=""),
        feishu=NS(
            send_post_to_chat=AsyncMock(return_value="om_test"),
            reply_post=AsyncMock(return_value="om_brief"),
            get_message_thread_id=AsyncMock(return_value="omt_result"),
        ),
    )

    async def spawn(*args, **kwargs):
        if outcome == "cancel":
            raise asyncio.CancelledError()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(spawning, "handle_spawn", spawn)
    monkeypatch.setattr(batches, "dispatch_safe_reply", AsyncMock())
    monkeypatch.setattr(tasks, "_DISPATCH_CHILDREN", {})
    r = await tasks.dispatch_task(
        bot,
        user_id="ou_owner",
        group_chat_id="oc_child",
        title="sample",
        prompt="sample",
        parent_thread="",
        parent_anchor="",
    )
    assert r["ok"]
    # The completion is written by the actual dispatcher future callback.
    for _ in range(4):
        await asyncio.sleep(0)
    result = task_results.get(r["thread_id"], profile="spx", user_id="ou_owner")
    assert (result["status"], result["result"]) == (status, text)
    batches.dispatch_safe_reply.assert_not_called()


def test_mcp_result_is_structured_and_owner_checked(monkeypatch):
    import cc_mcp_server

    task_results.begin(thread_id="omt_private", profile="spx", user_id="ou_a", title="x", chat_id="oc_x")
    monkeypatch.setenv("CC_LARK_PROFILE", "spx")
    monkeypatch.setenv("CC_LARK_USER_ID", "ou_a")
    out = cc_mcp_server._tool_get_task_result({"thread_id": "omt_private"})
    assert out["structuredContent"]["status"] == "running"
    monkeypatch.setenv("CC_LARK_USER_ID", "ou_b")
    assert cc_mcp_server._tool_get_task_result({"thread_id": "omt_private"})["isError"]


def test_finish_keeps_long_results_and_flags_truncation(tmp_path, monkeypatch):
    import task_results as tr

    monkeypatch.setattr(tr, "_path", lambda tid: tmp_path / f"{tid}.json")
    tr.begin(thread_id="t1", profile="p", user_id="u", title="x", chat_id="c")
    tr.finish("t1", ok=True, text="a" * 9000 + "结论：还没上线")
    rec = tr.get("t1", profile="p", user_id="u")
    assert rec["result"].endswith("结论：还没上线") and not rec["truncated"]
    assert rec["result_chars"] == 9000 + len("结论：还没上线")

    tr.begin(thread_id="t2", profile="p", user_id="u", title="x", chat_id="c")
    tr.finish("t2", ok=True, text="b" * (tr._RESULT_MAX_CHARS + 5))
    rec = tr.get("t2", profile="p", user_id="u")
    assert rec["truncated"] and len(rec["result"]) == tr._RESULT_MAX_CHARS


def test_wave_inline_keeps_tail_conclusion():

    text = "过程" * 6000 + "检查通过，但还没上线"
    body, cut = batches._clip_head_tail(text, batches._wave_inline_budget(3), "omt_x")
    assert cut == len(text)
    assert body.endswith("检查通过，但还没上线")
    assert 'get_task_result(thread_id="omt_x")' in body
    short, cut2 = batches._clip_head_tail("短结果", 2500, "omt_y")
    assert short == "短结果" and cut2 == 0
    # 批次越大每条越短，但不低于下限
    assert batches._wave_inline_budget(1) == batches._WAVE_INLINE_MAX
    assert batches._wave_inline_budget(15) == batches._WAVE_INLINE_TOTAL // 15
    assert batches._wave_inline_budget(100) == batches._WAVE_INLINE_MIN
