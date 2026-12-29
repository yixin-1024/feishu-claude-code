"""端到端集成测试（基于 BotInstance fixture）。

覆盖：
    - 私聊消息进 messages.process_message
    - 群聊未 @ 时被忽略
    - 群聊 @ 后正常处理，mention 占位符被剥离
    - allowed_open_ids 白名单
    - allowed_group_chat_ids 白名单
    - /stop 在锁外处理
    - /  显示菜单
    - per-chat 锁：同 chat 串行、跨 chat 并行
    - 同 user 私聊 vs 群聊 session 隔离

每个测试自带一个新的 BotInstance（绕开真 lark.Client.builder），feishu 字段 mock。
"""

import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test_app_id")
os.environ.setdefault("FEISHU_APP_SECRET", "test_app_secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dispatcher
import session_store as session_store_module
from bot_config import Profile
from bot_instance import BotInstance
from dispatcher import handle_message_async
from relay import messages, shared
from session_store import SessionStore

# ── fixtures ─────────────────────────────────────────────────


@pytest.fixture
def isolated_sessions(tmp_path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    monkeypatch.setattr(session_store_module, "SESSIONS_DIR", str(sessions_dir))
    dispatcher._seen_messages.clear()
    return sessions_dir


def _make_bot(
    *,
    profile_name: str = "test",
    allowed_groups: set | None = None,
    allowed_users: set | None = None,
    bot_open_id: str = "ou_bot_self",
) -> BotInstance:
    """构造不连真 Lark 的 BotInstance。feishu 字段 AsyncMock。"""
    bot = BotInstance.__new__(BotInstance)
    bot.profile = Profile(
        name=profile_name,
        app_id="cli_test",
        app_secret="secret",
        platform="lark",
        domain="open.larksuite.com",
        default_cwd="/tmp",
        allowed_group_chat_ids=allowed_groups or set(),
        allowed_open_ids=allowed_users or set(),
    )
    bot.feishu = AsyncMock()
    bot.feishu.get_bot_open_id = AsyncMock(return_value=bot_open_id)
    bot.active_runs = MagicMock()
    bot.chat_locks = {}
    bot.store = SessionStore(profile=profile_name)
    return bot


def _make_event(
    *,
    user_id: str = "ou_user_1",
    chat_id: str = "ou_user_1",
    chat_type: str = "p2p",
    text: str = "hello",
    message_id: str = "om_msg_1",
    thread_id: str = "",
    mentions: list | None = None,
    message_type: str = "text",
):
    ev = MagicMock()
    ev.event.sender.sender_id.open_id = user_id
    ev.event.message.chat_type = chat_type
    ev.event.message.chat_id = chat_id
    ev.event.message.message_type = message_type
    ev.event.message.content = json.dumps({"text": text}) if message_type == "text" else "{}"
    ev.event.message.message_id = message_id
    ev.event.message.thread_id = thread_id
    ev.event.message.mentions = mentions
    return ev


def _make_mention(key: str = "@_user_1", open_id: str = "ou_bot_self"):
    m = MagicMock()
    m.key = key
    m.id = MagicMock()
    m.id.open_id = open_id
    return m


# ── 私聊 ─────────────────────────────────────────────────────


async def test_private_chat_invokes_process(isolated_sessions):
    bot = _make_bot()
    event = _make_event(user_id="ou_u1", chat_id="ou_u1", chat_type="p2p", text="hi")
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)
    proc.assert_awaited_once()
    args = proc.await_args.args
    # (bot, user_id, chat_id, is_group, thread_id, msg)
    assert args[1] == "ou_u1"
    assert args[3] is False  # is_group


async def test_private_chat_empty_text_skipped(isolated_sessions):
    bot = _make_bot()
    # /stop 检测会在锁外路径处理，空文本经过这里 → 进入 lock 路径并 reach messages.process_message
    # 这里只验证流程能跑完。
    event = _make_event(text="")
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)
    # 空文本不会被 mention 校验拦截（私聊），仍然进 messages.process_message
    proc.assert_awaited_once()


# ── 群聊 mention 校验 ────────────────────────────────────────


async def test_group_chat_no_mention_ignored(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_group_1"})
    event = _make_event(user_id="ou_u1", chat_id="oc_group_1", chat_type="group", text="hi", mentions=None)
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)
    proc.assert_not_awaited()


async def test_group_chat_mention_other_bot_ignored(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_group_1"})
    other_mention = _make_mention(key="@_other_bot", open_id="ou_other_bot")
    event = _make_event(chat_id="oc_group_1", chat_type="group", text="@_other_bot hi", mentions=[other_mention])
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)
    proc.assert_not_awaited()


async def test_group_chat_mention_self_processed(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_group_1"})
    mention = _make_mention(key="@_user_1", open_id="ou_bot_self")
    event = _make_event(chat_id="oc_group_1", chat_type="group", text="@_user_1 do something", mentions=[mention])
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)
    proc.assert_awaited_once()


async def test_message_from_another_bot_runs_as_automation(isolated_sessions):
    """群里别的 bot @ 过来的消息（互相送审、复核）在并发闸门里算机器起的，不占留给人的名额。
    事件里 bot 的 sender_type 是 "bot"，拉消息列表的接口写作 "app"；没带这个字段的照旧算人发的。"""
    bot = _make_bot(allowed_groups={"oc_group_1"})
    bot.feishu.reply_card.return_value = "card_1"
    lanes = {}
    for who, sender_type in (("bot", "bot"), ("app", "app"), ("person", "user"), ("unknown", None)):
        mention = _make_mention(key="@_user_1", open_id="ou_bot_self")
        event = _make_event(
            user_id="ou_u1",
            chat_id="oc_group_1",
            chat_type="group",
            text="@_user_1 请复核",
            mentions=[mention],
            message_id=f"om_from_{who}",
        )
        if sender_type is not None:
            event.event.sender.sender_type = sender_type
        with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
            await handle_message_async(bot, event)
        lanes[who] = run.await_args.kwargs["lane"]
    assert lanes == {"bot": "auto", "app": "auto", "person": "human", "unknown": "human"}


async def test_group_switch_ignores_other_bot_mention(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_group_1"}, bot_open_id="ou_this_bot")
    mention = _make_mention(key="@Other", open_id="ou_other_bot")
    event = _make_event(chat_id="oc_group_1", chat_type="group", text="/switch info @Other", mentions=[mention])

    with patch("command_handlers.claude_accounts.switch_claude_account") as switch:
        await handle_message_async(bot, event)

    switch.assert_not_called()
    bot.feishu.reply_card.assert_not_awaited()


async def test_group_switch_handles_current_bot_mention(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_group_1"}, bot_open_id="ou_this_bot")
    mention = _make_mention(key="@This", open_id="ou_this_bot")
    event = _make_event(chat_id="oc_group_1", chat_type="group", text="/switch info @This", mentions=[mention])

    with patch(
        "command_handlers.claude_accounts.switch_claude_account", return_value="✅ Claude Code 账户已切换为 `info`。"
    ) as switch:
        await handle_message_async(bot, event)

    switch.assert_called_once_with("info")
    bot.feishu.reply_card.assert_awaited_once()


async def test_group_text_removes_mentions_before_agent(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_group_1"})
    bot.feishu.reply_card.return_value = "card_1"
    mention = _make_mention(key="@_user_1", open_id="ou_bot_self")
    event = _make_event(
        user_id="ou_u1", chat_id="oc_group_1", chat_type="group", text="@_user_1 你去看看", mentions=[mention]
    )

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_u1", "oc_group_1", True, "", event.event.message)

    run.assert_awaited_once()
    assert run.await_args.args[4] == "你去看看"


# ── 白名单 ─────────────────────────────────────────────────


async def test_group_not_in_whitelist_ignored(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_other"})
    event = _make_event(chat_id="oc_not_allowed", chat_type="group", text="hi")
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)
    proc.assert_not_awaited()


async def test_group_wildcard_whitelist_allows_any_group(isolated_sessions):
    bot = _make_bot(allowed_groups={"*"})
    mention = _make_mention()
    event = _make_event(chat_id="oc_any_group", chat_type="group", text="@_user_1 hi", mentions=[mention])
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)
    proc.assert_awaited_once()


async def test_group_systemd_restart_reports_supervisor_and_triggers(isolated_sessions):
    bot = _make_bot(allowed_groups={"*"})
    mention = _make_mention()
    event = _make_event(chat_id="oc_any_group", chat_type="group", text="/restart @_user_1", mentions=[mention])
    shared.restart_in_progress = False
    shared.restart_committed = False
    try:
        with (
            patch("command_handlers.supervisor.restart_strategy", return_value="systemd"),
            patch("relay.restarting._handle_restart_command", new_callable=AsyncMock, return_value=0),
            patch("command_handlers.supervisor.trigger_restart") as trigger,
        ):
            await handle_message_async(bot, event)
    finally:
        shared.restart_in_progress = False
        shared.restart_committed = False

    trigger.assert_called_once_with()
    bot.feishu.reply_text.assert_awaited_once()
    assert "重启" in bot.feishu.reply_text.await_args.args[1]


async def test_user_not_in_allowlist_ignored(isolated_sessions):
    bot = _make_bot(allowed_users={"ou_allowed"})
    event = _make_event(user_id="ou_random", text="hi")
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)
    proc.assert_not_awaited()


# ── /stop 锁外处理 ───────────────────────────────────────────


async def test_stop_command_handled_out_of_lock(isolated_sessions):
    bot = _make_bot()
    bot.active_runs.get_run.return_value = None  # 没有 active run
    event = _make_event(text="/stop")
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)
    # /stop 不走 messages.process_message
    proc.assert_not_awaited()
    # /stop 私聊会发卡片
    bot.feishu.send_card_to_user.assert_awaited()


async def test_stop_with_trailing_text_only_stops_and_never_starts_followup(isolated_sessions):
    """人工 /stop 后的说明文字不能再被隐式当成 steer 指令执行。"""
    bot = _make_bot()
    event = _make_event(text="/stop 这是说明，不要自动续跑")

    with (
        patch("relay.stopping.handle_stop_command", new_callable=AsyncMock, return_value="已发送停止请求") as stop,
        patch("relay.followups._deliver_followup", new_callable=AsyncMock) as followup,
        patch("relay.messages.process_message", new_callable=AsyncMock) as proc,
    ):
        await handle_message_async(bot, event)

    stop.assert_awaited_once_with(bot, "ou_user_1", "ou_user_1")
    followup.assert_not_awaited()
    proc.assert_not_awaited()
    bot.feishu.send_card_to_user.assert_awaited_once()
    content = bot.feishu.send_card_to_user.await_args.kwargs["content"]
    assert "不会自动执行" in content


async def test_group_stop_ignores_mentions_for_other_bot(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_a"}, bot_open_id="ou_this_bot")
    bot.active_runs.get_run.return_value = None
    other = _make_mention(key="@Other", open_id="ou_other_bot")
    event = _make_event(chat_id="oc_a", chat_type="group", text="/stop @Other", mentions=[other])
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)

    proc.assert_not_awaited()
    bot.feishu.reply_card.assert_not_awaited()


async def test_group_stop_handles_current_bot_mention(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_a"}, bot_open_id="ou_this_bot")
    bot.active_runs.get_run.return_value = None
    self_mention = _make_mention(key="@This", open_id="ou_this_bot")
    event = _make_event(chat_id="oc_a", chat_type="group", text="/stop @This", mentions=[self_mention])
    with patch("relay.messages.process_message", new_callable=AsyncMock) as proc:
        await handle_message_async(bot, event)

    proc.assert_not_awaited()
    bot.feishu.reply_card.assert_awaited()


async def test_group_restart_ignores_other_bot_mention(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_a"}, bot_open_id="ou_this_bot")
    other = _make_mention(key="@Other", open_id="ou_other_bot")
    event = _make_event(chat_id="oc_a", chat_type="group", text="/restart @Other", mentions=[other])

    with patch("relay.restarting.handle_restart_request", new_callable=AsyncMock) as restart:
        await handle_message_async(bot, event)

    restart.assert_not_awaited()


async def test_group_restart_handles_current_bot_mention(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_a"}, bot_open_id="ou_this_bot")
    mention = _make_mention(key="@This", open_id="ou_this_bot")
    event = _make_event(chat_id="oc_a", chat_type="group", text="/restart @This", mentions=[mention])

    with patch("relay.restarting.handle_restart_request", new_callable=AsyncMock) as restart:
        await handle_message_async(bot, event)

    restart.assert_awaited_once_with(bot, "ou_user_1", True, "om_msg_1")


async def test_restart_with_args_uses_safe_dispatcher_path(isolated_sessions):
    bot = _make_bot()
    event = _make_event(text="/restart now")

    with (
        patch("relay.restarting.handle_restart_request", new_callable=AsyncMock) as restart,
        patch("relay.messages.process_message", new_callable=AsyncMock) as process,
    ):
        await handle_message_async(bot, event)

    restart.assert_awaited_once_with(bot, "ou_user_1", False, "om_msg_1")
    process.assert_not_awaited()


# ── per-chat 锁 ─────────────────────────────────────────────


async def test_locks_are_per_chat(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_a", "oc_b"})
    ma = _make_mention()
    mb = _make_mention()
    event_a = _make_event(chat_id="oc_a", chat_type="group", text="@_u hi a", mentions=[ma], message_id="m_a")
    event_b = _make_event(chat_id="oc_b", chat_type="group", text="@_u hi b", mentions=[mb], message_id="m_b")
    with patch("relay.messages.process_message", new_callable=AsyncMock):
        await asyncio.gather(handle_message_async(bot, event_a), handle_message_async(bot, event_b))
    assert "oc_a" in bot.chat_locks
    assert "oc_b" in bot.chat_locks
    assert bot.chat_locks["oc_a"] is not bot.chat_locks["oc_b"]


async def test_same_chat_uses_same_lock(isolated_sessions):
    bot = _make_bot(allowed_groups={"oc_a"})
    m1 = _make_mention()
    m2 = _make_mention()
    e1 = _make_event(chat_id="oc_a", chat_type="group", text="@_u 1", mentions=[m1], message_id="m_1")
    e2 = _make_event(chat_id="oc_a", chat_type="group", text="@_u 2", mentions=[m2], message_id="m_2")
    with patch("relay.messages.process_message", new_callable=AsyncMock):
        await asyncio.gather(handle_message_async(bot, e1), handle_message_async(bot, e2))
    assert bot.chat_locks["oc_a"].locked() is False  # 处理完释放


# ── session 隔离 ────────────────────────────────────────────


async def test_session_isolated_private_vs_group(isolated_sessions):
    """同一 user 在私聊和群聊用的是不同 session。"""
    bot = _make_bot(allowed_groups={"oc_x"})
    store = bot.store
    user = "ou_u_1"
    chat_p = user  # 私聊 chat_id 等于 user_id
    chat_g = "oc_x"

    await store.set_cwd(user, chat_p, "/tmp/private")
    await store.set_cwd(user, chat_g, "/tmp/group")

    s_p = await store.get_current(user, chat_p)
    s_g = await store.get_current(user, chat_g)

    assert s_p.cwd == "/tmp/private"
    assert s_g.cwd == "/tmp/group"


# ── extract_chat_info ───────────────────────────────────────


def test_extract_chat_info_thread_compound_key():
    """话题群消息：chat_id = chat_id_raw + ':' + thread_id"""
    from dispatcher import extract_chat_info

    ev = _make_event(chat_id="oc_court", chat_type="group", thread_id="omt_t1", mentions=[_make_mention()])
    _user_id, chat_id, is_group, raw_chat_id, thread_id = extract_chat_info(ev)
    assert chat_id == "oc_court:omt_t1"
    assert raw_chat_id == "oc_court"
    assert thread_id == "omt_t1"
    assert is_group is True


# ── /fable /opus /sonnet /haiku 快捷指令：切模型 + 直接执行 ────────────────


async def test_model_shortcut_with_prompt_switches_and_runs(isolated_sessions):
    """`/opus 帮我查一下数据库`：不回"已切换"卡片，切完模型把后面的指令当普通消息跑，
    且沿用当前 session（不重开）。"""
    bot = _make_bot()
    bot.feishu.send_card_to_user.return_value = "card_1"
    await bot.store.on_claude_response("ou_user_1", "ou_user_1", "sid-keep", "earlier")
    event = _make_event(text="/opus 帮我查一下数据库 orders 表")

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_awaited_once()
    assert run.await_args.args[4] == "帮我查一下数据库 orders 表"
    session = run.await_args.args[6]  # (bot, uid, cid, is_group, text, card_id, session, notify_id)
    assert session.model == "opus[1m]"
    assert session.session_id == "sid-keep"
    assert run.await_args.kwargs["preview_text"] == "帮我查一下数据库 orders 表"


async def test_bare_model_shortcut_only_switches(isolated_sessions):
    bot = _make_bot()
    event = _make_event(text="/fable")

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_not_awaited()
    bot.feishu.send_card_to_user.assert_awaited_once()
    assert "fable[1m]" in bot.feishu.send_card_to_user.await_args.kwargs["content"]
    cur = await bot.store.get_current("ou_user_1", "ou_user_1")
    assert cur.model == "fable[1m]"


async def test_model_shortcut_refused_on_non_claude_runner(isolated_sessions):
    """runner 由 profile 钉死，codex bot 上 `/opus xxx` 明确拒绝、指令不执行。"""
    bot = _make_bot()
    bot.store = SessionStore(profile="codexbot", default_runner="codex", default_model="gpt-5.1-codex")
    event = _make_event(text="/opus 帮我查一下")

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_not_awaited()
    bot.feishu.send_card_to_user.assert_awaited_once()
    content = bot.feishu.send_card_to_user.await_args.kwargs["content"]
    assert content.startswith("❌") and "codex" in content and "没有执行" in content
    cur = await bot.store.get_current("ou_user_1", "ou_user_1")
    assert cur.model == "gpt-5.1-codex"


async def test_flash_shortcut_on_agy_with_prompt_switches_and_runs(isolated_sessions):
    """agy bot 上 `/flash 帮我查一下`：切到 3.8 Flash、沿用当前会话、把指令当普通消息跑。"""
    bot = _make_bot()
    bot.store = SessionStore(profile="agybot", default_runner="agy", default_model="gemini-4-neon")
    bot.feishu.send_card_to_user.return_value = "card_1"
    await bot.store.on_claude_response("ou_user_1", "ou_user_1", "agy-conv-keep", "earlier")
    event = _make_event(text="/flash 帮我查一下数据库 orders 表")

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_awaited_once()
    assert run.await_args.args[4] == "帮我查一下数据库 orders 表"
    session = run.await_args.args[6]
    assert session.model == "gemini-3.8-flash"
    assert session.session_id == "agy-conv-keep"


async def test_flash_shortcut_refused_on_claude_runner(isolated_sessions):
    bot = _make_bot()
    event = _make_event(text="/flash 帮我查一下")

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_not_awaited()
    content = bot.feishu.send_card_to_user.await_args.kwargs["content"]
    assert content.startswith("❌") and "agy runner" in content and "没有执行" in content


# ── /low … /max 快捷指令：切推理强度 + 直接执行 ────────────────────────────


async def test_effort_shortcut_with_prompt_switches_and_runs(isolated_sessions):
    """`/max 帮我查一下`：不回"已切换"卡片，切完档位把后面的指令当普通消息跑，沿用 session。"""
    bot = _make_bot()
    bot.feishu.send_card_to_user.return_value = "card_1"
    await bot.store.on_claude_response("ou_user_1", "ou_user_1", "sid-keep", "earlier")
    event = _make_event(text="/max 帮我查一下数据库 orders 表")

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_awaited_once()
    assert run.await_args.args[4] == "帮我查一下数据库 orders 表"
    session = run.await_args.args[6]
    assert session.effort == "max"
    assert session.session_id == "sid-keep"
    assert run.await_args.kwargs["preview_text"] == "帮我查一下数据库 orders 表"


async def test_bare_effort_shortcut_only_switches(isolated_sessions):
    bot = _make_bot()
    event = _make_event(text="/low")

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_not_awaited()
    bot.feishu.send_card_to_user.assert_awaited_once()
    assert "`low`" in bot.feishu.send_card_to_user.await_args.kwargs["content"]
    cur = await bot.store.get_current("ou_user_1", "ou_user_1")
    assert cur.effort == "low"


async def test_effort_shortcut_refused_when_runner_lacks_level(isolated_sessions):
    """agy 没有 max 档：`/max xxx` 明确拒绝、指令不执行、档位不变。"""
    bot = _make_bot()
    bot.store = SessionStore(profile="agybot", default_runner="agy", default_model="gemini-3.8-flash")
    event = _make_event(text="/max 帮我查一下")

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_not_awaited()
    bot.feishu.send_card_to_user.assert_awaited_once()
    content = bot.feishu.send_card_to_user.await_args.kwargs["content"]
    assert content.startswith("❌") and "agy" in content and "没有执行" in content
    cur = await bot.store.get_current("ou_user_1", "ou_user_1")
    assert cur.effort is None


# ── 带图富文本 / 带说明的文件里的快捷指令 ─────────────────────────────────


def _make_post_event(lines: list, *, image_key: str = "img_k1"):
    """一条 Lark post：每个元素是一行，str=文字，None=图片。"""
    content = []
    for ln in lines:
        if ln is None:
            content.append([{"tag": "img", "image_key": image_key}])
        else:
            content.append([{"tag": "text", "text": ln}])
    ev = _make_event(message_type="post")
    ev.event.message.content = json.dumps({"title": "", "content": content})
    return ev


async def test_effort_shortcut_in_post_with_image(isolated_sessions):
    """`/low` + 截图 + 一句话（11-05 实测）：要切到 low 再跑，不能被图片包装吞掉命令。"""
    bot = _make_bot()
    bot.feishu.download_image.return_value = "/tmp/feishu-image-x.jpg"
    event = _make_post_event(["/low", None, "给我本地 macbook ip加白"])

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_awaited_once()
    prompt = run.await_args.args[4]
    assert prompt.startswith("[用户发送了富文本消息，含 1 张图片]")
    assert "/low" not in prompt
    assert "给我本地 macbook ip加白" in prompt and "/tmp/feishu-image-x.jpg" in prompt
    assert run.await_args.args[6].effort == "low"
    assert run.await_args.kwargs["preview_text"] == "[图片]\n给我本地 macbook ip加白"


async def test_bare_shortcut_with_only_image_runs_image(isolated_sessions):
    """只有 `/opus` + 一张图：切模型并分析这张图（不是只切不跑）。"""
    bot = _make_bot()
    bot.feishu.download_image.return_value = "/tmp/feishu-image-y.jpg"
    event = _make_post_event(["/opus", None])

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_awaited_once()
    assert "/tmp/feishu-image-y.jpg" in run.await_args.args[4]
    assert run.await_args.args[6].model.startswith("opus")


async def test_post_with_image_without_shortcut_unchanged(isolated_sessions):
    bot = _make_bot()
    bot.feishu.download_image.return_value = "/tmp/feishu-image-z.jpg"
    event = _make_post_event(["这个不会是 /low 吗", None])

    with patch("relay.run_entry.run_and_display", new_callable=AsyncMock) as run:
        await messages.process_message(bot, "ou_user_1", "ou_user_1", False, "", event.event.message)

    run.assert_awaited_once()
    assert "文字内容：这个不会是 /low 吗" in run.await_args.args[4]
    assert run.await_args.args[6].effort is None


def test_split_run_shortcut():
    assert messages._split_run_shortcut("/max 查一下") == ("/max ", "查一下")
    assert messages._split_run_shortcut("/flash\n[图片]\n看看") == ("/flash ", "[图片]\n看看")
    assert messages._split_run_shortcut("/LOW\n[图片]\n看看") == ("/low ", "[图片]\n看看")
    assert messages._split_run_shortcut("/effort low") == ("", "/effort low")
    assert messages._split_run_shortcut("普通的话") == ("", "普通的话")
    assert messages._split_run_shortcut("") == ("", "")
