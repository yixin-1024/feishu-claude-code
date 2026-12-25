"""收消息：去重 → 查权限 → 不用排队的命令当场答 → 其余插进在跑的任务，或排队后交给 relay。

一轮任务怎么跑、卡片怎么刷、按钮、派活、重启都在 relay/ 里，一个模块管一件事（见 docs/architecture.md）。
事件循环和 bot 表由 main 启动时经 configure() 传进来，放在 relay.shared。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import traceback

from lark_oapi.api.im.v1.model import P2ImMessageReceiveV1

import inbox_watcher
import pending_start
import user_acl
from bot_instance import BotInstance
from commands import is_lock_free_command, parse_command
from feishu_post import strip_lark_mentions
from log_util import log
from relay import command_cards, interject, messages, restarting, session_commands, shared, stopping


def configure(*, bot_loop: asyncio.AbstractEventLoop, bots: dict[str, BotInstance]) -> None:
    """main.py 启动时调一次。注入跨 profile 共享的 loop 和 bot 注册表。"""
    shared.bot_loop = bot_loop
    shared.bots = bots


# ── 事件去重 ─────────────────────────────────────────────────
# Lark 的事件是「至少一次」：没在 3 秒内确认的，按 15 秒、5 分钟、1 小时、6 小时的间隔重推，
# 最多 4 次；长连接断线重连也会补投。同一条 om_ 不能跑两遍，否则用户看到的就是"一条消息收到
# 两次回复"（2026-05-22 16:43：WS 断开 7 秒后同一事件复推 → 两次完整翻译 + 一次"排队中"）。
# 按 message_id 认（文档明说接收消息别用 event_id 去重），记的时间要盖过最长的那次间隔。
#
# dict 按最近一次见到的先后排，最早的在最前面，清理只看开头几个。所有 handler 都跑在同一个 bot_loop 上
# （runtime._on_message 用 run_coroutine_threadsafe 投递），单线程访问，不需要锁。
_SEEN_MSG_TTL_SEC = 7 * 3600
_SEEN_MSG_MAX = 20000  # 12-25 的量是 7 小时约 400 条
_seen_messages: dict[str, float] = {}


def _is_duplicate_event(message_id: str, profile_name: str = "") -> bool:
    """同一 profile 的同一 message_id 在 TTL 内重复送达返回 True。"""
    if not message_id:
        return False
    dedupe_key = f"{profile_name}:{message_id}" if profile_name else message_id
    now = time.time()
    while _seen_messages:
        oldest = next(iter(_seen_messages))
        if now - _seen_messages[oldest] <= _SEEN_MSG_TTL_SEC and len(_seen_messages) < _SEEN_MSG_MAX:
            break
        del _seen_messages[oldest]
    # 重推的那次也刷新时间：四次间隔加起来有 7 小时 5 分，从第一次算会漏掉最后一次
    seen = _seen_messages.pop(dedupe_key, None) is not None
    _seen_messages[dedupe_key] = now
    return seen


# ── 工具：从 lark event 解析消息字段 ────────────────────────


def extract_chat_info(event: P2ImMessageReceiveV1) -> tuple[str, str, bool, str, str]:
    """Returns: (user_id, chat_id, is_group, raw_chat_id, thread_id)"""
    sender = event.event.sender
    user_id = sender.sender_id.open_id

    message = event.event.message
    chat_type = message.chat_type
    chat_id_raw = message.chat_id
    thread_id = getattr(message, "thread_id", "") or ""

    is_group = chat_type == "group"
    if is_group:
        chat_id = f"{chat_id_raw}:{thread_id}" if thread_id else chat_id_raw
    else:
        chat_id = user_id

    return user_id, chat_id, is_group, chat_id_raw, thread_id


async def _is_current_bot_mentioned(bot: BotInstance, msg) -> bool:
    """Return True when a group message explicitly mentions this bot."""
    mentions = getattr(msg, "mentions", None) or []
    if not mentions:
        return False
    bot_open_id = await bot.feishu.get_bot_open_id()
    if not bot_open_id:
        return False
    return any(getattr(getattr(m, "id", None), "open_id", "") == bot_open_id for m in mentions)


# ── ACL 拒绝日志去重 ───────────────────────────────────────
# bot 常驻在几个不在白名单的群里，一周能刷 300 条「群不在白名单」；同一个群一小时只记一次。
_ACL_LOG_INTERVAL_SEC = 3600
_acl_log_last: dict[str, float] = {}
_acl_log_suppressed: dict[str, int] = {}


def _log_acl_group_skip(tag: str, raw_chat_id: str) -> None:
    now = time.time()
    last = _acl_log_last.get(raw_chat_id, 0.0)
    if now - last < _ACL_LOG_INTERVAL_SEC:
        _acl_log_suppressed[raw_chat_id] = _acl_log_suppressed.get(raw_chat_id, 0) + 1
        return
    suppressed = _acl_log_suppressed.pop(raw_chat_id, 0)
    _acl_log_last[raw_chat_id] = now
    extra = f"（过去 1h 另有 {suppressed} 条已省略）" if suppressed else ""
    log(tag, "acl", "info", f"群不在白名单 chat={raw_chat_id[:10]}...{extra}")


# ── 核心消息处理 ─────────────────────────────────────────────


async def handle_message_async(bot: BotInstance, event: P2ImMessageReceiveV1):  # noqa: C901
    """异步处理一条飞书消息"""
    msg = event.event.message
    tag = bot.profile.name
    log(tag, "msg", "info", f"收到消息 type={msg.message_type} chat={msg.chat_type}")

    user_id, chat_id, is_group, raw_chat_id, thread_id = extract_chat_info(event)
    log(
        tag,
        "msg",
        "info",
        f"user={user_id[:8]}... chat={raw_chat_id[:10]}... "
        f"thread={thread_id[:10] if thread_id else '-'} is_group={is_group}",
    )

    # ── WS at-least-once 去重：Lark WS 断线重连会把同一条 om_ 重投一次，
    # 直接当新消息处理会跑两遍 claude。在最前面（inbox / ACL / lock 之前）
    # 拦掉，重复事件完全无副作用。
    if _is_duplicate_event(msg.message_id, tag):
        log(tag, "msg", "info", f"重复事件忽略 mid={msg.message_id[:14]}... (WS at-least-once redelivery)")
        return

    # ── Inbox 旁路 hook（非阻塞）：把源群消息喂给 inbox_watcher 做派单判定。
    # 故意放在 ACL 之前 — 源群里别的人发的消息可能不在 allowlist，
    # 但 inbox 要看到。inbox_watcher.observe 内部静默 / 非阻塞，不影响主路径。
    try:
        inbox_watcher.observe(bot, event)
    except Exception as e:
        log(tag, "inbox", "warn", f"inbox observe 失败（已忽略）: {e}")

    # 访问控制：群聊白名单 + 用户 allowlist（静默忽略，避免泄露 bot 存在）
    user_acl.refresh(bot.profile)  # .env 改了名单就重读，不用重启
    if (
        is_group
        and "*" not in bot.profile.allowed_group_chat_ids
        and raw_chat_id not in bot.profile.allowed_group_chat_ids
    ):
        _log_acl_group_skip(tag, raw_chat_id)
        return
    # 人员名单：管理员 > 本群名单 / 私聊开关+名单 > 全局名单（见 user_acl）
    if not user_acl.user_allowed(bot.profile, user_id, is_group=is_group, raw_chat_id=raw_chat_id):
        log(tag, "acl", "info", f"user={user_id} 不在{'本群' if is_group else '私聊'}名单 chat={raw_chat_id[:14]}")
        return

    # 锁外快路径：/stop、/restart、/ 命令菜单，以及所有只读命令（不排队）
    if msg.message_type == "text":
        try:
            _text = json.loads(msg.content).get("text", "").strip()
        except Exception:
            _text = ""
        if is_group:
            _text = strip_lark_mentions(_text, getattr(msg, "mentions", None))

        # 人工 /stop 永远只表示取消，不能把同一条消息后面的文字隐式当成
        # "停止并续跑"指令。实时纠偏仍由显式 MCP steer_task 提供。
        # 精确匹配命令前缀，避免"怎么让你 /stop"这类普通句子误触发。
        _parsed_stop = parse_command(_text)
        if _parsed_stop and _parsed_stop[0] == "stop":
            if is_group and not await _is_current_bot_mentioned(bot, msg):
                return
            _instr = _parsed_stop[1]
            reply = await stopping.handle_stop_command(bot, user_id, chat_id)
            if _instr:
                reply += "\n\nℹ️ `/stop` 后的文字不会自动执行；如需新任务，请另发一条消息。"
            if is_group:
                await bot.feishu.reply_card(msg.message_id, content=reply, loading=False)
            else:
                await bot.feishu.send_card_to_user(user_id, content=reply, loading=False)
            return

        _parsed_lock_free = parse_command(_text)
        if _parsed_lock_free and _parsed_lock_free[0] == "restart":
            if is_group and not await _is_current_bot_mentioned(bot, msg):
                return
            _rmode = restarting.restart_mode_arg(_parsed_lock_free[1])
            await restarting.handle_restart_request(
                bot, user_id, is_group, msg.message_id, **({"mode": _rmode} if _rmode else {})
            )
            return

        # /acl 要读消息里 @ 到的人（_text 里的 @ 占位已被剥掉），所以在这里直接处理；
        # 不碰 session，不用排队。富文本里的 /acl 走 handle_command（没有 @ 目标）。
        if _parsed_lock_free and _parsed_lock_free[0] == "acl":
            if is_group and not await _is_current_bot_mentioned(bot, msg):
                return
            bot_open_id = await bot.feishu.get_bot_open_id() if is_group else ""
            reply = await user_acl.handle_acl_command(
                bot,
                user_id,
                chat_id,
                _parsed_lock_free[1],
                user_acl.mention_targets(getattr(msg, "mentions", None), bot_open_id),
            )
            if is_group:
                await bot.feishu.reply_card(msg.message_id, content=reply, loading=False)
            else:
                await bot.feishu.send_card_to_user(user_id, content=reply, loading=False)
            return

        # /btw：任务在跑时旁路问一句，不排队、不打断、不进主对话。没有能接的进程时
        # 落到下面的普通流程（messages.process_message 会去掉 /btw 前缀当普通消息跑）。
        if _parsed_lock_free and _parsed_lock_free[0] == "btw":
            if is_group and not await _is_current_bot_mentioned(bot, msg):
                return
            if await session_commands.handle_btw(bot, user_id, chat_id, is_group, msg, _parsed_lock_free[1]):
                return

        # 只读命令（/usage /status /help /skills …）不进队列：它们跟前面那条消息
        # 毫无关系，也不会动 session，没理由陪着一个跑 20 分钟的任务一起等。
        # 每条消息本来就是 loop 上独立的 task，这里 await 掉即是真并行。
        if _parsed_lock_free and is_lock_free_command(*_parsed_lock_free):
            if is_group and not await _is_current_bot_mentioned(bot, msg):
                return
            await command_cards.run_lock_free_command(
                bot, user_id, chat_id, is_group, _parsed_lock_free[0], _parsed_lock_free[1], msg.message_id
            )
            return

        if _text == "/":
            if is_group and not await _is_current_bot_mentioned(bot, msg):
                return
            await command_cards.show_command_menu(bot, user_id, chat_id, is_group, msg.message_id)
            return

    # 群聊只响应 @机器人 的消息。
    # 例外：语音消息没法 @ 人，在已有会话记录的话题 thread 里直接放行
    # （新 thread 首条消息仍要求文字 @，和 text 行为一致）。
    if is_group:
        if not await _is_current_bot_mentioned(bot, msg):
            if not (msg.message_type == "audio" and thread_id and bot.store.has_chat_record(user_id, chat_id)):
                return

    with pending_start.track(
        bot,
        user_id=user_id,
        chat_id=chat_id,
        is_group=is_group,
        thread_id=thread_id,
        anchor=msg.message_id,
        raw=pending_start.pack_message(msg),
    ):
        await _enter_chat(bot, user_id, chat_id, is_group, thread_id, msg)


async def _enter_chat(bot: BotInstance, user_id: str, chat_id: str, is_group: bool, thread_id: str, msg) -> None:
    """确定是要处理的消息：插进正在跑的任务，或者排队拿会话锁再处理。"""
    tag = bot.profile.name
    lock = bot._ensure_chat_lock(chat_id)

    # 任务在跑时，新消息先试着直接插进正在跑的进程（不排队）；! 开头 = 打断改道
    if lock.locked():
        if await interject.inject_or_steer(bot, user_id, chat_id, is_group, thread_id, msg, lock):
            return

    if lock.locked():
        await interject.reply_queued_notice(bot, msg.message_id)

    async with lock:
        try:
            await messages.process_message(bot, user_id, chat_id, is_group, thread_id, msg)
        except Exception as e:
            log(tag, "msg", "error", f"消息处理异常: {type(e).__name__}: {e}")
            traceback.print_exc(file=sys.stdout)
            sys.stdout.flush()
            # messages.process_message 可能在建卡片之前就抛了（路由层 / store / 权限检查等），
            # 此时没有 card_msg_id / notify_msg_id 可改。直接 reply 用户原消息，让出错可见。
            try:
                err_text = f"❌ 异常退出：{type(e).__name__}: {e}"
                if is_group:
                    await bot.feishu.reply_text(msg.message_id, err_text)
                else:
                    await bot.feishu.send_text_to_user(user_id, err_text)
            except Exception:
                pass
