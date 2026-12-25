"""卡片推送（run_entry.run_and_display 里的 push）的抗挂死单测。

复现的线上症状（2026-08-17 12:14，spx 群多个并行任务）：
网络通路被掐断（同一时刻 6 条 WS 全 keepalive ping timeout 重连），已发出的
`PATCH /im/v1/messages` 收不到 RST。lark_oapi 的 Config.timeout 默认 None
（永不超时），于是这次 patch 永久挂在 in-flight —— 它持着本 run 的
card_update_lock，心跳和流式 push 全堵在锁上，卡片就此定格，任务跑完连收尾的
✅ 都写不进去。lsof 实测：3 条到 open.larksuite.com:443 的连接在多次采样中
本地端口纹丝不动，其余连接每秒都在换。

另一半是老 push 的 `push_failures >= 3` 永久开关：抖 10 秒就把这一 run 剩下
40 分钟的卡片刷新全关掉，再不恢复。
"""

import asyncio
import os
import sys
import time
from unittest import mock

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_runner
import card_pusher
from bot_config import Profile
from bot_instance import BotInstance
from relay import run_entry, stopping


@pytest.fixture(autouse=True)
def _fast_push(monkeypatch):
    """把看门狗和失败退避的秒数压小，别让单测真等 20s / 30s。"""
    monkeypatch.setattr(stopping, "PUSH_TIMEOUT", 0.2)
    monkeypatch.setattr(card_pusher, "MIN_INTERVAL", 0.0)
    monkeypatch.setattr(card_pusher, "FAIL_BASE", 0.1)
    monkeypatch.setattr(card_pusher, "HOLD_MAX", 0.2)


def _bot() -> BotInstance:
    bot = BotInstance.__new__(BotInstance)
    bot.profile = Profile(
        name="test", app_id="cli_x", app_secret="s", platform="lark", domain="open.larksuite.com", default_cwd="/tmp"
    )
    bot.feishu = mock.AsyncMock()
    bot.active_runs = mock.MagicMock()
    active_run = mock.Mock(stop_requested=False)
    active_run.card_update_lock = asyncio.Lock()
    bot.active_runs.start_run.return_value = active_run
    bot.store = mock.MagicMock()
    bot.store.on_agent_response = mock.AsyncMock()
    return bot, active_run


def _session():
    return mock.Mock(
        session_id=None,
        model="claude-opus-5[1m]",
        effort=None,
        cwd="/tmp",
        permission_mode="bypassPermissions",
        runner="claude",
    )


async def _run(bot, fake_run_agent):
    with mock.patch.object(agent_runner, "run_agent", fake_run_agent):
        await run_entry.run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=True,
            text="跑个活",
            card_msg_id="card_1",
            session=_session(),
            notify_msg_id="msg_orig",
        )


async def test_hung_patch_does_not_wedge_the_run():
    """一帧永久挂住，不能把后续帧和读流循环一起堵死。"""
    bot, active_run = _bot()
    started = []

    async def update_card(message_id, content, **_kw):
        started.append(content)
        if len(started) == 1:
            await asyncio.sleep(3600)  # 模拟死连接：永不返回、永不报错

    bot.feishu.update_card = update_card
    timings = []

    async def fake_run_agent(**kwargs):
        on_tool = kwargs["on_tool_use"]
        for cmd in ("撞上死连接的那一帧", "挂着的时候又来一个"):
            t0 = time.monotonic()
            await on_tool("Bash", {"command": cmd})
            timings.append(time.monotonic() - t0)
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.6)
        return "跑完了", "sid_1", False

    await _run(bot, fake_run_agent)

    assert max(timings) < 0.05, f"挂死的 push 把读流循环堵了 {max(timings):.2f}s"
    # 挂住的那一帧被看门狗掐断，后续帧仍然推得出去，而且带着挂住期间的新内容
    assert len(started) >= 2, "第一帧挂死后卡片再也不更新了"
    assert "又来一个" in started[1]
    assert not active_run.card_update_lock.locked(), "看门狗超时后没把锁还回来"


async def test_stop_card_writes_even_when_lock_is_wedged():
    """卡片锁被一次挂死的请求占着时，/stop、/restart 仍要能写出中断卡。

    否则 stop_run → on_stopped → `async with card_update_lock` 会永久阻塞，
    /restart 停在「中断任务」阶段出不来，整个服务救不回来。
    """
    bot, active_run = _bot()
    active_run.card_msg_id = "card_1"
    active_run.last_body = "已经跑了一半"
    await active_run.card_update_lock.acquire()  # 模拟被挂死的 push 占住

    await asyncio.wait_for(stopping.announce_stopped_run(bot, active_run), timeout=5.0)

    bot.feishu.update_card_final.assert_awaited()
    content = bot.feishu.update_card_final.await_args.args[1]
    assert "任务已被停止" in content
    assert "已经跑了一半" in content, "停止卡应保留停止前的进度"


async def test_push_failures_back_off_then_recover():
    """连续失败越隔越久、但不会像老代码那样永久关掉本轮的卡片；恢复后补上欠着的内容。"""
    bot, _ = _bot()
    calls = []
    fail = {"on": True}

    async def update_card(message_id, content, **_kw):
        calls.append((time.monotonic(), content))
        if fail["on"]:
            raise RuntimeError("boom")

    bot.feishu.update_card = update_card
    # ⚠️ 断言写在 _run 之外：假 runner 里抛的错会被任务的错误处理接住，用例会假绿。
    seen = {}

    async def fake_run_agent(**kwargs):
        await kwargs["on_tool_use"]("Bash", {"command": "失败期间的活"})
        await asyncio.sleep(0.6)
        seen["failed"] = len(calls)
        fail["on"] = False
        await asyncio.sleep(0.3)  # 没有新事件：欠着的内容自己补上
        return "跑完了", "sid_1", False

    await _run(bot, fake_run_agent)

    assert 3 <= seen["failed"] <= 6, f"0.6s 里该按 0.1 / 0.2 / 0.2… 退避着试：{seen}"
    assert len(calls) == seen["failed"] + 1, "恢复后补一帧就够，没有新内容不该接着推"
    assert "失败期间的活" in calls[-1][1]
