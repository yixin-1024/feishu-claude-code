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

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dispatcher
from bot_config import Profile
from bot_instance import BotInstance
from feishu_client import FeishuApiError, is_message_gone


def _bot() -> BotInstance:
    bot = BotInstance.__new__(BotInstance)
    bot.profile = Profile(
        name="test", app_id="cli_x", app_secret="s",
        platform="lark", domain="open.larksuite.com", default_cwd="/tmp",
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
        session_id=None, model="opus[1m]", effort=None, cwd="/tmp",
        permission_mode="bypassPermissions", runner="claude",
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

    with mock.patch.object(dispatcher, "run_agent", fake_run_agent):
        await dispatcher._run_and_display(
            bot, user_id="u1", chat_id="c1", is_group=True, text="hi",
            card_msg_id="card_1", session=_session(), notify_msg_id="msg_1",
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

    with mock.patch.object(dispatcher, "run_agent", fake_run_agent):
        await dispatcher._run_and_display(
            bot, user_id="u1", chat_id="c1", is_group=True, text="hi",
            card_msg_id="card_1", session=_session(), notify_msg_id="msg_1",
        )

    bot.feishu.reply_card.assert_not_awaited()
    texts = [c.args[1] for c in bot.feishu.reply_text.await_args_list]
    assert any("最终答案 42" in t for t in texts), texts
    bot.feishu.save_outbox.assert_not_called()


async def test_run_metrics_line_written(tmp_path, monkeypatch):
    import json
    log_path = tmp_path / "runs.jsonl"
    monkeypatch.setenv("CC_LARK_RUNS_LOG", str(log_path))
    bot = _bot()

    async def fake_run_agent(**kwargs):
        await kwargs["on_text_chunk"]("hi")
        kwargs["on_usage"]({"input_tokens": 10, "output_tokens": 5,
                            "cache_read_input_tokens": 1000})
        return "最终答案", "sess_1", False

    with mock.patch.object(dispatcher, "run_agent", fake_run_agent):
        await dispatcher._run_and_display(
            bot, user_id="u1", chat_id="oc_c:omt_t", is_group=True, text="hi",
            card_msg_id="card_1", session=_session(), notify_msg_id="msg_1",
        )
    rec = json.loads(log_path.read_text().strip().splitlines()[-1])
    assert rec["profile"] == "test" and rec["chat"] == "oc_c" and rec["thread"] == "omt_t"
    assert rec["ok"] is True and rec["runner"] == "claude" and rec["model"] == "opus[1m]"
    assert rec["input_tokens"] == 10 and rec["cache_read_tokens"] == 1000
    assert rec["first_output_s"] is not None and rec["elapsed_s"] >= rec["first_output_s"]

    monkeypatch.setenv("CC_LARK_RUNS_LOG", "")
    with mock.patch.object(dispatcher, "run_agent", fake_run_agent):
        await dispatcher._run_and_display(
            bot, user_id="u1", chat_id="oc_c:omt_t", is_group=True, text="hi",
            card_msg_id="card_1", session=_session(), notify_msg_id="msg_1",
        )
    assert len(log_path.read_text().strip().splitlines()) == 1


async def test_codex_tool_completed_stops_timer_out_of_order():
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
        assert "make test" in frames[-1].split("⏱")[-1]     # 另一个还在跑：留着它
        await tool("bash", {"command": "make test", "status": "completed"})
        assert "🔧" not in frames[-1].split("⏱")[-1]         # 都跑完了：不再计时
        return "done", "sess_1", False

    with mock.patch.object(dispatcher, "run_agent", fake_run_agent):
        await dispatcher._run_and_display(
            bot, user_id="u1", chat_id="c1", is_group=True, text="hi",
            card_msg_id="card_1", session=_session(), notify_msg_id="msg_1",
        )
    assert frames
