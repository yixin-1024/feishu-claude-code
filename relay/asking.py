"""agent 问用户问题（AskUserQuestion）→ 发一张提问卡，等用户点选或打字回答（见 ask_user.py）。"""

from __future__ import annotations

import asyncio
import time

import ask_user
from feishu_client import _err_desc
from relay import live_card, run_state


async def _send_card(run: run_state.Run, ask) -> bool:
    card, text = ask_user.question_card(ask), ask_user.question_text(ask)
    try:
        if run.is_group and run.notify_msg_id:
            ask.card_msg_id = await run.bot.feishu.reply_rich_card(run.notify_msg_id, card, text)
        else:
            ask.card_msg_id = await run.bot.feishu.send_rich_card_to_user(run.user_id, card, text)
    except Exception as e:
        run.log("ask", "error", f"提问卡发送失败: {_err_desc(e)}")
        ask_user.discard(ask.ask_id)
        return False
    return True


async def _close_card(run: run_state.Run, ask, card: dict, text: str, state: str) -> None:
    try:
        await run.bot.feishu.update_card(ask.card_msg_id, text, card=card)
    except Exception as e:
        run.log("ask", "warn", f"提问卡标{state}失败: {_err_desc(e)}")


async def _wait_answers(run: run_state.Run, ask) -> dict | None:
    """等到有人回答、超时或任务结束。没等到就把提问卡标成失效。"""
    answers: dict | None = None
    reason = ""
    try:
        answers = await asyncio.wait_for(asyncio.shield(ask.future), ask_user.ask_timeout())
    except TimeoutError:
        reason = f"⌛ {int(ask_user.ask_timeout() // 60)} 分钟没人回答，AI 先把问题写进回复里了。"
    except asyncio.CancelledError:
        reason = "⌛ 任务已经结束，这个问题失效了。"
        raise
    finally:
        ask_user.discard(ask.ask_id)
        run.active_run.pending_ask = ""
        if answers is None:
            await _close_card(run, ask, *ask_user.expired_card(ask, reason or "⌛ 这个问题失效了。"), "失效")
    return answers


async def ask(card: live_card.LiveCard, inp: dict) -> dict | None:
    """给 runner 的回调：返回用户的回答；None = 没问成 / 没人答，让模型改用文字问。"""
    run = card.run
    questions = ask_user.normalize_questions(inp)
    if not questions or run.stopping():
        return None
    pending = ask_user.create(questions, user_id=run.user_id, chat_id=run.chat_id, profile=run.bot.profile.name)
    if not await _send_card(run, pending):
        return None
    run.log("ask", "info", f"AskUserQuestion → 提问卡 {pending.card_msg_id[:14]} 共 {len(questions)} 题")
    run.active_run.pending_ask = pending.ask_id
    run.shown.accumulated += "\n\n❓ **等你回答**（问题在下面那张卡片里，也可以直接在话题里打字回答）\n\n"
    run.shown.last_output_ts = time.time()
    await card.changed()
    answers = await _wait_answers(run, pending)
    if answers is None:
        run.log("ask", "info", "提问超时没人回答，回 deny 让模型改用文字问")
        return None
    await _close_card(run, pending, *ask_user.answered_card(pending, answers), "已回答")
    run.log("ask", "info", f"提问已回答 via={pending.answered_via} {ask_user.answers_brief(answers, 60)!r}")
    run.shown.accumulated += f"✅ **你的回答：** {ask_user.answers_brief(answers, 200)}\n\n"
    run.shown.last_output_ts = time.time()
    await card.changed()
    return answers
