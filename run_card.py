"""任务的占位卡（「⏳ 思考中...」）：和拉上下文同时发，不跑了就把话写在这张卡上。

以前是拉完话题历史、下完附件才发占位卡，用户发完消息先看着空白等（平常约 1 秒，带附件时到
10 秒）。现在先发卡。代价是有两种情况卡发了却不用跑（只 @ 没正文、又读不到前面的消息），这时
把提示写在这张卡上，不能让它一直停在「思考中」。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import bg_tasks
import card_ui
import pending_start
from log_util import log


async def open_card(send: Callable[[], Awaitable[str]]) -> str:
    """发占位卡片。重启后接着跑的任务沿用原来那张，不再多发一张。"""
    pending_start.begin()
    rec = pending_start.current()
    if rec is not None and rec.get("replay") and rec.get("card_msg_id"):
        return rec["card_msg_id"]
    with pending_start.busy():
        card_msg_id = await send()
    pending_start.update(card_msg_id=card_msg_id)
    return card_msg_id


def open_early(bot: Any, user_id: str, is_group: bool, message_id: str) -> asyncio.Task[str]:
    """马上开始发，不等结果。await 它拿 card_msg_id，没发成就抛那个异常。"""
    return bg_tasks.spawn(open_for(bot, user_id, is_group, message_id), name="run-card")


async def open_for(bot: Any, user_id: str, is_group: bool, message_id: str) -> str:
    """群里回复那条消息，私聊直接发。"""
    if is_group:
        return await open_card(lambda: bot.feishu.reply_card(message_id, loading=True))
    return await open_card(lambda: bot.feishu.send_card_to_user(user_id, loading=True))


async def tell_instead(bot: Any, message_id: str, card: asyncio.Task[str] | None, content: str) -> None:
    """这条不跑了，只回一句话：占位卡发了就改它，没发（没发成、改不动）就另回一张。不抛异常。"""
    if card is not None:
        try:
            await bot.feishu.update_card_final(await card, content)
            return
        except Exception as e:
            log(bot.profile.name, "card", "warn", f"提示没写上占位卡，另发一张: {type(e).__name__}: {e}")
    try:
        await bot.feishu.reply_card(message_id, content=content, loading=False)
    except Exception:
        pass


async def show_stopped(bot: Any, card: asyncio.Task[str] | str) -> None:
    """还没开跑就被 /stop 了：写在占位卡上（还在路上就等它到）。不抛异常。"""
    text = "⏹ **任务已被停止**（还没开始执行）"
    try:
        card_msg_id = card if isinstance(card, str) else await card
        shown = card_ui.card(card_ui.md(text), head=card_ui.header("stopped"), summary="⏹ 已停止")
        await bot.feishu.update_card_final(card_msg_id, text, card=shown)
    except Exception as e:
        log(bot.profile.name, "stop", "warn", f"停止卡没写上: {type(e).__name__}: {e}")
