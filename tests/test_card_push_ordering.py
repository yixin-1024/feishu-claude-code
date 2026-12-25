"""运行中的帧和收尾 / 停止 / 重试 / 热重启快照的先后关系（经 _run_and_display 走全程）。

历史事故：心跳那一帧后到，把 ❌ / ✅ 盖回「进行中」（2026-05-17、07-04）；任务跑完了心跳还刷了
12 分钟（08-27）；读流循环等卡片更新，进度和结果晚到最多 50 秒（12-23）。
"""

import asyncio
import time
from unittest import mock

import pytest

import agent_runner
import dispatcher
from bot_config import Profile
from bot_instance import BotInstance
from relay import recovery, stopping
from run_control import ActiveRunRegistry

_FRAME = 0.3  # 一帧在路上要这么久


class SlowCard:
    """假 Lark：一帧要 _FRAME 秒才落地。log 按开始先后记 (种类, 正文)，landed 按落地先后记。"""

    def __init__(self):
        self.log, self.landed = [], []

    def _writer(self, kind):
        async def write(_mid, content, *_a, **_kw):
            self.log.append((kind, content))
            await asyncio.sleep(_FRAME)
            self.landed.append((kind, content))

        return write

    def bot(self) -> BotInstance:
        bot = BotInstance.__new__(BotInstance)
        bot.profile = Profile(
            name="test",
            app_id="cli_x",
            app_secret="s",
            platform="lark",
            domain="open.larksuite.com",
            default_cwd="/tmp",
        )
        bot.feishu = mock.AsyncMock()
        bot.feishu.update_card.side_effect = self._writer("live")
        bot.feishu.update_card_final.side_effect = self._writer("final")
        bot.store = mock.AsyncMock()
        bot.active_runs = ActiveRunRegistry()
        bot.chat_locks = {}
        return bot


async def _run(bot, agent, runner="claude"):
    session = mock.Mock(
        session_id=None, model="opus[1m]", effort=None, cwd="/tmp", permission_mode="bypassPermissions", runner=runner
    )
    with mock.patch.object(agent_runner, "run_agent", agent):
        await dispatcher._run_and_display(
            bot,
            user_id="u1",
            chat_id="oc_c:omt_t",
            is_group=True,
            text="hi",
            card_msg_id="card_1",
            session=session,
            notify_msg_id="msg_1",
        )


@pytest.mark.parametrize("fails", [False, True])
async def test_final_card_is_sent_after_the_frame_in_flight_lands(fails):
    lark = SlowCard()

    async def agent(**kw):
        await kw["on_text_chunk"]("进度")
        await asyncio.sleep(0.05)  # 这一帧还在路上，任务就结束了
        await kw["on_text_chunk"]("更多")
        if fails:
            raise RuntimeError("炸")
        return "结论", "s1", False

    await _run(lark.bot(), agent)
    assert [k for k, _ in lark.landed] == ["live", "final"]
    assert [k for k, _ in lark.log] == ["live", "final"], "结束后欠着的那一帧不该再发"
    assert ("炸" if fails else "结论") in lark.landed[-1][1]


async def test_reading_the_stream_does_not_wait_for_the_card():
    lark = SlowCard()
    took = []

    async def agent(**kw):
        for i in range(30):
            t0 = time.monotonic()
            await kw["on_tool_use"]("Bash", {"command": f"echo {i}"})
            await kw["on_text_chunk"]("字")
            await kw["on_status"]("warn", f"状态 {i}")
            took.append(time.monotonic() - t0)
            await asyncio.sleep(0.01)
        return "done", "s1", False

    await _run(lark.bot(), agent)
    assert sum(took) < _FRAME, f"30 轮事件在回调里一共花了 {sum(took):.2f}s——读流又在等卡片了"
    assert len(lark.log) <= 4


async def test_backlog_does_not_starve_other_coroutines():
    """管道里积压很多时读流一路不挂起：/stop、推卡片这些协程仍要轮得到。"""
    ticks = []

    async def agent(**kw):
        async def ticker():
            while True:
                ticks.append(1)
                await asyncio.sleep(0)

        t = asyncio.create_task(ticker())
        for _ in range(50):
            await kw["on_text_chunk"]("字")
        t.cancel()
        return "done", "s1", False

    await _run(SlowCard().bot(), agent)
    assert len(ticks) >= 40


async def test_stop_card_lands_last_and_keeps_the_latest_progress():
    lark = SlowCard()
    bot = lark.bot()
    started = asyncio.Event()

    async def agent(**kw):
        await kw["on_text_chunk"]("第一段")
        await asyncio.sleep(0.05)  # 第一帧已经在路上
        await kw["on_text_chunk"]("第二段")  # 还没来得及推
        started.set()
        while not kw["should_stop"]():
            await asyncio.sleep(0.01)
        await kw["on_text_chunk"]("迟到的内容")
        return "partial", "s1", False

    task = asyncio.create_task(_run(bot, agent))
    await started.wait()
    await stopping.handle_stop_command(bot, "u1", "oc_c:omt_t")
    await task
    await asyncio.sleep(_FRAME + 0.2)
    assert [k for k, _ in lark.landed] == ["live", "final"]  # 在途那帧 + 停止卡
    body = lark.landed[-1][1]
    assert "任务已被停止" in body
    assert "第一段第二段" in body, "停止卡要带上还没推出去的最新进度"
    assert "迟到" not in body


async def test_retry_notice_is_not_overwritten_by_an_old_frame(monkeypatch):
    lark = SlowCard()
    monkeypatch.setattr(recovery, "STALL_COOLDOWNS", (0.5,))
    calls = []

    async def agent(**kw):
        calls.append(1)
        if len(calls) == 1:
            await kw["on_text_chunk"]("断掉那次的残片")
            await asyncio.sleep(0.05)
            await kw["on_text_chunk"]("又一点")
            e = RuntimeError("上游响应中断")
            e.cc_retryable_resume = True
            e.cc_session_id = "s1"
            raise e
        await kw["on_text_chunk"]("续上了")
        await asyncio.sleep(0.05)
        return "结论", "s1", False

    await _run(lark.bot(), agent)
    texts = [c for _, c in lark.landed]
    assert "残片" in texts[0] and "自动续跑" in texts[1], texts
    assert "续上了" in texts[2] and "残片" not in texts[2]
    assert lark.landed[-1][0] == "final"


async def test_hot_restart_snapshot_is_complete_while_a_frame_is_in_flight():
    """交接包取的是回调更新后的状态，和帧推没推出去无关：正在发、待发都不影响。"""
    lark = SlowCard()
    bot = lark.bot()
    snaps = []

    async def agent(**kw):
        run = bot.active_runs.get_run("u1", "oc_c:omt_t")
        await kw["on_tool_use"]("Bash", {"command": "ls"})
        await asyncio.sleep(0.05)
        await kw["on_text_chunk"]("第二段")
        # 回调返回 = 读流停回安全点，此刻就能打包
        snaps.append((run.hot_display(), run.last_body, len(lark.landed), len(lark.log)))
        return "done", "s1", False

    await _run(bot, agent)
    display, body, landed, sent = snaps[0]
    assert (landed, sent) == (0, 1), "用例前提：第一帧还在路上，第二段还没推"
    assert display["accumulated"] == "第二段" and len(display["tool_history"]) == 1
    assert "第二段" in body
