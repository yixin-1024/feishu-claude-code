"""占位卡和拉上下文同时进行；不跑了的时候把话写在这张卡上（run_card.py）。"""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import dispatcher
import pending_start
import thread_context
from feishu_client import _card_json
from relay import run_entry
from tests.test_hot_restart import _bot_ns, _until


@pytest.fixture
def env(monkeypatch):
    """真的 _process_message，只换掉真正开跑、拼系统提示和拉历史。log 按先后记发生了什么。"""
    log, runs = [], []
    bot = _bot_ns()
    bot.profile.runner = "claude"
    bot.profile.lark_cli_profile = "main"
    bot.store.get_current.return_value = NS(runner="claude", session_id="sid", model="opus[1m]", effort=None)
    bot.store.get_last_seen.return_value = "om_before"

    async def reply_card(_mid, content="", loading=True):
        log.append("发占位卡" if loading else f"另发：{content}")
        await asyncio.sleep(0.05)
        log.append("占位卡到了")
        return "om_card"

    async def update_card_final(mid, content, **_kw):
        log.append(f"改 {mid}：{content}")

    async def history(*_a, **_kw):
        log.append("开始拉历史")
        await asyncio.sleep(0.1)
        log.append("历史到了")
        return e.history

    async def run(_bot, _user, _chat, _group, text, card, *_a, **_kw):
        log.append(f"开跑 {card}")
        runs.append(text)

    bot.feishu.reply_card.side_effect = reply_card
    bot.feishu.send_card_to_user.side_effect = reply_card
    bot.feishu.update_card_final.side_effect = update_card_final
    monkeypatch.setattr(thread_context, "build_thread_context", history)
    monkeypatch.setattr(thread_context, "build_chat_context", history)
    monkeypatch.setattr(dispatcher, "_peer_work_block", AsyncMock(return_value=""))
    monkeypatch.setattr(run_entry, "build_lark_system_prompt", lambda *a, **k: "")
    monkeypatch.setattr(run_entry, "run_and_display", run)
    monkeypatch.setattr(dispatcher, "_extract_message_text", AsyncMock(side_effect=lambda *a, **k: (e.text, e.text)))
    pending_start._ENTRIES.clear()

    async def send(thread="omt_1", is_group=True):
        msg = NS(message_id="om_msg", chat_id="oc_1", parent_id=None, message_type="text", content="{}", mentions=None)
        chat = f"oc_1:{thread}" if thread else "oc_1"
        await dispatcher._process_message(bot, "ou_a", chat, is_group, thread, msg)

    e = NS(bot=bot, log=log, runs=runs, text="帮我看看", history=("【话题新增】旧消息", [], None), send=send)
    return e


async def test_card_is_sent_while_the_history_is_still_loading(env):
    await env.send()
    assert set(env.log[:2]) == {"发占位卡", "开始拉历史"}
    assert env.log[2:] == ["占位卡到了", "历史到了", "开跑 om_card"]
    assert "旧消息" in env.runs[0] and "帮我看看" in env.runs[0]


async def test_run_waits_for_a_slow_card(env):
    env.bot.feishu.reply_card.side_effect = None

    async def slow(_mid, content="", loading=True):
        await asyncio.sleep(0.2)
        return "om_slow"

    env.bot.feishu.reply_card.side_effect = slow
    await env.send()
    assert env.log[-1] == "开跑 om_slow"


@pytest.mark.parametrize(("thread", "is_group"), [("", False), ("", True)])
async def test_only_one_card_without_a_topic(env, thread, is_group):
    await env.send(thread, is_group)
    assert env.log.count("发占位卡") == 1 and env.log[-1] == "开跑 om_card"


async def test_builtin_command_still_gets_its_card(env):
    env.text = "/compact"
    await env.send()
    assert env.log == ["发占位卡", "占位卡到了", "开跑 om_card"]


# ── 不跑了：卡已经发出去，不能停在「思考中」────────────────


async def test_unreadable_history_without_text_is_told_on_the_same_card(env):
    env.text, env.history = "", ("", [], "没有权限 99991672")
    await env.send()
    assert env.runs == []
    assert env.log[-1].startswith("改 om_card：") and not any(x.startswith("另发") for x in env.log)


@pytest.mark.parametrize("thread", ["omt_1", ""])
async def test_empty_message_is_told_on_the_same_card(env, thread):
    env.text, env.history = "", ("", [], None)
    if thread:
        env.bot.store.get_last_seen.return_value = "om_msg"
    await env.send(thread)
    assert env.runs == []
    assert "补一句" in env.log[-1] and env.log[-1].startswith("改 om_card：")
    assert not any(x.startswith("另发") for x in env.log)


@pytest.mark.parametrize("broken", ["reply_card", "update_card_final"])
async def test_the_hint_is_sent_separately_when_the_card_is_unusable(env, broken):
    env.text, env.history = "", ("", [], None)
    real, failed = env.bot.feishu.reply_card.side_effect, []

    async def boom(*a, **kw):
        if broken == "reply_card" and failed:
            return await real(*a, **kw)
        failed.append(1)
        raise RuntimeError("发不出去")

    getattr(env.bot.feishu, broken).side_effect = boom
    await env.send()
    assert any(x.startswith("另发：") and "补一句" in x for x in env.log)


async def test_failed_card_is_reported_and_nothing_runs(env):
    sent = []

    async def boom(_mid, content="", loading=True):
        sent.append(content)
        if loading:
            raise RuntimeError("额度用完")

    env.bot.feishu.reply_card.side_effect = boom
    await env.send()
    assert env.runs == [] and "发送消息失败" in sent[-1]


async def test_restart_waits_for_the_early_card_and_records_it(env, monkeypatch):
    """重启赶在拉历史的时候：卡片 id 已经登记，起来后接着用这张。"""
    # 卡片和历史各由一个事件放行，先后不靠睡多少毫秒（机器忙时睡 70ms 能睡过 100ms 的历史）
    card_back, history_back = asyncio.Event(), asyncio.Event()

    async def held_card(_mid, content="", loading=True):
        env.log.append("发占位卡")
        await card_back.wait()
        return "om_card"

    async def held_history(*_a, **_kw):
        env.log.append("开始拉历史")
        await history_back.wait()
        env.log.append("历史到了")
        return env.history

    env.bot.feishu.reply_card.side_effect = held_card
    monkeypatch.setattr(thread_context, "build_thread_context", held_history)
    with pending_start.track(env.bot, chat_id="oc_1:omt_1", user_id="ou_a", raw={"x": 1}) as rec:
        task = asyncio.create_task(env.send())
        await _until(lambda: {"发占位卡", "开始拉历史"} <= set(env.log))
        assert pending_start.is_busy()
        card_back.set()
        await _until(lambda: not pending_start.is_busy())
        assert rec["card_msg_id"] == "om_card"
        assert "历史到了" not in env.log
        history_back.set()
        await task
    assert env.log[-1] == "开跑 om_card"


# ── 自己刚发的占位卡不算话题里的新消息 ───────────────────


def _msg(mid, content, mtype="text", app=False):
    sender = NS(id="cli_self" if app else "ou_b", sender_type="app" if app else "user")
    return NS(
        message_id=mid,
        msg_type=mtype,
        body=NS(content=content),
        sender=sender,
        create_time="1760935540000",
        mentions=None,
    )


def _feishu(msgs):
    f = Mock(_app_id="cli_self")
    f.get_card_text.return_value = ""
    f.list_thread_messages = f.list_chat_messages = AsyncMock(return_value=msgs)
    f.batch_resolve_names = AsyncMock(return_value={})
    return f


async def test_placeholder_is_not_a_new_message():
    before, now = _msg("om_before", '{"text": "旧"}'), _msg("om_msg", '{"text": ""}')
    card = _msg("om_card", _card_json("", loading=True), "interactive", app=True)
    f = _feishu([before, now, card])
    assert await thread_context.build_thread_context(f, "omt_1", "om_before", "om_msg") == ("", [], None)
    new = _msg("om_new", json.dumps({"text": "新的一句"}))
    f = _feishu([before, new, now, card])
    text, _, _ = await thread_context.build_thread_context(f, "omt_1", "om_before", "om_msg")
    assert "· 1 条" in text and "新的一句" in text


async def test_placeholder_does_not_take_a_slot_in_group_context():
    old = [_msg(f"om_{i}", json.dumps({"text": f"第{i}句"})) for i in range(thread_context.CHAT_CONTEXT_LIMIT)]
    card = _msg("om_card", _card_json("", loading=True), "interactive", app=True)
    f = _feishu([*old, _msg("om_msg", '{"text": ""}'), card])
    text, _, _ = await thread_context.build_chat_context(f, "oc_1", "om_msg")
    assert "第0句" in text and f"· {thread_context.CHAT_CONTEXT_LIMIT} 条" in text
    assert f.list_chat_messages.await_args.kwargs["limit"] == thread_context.CHAT_CONTEXT_LIMIT + 2
