"""卡片被撤回 / 话题被删（飞书 230011）后的处理。

2026-12-18 18 点一个话题被删，一小时里对着它 patch 失败 56 次、终态卡和回退各失败 10 次：
push 失败只是「静音 N 秒再试」，终态卡失败又 reply_card 回退，回退也撞 230011。
现在：认出 230011 → 本轮不再推这张卡；终态不回退发送，结果落 outbox。
另：普通的卡片失败回退要发真正的纯文本（以前 reply_card 名为文本、实为又一张卡）。
"""

import asyncio
import os
import sys
from unittest import mock

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_runner
from bot_config import Profile
from bot_instance import BotInstance
from feishu_client import FeishuApiError, is_message_gone
from relay import run_entry, run_metrics, run_view


def _bot() -> BotInstance:
    bot = BotInstance.__new__(BotInstance)
    bot.profile = Profile(
        name="test", app_id="cli_x", app_secret="s", platform="lark", domain="open.larksuite.com", default_cwd="/tmp"
    )
    bot.feishu = mock.AsyncMock()
    bot.feishu.save_outbox = mock.Mock(return_value="/tmp/outbox-test.md")
    bot.store = mock.AsyncMock()
    bot.active_runs = mock.MagicMock()
    bot.chat_locks = {}
    active_run = mock.Mock(stop_requested=False, last_body="")
    active_run.card_update_lock = asyncio.Lock()
    bot.active_runs.start_run.return_value = active_run
    return bot


def _session():
    return mock.Mock(
        session_id=None, model="opus[1m]", effort=None, cwd="/tmp", permission_mode="bypassPermissions", runner="claude"
    )


_GONE = FeishuApiError("patch 卡片失败", 230011, "The message was withdrawn.")


def test_is_message_gone():
    assert is_message_gone(_GONE)
    assert not is_message_gone(FeishuApiError("patch 卡片失败", 230099, "render"))
    assert not is_message_gone(TimeoutError())


async def test_withdrawn_card_stops_pushing_and_does_not_fallback():
    bot = _bot()
    bot.feishu.update_card.side_effect = _GONE
    bot.feishu.update_card_final.side_effect = _GONE

    async def fake_run_agent(**kwargs):
        for _ in range(6):
            await kwargs["on_text_chunk"]("进度")
            await asyncio.sleep(0.45)
        return "最终答案", "sess_1", False

    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=True,
            text="hi",
            card_msg_id="card_1",
            session=_session(),
            notify_msg_id="msg_1",
        )

    # 第一次撞 230011 之后不再推（以前是静音 N 秒后接着推）
    assert bot.feishu.update_card.await_count == 1
    # 不换地方重发：不回复卡片、不回复文本
    bot.feishu.reply_card.assert_not_awaited()
    assert not any("最终答案" in str(c.args) for c in bot.feishu.reply_text.await_args_list)
    # 结果没丢
    bot.feishu.save_outbox.assert_called_once()
    assert "最终答案" in bot.feishu.save_outbox.call_args.args[0]


async def test_card_failure_falls_back_to_plain_text_reply():
    bot = _bot()
    bot.feishu.update_card_final.side_effect = FeishuApiError("patch 卡片失败", 230099, "render")

    async def fake_run_agent(**kwargs):
        return "最终答案 42", "sess_1", False

    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=True,
            text="hi",
            card_msg_id="card_1",
            session=_session(),
            notify_msg_id="msg_1",
        )

    bot.feishu.reply_card.assert_not_awaited()
    texts = [c.args[1] for c in bot.feishu.reply_text.await_args_list]
    assert any("最终答案 42" in t for t in texts), texts


@pytest.mark.parametrize("write_error", [None, FeishuApiError("patch 卡片失败", 230099, "render")])
async def test_failed_run_logs_whether_the_error_card_was_written(write_error, capsys):
    """报错那条路也留一句「收尾完成 patched=…」。以前写报错卡失败被整个吞掉，
    日志里看不出那张卡有没有从「运行中」翻成终态。"""
    bot = _bot()
    bot.feishu.update_card_final.side_effect = write_error

    async def fake_run_agent(**kwargs):
        raise RuntimeError("后端炸了")

    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=True,
            text="hi",
            card_msg_id="card_1",
            session=_session(),
            notify_msg_id="msg_1",
        )

    out = capsys.readouterr().out
    assert f"收尾完成 patched={write_error is None}" in out and "（报错卡）" in out
    assert ("报错卡没写上" in out) is (write_error is not None)
    # 写没写上，那句 ❌ 都照发
    assert any("异常退出" in c.args[1] for c in bot.feishu.reply_text.await_args_list)
    bot.feishu.save_outbox.assert_not_called()


async def test_run_metrics_line_written(tmp_path, monkeypatch):
    import json

    log_path = tmp_path / "runs.jsonl"
    monkeypatch.setenv("CC_LARK_RUNS_LOG", str(log_path))
    bot = _bot()

    async def fake_run_agent(**kwargs):
        await kwargs["on_text_chunk"]("hi")
        kwargs["on_usage"]({"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 1000})
        return "最终答案", "sess_1", False

    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="oc_c:omt_t",
            is_group=True,
            text="hi",
            card_msg_id="card_1",
            session=_session(),
            notify_msg_id="msg_1",
        )
    rec = json.loads(log_path.read_text().strip().splitlines()[-1])
    assert rec["profile"] == "test" and rec["chat"] == "oc_c" and rec["thread"] == "omt_t"
    assert rec["ok"] is True and rec["runner"] == "claude" and rec["model"] == "opus[1m]"
    assert rec["input_tokens"] == 10 and rec["cache_read_tokens"] == 1000
    assert rec["first_output_s"] is not None and rec["elapsed_s"] >= rec["first_output_s"]

    monkeypatch.setenv("CC_LARK_RUNS_LOG", "")
    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="oc_c:omt_t",
            is_group=True,
            text="hi",
            card_msg_id="card_1",
            session=_session(),
            notify_msg_id="msg_1",
        )
    assert len(log_path.read_text().strip().splitlines()) == 1


async def test_run_metrics_records_wake_session_and_default_effort(tmp_path, monkeypatch):
    """2026-12-20：当天 58 次自动唤醒在 runs.jsonl 里全是 wake=false——进到 run_core.execute_run 的
    text 前面拼了话题上下文，标记排在 200 字之后；话题第一轮的 session、没钉过的 effort
    也都记成了空串。"""
    import json

    log_path = tmp_path / "runs.jsonl"
    monkeypatch.setenv("CC_LARK_RUNS_LOG", str(log_path))
    bot = _bot()

    async def fake_run_agent(**kwargs):
        await kwargs["on_text_chunk"]("hi")
        return "最终答案", "sess_new_1", False

    wake_msg = "[⏰ 自动唤醒] 你在大约 30 分钟前给自己排了这次唤醒。\n你当时留下的待办：看 CI"
    with (
        mock.patch.object(agent_runner, "run_agent", fake_run_agent),
        mock.patch.object(run_view, "card_effort", return_value="xhigh"),
    ):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="oc_c:omt_t",
            is_group=True,
            text="【话题里之前的消息】\n" + "x" * 3000 + "\n\n" + wake_msg,
            card_msg_id="card_1",
            session=_session(),
            notify_msg_id="msg_1",
            preview_text=wake_msg,
        )
        # 普通一轮：话题历史里带着上一次的唤醒消息，不能算成唤醒
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="oc_c:omt_t",
            is_group=True,
            text=wake_msg + "\n\n【用户说】\n结果怎么样",
            card_msg_id="card_1",
            session=_session(),
            notify_msg_id="msg_1",
            preview_text="结果怎么样",
        )
    wake_rec, user_rec = [json.loads(x) for x in log_path.read_text().strip().splitlines()]
    assert wake_rec["wake"] is True
    assert wake_rec["session"] == "sess_new_1"  # session 对象上还是 None，记跑完拿到的
    assert wake_rec["effort"] == "xhigh"  # 话题没钉 effort，记实际跑的默认档
    assert user_rec["wake"] is False


def test_is_wake_turn():
    mark = "[⏰ 自动唤醒] 你在大约 5 分钟前给自己排了这次唤醒。"
    assert run_metrics.is_wake_turn("上下文" * 500 + mark, mark[:40])  # 进程内唤醒只给前 40 字
    assert run_metrics.is_wake_turn(mark)  # 没有 preview 时看 text 开头
    assert not run_metrics.is_wake_turn(mark + "\n【用户说】继续", "继续")
    assert not run_metrics.is_wake_turn("", "")


async def test_codex_tool_completed_stops_timer_out_of_order(next_frame):
    """codex 分开报开始 / 结束：结束事件不能重新开表；两个工具倒序结束也要都停表。"""
    bot = _bot()
    frames = []

    async def capture(msg_id, content, **kw):
        frames.append(content)

    bot.feishu.update_card.side_effect = capture

    async def fake_run_agent(**kwargs):
        tool = kwargs["on_tool_use"]
        await tool("bash", {"command": "sleep 1", "status": "in_progress"})
        await tool("bash", {"command": "make test", "status": "in_progress"})
        await tool("bash", {"command": "sleep 1", "status": "completed"})
        await next_frame()
        await tool("bash", {"command": "make test", "status": "completed"})
        await next_frame()
        return "done", "sess_1", False

    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=True,
            text="hi",
            card_msg_id="card_1",
            session=_session(),
            notify_msg_id="msg_1",
        )
    # 断言放在外面：假 runner 里抛的错会被任务的错误处理接住，用例照样是绿的
    one_left, all_done = [f.split("⏱")[-1] for f in frames[-2:]]
    assert "make test" in one_left  # 另一个还在跑：留着它
    assert "🔧" not in all_done  # 都跑完了：不再计时


async def test_run_metrics_names_the_scheduled_task_once(tmp_path, monkeypatch):
    """定时任务开出来的话题：第一轮记上是哪条任务（按任务算成本用），后面有人接着聊的不算。"""
    import json

    log_path = tmp_path / "runs.jsonl"
    monkeypatch.setenv("CC_LARK_RUNS_LOG", str(log_path))
    monkeypatch.setattr(run_metrics, "RUN_CRON", {"oc_c:omt_t": "agent_cron_1_abcd"})
    bot = _bot()

    async def fake_run_agent(**kwargs):
        return "最终答案", "sess_1", False

    for _ in range(2):
        with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
            await run_entry.run_and_display(
                bot,
                user_id="u1",
                chat_id="oc_c:omt_t",
                is_group=True,
                text="hi",
                card_msg_id="card_1",
                session=_session(),
                notify_msg_id="msg_1",
            )
    first, second = [json.loads(ln) for ln in log_path.read_text().strip().splitlines()]
    assert first["cron"] == "agent_cron_1_abcd" and second["cron"] == ""


async def test_parallel_calls_keep_independent_rows_and_clocks(next_frame):
    """并发调用可以同参；先结束的工具让出计时器，最后一帧一次性展示全部结果。"""
    bot = _bot()
    run = bot.active_runs.start_run.return_value
    session = _session()
    session.runner = "pi"
    snapshots = []
    stop_bodies = []

    async def fake_run_agent(**kwargs):
        async def event(tid, state=""):
            data = {"path": "same", "_cc_call_id": tid, "_cc_call_end": bool(state)}
            if state:
                data["_agy_state"] = state
            await kwargs["on_tool_use"]("read", data)
            snapshots.append(run.hot_display())
            stop_bodies.append(run.last_body)

        await event("a")
        await event("b")
        await event("c")
        await event("b", "ERROR")
        await event("c", "DONE")
        await event("a", "DONE")
        await next_frame()
        return "done", "s", False

    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=True,
            text="hi",
            card_msg_id="card_1",
            session=session,
            notify_msg_id="msg_1",
        )
    assert len(snapshots) == 6
    assert stop_bodies[3].count("same") == 3 and "❌" in stop_bodies[3]
    assert snapshots[3]["current_tool"] == snapshots[2]["current_tool"]
    assert snapshots[4]["current_tool"] == snapshots[0]["current_tool"]
    assert snapshots[5]["current_tool"] is None and snapshots[5]["running_tools"] == []
    for field in ("tool_history", "tool_full"):
        assert [line[0] for line in snapshots[5][field]] == ["✅", "❌", "✅"]
    frame = bot.feishu.update_card.await_args.args[1]
    assert frame.count("same") == 3 and "_cc_call" not in frame
    assert "🔧" not in frame.split("⏱")[-1]


async def test_parallel_calls_complete_on_their_original_rows_after_adoption():
    await _check_tool_adoption(legacy=False)


async def test_adopt_an_inflight_command_from_before_tool_ids():
    await _check_tool_adoption(legacy=True)


async def _check_tool_adoption(legacy):
    bot = _bot()
    session = _session()
    session.runner = "codex"
    run = bot.active_runs.start_run.return_value
    handoff = {
        "runner": {"kind": "codex", "offset": 7},
        "display": {
            "tool_history": ["first", "second"],
            "tool_full": ["first", "second"],
            "tool_idents": [["bash", "first"], ["bash", "second"]],
            "running_tools": [["c1", 0, 100.0], ["c2", 1, 200.0]],
            "current_tool": ["bash", "second", 200.0],
        },
    }
    snapshots = []
    if legacy:
        del handoff["display"]["running_tools"]
        handoff["display"]["tool_history"][0] = handoff["display"]["tool_full"][0] = "✅ first"

    async def fake_run_agent(**kwargs):
        events = [("c2", "second")]
        if not legacy:
            events.append(("c1", "first"))
        for tid, command in events:
            await kwargs["on_tool_use"](
                "bash", {"command": command, "status": "completed", "_cc_call_id": tid, "_cc_call_end": True}
            )
            snapshots.append(run.hot_display())
        return "done", "s", False

    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=False,
            text="hi",
            session=session,
            card_msg_id="card_1",
            notify_msg_id="msg_1",
            adopt=handoff,
            active_run=run,
        )
    if legacy:
        assert snapshots[0]["current_tool"] is None
        assert snapshots[0]["tool_full"] == ["✅ first", "✅ **执行命令：** `second`"]
        return
    assert snapshots[0]["current_tool"] == ["bash", "first", 100.0]
    assert snapshots[1]["current_tool"] is None
    assert snapshots[1]["tool_full"] == ["✅ **执行命令：** `first`", "✅ **执行命令：** `second`"]


async def test_interrupt_does_not_carry_unfinished_tool_clock_to_next_turn():
    bot = _bot()
    run = bot.active_runs.start_run.return_value
    session = _session()
    session.runner = "codex"
    snapshots = []

    async def fake_run_agent(**kwargs):
        handle = mock.Mock()
        kwargs["on_input_ready"](handle)
        await kwargs["on_tool_use"]("bash", {"command": "old", "_cc_call_id": "a"})
        await handle.on_turn_result("")
        await kwargs["on_text_chunk"]("switched")
        snapshots.append(run.hot_display())
        return "done", "s", False

    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=True,
            text="hi",
            card_msg_id="card_1",
            session=session,
            notify_msg_id="msg_1",
        )
    assert snapshots[0]["current_tool"] is None
    assert snapshots[0]["running_tools"] == []
    assert "old" in snapshots[0]["tool_full"][0]
