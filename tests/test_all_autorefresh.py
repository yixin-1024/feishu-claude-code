"""/all 卡自动刷新（yixin 2026-12-06）：「我和运营的最后一条 /all 的回复改成每 3 分钟
自动刷新一次，只定时刷新我和运营的最后一条 /all 即可」。

- 只跟 .env 里点了名的人（<PREFIX>_ALL_AUTO_REFRESH_OPEN_IDS）、只跟私聊、每人只跟最后一条；
- 到点原地重跑 /all 写回那张卡，和卡上按钮点出来的刷新排队，不互相盖；
- 跟的是哪张卡落盘，重启后接着刷；过了 14 天或连续失败太多轮就不再跟。
"""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import all_autorefresh as aar
import card_security
import commands
from relay import card_actions, command_cards

OWNER = "ou_owner"
T0 = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv("MAIN_ALL_AUTO_REFRESH_OPEN_IDS", OWNER)
    aar._last.clear()
    aar._fails.clear()
    yield
    aar._last.clear()
    aar._fails.clear()


def _bot(name="main"):
    return SimpleNamespace(
        profile=SimpleNamespace(name=name),
        store=object(),
        feishu=SimpleNamespace(update_card_with_buttons=AsyncMock(), update_card=AsyncMock()),
    )


def _recorder(fail=None):
    calls = []

    async def refresh(bot, user_id, message_id):
        calls.append((bot.profile.name, user_id, message_id))
        if fail:
            raise fail

    return calls, refresh


# ── 跟谁、跟哪张 ─────────────────────────────────────────────


def test_default_interval_is_three_minutes_and_can_be_turned_off(monkeypatch):
    assert aar.interval_sec() == 180
    monkeypatch.setenv("ALL_AUTO_REFRESH_SEC", "600")
    assert aar.interval_sec() == 600
    monkeypatch.setenv("ALL_AUTO_REFRESH_SEC", "5")
    assert aar.interval_sec() == aar.MIN_INTERVAL_SEC, "别让手滑的配置把额度探测刷爆"
    monkeypatch.setenv("ALL_AUTO_REFRESH_SEC", "0")
    assert aar.interval_sec() == 0
    assert not aar.enabled_for("main", OWNER)
    assert aar.configured_profiles(["main"]) == []
    monkeypatch.setenv("ALL_AUTO_REFRESH_SEC", "abc")
    assert aar.interval_sec() == 180


def test_only_named_users_on_named_profiles_are_tracked():
    assert aar.track("main", OWNER, "om_1", now=T0) is True
    assert aar.track("main", "ou_someone_else", "om_2", now=T0) is False
    assert aar.track("research", OWNER, "om_3", now=T0) is False, "同一个人在别的 bot 上不跟"
    assert aar.track("main", OWNER, "", now=T0) is False
    assert aar.tracked() == {f"main:{OWNER}": {"message_id": "om_1", "sent_at": int(T0)}}
    assert aar.configured_profiles(["main", "research"]) == ["main"]


def test_a_new_all_replaces_the_previous_card():
    aar.track("main", OWNER, "om_old", now=T0)
    aar.track("main", OWNER, "om_new", now=T0 + 60)
    assert aar.tracked()[f"main:{OWNER}"]["message_id"] == "om_new"
    assert "om_old" not in aar._last

    calls, refresh = _recorder()
    asyncio.run(aar.refresh_due({"main": _bot()}, refresh, now=T0 + 60 + 180))
    assert calls == [("main", OWNER, "om_new")], "旧卡不再刷"


def test_state_survives_restart(tmp_path):
    aar.track("main", OWNER, "om_1", now=T0)
    assert json.load(open(os.environ["CC_LARK_ALL_AUTOREFRESH_STORE"])) == aar.tracked()
    aar._last.clear()  # 进程重启：内存里的计时没了，落盘的还在

    calls, refresh = _recorder()
    assert asyncio.run(aar.refresh_due({"main": _bot()}, refresh, now=T0 + 5)) == 1
    assert calls == [("main", OWNER, "om_1")], "重启后第一轮就补刷"


# ── 什么时候刷 ───────────────────────────────────────────────


def test_refreshes_every_interval_not_every_tick():
    aar.track("main", OWNER, "om_1", now=T0)
    calls, refresh = _recorder()
    bots = {"main": _bot()}

    async def ticks():
        for dt in (15, 100, 179, 180, 195, 359, 360, 375):
            await aar.refresh_due(bots, refresh, now=T0 + dt)

    asyncio.run(ticks())
    assert len(calls) == 2, "刚发出来的不立刻刷；之后每 180 秒一次"


def test_nothing_happens_when_off_or_profile_missing(monkeypatch):
    aar.track("main", OWNER, "om_1", now=T0)
    calls, refresh = _recorder()
    assert asyncio.run(aar.refresh_due({}, refresh, now=T0 + 999)) == 0

    monkeypatch.setenv("MAIN_ALL_AUTO_REFRESH_OPEN_IDS", "")
    assert asyncio.run(aar.refresh_due({"main": _bot()}, refresh, now=T0 + 999)) == 0
    assert calls == []
    assert aar.tracked(), "名单里拿掉只是停刷，记录留着"

    monkeypatch.setenv("MAIN_ALL_AUTO_REFRESH_OPEN_IDS", OWNER)
    monkeypatch.setenv("ALL_AUTO_REFRESH_SEC", "0")
    assert asyncio.run(aar.refresh_due({"main": _bot()}, refresh, now=T0 + 999)) == 0
    assert calls == []


def test_card_older_than_14_days_is_dropped_without_trying():
    aar.track("main", OWNER, "om_1", now=T0)
    calls, refresh = _recorder()
    asyncio.run(aar.refresh_due({"main": _bot()}, refresh, now=T0 + 14 * 86400))
    assert calls == [] and aar.tracked() == {}


def test_failures_are_retried_then_dropped():
    aar.track("main", OWNER, "om_1", now=T0)
    calls, refresh = _recorder(fail=RuntimeError("patch 卡片失败: 230099"))
    bots = {"main": _bot()}

    async def rounds(n, start):
        for i in range(n):
            await aar.refresh_due(bots, refresh, now=T0 + 180 * (start + i))

    asyncio.run(rounds(aar.MAX_FAILS - 1, 1))
    assert len(calls) == aar.MAX_FAILS - 1 and aar.tracked(), "一时失败接着试"
    asyncio.run(rounds(1, aar.MAX_FAILS))
    assert aar.tracked() == {}, "一直失败就别再跟了"


def test_a_success_resets_the_failure_count():
    aar.track("main", OWNER, "om_1", now=T0)
    bots = {"main": _bot()}
    _, bad = _recorder(fail=RuntimeError("timeout"))
    _, good = _recorder()

    async def run():
        for i in range(1, aar.MAX_FAILS):
            await aar.refresh_due(bots, bad, now=T0 + 180 * i)
        await aar.refresh_due(bots, good, now=T0 + 180 * aar.MAX_FAILS)
        await aar.refresh_due(bots, bad, now=T0 + 180 * (aar.MAX_FAILS + 1))

    asyncio.run(run())
    assert aar.tracked() and aar._fails == {"om_1": 1}


def test_card_replaced_mid_refresh_keeps_the_new_one():
    """旧卡正刷到一半（而且失败了），这人又发了一次 /all：记录是新卡的，不能被旧卡的失败删掉。"""
    aar.track("main", OWNER, "om_old", now=T0)
    aar._fails["om_old"] = aar.MAX_FAILS - 1

    async def refresh(bot, user_id, message_id):
        aar.track("main", OWNER, "om_new", now=T0 + 181)
        raise RuntimeError("boom")

    asyncio.run(aar.refresh_due({"main": _bot()}, refresh, now=T0 + 180))
    assert aar.tracked()[f"main:{OWNER}"]["message_id"] == "om_new"


# ── dispatcher 接线 ──────────────────────────────────────────

ALL_REPLY = {
    "text": "📊 **Claude 用量**\n\n剩余 **31%**",
    "buttons": [{"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/all", "cid": OWNER}}],
    "after": "🖥️ **服务器状态**",
    "corner": "12-06 14:38:35 刷新",
}


def _reply():
    return json.loads(json.dumps(ALL_REPLY))


async def test_all_sent_in_p2p_is_tracked_but_not_in_groups_or_other_commands(monkeypatch):
    bot = _bot()
    monkeypatch.setattr(commands, "handle_command", AsyncMock(side_effect=lambda *a, **k: _reply()))
    monkeypatch.setattr(command_cards, "send_command_reply", AsyncMock(return_value="om_card"))

    await command_cards.run_lock_free_command(bot, OWNER, "oc_group:omt_1", True, "all", "", "om_msg")
    await command_cards.run_lock_free_command(bot, OWNER, OWNER, False, "usage", "", "om_msg")
    assert aar.tracked() == {}

    await command_cards.run_lock_free_command(bot, OWNER, OWNER, False, "all", "", "om_msg")
    assert aar.tracked()[f"main:{OWNER}"]["message_id"] == "om_card"


async def test_failed_send_is_not_tracked(monkeypatch):
    bot = _bot()
    monkeypatch.setattr(commands, "handle_command", AsyncMock(side_effect=lambda *a, **k: _reply()))
    monkeypatch.setattr(command_cards, "send_command_reply", AsyncMock(side_effect=RuntimeError("x")))
    await command_cards.run_lock_free_command(bot, OWNER, OWNER, False, "all", "", "om_msg")
    assert aar.tracked() == {}


async def test_refresh_all_card_reruns_all_as_p2p_and_patches_in_place(monkeypatch):
    bot = _bot()
    handle = AsyncMock(side_effect=lambda *a, **k: _reply())
    monkeypatch.setattr(commands, "handle_command", handle)
    monkeypatch.setattr(card_security, "card_action_allowed", lambda profile, uid, cid: True)

    await card_actions.refresh_all_card(bot, OWNER, "om_card")

    assert handle.await_args.args[:4] == ("all", "", OWNER, OWNER), "私聊的会话键就是 open_id"
    args, kwargs = bot.feishu.update_card_with_buttons.await_args
    assert args[0] == "om_card" and args[1] == ALL_REPLY["text"]
    assert kwargs["corner"] == ALL_REPLY["corner"] and kwargs["after"] == ALL_REPLY["after"]
    btn = args[2][0]["value"]
    assert btn["_cc_uid"] == OWNER and btn["profile"] == "main", "刷出来的按钮照样能点"


async def test_refresh_all_card_raises_so_the_loop_can_count_failures(monkeypatch):
    bot = _bot()
    monkeypatch.setattr(commands, "handle_command", AsyncMock(side_effect=lambda *a, **k: _reply()))
    monkeypatch.setattr(card_security, "card_action_allowed", lambda profile, uid, cid: True)
    bot.feishu.update_card_with_buttons.side_effect = RuntimeError("patch 卡片失败")
    with pytest.raises(RuntimeError):
        await card_actions.refresh_all_card(bot, OWNER, "om_card")


async def test_refresh_all_card_stops_for_someone_removed_from_the_allowlist(monkeypatch):
    bot = _bot()
    handle = AsyncMock()
    monkeypatch.setattr(commands, "handle_command", handle)
    monkeypatch.setattr(card_security, "card_action_allowed", lambda profile, uid, cid: False)
    with pytest.raises(PermissionError):
        await card_actions.refresh_all_card(bot, OWNER, "om_card")
    handle.assert_not_awaited()
    bot.feishu.update_card_with_buttons.assert_not_awaited()


async def test_button_click_and_auto_refresh_do_not_overwrite_each_other(monkeypatch):
    """自动刷新算到一半时点了卡上的「切号」：点的那次必须排在后面算、后面写，
    不然自动刷新的旧结果晚到一步，会把刚切的号盖回去。"""
    bot = _bot()
    monkeypatch.setattr(card_security, "card_action_allowed", lambda profile, uid, cid: True)
    gate = asyncio.Event()
    order = []

    async def handle(cmd, args, *a, **k):
        order.append(f"start:{args or 'auto'}")
        if not args:
            await gate.wait()
        order.append(f"end:{args or 'auto'}")
        return _reply()

    monkeypatch.setattr(commands, "handle_command", handle)

    auto = asyncio.create_task(card_actions.refresh_all_card(bot, OWNER, "om_card"))
    await asyncio.sleep(0)
    click = asyncio.create_task(card_actions.handle_menu_command(bot, OWNER, OWNER, "/all switch M1", "om_card"))
    await asyncio.sleep(0)
    assert order == ["start:auto"], "自动刷新没写完之前，点的那次不开始算"
    gate.set()
    await asyncio.gather(auto, click)
    assert order == ["start:auto", "end:auto", "start:switch M1", "end:switch M1"]
    assert bot.feishu.update_card_with_buttons.await_count == 2


async def test_menu_command_on_other_cards_is_unchanged(monkeypatch):
    bot = _bot()
    monkeypatch.setattr(commands, "handle_command", AsyncMock(return_value="纯文本结果"))
    await card_actions.handle_menu_command(bot, OWNER, OWNER, "/status", "om_card")
    bot.feishu.update_card.assert_awaited_once_with("om_card", "纯文本结果")

    bot.feishu.update_card.side_effect = RuntimeError("patch 失败")
    await card_actions.handle_menu_command(bot, OWNER, OWNER, "/status", "om_card")  # 只记日志，不抛
