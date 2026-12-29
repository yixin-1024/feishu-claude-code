"""任务在跑时又来一条消息：插话、`!` 打断改道、撤回插话，插不进去就排队。"""

from __future__ import annotations

import asyncio
import json
import re
from collections import OrderedDict

import ask_user
import pending_start
import run_control
from bot_instance import BotInstance
from feishu_client import _err_desc
from feishu_post import parse_post_content, strip_lark_mentions
from log_util import log
from relay import messages, run_text, stopping, tool_trace


async def reply_queued_notice(bot: BotInstance, message_id: str) -> None:
    try:
        await bot.feishu.reply_text(
            message_id,
            # 纯文本通道（Lark 这条不过 markdown），别加反引号
            "📬 前面还有任务在跑，排队中（/stop 可打断；/status、/usage 这类只读命令不用排队，随时可发）",
        )
    except Exception:
        pass


# ── 运行中插话 ────────────────────────────────────────────────────────────
# 话题里任务在跑时又来一条消息：claude print 后端开了 CLAUDE_PRINT_STREAM_INPUT、codex 走
# app-server 传输（turn/steer）、pi 走 rpc 传输（见 pi_rpc.py）、或 agy 走 acp 传输（见 agy_acp.py）时，
# 直接写进正在跑的进程，不再排队等整个任务结束（实测见 claude_runner.RunInput）。
_STEER_MARKS = ("!", "！")
_INJECT_FRAME = (
    "【任务进行中 · 用户追加的消息】你正在做上面的任务时，用户在话题里又发了下面这条。"
    "是补充或修正就据此调整后接着做；是新问题就先简短回答，再接着做原来的任务。\n\n"
)
STEER_FRAME = (
    "【用户打断了你正在做的事】上一步已被中止（正在跑的命令可能只执行了一部分，必要时先核实）。"
    "请改按下面的新指令继续，不要重复已经做过的写操作 / 命令 / 文件改动：\n\n"
)


def _raw_text_of(msg, is_group: bool) -> str:
    """text / post 消息去掉 @ 后的文字，只用来判断是不是命令、是不是 ! 开头。"""
    try:
        if msg.message_type == "text":
            t = json.loads(msg.content).get("text", "")
        elif msg.message_type == "post":
            t = parse_post_content(msg.content)
        else:
            return ""
    except Exception:
        return ""
    if is_group:
        t = strip_lark_mentions(t, getattr(msg, "mentions", None))
    return (t or "").strip()


def _strip_steer_mark(text: str) -> str:
    """去掉开头的一个 ! / ！（连同后面的空白）。带图富文本的正文是「文字内容：！…」。"""
    t = (text or "").lstrip()
    if t[:1] in _STEER_MARKS:
        return t[1:].lstrip()
    return re.sub(r"(文字内容：)\s*[!！]\s*", r"\1", text or "", count=1)


# 插进运行中进程、还可能撤回的插话：飞书 message_id → (user_id, chat_id, 插话 uuid)。
# 用户在飞书里撤回这条消息时，据此把还在排队的那条从 CLI 队列里拿掉（cancel_async_message）。
_INJECTED_BY_MSG: OrderedDict[str, tuple[str, str, str]] = OrderedDict()
_INJECTED_KEEP = 500


def _remember_injection(message_id: str, user_id: str, chat_id: str, uid: str) -> None:
    if not message_id or not uid:
        return
    _INJECTED_BY_MSG[message_id] = (user_id, chat_id, uid)
    while len(_INJECTED_BY_MSG) > _INJECTED_KEEP:
        _INJECTED_BY_MSG.popitem(last=False)


async def handle_recall_async(bot: BotInstance, data) -> None:
    """飞书 im.message.recalled_v1：撤回的是一条还没送进模型的插话，就从队列里取消。"""
    tag = bot.profile.name
    try:
        message_id = str(getattr(data.event, "message_id", "") or "")
    except Exception:
        return
    hit = _INJECTED_BY_MSG.pop(message_id, None)
    if not hit:
        return
    user_id, chat_id, uid = hit
    run = bot.active_runs.get_run(user_id, chat_id)
    run_input = getattr(run, "input", None) if run is not None else None
    if run_input is None or not getattr(run_input, "open", False) or not hasattr(run_input, "cancel_queued"):
        log(tag, "inject", "info", f"撤回的插话 {message_id[:16]} 所在进程已收尾，不用取消")
        return
    try:
        cancelled = await run_input.cancel_queued(uid)
    except Exception as e:
        log(tag, "inject", "warn", f"取消撤回的插话失败 uid={uid[:8]}: {_err_desc(e)}")
        return
    log(
        tag, "inject", "info", f"撤回插话 uid={uid[:8]} → {'已从队列取消' if cancelled else '模型已经开始处理，撤不回'}"
    )
    if cancelled and getattr(run, "on_note", None) is not None:
        try:
            await run.on_note("↩️ **撤回了一条插话**（还没送进任务，已取消）")
        except Exception as e:
            log(tag, "inject", "warn", f"卡片标记撤回失败: {_err_desc(e)}")


async def _reply_quietly(bot: BotInstance, msg, text: str) -> None:
    try:
        await bot.feishu.reply_text(msg.message_id, text)
    except Exception:
        pass


async def inject_or_steer(
    bot: BotInstance, user_id: str, chat_id: str, is_group: bool, thread_id: str, msg, lock: asyncio.Lock
) -> bool:
    """话题里有任务在跑时的新消息。返回 True = 已处理，False = 照旧排队。

    - 普通消息：priority=next 写进正在跑的进程，当前这一步（工具调用）做完就送达。
    - 第一个字是 ! 或 ！：软中断当前这一轮，立刻按新指令接着跑（同进程、上下文不丢）。
      插不进进程（其他后端 / 没开 stream 输入 / 还在等并发额度）时，退回「停掉当前
      任务，再按新指令续跑」。
    先发的图片 / 文件照旧经话题上下文带进去（和正常一条消息一样走 messages.attach_thread_context）。
    """
    run = bot.active_runs.get_run(user_id, chat_id)
    if run is None or run.stop_requested:
        return False
    raw = _raw_text_of(msg, is_group)
    if raw.startswith("/"):
        return False  # 命令走原路径（排队后照常处理）
    steer = raw[:1] in _STEER_MARKS
    if not steer and await _answer_question(bot, run, msg, raw):
        return True
    run_input = getattr(run, "input", None)
    if not steer and not (run_input is not None and getattr(run_input, "open", False)):
        return False

    composed = await _compose(bot, user_id, chat_id, is_group, thread_id, msg, steer)
    if composed is None:
        return True
    text, preview_text = composed
    if not text.strip():
        await _reply_quietly(bot, msg, "ℹ️ 这条消息没有内容，也没有新的话题消息可读，没有插进任务。")
        return True

    # 判断和写入之间有好几次网络请求（下载附件、拉话题历史），进程可能已经收尾——重新取
    run = bot.active_runs.get_run(user_id, chat_id)
    if run is not None and not run.stop_requested and getattr(run, "input", None) is not None:
        body = run_text.turn_header(msg.message_id, user_id, thread_id=thread_id)
        body += (STEER_FRAME if steer else _INJECT_FRAME) + text
        if uid := await _write_into(bot, run, user_id, chat_id, msg, body, steer):
            log(
                bot.profile.name,
                "inject",
                "info",
                f"{'打断改道' if steer else '插话'}已写进运行中的进程 "
                f"uid={uid[:8]} len={len(text)} chat={chat_id[:24]}",
            )
            await _tell_injected(bot, run, msg, preview_text.strip() or "（没写字）", steer)
            return True
        log(bot.profile.name, "inject", "info", "进程正好在收尾，插不进去，改走排队")

    if steer and run is not None and not run.stop_requested:
        await _stop_for_steer(bot, user_id, chat_id)
        text = STEER_FRAME + text
    elif lock.locked():
        await reply_queued_notice(bot, msg.message_id)

    async with lock:
        try:
            await messages.start_agent_run(bot, user_id, chat_id, is_group, thread_id, msg, text, preview_text)
        except Exception as e:
            await messages.report_crash(bot, user_id, is_group, msg, e)
    return True


async def _answer_question(bot: BotInstance, run, msg, raw: str) -> bool:
    """模型正在等提问卡的回答：打的字直接当回答交给它（不当插话排队）。"""
    ask_id = getattr(run, "pending_ask", "")
    if not isinstance(ask_id, str) or not ask_id or not raw.strip():
        return False
    ask = ask_user.get(ask_id)
    if ask is None or not ask_user.resolve(ask, ask_user.answers_from_text(ask, raw.strip()), via="text"):
        return False
    pending_start.done()
    log(bot.profile.name, "ask", "info", f"用户在话题里打字回答了提问 len={len(raw.strip())}")
    await _reply_quietly(bot, msg, "✅ 收到，已作为对上面那个问题的回答交给 AI")
    return True


async def _compose(
    bot: BotInstance, user_id: str, chat_id: str, is_group: bool, thread_id: str, msg, steer: bool
) -> tuple[str, str] | None:
    """取正文、带上还没看过的话题 / 群消息。None = 不用再处理了。

    只 @ 没写字时，预览用带上的那几条里人说的话：先发几句、最后补一个 @ 是常见发法，
    卡片上要看得出插进去的是哪几句。
    """
    said: list[str] = []
    extracted = await messages.extract_message_text(bot, user_id, is_group, thread_id, msg)
    if extracted is None:
        return None
    text, preview_text = extracted
    if steer:
        text, preview_text = _strip_steer_mark(text), _strip_steer_mark(preview_text)
    if thread_id:
        text = await messages.attach_thread_context(bot, user_id, chat_id, thread_id, msg, text, said=said)
        if text is None:
            return None
    elif is_group:
        text = await messages.attach_chat_context(bot, chat_id, msg, text, said=said)
    return text, preview_text.strip() or " / ".join(said)


async def _write_into(bot: BotInstance, run, user_id: str, chat_id: str, msg, body: str, steer: bool) -> str:
    """写进正在跑的进程，返回这句话的 uid；空串 = 它正好在收尾，没写进去。"""
    # 先销登记再写：写进去的内容跟着进程走，重启后再重放一遍就重复了
    rec = pending_start.done()
    uid = await (run.input.steer(body) if steer else run.input.send(body, "next"))
    if not uid:
        pending_start.restore(rec)
        return ""
    if not steer:
        _remember_injection(msg.message_id, user_id, chat_id, uid)
    return uid


async def _tell_injected(bot: BotInstance, run, msg, said: str, steer: bool) -> None:
    if run.on_inject is not None:
        try:
            await run.on_inject(tool_trace.short_arg(said, 60), steer)
        except Exception as e:
            log(bot.profile.name, "inject", "warn", f"卡片标记插话失败: {_err_desc(e)}")
    await _reply_quietly(
        bot,
        msg,
        "⏹ 已打断当前任务，按这条新指令接着做"
        if steer
        else "📨 已插进正在执行的任务：当前这一步做完就处理，不用等整个任务结束",
    )


async def _stop_for_steer(bot: BotInstance, user_id: str, chat_id: str) -> None:
    """插不进进程：停掉当前任务，拿到锁后按新指令续跑（resume 同一会话）。"""
    tag = bot.profile.name
    log(tag, "inject", "info", f"! 打断：当前任务没有可写入的进程，停掉后续跑 chat={chat_id[:24]}")
    try:
        await run_control.stop_run(
            bot.active_runs, user_id, chat_id, on_stopped=lambda r: stopping.announce_stopped_run(bot, r)
        )
    except Exception as e:
        log(tag, "inject", "warn", f"停止当前任务失败: {_err_desc(e)}")
