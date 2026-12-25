"""消息分发 + 业务核心。

从 WS 收到一条 Lark 消息，到向 Claude 发请求、把流式输出推回飞书，
全部逻辑都在这里。也包括卡片按钮回调、/spawn、/handover、菜单命令等业务路径。

不直接持有 bot_loop / bots 的全局；通过 configure() 注入，避免与 main.py
循环依赖。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import traceback
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Callable

from lark_oapi.api.im.v1.model import P2ImMessageReceiveV1
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    CallBackToast,
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

import all_autorefresh
import ask_user
import card_security
import card_ui
import commands
import handover_store
import inbox_watcher
import pending_start
import resume_store
import run_card
import run_control
import session_branch
import session_store
import task_routes
import thread_context
import user_acl
from bot_config import is_model_compatible_with_runner, normalize_effort, normalize_model, normalize_model_for_runner
from bot_instance import BotInstance
from card_security import card_context_matches, claim_event, verify_action_value
from command_handlers.quick_switch import (
    EFFORT_SHORTCUTS,
    MODEL_SHORTCUTS,
    EffortShortcutUnavailable,
    ModelShortcutUnavailable,
    apply_effort_shortcut,
    apply_model_effort,
    apply_model_shortcut,
)
from commands import is_lock_free_command, parse_command
from feishu_client import _err_desc, literal_at_text
from feishu_post import extract_post_image_keys, parse_post_content, strip_lark_mentions
from lark_prompts import PROMPTS_DIR
from log_util import log
from passthrough import is_builtin_passthrough
from relay import restarting, run_entry, run_metrics, run_text, shared, stopping, tool_trace
from run_control import ActiveRun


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


async def replay_pending_start(bot: BotInstance, rec: dict) -> None:
    """重启后把一条「收到了但没来得及开跑」的任务接着跑，用它原来那张占位卡片。"""
    user_id, chat_id = str(rec.get("user_id") or ""), str(rec.get("chat_id") or "")
    is_group, thread_id = bool(rec.get("is_group")), str(rec.get("thread_id") or "")
    fields = {k: rec.get(k) for k in pending_start.FIELDS if k != "chat_id"}
    with pending_start.track(bot, chat_id=chat_id, replay=True, **fields):
        # 登记接手了，磁盘那条就可以销了：又赶上重启的话会重新落一条
        resume_store.drop(rec.get("key") or "")
        log(bot.profile.name, "resume", "info", f"接着跑重启前没来得及开跑的任务 chat={chat_id[:24]}")
        try:
            if rec.get("spawn"):
                await handle_spawn(bot, user_id=user_id, **rec["spawn"])
                return
            prompt = str(rec.get("prompt") or "")
            if prompt:
                text = prompt if is_builtin_passthrough(prompt) else resume_store.build_resume_prompt(rec)
                msg = _SyntheticMsg(str(rec.get("anchor") or ""), text, chat_id.partition(":")[0], thread_id)
                if not is_group:
                    msg.chat_type = "p2p"
            else:
                msg = pending_start.unpack_message(rec.get("raw") or {})
            async with bot._ensure_chat_lock(chat_id):
                resume_store.remember_original(bot.profile.name, user_id, chat_id, prompt)
                await _process_message(bot, user_id, chat_id, is_group, thread_id, msg)
        except Exception as e:
            log(bot.profile.name, "resume", "error", f"接着跑失败: {type(e).__name__}: {e}")
            await notify_resume_skipped(bot, rec, f"出错了（{type(e).__name__}: {e}）")


async def adopt_handoff(path: str) -> set:
    """新进程启动时（入站通道连上之前）把热重启交过来的任务逐个接回去。

    返回接上了的续跑记录 key（scheduler 别再把它们当「被中断」重投）。没交接文件时只做
    一次托管目录清扫。接不上的（壳没了 / profile 没了）留给续跑记录兜底。
    """
    import hot_restart
    import run_host

    recs = hot_restart.take_handoff(path) if path else []
    # 父批次先读回来：接管的子任务可能很快就跑完，得先知道它属于哪一批
    try:
        restore_dispatch_parents()
    except Exception as e:
        log("global", "dispatch", "warn", f"恢复父批次失败: {type(e).__name__}: {e}")
    adopted: set = set()
    keep_dirs: set = set()
    for rec in recs:
        prof = str(rec.get("profile") or "")
        try:
            b = shared.bots.get(prof)
            runner = rec.get("runner") or {}
            host_dir = str(runner.get("host_dir") or "")
            state = run_host.inspect(host_dir) if host_dir else "gone"
            user_id, chat_id = str(rec.get("user_id") or ""), str(rec.get("chat_id") or "")
            if b is None or state == "gone" or not (user_id and chat_id):
                log(
                    prof or "hot",
                    "hot",
                    "warn",
                    f"接管不了 chat={chat_id[:24]}（profile={'有' if b else '没了'} 进程={state}），交给续跑",
                )
                continue
            lock = b._ensure_chat_lock(chat_id)
            if lock.locked():
                log(prof, "hot", "warn", f"接管时会话锁已被占 chat={chat_id[:24]}，交给续跑")
                continue
            await lock.acquire()
            try:
                session = await b.store.get_current(user_id, chat_id)
                is_group = bool(rec.get("is_group"))
                raw_chat_id, _, thread_id = chat_id.partition(":")
                try:
                    lark_sys = run_entry.build_lark_system_prompt(
                        b.profile,
                        raw_chat_id if is_group else chat_id,
                        thread_id,
                        str(rec.get("anchor") or ""),
                        is_group,
                        asker_open_id=user_id,
                        runner=session.runner,
                        bot_username=getattr(b.feishu, "bot_username", ""),
                    )
                except Exception:
                    lark_sys = ""
                run = b.active_runs.start_run(user_id, chat_id, str(rec.get("card_msg_id") or ""))
                run.adopted = True
            except BaseException:
                lock.release()
                raise

            async def _go(b=b, rec=rec, session=session, lock=lock, run=run, lark_sys=lark_sys):
                try:
                    await run_entry.run_and_display(
                        b,
                        rec["user_id"],
                        rec["chat_id"],
                        bool(rec.get("is_group")),
                        str(rec.get("prompt") or ""),
                        str(rec.get("card_msg_id") or ""),
                        session,
                        str(rec.get("anchor") or ""),
                        append_system_prompt=lark_sys,
                        adopt=rec,
                        active_run=run,
                    )
                except Exception as e:
                    log(b.profile.name, "hot", "error", f"接管的任务出错: {type(e).__name__}: {e}")
                finally:
                    lock.release()

            task = asyncio.create_task(_go())
            _ADOPT_TASKS.add(task)
            task.add_done_callback(_ADOPT_TASKS.discard)
            keep_dirs.add(host_dir)
            if rec.get("resume_key"):
                adopted.add(str(rec["resume_key"]))
            log(
                prof,
                "hot",
                "info",
                f"已接管 {runner.get('kind')} 任务 chat={chat_id[:24]}（进程{'已结束' if state == 'exited' else '在跑'}）",
            )
        except Exception as e:
            log(prof or "hot", "hot", "error", f"接管失败: {type(e).__name__}: {e}")
    try:
        swept = run_host.sweep(keep=keep_dirs)
        if swept:
            log("global", "hot", "info", f"清掉 {len(swept)} 个没人接管的托管目录")
    except Exception as e:
        log("global", "hot", "warn", f"清扫托管目录失败: {e}")
    resume_store.mark_adopted(adopted)
    return adopted


_ADOPT_TASKS: set = set()


# ── /verify：审计当前 thread ─────────────────────────────────

_VERIFY_TEMPLATE_PATH = os.path.join(PROMPTS_DIR, "verify.md")
_verify_template_cache: str | None = None


def _load_verify_template() -> str:
    """读 prompts/verify.md，简单内存缓存（模板基本不会改）"""
    global _verify_template_cache
    if _verify_template_cache is None:
        with open(_VERIFY_TEMPLATE_PATH, encoding="utf-8") as f:
            _verify_template_cache = f.read()
    return _verify_template_cache


async def _handle_verify_command(
    bot: BotInstance, user_id: str, chat_id: str, is_group: bool, thread_id: str, msg, args: str
):
    """/verify [关注点] — 在话题群里开新 session 审上方整段对话。

    流程：
      1. 校验必须在话题群（有 thread_id），否则一句话报错。
      2. 拉整个 thread 的消息（build_thread_context 已经默认保留 bot 消息和附件）。
      3. new_session + 强制 bypassPermissions（验证完可直接动手改）。
      4. 拼 prompt = prompts/verify.md 替换 ${focus} ${history}。
      5. 走 _run_and_display 流式审计。
    """
    tag = bot.profile.name

    if not is_group or not thread_id:
        try:
            await bot.feishu.reply_card(
                msg.message_id,
                content="⚠️ `/verify` 只支持话题群里使用 —— 私聊 / 非话题群拉不到完整对话历史。",
                loading=False,
            )
        except Exception:
            pass
        return

    # 拉整个 thread（last_seen_message_id="" → 全量从头；current_message_id=本条 /verify
    # 本身会被跳过，避免审计指令进入审计对象）
    try:
        context_block, ctx_paths, ctx_err = await thread_context.build_thread_context(
            bot.feishu, thread_id, "", msg.message_id, cli_profile=bot.profile.lark_cli_profile or bot.profile.name
        )
    except Exception as e:
        log(tag, "verify", "error", f"拉 thread 失败: {e}")
        try:
            await bot.feishu.reply_card(msg.message_id, content=f"❌ 拉 thread 失败：{e}", loading=False)
        except Exception:
            pass
        return

    if ctx_err:
        log(tag, "verify", "error", f"拉 thread 历史失败: {ctx_err}")
        try:
            await bot.feishu.reply_card(msg.message_id, content=run_text.thread_ctx_error_hint(ctx_err), loading=False)
        except Exception:
            pass
        return

    if not context_block:
        try:
            await bot.feishu.reply_card(msg.message_id, content="⚠️ 这个 thread 里没有可审计的历史消息。", loading=False)
        except Exception:
            pass
        return

    # 新 session + bypassPermissions（验证后可直接动手）
    await bot.store.new_session(user_id, chat_id)
    await bot.store.set_permission_mode(user_id, chat_id, "bypassPermissions")
    session = await bot.store.get_current(user_id, chat_id)

    focus = args.strip() if args.strip() else "（无指定，全面审）"
    template = _load_verify_template()
    user_msg = template.replace("${focus}", focus).replace("${history}", context_block)

    log(
        tag,
        "verify",
        "info",
        f"thread={thread_id[:12]}... history_len={len(context_block)} "
        f"attachments={len(ctx_paths)} focus={focus[:30]!r}",
    )

    try:
        card_msg_id = await bot.feishu.reply_card(msg.message_id, loading=True)
    except Exception as e:
        log(tag, "verify", "error", f"占位卡片失败: {e}")
        try:
            await bot.feishu.reply_text(msg.message_id, f"❌ 发送占位卡片失败：{e}")
        except Exception:
            pass
        return

    raw_chat_id = chat_id.split(":", 1)[0] if ":" in chat_id else chat_id
    lark_sys = run_entry.build_lark_system_prompt(
        bot.profile, raw_chat_id, thread_id, msg.message_id, is_group=True, asker_open_id=user_id, runner=session.runner
    )

    await run_entry.run_and_display(
        bot,
        user_id,
        chat_id,
        True,
        user_msg,
        card_msg_id,
        session,
        msg.message_id,
        preview_text="/verify",
        append_system_prompt=lark_sys,
    )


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


# ── 命令菜单（锁外即时响应）──────────────────────────────────

_COMMAND_MENU_GROUPS = [
    (
        "**会话**",
        [
            {"text": "🆕 新会话", "value": {"action": "run_cmd", "cmd": "/new"}},
            {"text": "📋 新会话(规划)", "value": {"action": "run_cmd", "cmd": "/new plan"}},
            {"text": "📂 恢复会话", "value": {"action": "run_cmd", "cmd": "/resume"}},
            {"text": "⏹ 停止任务", "value": {"action": "run_cmd", "cmd": "/stop"}},
        ],
    ),
    (
        "**配置**",
        [
            {"text": "🔄 切模型", "value": {"action": "run_cmd", "cmd": "/model"}},
            {"text": "🧠 推理强度", "value": {"action": "run_cmd", "cmd": "/effort"}},
            {"text": "⚙️ 切模式", "value": {"action": "run_cmd", "cmd": "/mode"}},
            {"text": "📁 工作空间", "value": {"action": "run_cmd", "cmd": "/ws"}},
        ],
    ),
    (
        "**查看**",
        [
            {"text": "📊 状态", "value": {"action": "run_cmd", "cmd": "/status"}},
            {"text": "📈 用量", "value": {"action": "run_cmd", "cmd": "/usage"}},
            {"text": "🖥 服务器", "value": {"action": "run_cmd", "cmd": "/server"}},
            {"text": "⏰ 定时任务", "value": {"action": "run_cmd", "cmd": "/cron"}},
            {"text": "🛠 Skills", "value": {"action": "run_cmd", "cmd": "/skills"}},
            {"text": "🔌 MCP", "value": {"action": "run_cmd", "cmd": "/mcp"}},
            {"text": "📄 目录", "value": {"action": "run_cmd", "cmd": "/ls"}},
            {"text": "❓ 帮助", "value": {"action": "run_cmd", "cmd": "/help"}},
        ],
    ),
]


async def _show_command_menu(bot: BotInstance, user_id: str, chat_id: str, is_group: bool, msg_id: str):
    """显示分组命令菜单，不走队列锁"""
    elements = []
    for title, buttons in _COMMAND_MENU_GROUPS:
        elements.append({"tag": "markdown", "content": title})
        columns = []
        for btn in buttons:
            value = {**btn["value"], "cid": chat_id, "profile": bot.profile.name, "_cc_uid": user_id}
            columns.append(
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": btn["text"]},
                            "type": "default",
                            "size": "small",
                            "name": f"menu_{btn['value']['cmd'].replace('/', '').replace(' ', '_')}",
                            "value": value,
                            "behaviors": [{"type": "callback", "value": value}],
                        }
                    ],
                }
            )
        elements.append({"tag": "column_set", "flex_mode": "flow", "columns": columns})
    try:
        if is_group:
            card_id = await bot.feishu.reply_card(msg_id, content="⚡ 快捷命令", loading=False)
        else:
            card_id = await bot.feishu.send_card_to_user(user_id, content="⚡ 快捷命令", loading=False)
        await bot.feishu.update_card_elements(card_id, elements)
    except Exception as e:
        log(bot.profile.name, "menu", "error", f"命令菜单发送失败: {e}")


# 命令回复 dict 里能带的排版键（原样转给 update_card_with_buttons）：
#   corner / after   /all 的右上角小字、按钮下面的正文
#   select           一组按钮收成下拉框（/model、/effort）
#   body             用这组卡片元素代替 text 渲染正文（/server、/status、/cron）
#   lead / trail     正文上面 / 下面再放的元素（/usage 的柱状图）
#   head / summary   标题栏、会话列表预览
_LAYOUT_KEYS = ("corner", "after", "select", "body", "lead", "trail", "head", "summary")
_RICH_LAYOUT_KEYS = ("select", "body", "lead", "trail", "head", "summary")


def _bind_card_values(node, bot: BotInstance, user_id: str) -> None:
    """命令卡自定义元素里的回调值（按钮 / 下拉框）补上 profile + 发起人，好验签。"""
    for el in card_ui.iter_elements(node):
        for behavior in el.get("behaviors", []) or []:
            val = behavior.get("value")
            if behavior.get("type") == "callback" and isinstance(val, dict):
                val.setdefault("profile", bot.profile.name)
                val["_cc_uid"] = user_id
        if isinstance(el.get("value"), dict):
            el["value"].setdefault("profile", bot.profile.name)
            el["value"]["_cc_uid"] = user_id


def _command_card_layout(reply, bot: BotInstance | None = None, user_id: str = "") -> dict:
    """命令回复里的额外排版（见 _LAYOUT_KEYS）。没有就是空 dict，老的调用（和测试里的
    假客户端）完全不受影响。给了 bot/user_id 时顺手把自定义元素里的回调值绑上发起人。"""
    if not isinstance(reply, dict):
        return {}
    layout = {k: reply[k] for k in _LAYOUT_KEYS if reply.get(k)}
    if bot is not None:
        for k in ("body", "lead", "trail"):
            if k in layout:
                _bind_card_values(layout[k], bot, user_id)
    return layout


def _has_rich_layout(layout: dict) -> bool:
    return any(k in layout for k in _RICH_LAYOUT_KEYS)


def _command_plain_text(text: str, layout: dict) -> str:
    """不带按钮排版时的全文（先发出去的占位卡 / 没按钮时直接 update_card）。"""
    after = layout.get("after")
    return f"{text}\n\n{after}" if after else text


async def _send_command_reply(bot: BotInstance, user_id: str, is_group: bool, msg_id: str, reply) -> str:
    """把 handle_command 的返回值渲染成一张卡片发出去，返回这张卡的 message_id。

    reply 可以是纯文本，也可以是 {"text", "buttons"}（/model、/usage 这类带
    切换按钮的卡），/all 还多 `corner` / `after` 两个排版键。群里回原消息、
    私聊直发给用户。
    """
    if isinstance(reply, dict):
        reply_text, reply_buttons = reply["text"], reply.get("buttons", [])
    else:
        reply_text, reply_buttons = reply, []
    layout = _command_card_layout(reply, bot, user_id)

    for btn in reply_buttons:
        val = btn.get("value")
        if isinstance(val, dict):
            val.setdefault("profile", bot.profile.name)
            val["_cc_uid"] = user_id

    first_text = _command_plain_text(reply_text, layout)
    if is_group:
        card_id = await bot.feishu.reply_card(msg_id, content=first_text, loading=False)
    else:
        card_id = await bot.feishu.send_card_to_user(user_id, content=first_text, loading=False)

    if reply_buttons or _has_rich_layout(layout):
        try:
            short = all(len(b["text"]) <= 12 for b in reply_buttons)
            await bot.feishu.update_card_with_buttons(card_id, reply_text, reply_buttons, flow=short, **layout)
        except Exception as btn_err:
            log(bot.profile.name, "btn", "warn", f"按钮渲染失败: {btn_err}")
    return card_id


def _track_all_card(bot: BotInstance, user_id: str, is_group: bool, cmd: str, card_id: str) -> None:
    """私聊里发出去的 /all 卡交给 all_autorefresh 跟着定时刷（只跟 .env 里点了名的人、
    每人只跟最后一条）。记不上不影响这次回复。"""
    if cmd != "all" or is_group or not card_id:
        return
    try:
        if all_autorefresh.track(bot.profile.name, user_id, card_id):
            log(
                bot.profile.name,
                "autorefresh",
                "info",
                f"/all 卡 {card_id} 起每 {all_autorefresh.interval_sec()}s 自动刷新",
            )
    except Exception as e:
        log(bot.profile.name, "autorefresh", "warn", f"/all 卡没记上自动刷新: {_err_desc(e)}")


async def _run_lock_free_command(
    bot: BotInstance, user_id: str, chat_id: str, is_group: bool, cmd: str, args: str, msg_id: str
) -> None:
    """在 per-chat 锁**外面**跑一条只读命令，和运行中的任务并行。

    只读命令（/usage /status /help …）跟前面那条消息没有任何关联，排队等它跑完
    纯属浪费。判定见 commands.is_lock_free_command。
    """
    tag = bot.profile.name
    log(tag, "cmd", "info", f"执行 {cmd}（免排队，与运行中任务并行）")
    try:
        reply = await commands.handle_command(cmd, args, user_id, chat_id, bot.store, bot=bot)
    except Exception as e:
        log(tag, "cmd", "error", f"/{cmd} 执行异常: {type(e).__name__}: {e}")
        traceback.print_exc(file=sys.stdout)
        sys.stdout.flush()
        reply = f"❌ `/{cmd}` 执行失败：{type(e).__name__}: {e}"
    if reply is None:
        return
    try:
        card_id = await _send_command_reply(bot, user_id, is_group, msg_id, reply)
    except Exception as e:
        log(tag, "cmd", "error", f"/{cmd} 回复失败: {_err_desc(e)}")
        return
    _track_all_card(bot, user_id, is_group, cmd, card_id)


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
        # 落到下面的普通流程（_process_message 会去掉 /btw 前缀当普通消息跑）。
        if _parsed_lock_free and _parsed_lock_free[0] == "btw":
            if is_group and not await _is_current_bot_mentioned(bot, msg):
                return
            if await _handle_btw(bot, user_id, chat_id, is_group, msg, _parsed_lock_free[1]):
                return

        # 只读命令（/usage /status /help /skills …）不进队列：它们跟前面那条消息
        # 毫无关系，也不会动 session，没理由陪着一个跑 20 分钟的任务一起等。
        # 每条消息本来就是 loop 上独立的 task，这里 await 掉即是真并行。
        if _parsed_lock_free and is_lock_free_command(*_parsed_lock_free):
            if is_group and not await _is_current_bot_mentioned(bot, msg):
                return
            await _run_lock_free_command(
                bot, user_id, chat_id, is_group, _parsed_lock_free[0], _parsed_lock_free[1], msg.message_id
            )
            return

        if _text == "/":
            if is_group and not await _is_current_bot_mentioned(bot, msg):
                return
            await _show_command_menu(bot, user_id, chat_id, is_group, msg.message_id)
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
        if await _inject_or_steer(bot, user_id, chat_id, is_group, thread_id, msg, lock):
            return

    if lock.locked():
        await _reply_queued_notice(bot, msg.message_id)

    async with lock:
        try:
            await _process_message(bot, user_id, chat_id, is_group, thread_id, msg)
        except Exception as e:
            log(tag, "msg", "error", f"消息处理异常: {type(e).__name__}: {e}")
            traceback.print_exc(file=sys.stdout)
            sys.stdout.flush()
            # _process_message 可能在建卡片之前就抛了（路由层 / store / 权限检查等），
            # 此时没有 card_msg_id / notify_msg_id 可改。直接 reply 用户原消息，让出错可见。
            try:
                err_text = f"❌ 异常退出：{type(e).__name__}: {e}"
                if is_group:
                    await bot.feishu.reply_text(msg.message_id, err_text)
                else:
                    await bot.feishu.send_text_to_user(user_id, err_text)
            except Exception:
                pass


async def _reply_queued_notice(bot: BotInstance, message_id: str) -> None:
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
# app-server 传输（turn/steer）、或 pi 走 rpc 传输（见 pi_rpc.py）时，
# 直接写进正在跑的进程，不再排队等整个任务结束（实测见 claude_runner.RunInput）。
_STEER_MARKS = ("!", "！")
_INJECT_FRAME = (
    "【任务进行中 · 用户追加的消息】你正在做上面的任务时，用户在话题里又发了下面这条。"
    "是补充或修正就据此调整后接着做；是新问题就先简短回答，再接着做原来的任务。\n\n"
)
_STEER_FRAME = (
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


_BTW_USAGE = (
    "用法：`/btw 你的问题`\n\n任务在跑时，它会根据当前对话直接回答，"
    "**不打断任务、不写进主对话**。没有任务在跑时就当普通消息处理。"
)


async def _handle_btw(bot: BotInstance, user_id: str, chat_id: str, is_group: bool, msg, question: str) -> bool:
    """/btw 旁路提问。返回 True = 已处理；False = 没有能接的进程，交给普通流程。"""
    tag = bot.profile.name
    question = (question or "").strip()
    if not question:
        await _send_command_reply(bot, user_id, is_group, msg.message_id, _BTW_USAGE)
        return True
    run = bot.active_runs.get_run(user_id, chat_id)
    run_input = getattr(run, "input", None) if run is not None and not run.stop_requested else None
    if run_input is None or not getattr(run_input, "open", False) or not hasattr(run_input, "side_question"):
        return False
    log(tag, "btw", "info", f"旁路提问 len={len(question)} chat={chat_id[:24]}")
    t0 = time.time()
    try:
        answer = await run_input.side_question(question)
    except Exception as e:
        log(tag, "btw", "warn", f"旁路提问失败: {_err_desc(e)}")
        reply = f"⚠️ 顺便问没拿到回答：{_err_desc(e)}\n\n任务还在照常跑，可以等它做完再问。"
    else:
        log(tag, "btw", "info", f"旁路提问已回答 {time.time() - t0:.1f}s len={len(answer)}")
        reply = f"💬 **顺便问**：{tool_trace.short_arg(question, 60)}\n\n{answer or '（没有回答内容）'}"
    await _send_command_reply(bot, user_id, is_group, msg.message_id, reply)
    return True


# ── /rewind 回退 · /fork 分叉（改下一次 resume 的参数，见 session_branch）────────


async def _claude_session_or_reason(bot: BotInstance, user_id: str, chat_id: str):
    """当前话题的 Claude 会话 + 记录文件；不行就返回 (None, None, 原因)。"""
    session = await bot.store.get_current(user_id, chat_id)
    if session.runner != "claude" or not session.session_id:
        return None, None, "ℹ️ 这个话题还没有 Claude 会话（或者用的不是 Claude），没有可操作的对话。"
    fpath = session_store._find_session_file(session.session_id)
    if not fpath:
        return None, None, "⚠️ 找不到当前会话的记录文件，没法操作。"
    return session, fpath, ""


async def _handle_rewind(bot: BotInstance, user_id: str, chat_id: str, args: str) -> str:
    raw = (args or "").strip()
    if raw and not raw.isdigit():
        return "用法：`/rewind` 退回一轮，`/rewind 3` 退回三轮。"
    turns = max(1, min(int(raw or 1), 50))
    session, fpath, reason = await _claude_session_or_reason(bot, user_id, chat_id)
    if session is None:
        return reason
    sid = session.session_id
    pending = session_branch.get_option(sid) or {}
    try:
        target, undone = await asyncio.to_thread(
            session_branch.rewind_target, fpath, turns, pending.get("resume_at", "")
        )
    except ValueError as e:
        return f"ℹ️ 退不了：{e}"
    session_branch.set_option(sid, resume_at=target, fork_from=pending.get("fork_from", ""))
    log(bot.profile.name, "rewind", "info", f"会话 {sid[:8]} 退回 {turns} 轮 → {target[:8]}")
    lines = "\n".join(f"· {u or '（附件 / 空消息）'}" for u in undone)
    return (
        f"⏪ 已退回 {turns} 轮，下一条消息从这之前接着聊。撤掉的是：\n{lines}\n\n"
        "⚠️ 只退对话，这期间改过的文件、跑过的命令不会撤销。连着发 /rewind 可以继续往前退。"
    )


async def _handle_fork(bot: BotInstance, user_id: str, chat_id: str, is_group: bool, thread_id: str, args: str) -> str:
    if not (is_group and thread_id and ":" in chat_id):
        return "ℹ️ /fork 只能在话题群的话题里用：它会在群里新开一个话题，带着当前对话接着聊。"
    session, _fpath, reason = await _claude_session_or_reason(bot, user_id, chat_id)
    if session is None:
        return reason
    group_chat_id = chat_id.split(":", 1)[0]
    title = (args or "").strip().splitlines()[0][:60] if (args or "").strip() else "分叉出来的话题"
    try:
        root_mid = await bot.feishu.send_post_to_chat(
            group_chat_id,
            title=f"🔀 {title}",
            body_text=("从另一个话题分叉出来，带着分叉那一刻的全部对话。在这个话题里 @我 接着聊，原话题不受影响。"),
            mention_open_id=user_id,
        )
        new_thread = ""
        for _ in range(3):
            new_thread = await bot.feishu.get_message_thread_id(root_mid)
            if new_thread.startswith("omt_"):
                break
            await asyncio.sleep(1)
    except Exception as e:
        return f"⚠️ 新话题没建成：{_err_desc(e)}"
    if not new_thread.startswith("omt_"):
        return "⚠️ 新话题发出去了，但拿不到它的话题 id，分叉没绑上。"
    new_sid = str(uuid.uuid4())
    pending = session_branch.get_option(session.session_id) or {}
    session_branch.set_option(new_sid, fork_from=session.session_id, resume_at=pending.get("resume_at", ""))
    new_key = f"{group_chat_id}:{new_thread}"
    await bot.store.handover_session(user_id, new_key, new_sid, cwd=session.cwd)
    log(bot.profile.name, "fork", "info", f"会话 {session.session_id[:8]} 分叉 → {new_sid[:8]} thread={new_thread}")
    return f"🔀 已分叉到新话题「{title}」：去那边 @我 接着聊，上下文是到现在为止的；这个话题照旧。"


async def _inject_or_steer(  # noqa: C901
    bot: BotInstance, user_id: str, chat_id: str, is_group: bool, thread_id: str, msg, lock: asyncio.Lock
) -> bool:
    """话题里有任务在跑时的新消息。返回 True = 已处理，False = 照旧排队。

    - 普通消息：priority=next 写进正在跑的进程，当前这一步（工具调用）做完就送达。
    - 第一个字是 ! 或 ！：软中断当前这一轮，立刻按新指令接着跑（同进程、上下文不丢）。
      插不进进程（其他后端 / 没开 stream 输入 / 还在等并发额度）时，退回「停掉当前
      任务，再按新指令续跑」。
    先发的图片 / 文件照旧经话题上下文带进去（和正常一条消息一样走 _attach_thread_context）。
    """
    tag = bot.profile.name
    run = bot.active_runs.get_run(user_id, chat_id)
    if run is None or run.stop_requested:
        return False
    raw = _raw_text_of(msg, is_group)
    if raw.startswith("/"):
        return False  # 命令走原路径（排队后照常处理）
    steer = raw[:1] in _STEER_MARKS
    # 模型正在等提问卡的回答：打的字直接当回答交给它（不当插话排队）
    _ask_id = getattr(run, "pending_ask", "")
    if not steer and isinstance(_ask_id, str) and _ask_id and raw.strip():
        ask = ask_user.get(_ask_id)
        if ask is not None and ask_user.resolve(ask, ask_user.answers_from_text(ask, raw.strip()), via="text"):
            pending_start.done()
            log(tag, "ask", "info", f"用户在话题里打字回答了提问 len={len(raw.strip())}")
            try:
                await bot.feishu.reply_text(msg.message_id, "✅ 收到，已作为对上面那个问题的回答交给 AI")
            except Exception:
                pass
            return True
    run_input = getattr(run, "input", None)
    if not steer and not (run_input is not None and getattr(run_input, "open", False)):
        return False

    extracted = await _extract_message_text(bot, user_id, is_group, thread_id, msg)
    if extracted is None:
        return True
    text, preview_text = extracted
    if steer:
        text = _strip_steer_mark(text)
        preview_text = _strip_steer_mark(preview_text)
    if thread_id:
        text = await _attach_thread_context(bot, user_id, chat_id, thread_id, msg, text)
        if text is None:
            return True
    elif is_group:
        text = await _attach_chat_context(bot, chat_id, msg, text)
    if not text.strip():
        try:
            await bot.feishu.reply_text(msg.message_id, "ℹ️ 这条消息没有内容，也没有新的话题消息可读，没有插进任务。")
        except Exception:
            pass
        return True
    preview = tool_trace.short_arg((preview_text or raw or "[附件]").strip(), 60)

    # 判断和写入之间有好几次网络请求（下载附件、拉话题历史），进程可能已经收尾——重新取
    run = bot.active_runs.get_run(user_id, chat_id)
    run_input = getattr(run, "input", None) if run is not None else None
    if run is not None and not run.stop_requested and run_input is not None:
        body = (
            run_text.turn_header(msg.message_id, user_id, thread_id=thread_id)
            + (_STEER_FRAME if steer else _INJECT_FRAME)
            + text
        )
        # 先销登记再写：写进去的内容跟着进程走，重启后再重放一遍就重复了
        rec = pending_start.done()
        uid = await (run_input.steer(body) if steer else run_input.send(body, "next"))
        if not uid:
            pending_start.restore(rec)
        if uid and not steer:
            _remember_injection(msg.message_id, user_id, chat_id, uid)
        if uid:
            log(
                tag,
                "inject",
                "info",
                f"{'打断改道' if steer else '插话'}已写进运行中的进程 "
                f"uid={uid[:8]} len={len(text)} chat={chat_id[:24]}",
            )
            if run.on_inject is not None:
                try:
                    await run.on_inject(preview, steer)
                except Exception as e:
                    log(tag, "inject", "warn", f"卡片标记插话失败: {_err_desc(e)}")
            try:
                await bot.feishu.reply_text(
                    msg.message_id,
                    "⏹ 已打断当前任务，按这条新指令接着做"
                    if steer
                    else "📨 已插进正在执行的任务：当前这一步做完就处理，不用等整个任务结束",
                )
            except Exception:
                pass
            return True
        log(tag, "inject", "info", "进程正好在收尾，插不进去，改走排队")

    if steer and run is not None and not run.stop_requested:
        # 插不进进程：停掉当前任务，拿到锁后按新指令续跑（resume 同一会话）
        log(tag, "inject", "info", f"! 打断：当前任务没有可写入的进程，停掉后续跑 chat={chat_id[:24]}")
        try:
            await run_control.stop_run(
                bot.active_runs, user_id, chat_id, on_stopped=lambda r: stopping.announce_stopped_run(bot, r)
            )
        except Exception as e:
            log(tag, "inject", "warn", f"停止当前任务失败: {_err_desc(e)}")
        text = _STEER_FRAME + text
    elif lock.locked():
        await _reply_queued_notice(bot, msg.message_id)

    async with lock:
        try:
            await _start_agent_run(bot, user_id, chat_id, is_group, thread_id, msg, text, preview_text)
        except Exception as e:
            log(tag, "msg", "error", f"消息处理异常: {type(e).__name__}: {e}")
            traceback.print_exc(file=sys.stdout)
            sys.stdout.flush()
            try:
                err_text = f"❌ 异常退出：{type(e).__name__}: {e}"
                if is_group:
                    await bot.feishu.reply_text(msg.message_id, err_text)
                else:
                    await bot.feishu.send_text_to_user(user_id, err_text)
            except Exception:
                pass
    return True


async def _process_message(bot: BotInstance, user_id: str, chat_id: str, is_group: bool, thread_id: str, msg):
    """实际处理消息的逻辑，在 per-chat lock 保护下执行"""
    tag = bot.profile.name
    log(
        tag,
        "process",
        "info",
        f"user={user_id[:8]}... chat={chat_id[:10]}... "
        f"thread={thread_id[:10] if thread_id else '-'} is_group={is_group}",
    )
    extracted = await _extract_message_text(bot, user_id, is_group, thread_id, msg)
    if extracted is None:
        return
    text, preview_text = extracted

    # ── 斜杠命令 ──────────────────────────────────────────────
    parsed = parse_command(text)
    if (
        parsed
        and not is_builtin_passthrough(text)
        and not (
            (parsed[1] or "").strip()
            and (parsed[0] == "btw" or parsed[0] in MODEL_SHORTCUTS or parsed[0] in EFFORT_SHORTCUTS)
        )
    ):
        # 命令当场执行完，重启后不重放（/fork 会多建话题，/restart 会没完没了）
        pending_start.done()

    # /rewind /fork：在锁里做（这个话题没有任务在跑），改的是下一次 resume 的参数
    if parsed and parsed[0] in ("rewind", "fork"):
        cmd, args = parsed
        log(tag, "cmd", "info", f"执行 {cmd} args={args!r}")
        try:
            if cmd == "rewind":
                reply = await _handle_rewind(bot, user_id, chat_id, args)
            else:
                reply = await _handle_fork(bot, user_id, chat_id, is_group, thread_id, args)
        except Exception as e:
            log(tag, "cmd", "error", f"/{cmd} 失败: {_err_desc(e)}")
            reply = f"❌ /{cmd} 失败：{_err_desc(e)}"
        await _send_command_reply(bot, user_id, is_group, msg.message_id, reply)
        return

    # /btw 没赶上运行中的进程（任务已结束 / 后端不支持旁路提问）：当普通消息跑
    if parsed and parsed[0] == "btw" and parsed[1].strip():
        text = parsed[1].strip()
        _pp = parse_command(preview_text or "")
        preview_text = _pp[1] if _pp and _pp[0] == "btw" and _pp[1] else text
        parsed = None

    # `/fable xxx` `/opus xxx` `/sonnet xxx` `/haiku xxx`（agy 上是 `/flash xxx`）：一条
    # 消息完成「切模型 + 执行」；`/low` … `/max xxx` 同理，换的是推理强度。切完不回"已切换"卡片，把
    # 后面的指令当普通消息落到下面的 agent 分支去跑（沿用当前 session，上下文不丢）。
    # 裸 `/opus` `/max` 不在这里处理，仍走 handle_command 只切换。当前 runner/模型
    # 用不了（Claude 四个只给 claude、`/flash` 只给 agy；档位要当前 runner 有这一档），明确告知且不执行，
    # 绝不静默按错的模型 / 档位跑。
    if parsed and parsed[1] and (parsed[0] in MODEL_SHORTCUTS or parsed[0] in EFFORT_SHORTCUTS):
        cmd, args = parsed
        is_effort = cmd in EFFORT_SHORTCUTS
        what = "推理强度" if is_effort else "模型"
        try:
            if is_effort:
                applied = await apply_effort_shortcut(cmd, user_id, chat_id, bot.store)
            else:
                applied = await apply_model_shortcut(cmd, user_id, chat_id, bot.store)
        except (ModelShortcutUnavailable, EffortShortcutUnavailable) as e:
            log(tag, "cmd", "warn", f"/{cmd} 快捷切{what}不可用: {e}")
            err = f"❌ {e}"
            if is_group:
                try:
                    await bot.feishu.reply_card(msg.message_id, content=err, loading=False)
                except Exception:
                    pass
            else:
                await bot.feishu.send_card_to_user(user_id, content=err, loading=False)
            return
        except Exception as e:
            log(tag, "cmd", "error", f"/{cmd} 快捷切{what}失败: {e}")
            err = f"❌ 切换{what}失败：{e}（这条指令没有执行）"
            if is_group:
                try:
                    await bot.feishu.reply_card(msg.message_id, content=err, loading=False)
                except Exception:
                    pass
            else:
                await bot.feishu.send_card_to_user(user_id, content=err, loading=False)
            return
        log(tag, "cmd", "info", f"/{cmd} 快捷切{what} → {applied}（沿用当前 session），直接执行后续指令")
        text = args
        # 带图富文本时 args 是整段「[用户发送了富文本消息…]」包装，预览只要用户那句话
        _pp = parse_command(preview_text or "")
        preview_text = _pp[1] if _pp and _pp[0] == cmd and _pp[1] else args
        parsed = None  # 命令部分已消费，剩下的按普通消息处理

    if parsed:
        cmd, args = parsed
        # 富文本或带参数的 /restart 不会命中 handle_message_async 的精确文本快路径，
        # 仍必须走同一套“先提醒、再中断、后重拉”编排，不能落到 commands 旧路径。
        if cmd == "restart":
            _rmode = restarting.restart_mode_arg(args)
            await restarting.handle_restart_request(
                bot, user_id, is_group, msg.message_id, **({"mode": _rmode} if _rmode else {})
            )
            return
        if cmd == "verify":
            log(tag, "cmd", "info", f"执行 /verify args={args!r}")
            await _handle_verify_command(bot, user_id, chat_id, is_group, thread_id, msg, args)
            return
        log(tag, "cmd", "info", f"执行 {cmd}")
        reply = await commands.handle_command(cmd, args, user_id, chat_id, bot.store, bot=bot)
        if reply is not None:
            card_id = await _send_command_reply(bot, user_id, is_group, msg.message_id, reply)
            _track_all_card(bot, user_id, is_group, cmd, card_id)
            return

    # ── 普通消息 → 调用当前 profile 的 agent ─────────────────
    session = await bot.store.get_current(user_id, chat_id)
    log(tag, "agent", "info", f"runner={session.runner} session={session.session_id} model={session.model}")

    # 透传给 claude 内置的控制命令（如 /compact）：绝不能在前面拼话题上下文，否则
    # 消息不再以 /compact 开头，_escape_for_pty 不透传、claude 当普通文本，内置命令
    # 不触发 = 没效果。同时跳过 set_last_seen——这条命令并没有真正"读"话题内容，
    # 把未读上下文留给下一条真实消息。
    card = None
    try:
        if is_builtin_passthrough(text):
            log(tag, "thread", "info", "透传内置命令，跳过话题/群聊上下文注入")
        elif thread_id:
            card = run_card.open_early(bot, user_id, is_group, msg.message_id)
            text = await pending_start.stoppable(
                _attach_thread_context(bot, user_id, chat_id, thread_id, msg, text, card=card)
            )
            if text is None:
                return
        elif is_group:
            card = run_card.open_early(bot, user_id, is_group, msg.message_id)
            text = await pending_start.stoppable(_attach_chat_context(bot, chat_id, msg, text))
    except pending_start.Stopped:
        await run_card.show_stopped(bot, card)
        return

    await _start_agent_run(
        bot, user_id, chat_id, is_group, thread_id, msg, text, preview_text, session=session, card=card
    )


def _split_run_shortcut(user_text: str) -> tuple[str, str]:
    """用户文字以 `/low` `/opus` 这类「切换 + 执行」快捷命令开头时，拆成 ("/low ", 剩下的话)。

    带图富文本、带说明的文件会被包成「[用户发送了…] 文字内容：…」再交给 parse_command，
    命令就不在开头了、认不出来，结果按默认档位/模型跑（11-05 `/low` + 截图实测踩到）。
    把命令前缀留在包装外面，后面照常走快捷命令分支。不是快捷命令就返回 ("", 原文)。
    """
    parsed = parse_command(user_text or "")
    if parsed and (parsed[0] in MODEL_SHORTCUTS or parsed[0] in EFFORT_SHORTCUTS):
        return f"/{parsed[0]} ", parsed[1]
    return "", user_text


async def _extract_message_text(  # noqa: C901
    bot: BotInstance, user_id: str, is_group: bool, thread_id: str, msg
) -> tuple[str, str] | None:
    """把一条飞书消息转成给 agent 的正文：下载图片 / 文件、语音转写、富文本拆图。

    返回 (text, preview_text)；None = 不用处理（空消息，或已经向用户报过错）。
    群聊里只 @ 没正文时返回空 text：话题里由话题上下文补齐，普通群由群里最近的
    消息补齐（_attach_chat_context）。
    """
    tag = bot.profile.name
    text = ""
    preview_text = ""

    if msg.message_type == "text":
        try:
            text = json.loads(msg.content).get("text", "").strip()
        except Exception:
            return None
        if not text:
            return None

        if is_group:
            text = strip_lark_mentions(text, getattr(msg, "mentions", None))

        preview_text = text
        log(tag, "text", "info", f"{text[:50] if text else '(空)'}")

    elif msg.message_type == "image":
        try:
            image_key = json.loads(msg.content).get("image_key", "")
            if not image_key:
                return None
            img_path = await bot.feishu.download_image(msg.message_id, image_key)
            text = f"[用户发送了一张图片，路径：{img_path}，请读取并分析这张图片，直接回复用中文]"
            preview_text = "[图片]"
        except Exception as e:
            log(tag, "image", "error", f"下载图片失败: {e}")
            if is_group:
                try:
                    await bot.feishu.reply_card(msg.message_id, content=f"❌ 下载图片失败：{e}", loading=False)
                except Exception:
                    pass
            else:
                await bot.feishu.send_text_to_user(user_id, f"❌ 下载图片失败：{e}")
            return None

    elif msg.message_type == "audio":
        try:
            content_obj = json.loads(msg.content)
            file_key = content_obj.get("file_key", "")
            if not file_key:
                return None
            duration_ms = int(content_obj.get("duration") or 0)
            audio_path = await bot.feishu.download_file(
                msg.message_id, file_key, msg_type="audio", file_name="voice.opus"
            )
            transcript = await bot.feishu.speech_to_text(audio_path, file_id=msg.message_id)
            if not transcript:
                raise RuntimeError("识别结果为空（可能没说话或环境噪音过大）")
            text = (
                f"[用户发送了一条语音消息（{duration_ms // 1000}s），以下为自动转写，"
                f"可能存在同音字/分词误差，请按口语理解]\n{transcript}"
            )
            preview_text = f"🎤 {transcript[:40]}"
            log(tag, "audio", "info", f"转写 {duration_ms}ms → {transcript[:50]}")
        except Exception as e:
            log(tag, "audio", "error", f"语音转写失败: {e}")
            if is_group:
                try:
                    await bot.feishu.reply_card(msg.message_id, content=f"❌ 语音转写失败：{e}", loading=False)
                except Exception:
                    pass
            else:
                await bot.feishu.send_text_to_user(user_id, f"❌ 语音转写失败：{e}")
            return None

    elif msg.message_type == "file":
        try:
            content_obj = json.loads(msg.content)
            file_key = content_obj.get("file_key", "")
            file_name = content_obj.get("file_name", "") or "file"
            if not file_key:
                return None
            fpath = await bot.feishu.download_file(msg.message_id, file_key, msg_type="file", file_name=file_name)
            text = f"[用户发送了文件：{file_name}，本地路径：{fpath}。请根据需要读取该文件并分析，用中文回复。]"
            # Telegram 的文件/视频可以带一句说明（caption），Lark 的 file 消息没有
            # 这个字段，所以这里读到就带上、读不到就照旧。
            caption = (content_obj.get("caption") or "").strip()
            prefix, caption = _split_run_shortcut(caption)
            if caption:
                text += f"\n用户对这个文件的说明：{caption}"
            preview_text = f"[文件 {file_name}]"
            if prefix:
                text = prefix + text
                preview_text = prefix + preview_text
        except Exception as e:
            log(tag, "file", "error", f"下载文件失败: {e}")
            if is_group:
                try:
                    await bot.feishu.reply_card(msg.message_id, content=f"❌ 下载文件失败：{e}", loading=False)
                except Exception:
                    pass
            else:
                await bot.feishu.send_text_to_user(user_id, f"❌ 下载文件失败：{e}")
            return None

    elif msg.message_type == "post":
        post_text = parse_post_content(msg.content).strip()
        image_keys = extract_post_image_keys(msg.content)

        if is_group:
            post_text = strip_lark_mentions(post_text, getattr(msg, "mentions", None))

        img_paths: list[str] = []
        for ik in image_keys:
            try:
                path = await bot.feishu.download_image(msg.message_id, ik)
                img_paths.append(path)
            except Exception as e:
                log(tag, "post", "warn", f"下载 post 图片失败 key={ik[:8]}...: {e}")

        if not post_text and not img_paths and not is_group:
            log(tag, "post", "info", "空内容，忽略")
            return None

        if img_paths:
            paths_list = "\n".join(f"  - {p}" for p in img_paths)
            prefix, user_words = _split_run_shortcut(post_text)
            caption = user_words or "（无文字说明）"
            text = prefix + (
                f"[用户发送了富文本消息，含 {len(img_paths)} 张图片]\n"
                f"文字内容：{caption}\n"
                f"图片路径：\n{paths_list}\n"
                f"请读取并分析这些图片，结合文字回复（中文）。"
            )
            preview_text = prefix + (user_words[:40] if user_words else f"[富文本 + {len(img_paths)} 图]")
        else:
            text = post_text
            preview_text = post_text

        log(tag, "post", "info", f"text_len={len(post_text)} imgs={len(img_paths)}")

    else:
        return None

    return text, preview_text


async def _peer_work_block(bot: BotInstance, user_id: str, chat_id: str) -> str:
    """同一话题里本机别的 bot 干过的活 → 给本 bot 的提示词块（见 peer_transcripts）。

    本会话第一次开工给全部，之后只给对方有新进展的；出任何错都只记日志、返回空串。
    """
    tag = bot.profile.name
    try:
        import peer_transcripts

        cur = await bot.store.get_current_raw(user_id, chat_id)
        fresh = not cur.get("session_id")
        seen = await bot.store.get_peer_seen(user_id, chat_id)
        snaps = peer_transcripts.snapshot(chat_id, tag, list(shared.bots.values()))
        if not snaps:
            return ""
        block, new_seen = await asyncio.to_thread(
            peer_transcripts.collect, chat_id, snaps, self_cwd=cur.get("cwd") or "", seen=seen, fresh=fresh
        )
        if new_seen != seen:
            await bot.store.set_peer_seen(user_id, chat_id, new_seen)
        if block:
            log(tag, "thread", "info", f"转交其他 bot 的工作过程（{'新会话' if fresh else '有更新'}）")
        return block
    except Exception as e:
        log(tag, "thread", "warn", f"整理其他 bot 的工作过程失败（不影响本轮）: {e}")
        return ""


async def _attach_thread_context(
    bot: BotInstance,
    user_id: str,
    chat_id: str,
    thread_id: str,
    msg,
    text: str,
    *,
    card: asyncio.Task[str] | None = None,
) -> str | None:
    """把上次读到之后的话题消息（含先发的图片 / 文件）拼到 text 前面，并推进 last_seen。
    card = 已经在发的占位卡（run_card.open_early），不跑时提示写在它上面。

    返回拼好的正文；None = 已经回了用户提示（拉历史失败又没有正文），不用再跑。
    """
    tag = bot.profile.name
    try:
        last_seen = await bot.store.get_last_seen(user_id, chat_id)
        context_block, ctx_paths, ctx_err = await thread_context.build_thread_context(
            bot.feishu,
            thread_id,
            last_seen,
            msg.message_id,
            cli_profile=bot.profile.lark_cli_profile or bot.profile.name,
        )
        if ctx_err:
            # 拉历史失败（多半缺 im:message.group_msg 权限）。不再静默吞掉：
            # 结构化告警 + 告诉用户读不到历史。失败时【不推进 last_seen】，
            # 权限修好后下次仍能补全这段 backlog。
            log(tag, "thread", "warn", f"拉取话题历史失败: {ctx_err}")
            hint = run_text.thread_ctx_error_hint(ctx_err)
            if text.strip():
                text = f"{hint}\n\n【用户说】\n{text}"
            else:
                # 只 @ 没正文，本来就指望历史 → 直接回提示，不浪费一次 runner 调用
                await run_card.tell_instead(bot, msg.message_id, card, hint)
                return None
        else:
            peer_block = await _peer_work_block(bot, user_id, chat_id)
            if peer_block:
                context_block = f"{context_block}\n\n{peer_block}" if context_block else peer_block
            if context_block:
                log(
                    tag,
                    "thread",
                    "info",
                    f"注入上下文 last_seen={last_seen[:12] if last_seen else '-'}, 附件={len(ctx_paths)}",
                )
                if text.strip():
                    text = f"{context_block}\n\n【用户刚刚 @ 你并说】\n{text}"
                else:
                    text = f"{context_block}\n\n【用户刚刚 @ 你，没有新正文，请基于上方内容回复】"
            pending_start.set_prompt(text)  # 游标一推进，这段历史重启后就拼不回来了
            await bot.store.set_last_seen(user_id, chat_id, msg.message_id)
    except Exception as e:
        log(tag, "thread", "warn", f"构建上下文失败（继续处理当前消息）: {e}")
    return text


async def _attach_chat_context(bot: BotInstance, chat_id: str, msg, text: str) -> str:
    """普通群（非话题）里的 @：只 @ 没正文 → 拼上群里最近的消息；引用回复某条 → 拼上被引用的那条。

    以前普通群里单独补的一条 @、或引用回复只写 @，都被当空消息直接丢掉，发的人等不到任何回应。
    拉不到上下文时原样返回，空正文由 _start_agent_run 回一句提示，不再静默。
    """
    tag = bot.profile.name
    parent_id = getattr(msg, "parent_id", None)
    parent_id = parent_id if isinstance(parent_id, str) else ""
    if text.strip() and not parent_id:
        return text
    cli_profile = bot.profile.lark_cli_profile or bot.profile.name
    msg_chat_id = getattr(msg, "chat_id", None)
    try:
        if text.strip():
            block, paths, err = await thread_context.build_quoted_context(
                bot.feishu, parent_id, cli_profile=cli_profile
            )
        else:
            block, paths, err = await thread_context.build_chat_context(
                bot.feishu,
                msg_chat_id if isinstance(msg_chat_id, str) and msg_chat_id else chat_id,
                msg.message_id,
                parent_id=parent_id,
                cli_profile=cli_profile,
            )
    except Exception as e:
        log(tag, "chat", "warn", f"构建群上下文失败（继续处理当前消息）: {e}")
        return text
    if err:
        log(tag, "chat", "warn", f"拉取群消息失败: {err}")
        return text
    if not block:
        return text
    log(tag, "chat", "info", f"注入群上下文 {'引用' if text.strip() else '最近消息'} 附件={len(paths)}")
    if text.strip():
        return f"{block}\n\n【用户引用回复上面这条消息，@ 你并说】\n{text}"
    return (
        f"{block}\n\n【用户刚刚 @ 你，没有写正文。请结合上方的消息判断要你做什么"
        f"（通常是最近一条还没人回答的问题，或被引用的那条），直接回复】"
    )


async def _start_agent_run(
    bot: BotInstance,
    user_id: str,
    chat_id: str,
    is_group: bool,
    thread_id: str,
    msg,
    text: str,
    preview_text: str,
    *,
    session=None,
    card: asyncio.Task[str] | None = None,
):
    """开占位卡片（card = 已经在发的那张）、拼系统提示，交给 _run_and_display 跑。
    调用方须已持有 per-chat lock。"""
    tag = bot.profile.name
    if session is None:
        session = await bot.store.get_current(user_id, chat_id)
    if not text.strip():
        await run_card.tell_instead(
            bot, msg.message_id, card, "ℹ️ 只 @ 了我但没有正文，也读不到前面的消息。请补一句说明你想做什么。"
        )
        return

    pending_start.set_prompt(text)
    try:
        card_msg_id = await (card or run_card.open_for(bot, user_id, is_group, msg.message_id))
    except Exception as e:
        log(tag, "card", "error", f"发送占位卡片失败: {e}")
        if is_group:
            try:
                await bot.feishu.reply_card(msg.message_id, content=f"❌ 发送消息失败：{e}", loading=False)
            except Exception:
                pass
        else:
            await bot.feishu.send_text_to_user(user_id, f"❌ 发送消息失败：{e}")
        return

    raw_chat_id = chat_id.split(":", 1)[0] if ":" in chat_id else chat_id
    lark_sys = run_entry.build_lark_system_prompt(
        bot.profile,
        raw_chat_id,
        thread_id,
        msg.message_id,
        is_group,
        asker_open_id=user_id,
        runner=session.runner,
        bot_username=getattr(bot.feishu, "bot_username", ""),
    )

    await run_entry.run_and_display(
        bot,
        user_id,
        chat_id,
        is_group,
        text,
        card_msg_id,
        session,
        msg.message_id,
        preview_text=preview_text,
        append_system_prompt=lark_sys,
    )


# ── 卡片按钮点击处理 ─────────────────────────────────────────


def _resolve_bot_from_value(value: dict) -> BotInstance | None:
    """从按钮 value.profile 取 BotInstance；兼容老卡片（无 profile 字段）时取第一个 profile。"""
    name = value.get("profile") if isinstance(value, dict) else None
    if name and name in shared.bots:
        return shared.bots[name]
    if len(shared.bots) == 1:
        return next(iter(shared.bots.values()))
    return None


def card_action_ext(
    bot: BotInstance,
    action_type: str,
    value: dict,
    *,
    user_id: str,
    chat_id: str,
    clicked_msg_id: str,
    option: str = "",
    form_value: dict | None = None,
) -> tuple[str, str] | None:
    """返回 (toast 类型, 文案)；不是这里管的动作返回 None。跑在回调线程里。"""

    def submit(coro):
        asyncio.run_coroutine_threadsafe(coro, shared.bot_loop)

    if action_type == "stop_run":
        run = bot.active_runs.get_run(user_id, chat_id)
        starting = stopping.starting_run(bot, user_id, chat_id) if run is None else None
        if starting is not None and starting.get("card_msg_id") == clicked_msg_id:
            if starting.get("stopped"):
                return "info", "正在停止，请稍候"
            shared.bot_loop.call_soon_threadsafe(stopping.stop_starting_run, bot, starting)
            return "info", "正在停止…"
        if run is None or run.card_msg_id != clicked_msg_id:
            return "info", "这个任务已经结束了"
        if run.stop_requested:
            return "info", "正在停止，请稍候"
        submit(stopping.stop_from_card(bot, user_id, chat_id, clicked_msg_id))
        return "info", "正在停止…"

    if action_type == "run_cmd_select":
        opts = value.get("opts") or []
        if not option or option not in opts:
            return "warning", "选项无效，请重新打开菜单"
        submit(handle_menu_command(bot, user_id, chat_id, option, clicked_msg_id))
        from command_handlers.overview import run_cmd_toast

        return "info", run_cmd_toast(option)

    if action_type == "ask_answer":
        ask = ask_user.get(str(value.get("ask_id") or ""))
        if ask is None:
            return "info", "这个问题已经失效了"
        if value.get("form"):
            answers, err = ask_user.answers_from_form(ask, form_value)
            if answers is None:
                return "warning", err
        else:
            answers = ask_user.answers_from_option(ask, value.get("opt"))
            if answers is None:
                return "warning", "选项无效"
        if not ask_user.resolve(ask, answers, via="card"):
            return "info", "已经回答过了"
        return "success", "已提交，AI 接着干"

    if action_type == "cron_op":
        op = str(value.get("op") or "")
        name = str(value.get("name") or "")
        if op not in ("pause", "resume", "cancel") or not name:
            return "warning", "按钮无效"
        submit(handle_cron_op(bot, user_id, chat_id, op, name, clicked_msg_id))
        return "info", {"pause": "正在暂停…", "resume": "正在恢复…", "cancel": "正在删除…"}[op]

    return None


def on_card_action(bot: BotInstance, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
    """用户点击卡片按钮（SDK 长连接回调路径）"""
    # 通知 runtime 刷新最近活动时间
    try:
        from runtime import touch_event

        touch_event()
    except Exception:
        pass

    event = data.event
    user_id = event.operator.open_id
    value = event.action.value or {}
    action_type = value.get("action", "")
    chat_id = value.get("cid", user_id)
    clicked_msg_id = event.context.open_message_id if event.context else None
    callback_chat_id = event.context.open_chat_id if event.context else ""

    header = data.header
    source_valid = bool(
        header
        and data.schema == "2.0"
        and header.event_type == "card.action.trigger"
        and header.app_id == bot.profile.app_id
        and value.get("profile") == bot.profile.name
    )
    if not source_valid:
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "warning"
        toast.content = "按钮已过期，请重新操作"
        resp.toast = toast
        return resp

    verified, reason = verify_action_value(
        value, bot.profile.app_secret, user_id=user_id, message_id=clicked_msg_id or ""
    )
    context_valid = card_context_matches(user_id, chat_id, callback_chat_id or "")
    if not verified or not context_valid or not card_security.card_action_allowed(bot.profile, user_id, chat_id):
        log(bot.profile.name, "card", "warn", f"拒绝卡片动作 user={user_id[:8]}... reason={reason or 'acl/replay'}")
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "warning"
        toast.content = "按钮无效或已过期，请重新操作"
        resp.toast = toast
        return resp
    if not claim_event(bot.profile.name, header.event_id or ""):
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "info"
        toast.content = "该操作已处理"
        resp.toast = toast
        return resp

    ext = card_action_ext(
        bot,
        action_type,
        value,
        user_id=user_id,
        chat_id=chat_id,
        clicked_msg_id=clicked_msg_id or "",
        option=getattr(event.action, "option", None) or "",
        form_value=getattr(event.action, "form_value", None) or {},
    )
    if ext is not None:
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type, toast.content = ext
        resp.toast = toast
        return resp

    if action_type == "set_mode":
        mode = value.get("mode", "")
        if mode:
            asyncio.run_coroutine_threadsafe(
                handle_set_mode(bot, user_id, chat_id, mode, clicked_msg_id), shared.bot_loop
            )
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "success"
        toast.content = f"已切换: {mode}"
        resp.toast = toast
        return resp

    if action_type == "run_cmd":
        cmd_text = value.get("cmd", "")
        if cmd_text:
            asyncio.run_coroutine_threadsafe(
                handle_menu_command(bot, user_id, chat_id, cmd_text, clicked_msg_id), shared.bot_loop
            )
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "info"
        from command_handlers.overview import run_cmd_toast

        toast.content = run_cmd_toast(cmd_text)
        resp.toast = toast
        return resp

    if action_type == "switch_usage":
        name = value.get("name", "")
        if name:
            asyncio.run_coroutine_threadsafe(
                handle_switch_usage(bot, user_id, chat_id, name, clicked_msg_id), shared.bot_loop
            )
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "info"
        from command_handlers.claude_accounts import switch_target_label

        toast.content = f"正在切换到 {switch_target_label(name)}…"
        resp.toast = toast
        return resp

    if action_type == "resume_session":
        sid = value.get("sid", "")
        if sid:
            asyncio.run_coroutine_threadsafe(
                handle_resume_session(bot, user_id, chat_id, sid, clicked_msg_id), shared.bot_loop
            )
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "info"
        toast.content = "正在恢复..."
        resp.toast = toast
        return resp

    reply_text = value.get("reply", "")
    if reply_text:
        asyncio.run_coroutine_threadsafe(
            handle_button_reply(bot, user_id, chat_id, reply_text, clicked_msg_id), shared.bot_loop
        )

    resp = P2CardActionTriggerResponse()
    toast = CallBackToast()
    toast.type = "info"
    toast.content = f"已发送: {reply_text}"
    resp.toast = toast
    return resp


async def handle_menu_command(bot: BotInstance, user_id: str, chat_id: str, cmd_text: str, card_msg_id: str):
    is_group = chat_id != user_id
    parsed = parse_command(cmd_text)
    if not parsed:
        return
    cmd, args = parsed

    if cmd == "stop":
        reply_text = await stopping.handle_stop_command(bot, user_id, chat_id)
        if card_msg_id:
            try:
                await bot.feishu.update_card(card_msg_id, reply_text)
            except Exception:
                pass
        return

    if cmd == "restart":
        await restarting.handle_restart_request(bot, user_id, is_group, "", card_msg_id=card_msg_id)
        return

    async def _run() -> None:
        reply = await commands.handle_command(cmd, args, user_id, chat_id, bot.store, bot=bot)
        if reply is None or not card_msg_id:
            return
        try:
            await _render_command_card(bot, user_id, card_msg_id, reply)
        except Exception as e:
            log(bot.profile.name, "menu", "error", f"菜单命令卡片更新失败: {e}")

    if cmd == "all" and card_msg_id:
        # 和自动刷新排队：两边各算各的再抢着写，旧结果可能盖掉刚切的号
        lock = _all_card_lock(card_msg_id)
        async with lock:
            await _run()
    else:
        await _run()


async def _render_command_card(bot: BotInstance, user_id: str, card_msg_id: str, reply) -> None:
    """把 handle_command 的返回值原地渲染到一张已有的卡上。失败抛异常，调用方自己决定怎么办。"""
    if isinstance(reply, dict):
        reply_text, reply_buttons = reply["text"], reply.get("buttons", [])
    else:
        reply_text, reply_buttons = reply, []
    layout = _command_card_layout(reply, bot, user_id)

    for btn in reply_buttons:
        val = btn.get("value")
        if isinstance(val, dict):
            val.setdefault("profile", bot.profile.name)
            val["_cc_uid"] = user_id

    if reply_buttons or _has_rich_layout(layout):
        short = all(len(b["text"]) <= 12 for b in reply_buttons)
        await bot.feishu.update_card_with_buttons(card_msg_id, reply_text, reply_buttons, flow=short, **layout)
    else:
        await bot.feishu.update_card(card_msg_id, _command_plain_text(reply_text, layout))


# 同一张 /all 卡上的「重算 + 写卡」一次只跑一个（按钮点的和自动刷新的）。
# 弱引用表：没人在用的锁自己回收，不用另外清。
_all_card_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _all_card_lock(card_msg_id: str) -> asyncio.Lock:
    lock = _all_card_locks.get(card_msg_id)
    if lock is None:
        lock = asyncio.Lock()
        _all_card_locks[card_msg_id] = lock
    return lock


async def refresh_all_card(bot: BotInstance, user_id: str, card_msg_id: str) -> None:
    """自动刷新（all_autorefresh）：按私聊重跑一遍 /all，原地写回这张卡。写不上抛异常。"""
    # 和点卡上按钮同一道名单：这人后来被拿出名单了，就别再往他的卡上写用量
    if not card_security.card_action_allowed(bot.profile, user_id, user_id):
        raise PermissionError("这人已不在可用名单里")
    lock = _all_card_lock(card_msg_id)
    async with lock:
        reply = await commands.handle_command("all", "", user_id, user_id, bot.store, bot=bot)
        if reply is not None:
            await _render_command_card(bot, user_id, card_msg_id, reply)


# main.py 启动时填：改完定时任务 yaml 后重载 scheduler（同 http /reload）
CRON_RELOAD = None


async def handle_cron_op(bot: BotInstance, user_id: str, chat_id: str, op: str, name: str, card_msg_id: str) -> None:
    """/cron 卡片上的暂停 / 恢复 / 删除：改完原地把卡片刷新成最新列表。"""
    import cron_store
    from command_handlers.crons import cron_overview

    raw_chat = chat_id.split(":", 1)[0]
    fn = {"pause": cron_store.pause, "resume": cron_store.resume, "cancel": cron_store.cancel}[op]
    reload_fn = CRON_RELOAD
    if reload_fn is None:
        import scheduler

        reload_fn = scheduler.reload_tasks
    try:
        res = await asyncio.to_thread(fn, name, chat_id=raw_chat, reload_fn=reload_fn)
    except Exception as e:
        res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    verb = {"pause": "暂停", "resume": "恢复", "cancel": "删除"}[op]
    headline = f"✅ 已{verb} `{name}`" if res.get("ok") else f"❌ {verb}失败：{res.get('error')}"
    log(bot.profile.name, "cron", "info" if res.get("ok") else "warn", f"卡片{verb}定时任务 {name}: {headline}")
    if card_msg_id:
        await handle_menu_command_reply(
            bot, user_id, card_msg_id, await asyncio.to_thread(cron_overview, chat_id, headline)
        )


async def handle_menu_command_reply(bot: BotInstance, user_id: str, card_msg_id: str, reply) -> None:
    """把一个命令回复（str 或 dict）原地画到已有卡片上。"""
    if isinstance(reply, dict):
        reply_text, reply_buttons = reply["text"], reply.get("buttons", [])
    else:
        reply_text, reply_buttons = reply, []
    layout = _command_card_layout(reply, bot, user_id)
    for btn in reply_buttons:
        val = btn.get("value")
        if isinstance(val, dict):
            val.setdefault("profile", bot.profile.name)
            val["_cc_uid"] = user_id
    try:
        if reply_buttons or _has_rich_layout(layout):
            short = all(len(b["text"]) <= 12 for b in reply_buttons)
            await bot.feishu.update_card_with_buttons(card_msg_id, reply_text, reply_buttons, flow=short, **layout)
        else:
            await bot.feishu.update_card(card_msg_id, _command_plain_text(reply_text, layout))
    except Exception as e:
        log(bot.profile.name, "menu", "error", f"命令卡片更新失败: {e}")


async def handle_switch_usage(bot: BotInstance, user_id: str, chat_id: str, name: str, card_msg_id: str):
    """点击 /usage 里的账户按钮：切换账户后把当前卡片原地重渲染成最新 /usage。

    与直接跑 `/switch` 的区别——不把整张卡换成裸切换提示，而是切完立刻重出一份
    /usage（切换后的账户置顶 ● + 按钮保留），顶部只加一行切换结果 headline。

    切哪套账户由**当前 chat 的 runner** 决定（按钮就是按它渲染出来的）：
    agy runner 切 Antigravity 的 Google 号，codex runner 切 ChatGPT 号（本机 codex bot 共用），
    其余走 Claude Code 账户。
    """
    from command_handlers.agy_accounts import switch_agy_account as _switch_agy_account
    from command_handlers.claude_accounts import switch_claude_account as _switch_claude_account
    from command_handlers.claude_usage import get_usage as _get_usage
    from command_handlers.codex_accounts import CODEX_ADMIN_ONLY as _CODEX_ADMIN_ONLY
    from command_handlers.codex_accounts import codex_is_admin as _codex_is_admin
    from command_handlers.codex_accounts import switch_codex_account as _switch_codex_account

    cur = await bot.store.get_current_raw(user_id, chat_id)
    runner = str(cur.get("runner") or getattr(getattr(bot, "profile", None), "runner", "claude")).lower()

    if runner == "agy":
        switch_result = await asyncio.to_thread(_switch_agy_account, name)
        usage = await commands.handle_command("usage", "", user_id, chat_id, bot.store, bot)
    elif runner == "codex":
        # codex 切的是本机全局 ~/.codex/auth.json（所有 codex bot 共用），只放管理员
        if _codex_is_admin(bot, user_id):
            switch_result = await asyncio.to_thread(_switch_codex_account, name)
        else:
            switch_result = _CODEX_ADMIN_ONLY
        usage = await commands.handle_command("usage", "", user_id, chat_id, bot.store, bot)
    else:
        switch_result = await asyncio.to_thread(_switch_claude_account, name)
        usage = await asyncio.to_thread(_get_usage, chat_id)
    headline = (switch_result or "").split("\n", 1)[0].strip()
    # 卡片按钮不走 [cmd] 日志，这里留一行：谁、在哪、切到了什么
    log(
        bot.profile.name,
        "switcher",
        "info",
        f"卡片按钮切账户 user={user_id[:8]}... runner={runner} → {name}: {headline[:60]}",
    )

    if isinstance(usage, dict):
        usage_text, buttons = usage["text"], usage.get("buttons", [])
    else:
        usage_text, buttons = usage, []
    layout = _command_card_layout(usage, bot, user_id)

    text = f"{headline}\n\n{usage_text}" if headline else usage_text

    for btn in buttons:
        val = btn.get("value")
        if isinstance(val, dict):
            val.setdefault("profile", bot.profile.name)
            val["_cc_uid"] = user_id

    if not card_msg_id:
        return
    try:
        if buttons:
            short = all(len(b["text"]) <= 12 for b in buttons)
            await bot.feishu.update_card_with_buttons(card_msg_id, text, buttons, flow=short, **layout)
        else:
            await bot.feishu.update_card(card_msg_id, text)
    except Exception as e:
        log(bot.profile.name, "switch_usage", "error", f"切换后刷新 /usage 卡片失败: {e}")


async def handle_resume_session(bot: BotInstance, user_id: str, chat_id: str, session_id: str, card_msg_id: str):
    sid, old_title = await bot.store.resume_session(user_id, chat_id, session_id)
    if not sid:
        log(bot.profile.name, "resume", "warn", f"未找到 session: {session_id[:8]}")
        return
    log(bot.profile.name, "resume", "info", f"已恢复 session: {sid[:8]}")
    if card_msg_id:
        try:
            name = bot.store.get_summary(user_id, sid) or f"#{sid[:8]}"
            text = f"✅ 已恢复会话「{name}」，继续对话吧。"
            if old_title:
                text += f"\n上个会话：「{old_title}」"
            await bot.feishu.update_card(card_msg_id, text)
        except Exception:
            pass


async def handle_set_mode(bot: BotInstance, user_id: str, chat_id: str, mode: str, card_msg_id: str):
    from command_handlers.sessions import VALID_MODES

    await bot.store.set_permission_mode(user_id, chat_id, mode)
    desc = VALID_MODES.get(mode, "")
    log(bot.profile.name, "mode", "info", f"user={user_id[:8]}... mode={mode}")
    if card_msg_id:
        try:
            await bot.feishu.update_card(card_msg_id, f"✅ 已切换为 **{mode}**\n{desc}")
        except Exception:
            pass


async def handle_button_reply(bot: BotInstance, user_id: str, chat_id: str, text: str, clicked_msg_id: str):
    is_group = chat_id != user_id
    with pending_start.track(
        bot,
        user_id=user_id,
        chat_id=chat_id,
        is_group=is_group,
        thread_id=chat_id.partition(":")[2],
        anchor=clicked_msg_id or "",
        prompt=text,
    ):
        await _button_reply(bot, user_id, chat_id, is_group, text, clicked_msg_id)


async def _button_reply(bot: BotInstance, user_id: str, chat_id: str, is_group: bool, text: str, clicked_msg_id: str):
    lock = bot._ensure_chat_lock(chat_id)

    if lock.locked() and clicked_msg_id:
        try:
            await bot.feishu.reply_text(clicked_msg_id, "📬 前面还有任务在跑，排队中（/stop 可打断）")
        except Exception:
            pass

    async with lock:
        try:
            session = await bot.store.get_current(user_id, chat_id)
            try:
                card_msg_id = await run_card.open_card(
                    lambda: (
                        bot.feishu.reply_card(clicked_msg_id, loading=True)
                        if is_group and clicked_msg_id
                        else bot.feishu.send_card_to_user(user_id, loading=True)
                    )
                )
            except Exception as e:
                log(bot.profile.name, "btn", "error", f"按钮回复占位卡片失败: {e}")
                return
            raw_chat_id, _, btn_thread_id = chat_id.partition(":")
            lark_sys = run_entry.build_lark_system_prompt(
                bot.profile,
                raw_chat_id,
                btn_thread_id,
                clicked_msg_id or "",
                is_group,
                asker_open_id=user_id,
                runner=session.runner,
            )
            await run_entry.run_and_display(
                bot,
                user_id,
                chat_id,
                is_group,
                text,
                card_msg_id,
                session,
                clicked_msg_id or "",
                append_system_prompt=lark_sys,
            )
        except Exception as e:
            log(bot.profile.name, "btn", "error", f"按钮回复处理异常: {type(e).__name__}: {e}")
            traceback.print_exc(file=sys.stdout)


# ── CLI Handover ─────────────────────────────────────────────


async def handle_handover(
    session_id: str, cwd: str, model: str, profile_name: str = "", target_user: str = "", target_chat: str = ""
) -> dict:
    """处理来自 CLI 的 handover 请求。profile_name 为空时自动选第一个。"""
    bot: BotInstance | None = None
    if profile_name:
        bot = shared.bots.get(profile_name)
    if bot is None:
        if not shared.bots:
            return {"ok": False, "error": "no bot profile loaded"}
        bot = next(iter(shared.bots.values()))

    user_id = target_user or bot.store.find_primary_user()
    if not user_id:
        return {"ok": False, "error": f"no user found in profile {bot.profile.name}, pass user_id param"}

    chat_id = target_chat or user_id

    result = await bot.store.handover_session(user_id, chat_id, session_id, cwd=cwd, model=model)

    cur = await bot.store.get_current_raw(user_id, chat_id)
    display_cwd = cur.get("cwd", "~")
    display_model = cur.get("model_override") or bot.store.default_model_for(chat_id, cur.get("runner"))
    display_mode = cur.get("permission_mode", "bypassPermissions")
    old_summary = result.get("old_summary", "")
    old_note = f"\n上个会话：「{old_summary}」" if old_summary else ""

    notify_text = (
        f"**CLI 会话已接入**（profile `{bot.profile.name}`）\n"
        f"Session: `{session_id[:12]}...`\n"
        f"目录: `{display_cwd}`\n"
        f"模型: `{display_model}`\n"
        f"模式: `{display_mode}`{old_note}\n\n"
        f"直接发消息即可继续对话。"
    )

    try:
        await bot.feishu.send_card_to_user(user_id, content=notify_text, loading=False)
    except Exception as e:
        log(bot.profile.name, "handover", "warn", f"推送通知失败: {e}")

    log(bot.profile.name, "handover", "info", f"session={session_id[:8]}... cwd={display_cwd}")
    return {"ok": True, "profile": bot.profile.name, "user_id": user_id, "session_id": session_id}


# ── /spawn：在指定 (user, chat:thread) 起一条全新 session ────


async def handle_spawn(bot: BotInstance, user_id: str, **kwargs) -> tuple[bool, str]:
    """开新 session 跑一条指令（参数和返回值见 _handle_spawn）；开跑前赶上重启也不丢。"""
    chat_id = f"{kwargs.get('chat_id_raw', '')}:{kwargs.get('thread_id', '')}"
    with pending_start.track(
        bot,
        user_id=user_id,
        chat_id=chat_id,
        is_group=True,
        thread_id=kwargs.get("thread_id", ""),
        anchor=kwargs.get("anchor_message_id", ""),
        prompt=kwargs.get("prompt", ""),
        spawn=dict(kwargs),
    ):
        return await _handle_spawn(bot, user_id, **kwargs)


async def _handle_spawn(
    bot: BotInstance,
    user_id: str,
    chat_id_raw: str,
    thread_id: str,
    anchor_message_id: str,
    prompt: str,
    model: str = "",
    effort: str = "",
    cwd: str = "",
    workspace: str = "",
    runner: str = "",
    cron: str = "",
) -> tuple[bool, str]:
    """在 (user, chat_id_raw:thread_id) 这一格强制开新 session 跑 prompt。

    cron：这一轮是哪条定时任务触发的（任务名），只用来记进 runs.jsonl。

    runner：这条话题换个后端跑（不传 = bot 的 profile runner）。派活点名了某个后端、
    但本机没有专门跑它的 bot 时用（目前只有 pi，见 http_server.runner_fallback_for）。

    设计场景：大群里的"调度 session"读完上下文后，用 lark-cli 在会话群创建新话题，
    再 curl 这个端点把后续工作派给独立 session。和 WS 路径不冲突——这是绕过 WS 的
    内部触发入口。

    cwd/workspace：**强制这条 session 的工作目录**。新话题的 cwd 默认来自
    `<PROFILE>_CHAT_CWD_<chat_id>` / DEFAULT_CWD，而外部触发 API 的 route 要求
    "群 → workspace" 由配置钉死，所以在这里显式落一次，不依赖 env 里那份映射。

    返回 (ok, text)：ok=True 时 text 是子会话最终响应文本；ok=False 时 text 是
    失败原因（忙被拒 / 卡片失败 / agent 出错等）。此前所有失败路径都裸 return None，
    dispatch_task 的 done-callback 无法区分"跑完了"和"根本没跑"，掉活会被记成 ✅。
    """
    tag = bot.profile.name

    # 兜底：dispatcher Claude 偶尔会把 anchor 的 message_id (om_xxx) 当成 thread_id 传过来。
    # 这样起的 session chat_key 是 oc_xxx:om_xxx，跟用户后续在该话题 @ bot 时构造的
    # oc_xxx:omt_xxx 不匹配，session 就丢了。识别出 om_xxx 形式 → 主动 mget 转成真 thread_id。
    if thread_id.startswith("om_") and not thread_id.startswith("omt_"):
        # 网络瞬断 / SSL handshake 超时会让单次 mget 失败 → 必须重试。
        # 退避：1s, 3s, 7s（总 11s 上限），3 次都失败再放弃。
        actual = ""
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                actual = await bot.feishu.get_message_thread_id(thread_id)
                if actual and actual.startswith("omt_"):
                    break
            except Exception as e:
                last_err = e
                log(tag, "spawn", "warn", f"mget thread_id 失败 (try {attempt + 1}/3) {thread_id[:14]}...: {e}")
            if attempt < 2:
                await asyncio.sleep(1 + attempt * 2)
        if actual and actual.startswith("omt_"):
            log(tag, "spawn", "info", f"自动修正 thread_id: {thread_id[:14]}... → {actual[:14]}...")
            thread_id = actual
        else:
            reason = f"mget 三次失败: {last_err}" if last_err else "mget 返回空 thread_id"
            log(tag, "spawn", "warn", f"拒绝：thread_id={thread_id[:14]}... — {reason}")
            try:
                await bot.feishu.reply_text(
                    anchor_message_id,
                    f"⚠️ /spawn 无法转换 thread_id（{thread_id[:14]}...）：{reason}。通常是网络瞬断；下个 cron 会重试。",
                )
            except Exception:
                pass
            return (False, f"thread_id 转换失败：{reason}")

    chat_id = f"{chat_id_raw}:{thread_id}"
    pending_start.update(chat_id=chat_id, thread_id=thread_id)
    if cron:
        run_metrics.RUN_CRON[chat_id] = cron

    lock = bot._ensure_chat_lock(chat_id)
    if lock.locked():
        try:
            await bot.feishu.reply_text(anchor_message_id, "⚠️ 这条话题里已有任务在跑，spawn 已忽略")
        except Exception:
            pass
        log(tag, "spawn", "warn", f"拒绝：目标话题忙 chat={chat_id_raw[:10]}... thread={thread_id[:10]}...")
        return (False, "目标话题已有任务在跑，spawn 被拒（忙）")

    async with lock:
        try:
            await bot.store.new_session(user_id, chat_id)
            if runner:
                await bot.store.set_runner(user_id, chat_id, runner)
            if model:
                child_runner = runner or bot.profile.runner
                user_acl.refresh(bot.profile)  # 兜底模型读 profile，先吃进 .env 的改动
                if not is_model_compatible_with_runner(model, child_runner):
                    # profile 的默认模型属于 profile 的 runner；换了后端就让那个后端用它自己的默认
                    profile_fallback = "" if runner else (bot.profile.dispatch_model or bot.profile.default_model or "")
                    corrected = normalize_model_for_runner("", child_runner, fallback=profile_fallback)
                    log(
                        tag,
                        "spawn",
                        "warn",
                        f"spawn model={model!r} 不兼容 runner={child_runner}，已自动修正为 {corrected!r}",
                    )
                    model = corrected
                if model:
                    await bot.store.set_model(user_id, chat_id, model)
            # 新话题的 effort_override 一律是 None，定时任务/派单要指定强度只能在这里落
            if effort:
                await bot.store.set_effort(user_id, chat_id, effort)
            if cwd:
                await bot.store.set_cwd(user_id, chat_id, cwd, workspace or None)
            session = await bot.store.get_current(user_id, chat_id)

            try:
                card_msg_id = await run_card.open_card(lambda: bot.feishu.reply_card(anchor_message_id, loading=True))
            except Exception as e:
                log(tag, "spawn", "error", f"占位卡片发送失败: {e}")
                try:
                    await bot.feishu.reply_text(anchor_message_id, f"❌ spawn 失败：{e}")
                except Exception:
                    pass
                return (False, f"占位卡片发送失败：{e}")

            lark_sys = run_entry.build_lark_system_prompt(
                bot.profile,
                chat_id_raw,
                thread_id,
                anchor_message_id,
                is_group=True,
                asker_open_id=user_id,
                runner=session.runner,
            )

            log(
                tag,
                "spawn",
                "info",
                f"user={user_id[:8]}... chat={chat_id_raw[:10]}... "
                f"thread={thread_id[:10]}... anchor={anchor_message_id[:12]}... "
                f"prompt_len={len(prompt)}",
            )

            # 返回子会话最终响应文本，供 dispatch_task 的 done-callback 内联进唤醒消息。
            # _run_and_display：成功返回 full_text，错误/被停止路径返回 None。
            res = await run_entry.run_and_display(
                bot,
                user_id,
                chat_id,
                True,
                prompt,
                card_msg_id,
                session,
                anchor_message_id,
                preview_text=prompt[:40],
                append_system_prompt=lark_sys,
            )
            if res is None:
                return (False, "agent 运行失败或被停止（详见子话题卡片）")
            return (True, res)
        except Exception as e:
            log(tag, "spawn", "error", f"异常: {type(e).__name__}: {e}")
            traceback.print_exc(file=sys.stdout)
            sys.stdout.flush()
            return (False, f"内部异常：{type(e).__name__}: {e}")


# ── 通用多 agent 派发（dispatch_task / read_thread）────────────────────────
# 基于 Lark 的多 agent 派发+监工系统的可复用内核。把两条原语做进 bot 侧，
# 经 cc_mcp_server 的 dispatch_task / read_thread 工具暴露给任意编排 agent：
#   · dispatch_task —— 在目标群新开一条 thread 派一个独立 cc-lark 子会话（fan-out）
#   · read_thread   —— 拉回某子会话 thread 的全部消息（supervise / 取结果）
# 派发走内部 handle_spawn（不依赖 lark-cli user 身份 / WS 往返），子会话在新 thread
# 里独立跑；编排方拿 thread_id 后用 read_thread 轮询。保留实测出的物理硬约束：
# 并发 ≤ cap（实测 14 全卡死）。"不碰 prod"靠派发 prompt 自带，不在这层强制。
# 默认 7：与 prompts/default.md、cc_mcp_server 工具描述保持同一口径（实测 14 全卡死）。
DISPATCH_CONCURRENCY_CAP = int(os.getenv("DISPATCH_CONCURRENCY_CAP", "7") or "7")
# 批次收口 debounce：一波里最后一个子会话结束后，等这么多秒再唤醒父 agent。
# 窗口内若父又派进新 dispatch（同一 parent_thread），则本次收口作废、并进同一波——
# 修掉"快任务/秒失败的子会话在父把整波 dispatch 落库前就把 pending 打到 0、导致
# 提前用半波结果唤醒父 + 父被唤醒多次"的 wave-split 竞态。
WAVE_DEBOUNCE_SEC = int(os.getenv("DISPATCH_WAVE_DEBOUNCE_SEC", "6") or "6")
_DISPATCH_TASKS: set = set()  # 持回报/唤醒等辅助 task 引用，防被 GC
# cap 的计数依据：每个子会话 task 从 create_task 起就进对应 chat 的集合、done 才出。
# 此前用 active_runs 计数有 TOCTOU 窗口——子会话从派发到真正 start_run 之间隔着
# 建话题/mget/发卡片好几个 await，一波快速连派会全部通过检查。
# 按 chat 分桶（此前是全局单一集合）：cap 是**每个群**独立的 —— 多群/多租户时一个
# 忙群不会把并发额度吃光饿死别的群。计数 = 目标群当前在跑/在启动的子会话数。
_DISPATCH_CHILDREN: dict[str, set] = {}


def _dispatch_active(chat_id: str) -> int:
    return len(_DISPATCH_CHILDREN.get(chat_id, ()))


# 首轮还在跑的派发子会话话题（thread_id）。这一轮结束 = 任务完成、结果回报给派发方，
# 所以子会话不能在首轮里用 set_model_effort「结束本轮、换档续跑」（见 set_thread_model_effort）。
# 只放内存：重启后父子回报关系本来就丢了，不用恢复。
_DISPATCH_CHILD_THREADS: set = set()
# 父→子批次跟踪：parent_thread -> {bot, thread, anchor, chat, user, pending:int, children:[(title,thread)]}
# 子会话**结束后一定回报父 agent**靠这层工程化（不靠子 agent 自觉 @）：
#   · 每个子会话结束 → 往父 thread 贴一行完成/异常通知（bot 知道 turn 生命周期，子崩了也能报）
#   · 父的最后一个子会话结束 → 唤醒父 agent 一次（handle_spawn 进父 thread，带"去 read_thread 收 N 个结果"）
# 只在 dispatch_task 带了父上下文（parent_thread/parent_anchor）时启用；缺则退化成纯 fire-and-forget。
_DISPATCH_PARENTS: dict[str, dict] = {}

# ── 父批次落盘：重启之后照样向父话题交差 ─────────────────────────────
# 以前 _DISPATCH_PARENTS 只在内存里：热重启 execve 后子任务进程被接管、照常跑完，
# 但「它属于哪一批、还差几个、跑完叫醒谁」全丢了——父 agent 永远等不到汇总
# （12-20 复盘：一条子任务结果记录停在 running 15 小时）。冷重启时子任务被停掉，
# 旧进程还会把它们当「⚠️ 未完成」报给父话题，可续跑起来以后又没人管。
# 现在每次变动都落盘；新进程启动时读回来，子话题里的任务（接管的 / 续跑的）
# 跑完时由 _run_and_display 接着交差。
_PARENT_KEYS = ("thread", "anchor", "chat", "user", "pending", "results", "durations", "t0", "children", "created_at")
_RESTORED_CHILDREN: dict[str, dict] = {}  # 子会话 chat_key（oc:omt）-> {ptid, title, thread}
_RESTORED_CHILD_GRACE_SEC = int(os.getenv("CC_LARK_RESTORED_CHILD_GRACE_SEC", str(6 * 3600)))
_PARENT_STATE_MAX_AGE_SEC = 48 * 3600


def _dispatch_parents_path() -> str:
    raw = os.getenv("CC_LARK_DISPATCH_PARENTS")
    if raw:
        return os.path.expanduser(raw)
    return os.path.join(os.path.dirname(PROMPTS_DIR), "data", "dispatch_parents.json")


def _persist_dispatch_parents() -> None:
    snap = {}
    for ptid, g in _DISPATCH_PARENTS.items():
        rec = {k: g[k] for k in _PARENT_KEYS if k in g}
        rec["profile"] = getattr(getattr(g.get("bot"), "profile", None), "name", "")
        snap[ptid] = rec
    path = _dispatch_parents_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        log("global", "dispatch", "warn", f"父批次落盘失败: {type(e).__name__}: {e}")


def _task_result_status(thread: str) -> tuple[str, str]:
    """直接读子任务结果文件（不校验调用方身份，只给重启恢复用）→ (status, result)。"""
    import task_results

    try:
        rec = json.loads(task_results._path(thread).read_text())
        return str(rec.get("status") or ""), str(rec.get("result") or "")
    except Exception:
        return "", ""


def restore_dispatch_parents(now: float | None = None) -> int:
    """新进程启动时读回父批次。已经有结果的子任务直接记上；还在跑的登记到
    _RESTORED_CHILDREN，等它所在话题的下一次运行结束时交差。返回恢复了几批。"""
    path = _dispatch_parents_path()
    try:
        with open(path, encoding="utf-8") as f:
            snap = json.load(f)
    except FileNotFoundError:
        return 0
    except Exception as e:
        log("global", "dispatch", "warn", f"父批次读取失败: {type(e).__name__}: {e}")
        return 0
    now = time.time() if now is None else now
    restored = 0
    for ptid, rec in (snap or {}).items():
        if ptid in _DISPATCH_PARENTS or not isinstance(rec, dict):
            continue
        b = shared.bots.get(str(rec.get("profile") or ""))
        if b is None or now - float(rec.get("created_at") or now) > _PARENT_STATE_MAX_AGE_SEC:
            continue
        grp = {k: rec[k] for k in _PARENT_KEYS if k in rec}
        grp["bot"] = b
        grp["results"] = [tuple(r) for r in grp.get("results") or []]
        grp.setdefault("children", {})
        _DISPATCH_PARENTS[ptid] = grp
        restored += 1
        for child_thread, info in list(grp["children"].items()):
            status, result = _task_result_status(child_thread)
            title = str(info.get("title") or child_thread)
            if status in ("completed", "failed", "cancelled"):
                _dispatch_child_complete(
                    ptid,
                    title=title,
                    thread=child_thread,
                    ok=status == "completed",
                    result_text=result if status == "completed" else "",
                    fail_reason=result or status,
                    record_result=False,
                    notify=False,
                )
                continue
            key = f"{info.get('chat') or ''}:{child_thread}"
            _RESTORED_CHILDREN[key] = {"ptid": ptid, "title": title, "thread": child_thread}
        if grp.get("pending", 0) <= 0 and ptid in _DISPATCH_PARENTS:
            _schedule_wave_wake(ptid)
    if restored:
        log("global", "dispatch", "info", f"重启后接回 {restored} 批子任务，{len(_RESTORED_CHILDREN)} 个还在跑")
        if _RESTORED_CHILDREN:
            t = asyncio.get_event_loop().create_task(_expire_restored_children())
            _DISPATCH_TASKS.add(t)
            t.add_done_callback(_DISPATCH_TASKS.discard)
    _persist_dispatch_parents()
    return restored


async def _expire_restored_children() -> None:
    """重启后迟迟没跑完的子任务（冷重启没续跑、续跑被跳过…）：到点按未完成交差，
    别让父 agent 永远等。"""
    await asyncio.sleep(_RESTORED_CHILD_GRACE_SEC)
    for key, info in list(_RESTORED_CHILDREN.items()):
        _RESTORED_CHILDREN.pop(key, None)
        _dispatch_child_complete(
            info["ptid"],
            title=info["title"],
            thread=info["thread"],
            ok=False,
            result_text="",
            fail_reason="重启后一直没跑完（超时按未完成交差）",
        )


def _finish_restored_child(chat_id: str, res) -> None:
    """_run_and_display 跑完一轮：这个话题若是重启前派出的子任务，就替它交差。"""
    info = _RESTORED_CHILDREN.get(chat_id)
    if info is None or shared.restart_committed:
        return  # 又在重启：留给下一个进程
    _RESTORED_CHILDREN.pop(chat_id, None)
    ok = bool(res)
    _dispatch_child_complete(
        info["ptid"],
        title=info["title"],
        thread=info["thread"],
        ok=ok,
        result_text=str(res) if ok else "",
        fail_reason="" if ok else "agent 运行失败或被停止（重启后接上的）",
    )


run_entry.AFTER_RUN.append(_finish_restored_child)


def _schedule_wave_wake(ptid: str) -> None:
    grp = _DISPATCH_PARENTS.get(ptid)
    if grp is None:
        return
    # 不立即收口：挂一个 debounce，给父把整波剩下的 dispatch 落库的时间。
    # 窗口内来了新 dispatch 会 cancel 掉它（并进同一波），否则到点才唤醒父。
    _old = grp.pop("wake_timer", None)
    if _old is not None and not _old.done():
        _old.cancel()
    wt = asyncio.get_event_loop().create_task(_dispatch_wake_parent_debounced(ptid))
    grp["wake_timer"] = wt
    _DISPATCH_TASKS.add(wt)
    wt.add_done_callback(_DISPATCH_TASKS.discard)


def _dispatch_child_complete(
    ptid: str,
    *,
    title: str,
    thread: str,
    ok: bool,
    result_text: str,
    fail_reason: str,
    cancelled: bool = False,
    record_result: bool = True,
    notify: bool = True,
    bot: BotInstance | None = None,
    parent_anchor: str = "",
) -> None:
    """一个子任务结束：记结果 → 回报父话题一行 → 记进批次，整批齐了就（防抖后）唤醒父。
    正常派活的 done-callback 和重启后接上的子任务共用这一段。"""
    import task_results

    grp = _DISPATCH_PARENTS.get(ptid) if ptid else None
    bot = bot or (grp or {}).get("bot")
    parent_anchor = parent_anchor or (grp or {}).get("anchor", "")
    tag = getattr(getattr(bot, "profile", None), "name", "global")
    if record_result:
        try:
            task_results.finish(thread, ok=ok, text=result_text if ok else fail_reason, cancelled=cancelled)
        except Exception as e:
            log(tag, "dispatch", "warn", f"completion result write failed: {type(e).__name__}")
    # 1) 每个子会话结束 → 回报父 thread（含结果摘要；工程化保证，子崩了也报）
    if notify and parent_anchor and bot is not None:
        status = "✅ 完成" if ok else f"⚠️ 未完成（{fail_reason[:120]}）"
        line = f"🔔 子任务「{title}」{status}　thread={thread}"
        snippet = (result_text or "").strip().replace("\n", " ")
        if snippet:
            line += f"\n{snippet[:200]}"
        rt = asyncio.get_event_loop().create_task(_dispatch_safe_reply(bot, parent_anchor, line))
        _DISPATCH_TASKS.add(rt)
        rt.add_done_callback(_DISPATCH_TASKS.discard)
    # 2) 批次全完 → 唤醒父 agent 一次收口（内联所有子结果；失败的内联原因）
    if grp is None:
        return
    children = grp.setdefault("children", {})
    if thread not in children:
        return  # 已经交过差了（重复回调）/ 不是这一批的
    children.pop(thread, None)
    grp["pending"] = grp.get("pending", 0) - 1
    _t0 = (grp.get("t0") or {}).get(thread)
    if _t0:
        grp.setdefault("durations", {})[thread] = time.time() - _t0
    grp.setdefault("results", []).append((title, thread, result_text if ok else f"（未完成）{fail_reason}", ok))
    if grp["pending"] <= 0:
        _schedule_wave_wake(ptid)
    _persist_dispatch_parents()


def _format_dispatch_body(prompt: str, header: str = "", show_prompt: bool = True) -> str:
    """新建子任务 thread 顶楼展示：状态 + 完整 worker prompt。

    header 可换掉默认那行状态说明（外部触发 API 用它标出 route / client / 来源），
    让群里一眼看出这条话题是谁派的。

    show_prompt=False：顶楼只贴 header，不贴提示词全文（外部触发 API 用——提示词是
    route 里写死的固定流程，贴进业务群只会刷屏。agent 照样拿到完整提示词，只是不展示）。
    """
    if not show_prompt:
        return header.strip() or "（正在处理…）"
    return f"{header.strip() or '（cc-lark 子任务已派发，正在独立处理…）'}\n\n【完整任务提示词】\n{prompt.strip()}"


async def _resolve_bot_open_id(bot: BotInstance) -> str:
    """拿 bot 自己的 open_id（用于 @ 自己触发 WS 唤醒）。profile 配了 BOT_OPEN_ID 优先；
    否则问 Lark（查到就缓存）。失败返回空串（调用方降级）。"""
    if getattr(bot.profile, "bot_open_id", ""):
        return bot.profile.bot_open_id
    return await bot.feishu.get_bot_open_id() or ""


async def wake_thread_as_user(bot: BotInstance, anchor_msg_id: str, prompt: str) -> bool:
    """以 **user 身份** 在 anchor_msg_id 所在 thread 里 @bot 自己发一条 prompt。

    走的是正常 WS 入站路径（owner 发的 @bot 消息）——和 /spawn 不同：忙时 **排队** 而非
    "已忽略" 丢弃，且会 **resume 该 thread 的现有 session**（带上下文）。这才是稳的唤醒姿势。
    返回是否发送成功（失败仅 log，调用方不崩）。"""
    if not anchor_msg_id:
        log(bot.profile.name, "wake", "warn", "缺 anchor，无法 send-as-user 唤醒")
        return False
    if getattr(bot.profile, "is_telegram", False):
        # Telegram 没有"user 身份发消息"这回事（Bot API 只能以 bot 身份发），直接让调用方走
        # 进程内直投兜底（wake_thread_internal）。
        return False
    bot_oid = await _resolve_bot_open_id(bot)
    if not bot_oid:
        log(bot.profile.name, "wake", "warn", "拿不到 bot open_id，无法 @ 自己唤醒")
        return False
    cli_profile = bot.profile.lark_cli_profile or bot.profile.name
    text = f'<at user_id="{bot_oid}"></at> {prompt}'
    cmd = [
        "lark-cli",
        "--profile",
        cli_profile,
        "im",
        "+messages-reply",
        "--as",
        "user",
        "--message-id",
        anchor_msg_id,
        "--reply-in-thread",
        "--text",
        text,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        _out, err = await asyncio.wait_for(proc.communicate(), timeout=25)
    except Exception as e:
        log(bot.profile.name, "wake", "warn", f"send-as-user 唤醒异常: {type(e).__name__}: {e}")
        return False
    if proc.returncode != 0:
        log(
            bot.profile.name,
            "wake",
            "warn",
            f"send-as-user 唤醒 lark-cli rc={proc.returncode} err={err.decode('utf-8', 'replace')[:200]}",
        )
        return False
    return True


class _SyntheticMsg:
    """进程内直投用的最小消息对象：只带 _process_message 真正会读的字段
    （message_id / message_type / content / mentions），其余字段给个合理值防 getattr 踩空。"""

    def __init__(self, message_id: str, text: str, chat_id: str, thread_id: str):
        self.message_id = message_id
        self.message_type = "text"
        self.content = json.dumps({"text": text}, ensure_ascii=False)
        self.mentions = None
        self.chat_id = chat_id
        self.chat_type = "group"
        self.thread_id = thread_id
        self.root_id = message_id
        self.parent_id = message_id
        self.create_time = str(int(time.time() * 1000))


async def wake_thread_internal(
    bot: BotInstance, *, user_id: str, chat_id_raw: str, thread_id: str, anchor_msg_id: str, prompt: str
) -> bool:
    """不经 Lark、在进程内把 prompt 当作「owner 在该 thread 里 @bot 说的一句话」直投给
    _process_message：resume 该 thread 现有 session、忙时等 per-chat 锁（排队不丢）。

    是 wake_thread_as_user 的兜底——后者靠 `lark-cli --as user` 发消息，要求对应 profile
    的 lark-cli 有 user 身份，线上只有 spx 有。与 handle_spawn 的区别：不开新 session
    （父上下文保留）、不 reject-if-busy。返回是否成功投递并跑完；异常只 log 不冒泡。"""
    tag = bot.profile.name
    if not (user_id and chat_id_raw and thread_id):
        log(
            tag,
            "wake",
            "warn",
            f"进程内唤醒缺参数 user={bool(user_id)} chat={bool(chat_id_raw)} thread={bool(thread_id)}",
        )
        return False
    chat_id = f"{chat_id_raw}:{thread_id}"
    try:
        msg = _SyntheticMsg(anchor_msg_id or "", prompt, chat_id_raw, thread_id)
        lock = bot._ensure_chat_lock(chat_id)
        if lock.locked():
            log(tag, "wake", "info", f"进程内唤醒：父 thread 忙，排队等待 thread={thread_id[:12]}...")
        with pending_start.track(
            bot,
            user_id=user_id,
            chat_id=chat_id,
            is_group=True,
            thread_id=thread_id,
            anchor=anchor_msg_id or "",
            prompt=prompt,
        ):
            async with lock:
                await _process_message(bot, user_id, chat_id, True, thread_id, msg)
        return True
    except Exception as e:
        log(tag, "wake", "warn", f"进程内唤醒异常: {type(e).__name__}: {e}")
        return False


async def wake_thread_announced(
    bot: BotInstance, *, user_id: str, chat_id_raw: str, thread_id: str, anchor_msg_id: str, prompt: str, announce: str
) -> bool:
    """**默认的自动唤醒姿势**：bot 先以自己身份在本话题贴一行「这次唤醒要干啥」的人话公告，
    再走进程内直投（wake_thread_internal）把完整 prompt 喂给自己。

    取代老的 send-as-user @bot：那条是借 owner 身份发的，在群里看着像用户自己说的话，
    而且整段唤醒 prompt 会原样铺在群里刷屏（dispatch 批次那条还内联了全部子任务结果，
    动辄上万字）。现在群里只留一行公告，长 prompt 只进 session。顺带甩掉对 lark-cli
    user 身份的依赖——线上只有 spx profile 有。

    公告消息的 message_id 当作新 anchor → 本轮回答卡片挂在公告底下，阅读顺序自然。
    公告发失败不拦唤醒（退回用原 anchor 直投）。返回是否唤醒成功。
    """
    tag = bot.profile.name
    anchor = anchor_msg_id
    with pending_start.track(
        bot,
        user_id=user_id,
        chat_id=f"{chat_id_raw}:{thread_id}",
        is_group=True,
        thread_id=thread_id,
        anchor=anchor,
        prompt=prompt,
    ):
        if announce and anchor_msg_id:
            try:
                mid = await bot.feishu.reply_text(anchor_msg_id, announce)
                if mid:
                    anchor = mid
                    pending_start.update(anchor=mid)
            except Exception as e:
                log(tag, "wake", "warn", f"唤醒公告发送失败（不影响唤醒）: {type(e).__name__}: {e}")
        return await wake_thread_internal(
            bot, user_id=user_id, chat_id_raw=chat_id_raw, thread_id=thread_id, anchor_msg_id=anchor, prompt=prompt
        )


async def resume_run_internal(
    bot: BotInstance, *, user_id: str, chat_id: str, is_group: bool, thread_id: str, anchor_msg_id: str, prompt: str
) -> bool:
    """把一条续跑指令在进程内直投给 _process_message（群 / 私聊都支持）。

    与 wake_thread_internal 的区别：那个只服务话题群（写死 is_group=True），而被
    重启打断的 run 也可能来自私聊。同样是"不经 Lark、resume 本会话、忙时等 per-chat
    锁排队"，所以续跑不需要 WS 已经连上，开机即可投。异常只 log 不冒泡。
    """
    tag = bot.profile.name
    if not (user_id and chat_id and prompt):
        log(tag, "resume", "warn", f"续跑缺参数 user={bool(user_id)} chat={bool(chat_id)} prompt={bool(prompt)}")
        return False
    raw_chat_id = chat_id.partition(":")[0] if is_group else chat_id
    try:
        msg = _SyntheticMsg(anchor_msg_id or "", prompt, raw_chat_id, thread_id or "")
        if not is_group:
            msg.chat_type = "p2p"
        lock = bot._ensure_chat_lock(chat_id)
        if lock.locked():
            log(tag, "resume", "info", f"续跑：该会话忙，排队等待 chat={chat_id[:24]}")
        # persisted：它的续跑记录还在磁盘上，开跑前又重启的话那条会再投一次，这里别重复落
        with pending_start.track(bot, user_id=user_id, chat_id=chat_id, persisted=True):
            async with lock:
                await _process_message(bot, user_id, chat_id, is_group, thread_id or "", msg)
        return True
    except Exception as e:
        log(tag, "resume", "warn", f"续跑直投异常: {type(e).__name__}: {e}")
        return False


async def notify_resume_skipped(bot: BotInstance, rec: dict, why: str) -> None:
    """不自动续跑时也要让用户看见（否则任务就这么无声无息地没了）。"""
    text = (
        f"♻️ 上次被中断的任务**没有自动续跑**：{why}\n"
        f"原指令：{(rec.get('prompt') or '')[:120]}…\n"
        f"要继续的话回我一句「继续」即可。"
    )
    anchor = rec.get("anchor") or ""
    try:
        if rec.get("is_group") and anchor:
            await bot.feishu.reply_text(anchor, text)
        elif rec.get("user_id"):
            await bot.feishu.send_text_to_user(rec["user_id"], text)
    except Exception as e:
        log(bot.profile.name, "resume", "warn", f"跳过续跑的提示发送失败: {type(e).__name__}: {e}")


def _dispatch_summary_card(results: list, durations: dict) -> tuple[dict, str]:
    """一波子任务的汇总：每个任务一段（状态 + 标题 + 耗时，下面一行灰字结果摘要）。

    不用表格：手机上 4 列放不下，结果摘要那列被挤到屏幕外要横滑（12-03 截图）。
    """
    els: list[dict] = []
    lines = []
    n_ok = sum(1 for r in results if r[3])
    for title, thread, text, ok in results:
        dur = durations.get(thread)
        dur_s = run_text.fmt_elapsed(dur) if isinstance(dur, (int, float)) else ""
        brief = card_ui.summary_text(text or "", 80) or "（无文本输出）"
        mark = "✅" if ok else "⚠️"
        tail = f"　<font color='grey'>{dur_s}</font>" if dur_s else ""
        els += card_ui.md(f"{mark} **{title}**{tail}")
        els.append(card_ui.plain_line(brief, size="normal", lines=3))
        lines.append(f"- {mark} {title}" + (f"（{dur_s}）" if dur_s else "") + f"：{brief}")
    status = "done" if n_ok == len(results) else "incomplete"
    title = f"🔔 子任务全部跑完 · {n_ok}/{len(results)} 完成"
    card = card_ui.card(els, head=card_ui.header(status, title, force=True), summary=title)
    return card, title + "\n" + "\n".join(lines)


async def _dispatch_safe_reply(bot: BotInstance, anchor: str, text: str) -> None:
    """往父 thread 贴一行（best-effort，失败只 log）。"""
    try:
        await bot.feishu.reply_text(anchor, text)
    except Exception as e:
        log(bot.profile.name, "dispatch", "warn", f"回父 thread 失败: {type(e).__name__}: {e}")


# 批次收口时内联子任务结果的预算。以前每条只留前 1500 字：12-13~19 回报父话题的
# 121 个完成结果里 63 个（52%）超长，结论常在结尾（「检查通过，但还没上线」），
# 父 agent 只看开头就可能报错状态。现在按批次总预算分，超长的保留首尾、标明截断。
_WAVE_INLINE_TOTAL = 48_000
_WAVE_INLINE_MAX = 8_000
_WAVE_INLINE_MIN = 2_500


def _wave_inline_budget(n: int) -> int:
    if n <= 0:
        return _WAVE_INLINE_MAX
    return max(_WAVE_INLINE_MIN, min(_WAVE_INLINE_MAX, _WAVE_INLINE_TOTAL // n))


def _clip_head_tail(text: str, budget: int, thread: str) -> tuple[str, int]:
    """超过 budget 就留开头 60% + 结尾 40%，中间换成说明。返回 (文本, 原长度或 0)。"""
    if len(text) <= budget:
        return text, 0
    head_n = int(budget * 0.6)
    tail_n = budget - head_n
    omitted = len(text) - head_n - tail_n
    marker = (
        f'\n\n…（中间省略 {omitted} 字。完整结果：get_task_result(thread_id="{thread}")；'
        f'讨论过程：read_thread(thread_id="{thread}")）…\n\n'
    )
    return text[:head_n] + marker + text[-tail_n:], len(text)


async def _dispatch_wake_parent(grp: dict) -> None:
    """父的子任务批次全部完成 → 唤醒父 agent 一次去收口（监工闭环）。

    走「bot 贴一行公告 + 进程内直投」（wake_thread_announced）而不是 handle_spawn——后者
    reject-if-busy 会被 "话题已有任务在跑，已忽略" 丢掉（实测闭环就栽在这）；前者等 per-chat
    锁排队不丢、且 resume 父 session。**唤醒消息内联每个子任务的实际结果**（grp["results"] 里存的子会话最终响应
    文本），主 agent 醒来即拿到全部内容，无需再 read_thread。"""
    bot = grp["bot"]
    results = grp.get("results", [])
    blocks = []
    per_result = _wave_inline_budget(len(results))
    for title, thread, text, ok in results:
        head = f"━━ {title} {'✅' if ok else '⚠️ 未完成'}（thread {thread}）"
        body, cut = _clip_head_tail((text or "").strip(), per_result, thread)
        if cut:
            head += f" ⚠️ 结果共 {cut} 字，只内联了首尾"
        blocks.append(f"{head}\n{body or '（子会话无文本输出）'}")
    joined = "\n\n".join(blocks) or "（无结果）"
    # 父话题里先贴一张汇总表（任务 / 状态 / 耗时 / 摘要），再贴公告唤醒父 agent
    if grp.get("anchor") and results:
        try:
            card, text = _dispatch_summary_card(results, grp.get("durations") or {})
            await bot.feishu.reply_rich_card(grp["anchor"], card, text)
        except Exception as e:
            log(bot.profile.name, "dispatch", "warn", f"子任务汇总表发送失败: {_err_desc(e)}")
    prompt = (
        f"[🔔 子任务批次完成] 你派出的 {len(results)} 个子任务都跑完了，结果已**内联**在下面"
        f"（无需再 read_thread，除非要看完整细节）：\n\n{joined}\n\n"
        f"请核对 / 汇总后回复用户。如还需继续，可再 dispatch_task 派下一波。"
    )
    # 群里只贴一行人话公告；上面那坨内联结果只进 session，不铺屏。
    announce = f"🔔 派出的 {len(results)} 个子任务已全部跑完，我来汇总结果。"
    ok = await wake_thread_announced(
        bot,
        user_id=grp.get("user", ""),
        chat_id_raw=grp.get("chat", ""),
        thread_id=grp.get("thread", ""),
        anchor_msg_id=grp.get("anchor", ""),
        prompt=prompt,
        announce=announce,
    )
    if ok:
        return
    # 直投没成（grp 缺 user/chat/thread，或 _process_message 抛了）→ 退回老路径
    # send-as-user @bot。它要求该 profile 的 lark-cli 有 user 身份（线上只有 spx 有），
    # 所以多半也救不回来，但比让父 agent 永远不醒强（2026-09-03 16:07 有过实锤断链）。
    log(bot.profile.name, "dispatch", "warn", "批次完成唤醒父 agent：进程内直投未成功，回退 send-as-user")
    ok = await wake_thread_as_user(bot, grp.get("anchor", ""), prompt)
    if not ok:
        log(bot.profile.name, "dispatch", "error", "批次完成唤醒父 agent 失败（进程内直投与 send-as-user 都未成功）")


async def _dispatch_wake_parent_debounced(ptid: str) -> None:
    """pending 归零后延迟 WAVE_DEBOUNCE_SEC 再收口，吸收"父还在把整波 dispatch 落库"
    的时间差。窗口内被 dispatch_task 取消（有新 dispatch 进同一 parent）则本次作废。

    只有一个挂起点（sleep）；醒来后到 pop 之间**无 await**，单线程事件循环下不会有新
    dispatch 插进来偷改状态 → 判定 + 摘出批次是原子的。"""
    try:
        await asyncio.sleep(WAVE_DEBOUNCE_SEC)
    except asyncio.CancelledError:
        return  # 窗口内来了新 dispatch，本次收口并进同一波，作废
    grp = _DISPATCH_PARENTS.get(ptid)
    if grp is None or grp.get("pending", 0) > 0:
        return  # 已被收口 / 又有在跑的了：交给后续 child 完成时再触发
    _DISPATCH_PARENTS.pop(ptid, None)
    _persist_dispatch_parents()
    await _dispatch_wake_parent(grp)


@pending_start.busy_call  # 建话题 → 登记 → 起子会话，一气做完再让重启走
async def dispatch_task(  # noqa: C901
    bot: BotInstance,
    *,
    user_id: str,
    group_chat_id: str,
    title: str,
    prompt: str,
    cap: int = DISPATCH_CONCURRENCY_CAP,
    parent_thread: str = "",
    parent_anchor: str = "",
    parent_chat: str = "",
    target_bot: BotInstance | None = None,
    model: str = "",
    effort: str = "",
    cwd: str = "",
    workspace: str = "",
    body_header: str = "",
    runner: str = "",
    show_prompt: bool = True,
) -> dict:
    """在 group_chat_id 新开一条 thread 派一个独立 cc-lark 子会话跑 prompt。

    fire-and-forget：建好话题 + 启动子会话后立即返回 thread_id，子会话独立续跑，
    不阻塞本次调用。编排方用 read_thread(thread_id) 轮询拉结果。≤cap 并发保护。

    parent_thread/parent_anchor：派发方（主 agent）所在 thread + 其锚点消息。给了就启用
    "子会话结束→回报父 thread + 批次全完→唤醒父 agent"的工程化闭环（见 _DISPATCH_PARENTS）。

    parent_chat：派发方**自己所在的群**。同群派发时它等于 group_chat_id，可以省；但
    **跨群派发（workspace 路由）时两者不同**——子会话开在目标群，父 thread 仍在原群。
    批次收口要 resume 的是父 session，其 chat_key 是 `父群:父thread`，这里取错群就
    拼出一个不存在的 key，父 agent 永远醒不过来。缺省回退 group_chat_id（旧行为）。

    target_bot：**跨 agent 派发**——子会话在 target_bot 名下跑（可为异后端 bot，如
    codex=GPT / opencode=Gemini / mimo / grok=Grok CLI），从而实现 claude 调 GPT 这类跨 agent 编排。
    缺省 = bot（同 agent 派发，原行为）。target_bot 必须是同进程已加载、且是本群成员的
    bot；建话题 + 跑子会话都用 target_bot，而回报父 thread + 唤醒父 agent 仍用 bot
    （派发方自己）——因为唤醒父 = resume 父自己的 session，必须父 bot @ 父自己。

    model/effort：**指定子会话的模型 / 推理强度**（支持 /model 的别名：fable / opus /
    sonnet / haiku / codex ...）。子会话是全新 thread + 全新 session，不继承派发方
    thread 里的 /model /effort，缺省就是目标 bot 的 profile 默认；要让一路跑 Opus、
    另一路跑 Fable 交叉验证，只能在这里显式指定。跨 agent 时 model 是给 **target_bot 的
    runner** 用的（别给 codex 传 fable），这里不按 runner 校验，错配由 runner 自己报错。

    cwd/workspace/body_header：外部事件触发 API（external_api）用——workspace 由
    route 配置钉死并强制落到子会话，body_header 换掉顶楼那行状态说明以标出触发来源。
    """
    if not group_chat_id:
        log(bot.profile.name, "dispatch", "warn", "派发被拒：缺少 group_chat_id")
        return {"ok": False, "error": "缺少 group_chat_id（派发目标群）"}
    if not (prompt and prompt.strip()):
        log(bot.profile.name, "dispatch", "warn", f"派发被拒：prompt 为空 chat={group_chat_id[:12]}...")
        return {"ok": False, "error": "prompt 不能为空"}
    # 先归一 model/effort 再建话题：非法值不该留下一条空话题在群里。
    try:
        model = normalize_model(model)
        effort = normalize_effort(effort, "dispatch_task")
    except ValueError as e:
        log(bot.profile.name, "dispatch", "warn", f"派发被拒：{e}")
        return {"ok": False, "error": str(e)}
    active = _dispatch_active(group_chat_id)
    if active >= cap:
        log(
            bot.profile.name,
            "dispatch",
            "warn",
            f"派发被拒：并发达上限 chat={group_chat_id[:12]}... active={active}/{cap}",
        )
        return {"ok": False, "error": f"并发已达上限 {cap}（本群在跑/在启动的子会话 {active}），等已派的跑完再派下一波"}
    user = user_id or bot.store.find_primary_user() or ""
    if not user:
        log(bot.profile.name, "dispatch", "warn", "派发被拒：无法确定归属人 user_id")
        return {"ok": False, "error": "无法确定归属人 user_id"}

    # 跨 agent：子会话在 child_bot 名下跑；缺省同 bot（原行为）。
    child_bot = target_bot or bot
    cross = child_bot is not bot
    # open_id 是按 app 维度的——父的 open_id 在异 app 子 bot 里无效。跨 agent 时
    # 用子 bot 自己的 primary user 作 @/session 归属；拿不到就拒绝，不能借父 open_id。
    child_user = user if not cross else (child_bot.store.find_primary_user() or "")
    if not child_user:
        return {"ok": False, "error": "无法确定目标 bot 侧的 user_id，不能复用调用方 open_id"}

    # runner：子话题换个后端跑（agent 点名的后端本机没有专门的 bot，由同一个 bot 代跑）
    child_runner = runner or child_bot.profile.runner
    # 下面直接读子 bot 的 DISPATCH_MODEL / DEFAULT_MODEL：先看一眼 .env 改没改（不用重启）
    user_acl.refresh(child_bot.profile)
    if model:
        if not is_model_compatible_with_runner(model, child_runner):
            fallback_target = (
                "" if runner else (child_bot.profile.dispatch_model or child_bot.profile.default_model or "")
            )
            corrected_model = normalize_model_for_runner("", child_runner, fallback=fallback_target)
            log(
                bot.profile.name,
                "dispatch",
                "warn",
                f"派发指定模型 {model!r} 与目标 runner={child_runner} 不兼容，已自动修正为 {corrected_model!r}",
            )
            model = corrected_model
        else:
            model = normalize_model_for_runner(model, child_runner)

    # 没显式指定就用**子 bot** profile 的 dispatch 默认模型（DISPATCH_MODEL）——
    # 让"主对话用便宜模型聊天、派出去的活用最强模型"成为配置保证，而不是靠派发方
    # 每次记得传 model。取 child_bot 的：model 属于跑它的那个后端。
    if not model and not runner:
        model = normalize_model(child_bot.profile.dispatch_model)

    topic_title = (title.strip() if (title and title.strip()) else prompt.strip().splitlines()[0])[:60]
    if cross or runner:
        topic_title = f"[{child_runner}] {topic_title}"[:60]
    try:
        anchor = await child_bot.feishu.send_post_to_chat(
            chat_id=group_chat_id,
            title=f"🤖 {topic_title}",
            body_text=_format_dispatch_body(prompt, body_header, show_prompt),
            mention_open_id=child_user,
        )
    except Exception as e:
        hint = ""
        if cross:
            hint = f"（跨 agent 派发：确认 {child_bot.profile.name}[{child_bot.profile.runner}] 这个 bot 已被拉进本群）"
        return {"ok": False, "error": f"建话题失败: {type(e).__name__}: {e}{hint}"}

    thread_id = anchor
    try:
        resolved = await child_bot.feishu.get_message_thread_id(anchor)
        if resolved:
            thread_id = resolved
    except Exception:
        pass

    # Persist before scheduling the worker: even a queued/failed startup belongs to it.
    try:
        task_routes.bind(
            chat_id=group_chat_id,
            thread_id=thread_id,
            profile=child_bot.profile.name,
            user_id=child_user,
            anchor=anchor,
        )
    except Exception as e:
        return {
            "ok": False,
            "error": f"任务归属保存失败，未启动子任务: {e}",
            "thread_id": thread_id,
            "anchor_message_id": anchor,
        }

    # 父批次登记（带父上下文才启用回报闭环）
    if parent_thread and parent_anchor:
        grp = _DISPATCH_PARENTS.setdefault(
            parent_thread,
            {
                "bot": bot,
                "thread": parent_thread,
                "anchor": parent_anchor,
                # 父在哪个群：跨群派发时**不是** group_chat_id（那是子会话的群）
                "chat": parent_chat or group_chat_id,
                "user": user,
                "pending": 0,
                "results": [],
                "created_at": time.time(),
            },
        )
        grp["pending"] += 1
        grp.setdefault("t0", {})[thread_id] = time.time()
        grp.setdefault("children", {})[thread_id] = {"title": topic_title, "chat": group_chat_id}
        _persist_dispatch_parents()
        # 新 dispatch 进来 → 作废上一次"疑似收口"的 debounce（把这一波并进来），
        # 修 wave-split：不让先跑完的子会话提前用半波结果唤醒父 agent。
        _timer = grp.pop("wake_timer", None)
        if _timer is not None and not _timer.done():
            _timer.cancel()

    # Local completion mailbox is independent of Lark parent-thread notifications.
    # In particular, cc voice intentionally disables those notifications.
    import task_results

    try:
        task_results.begin(
            thread_id=thread_id, profile=bot.profile.name, user_id=user_id, title=topic_title, chat_id=group_chat_id
        )
    except Exception as e:
        log(bot.profile.name, "dispatch", "warn", f"completion mailbox unavailable: {type(e).__name__}")

    # fire-and-forget：子会话独立跑，不阻塞派发返回。进目标群的 _DISPATCH_CHILDREN
    # 桶（per-chat cap 依据）兼防 GC。
    t = asyncio.create_task(
        handle_spawn(
            child_bot,
            user_id=(child_user or user),
            chat_id_raw=group_chat_id,
            thread_id=thread_id,
            anchor_message_id=anchor,
            prompt=prompt,
            model=model,
            effort=effort,
            cwd=cwd,
            workspace=workspace,
            runner=runner,
        )
    )
    _DISPATCH_CHILDREN.setdefault(group_chat_id, set()).add(t)
    _DISPATCH_CHILD_THREADS.add(thread_id)

    def _on_child_done(fut, _title=topic_title, _thread=thread_id, _ptid=parent_thread, _chat=group_chat_id):
        _DISPATCH_CHILD_THREADS.discard(_thread)
        _bucket = _DISPATCH_CHILDREN.get(_chat)
        if _bucket is not None:
            _bucket.discard(fut)
            if not _bucket:
                _DISPATCH_CHILDREN.pop(_chat, None)
        # handle_spawn 返回 (ok, text)：ok=False 时 text 是失败原因。
        # 掉活（忙被拒/卡片失败/agent 出错）必须报 ⚠️，不能装 ✅。
        exc = None
        ok = False
        result_text = ""
        fail_reason = ""
        cancelled = fut.cancelled()
        try:
            exc = fut.exception() if not cancelled else None
        except Exception:
            exc = None
        if exc is not None:
            fail_reason = f"{type(exc).__name__}: {exc}"
        else:
            r = None
            try:
                r = fut.result() if not cancelled else None
            except Exception:
                pass
            if isinstance(r, tuple) and len(r) == 2:
                ok = bool(r[0])
                if ok:
                    result_text = r[1] or ""
                else:
                    fail_reason = r[1] or "子会话未跑完（原因未知）"
            else:  # 兼容旧契约（裸文本/None）
                ok = r is not None
                result_text = r or ""
                if not ok:
                    fail_reason = "子会话未返回结果"
        if cancelled:
            fail_reason = "子任务已取消"
        if shared.restart_committed and not ok:
            # 是重启把它停掉的：新进程会接管 / 续跑它，到时再交差（父批次已落盘）。
            # 这里别报「⚠️ 未完成」，也别把结果记成 failed。
            log(bot.profile.name, "dispatch", "info", f"子任务 {_thread[:14]} 因重启中断，留给重启后的进程交差")
            return
        _dispatch_child_complete(
            _ptid,
            title=_title,
            thread=_thread,
            ok=ok,
            result_text=result_text,
            fail_reason=fail_reason,
            cancelled=cancelled,
            bot=bot,
            parent_anchor=parent_anchor,
        )

    t.add_done_callback(_on_child_done)

    over = "".join(f" {k}={v}" for k, v in (("model", model), ("effort", effort)) if v)
    log(
        bot.profile.name,
        "dispatch",
        "info",
        f"派子会话 chat={group_chat_id[:12]}... thread={thread_id[:14]}... "
        f"agent={child_bot.profile.name}[{child_bot.profile.runner}]"
        f"{'(cross)' if cross else ''}{over} "
        f"active={active + 1} parent={parent_thread[:12] + '...' if parent_thread else '-'}",
    )
    return {
        "ok": True,
        "thread_id": thread_id,
        "anchor_message_id": anchor,
        "active_after": active + 1,
        "cap": cap,
        "agent": child_bot.profile.name,
        "agent_runner": child_bot.profile.runner,
        "model": model,
        "effort": effort,
        # 派到哪儿了：跨群派发时调用方必须能在回执里看见（不然它以为还在本群）
        "chat_id": group_chat_id,
        "workspace": workspace,
        "cwd": cwd,
    }


async def continue_task(
    bot: BotInstance,
    *,
    group_chat_id: str,
    thread_id: str,
    title: str,
    prompt: str,
    model: str = "",
    effort: str = "",
    cwd: str = "",
    workspace: str = "",
    body_header: str = "",
    show_prompt: bool = True,
) -> dict:
    """在一条**已有**派单话题里续一轮：完整 prompt 以回帖贴进话题，再 resume 该话题的
    session 跑一轮（外部触发 API 的 thread_id 用——同一 case 的补件/复审留在同一话题）。

    和 dispatch_task 的区别：不建新话题、不开新 session、不占 per-chat 派发 cap；
    话题忙时排在当前 run 后面（等 per-chat 锁，不丢），和 append_to_task 同一套
    _deliver_followup 机械。执行者 / 会话归属人取派单时落的 task_routes 记录，
    不认调用方传的人——没有记录就拒绝，不猜。

    cwd/workspace：每轮都按 route 配置重新钉一次，外部输入碰不到工作目录。
    """
    if not (group_chat_id and thread_id):
        return {"ok": False, "error": "缺少 group_chat_id / thread_id"}
    if not (prompt and prompt.strip()):
        return {"ok": False, "error": "prompt 不能为空"}
    try:
        model = normalize_model(model)
        effort = normalize_effort(effort, "dispatch_task")
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    try:
        route = task_routes.get(group_chat_id, thread_id)
    except Exception as e:
        return {"ok": False, "error": f"任务归属记录损坏，未续跑: {e}"}
    if not route:
        return {"ok": False, "error": "该话题没有派单归属记录，无法续跑"}
    target = dict(shared.bots).get(route["profile"]) or (bot if bot.profile.name == route["profile"] else None)
    if target is None:
        return {"ok": False, "error": f"目标 bot {route['profile']} 未加载"}
    user, anchor = route["user_id"], route["anchor"]
    thread_id = route["thread_id"]
    if thread_id.startswith("om_"):
        try:
            actual = await target.feishu.get_message_thread_id(thread_id)
        except Exception as e:
            return {"ok": False, "error": f"无法解析话题 thread_id: {type(e).__name__}: {e}"}
        if not actual or not actual.startswith("omt_"):
            return {"ok": False, "error": "无法解析话题 thread_id"}
        thread_id = actual
        try:
            task_routes.bind(**{**route, "thread_id": actual})
        except Exception as e:
            log(target.profile.name, "dispatch", "warn", f"续跑：归属记录规范化失败: {e}")

    chat_id = f"{group_chat_id}:{thread_id}"
    busy = target._ensure_chat_lock(chat_id).locked()
    topic_title = (title.strip() if (title and title.strip()) else prompt.strip().splitlines()[0])[:60]
    try:
        reply_mid = await target.feishu.reply_post(
            anchor, title=f"🔁 {topic_title}", body_text=_format_dispatch_body(prompt, body_header, show_prompt)
        )
    except Exception as e:
        return {"ok": False, "error": f"往话题贴续跑指令失败: {type(e).__name__}: {e}"}

    try:
        if model:
            await target.store.set_model(user, chat_id, normalize_model_for_runner(model, target.profile.runner))
        if effort:
            await target.store.set_effort(user, chat_id, effort)
        if cwd:
            await target.store.set_cwd(user, chat_id, cwd, workspace or None)
    except Exception as e:
        log(target.profile.name, "dispatch", "warn", f"续跑：会话设置写入失败: {type(e).__name__}: {e}")

    t = asyncio.create_task(
        _deliver_followup(
            target,
            user_id=user,
            chat_id=chat_id,
            thread_id=thread_id,
            anchor_message_id=reply_mid or anchor,
            instruction=prompt.strip(),
            stop_first=False,
            is_group=True,
        )
    )
    _DISPATCH_TASKS.add(t)
    t.add_done_callback(_DISPATCH_TASKS.discard)
    log(
        target.profile.name,
        "dispatch",
        "info",
        f"续跑已有话题 chat={group_chat_id[:12]}... thread={thread_id[:14]}... queued={busy} prompt_len={len(prompt)}",
    )
    return {
        "ok": True,
        "thread_id": thread_id,
        "anchor_message_id": reply_mid or anchor,
        "agent": target.profile.name,
        "agent_runner": target.profile.runner,
        "model": model,
        "effort": effort,
        "queued": busy,
        "chat_id": group_chat_id,
        "workspace": workspace,
        "cwd": cwd,
    }


# ── 会话移交（handover）───────────────────────────────────────────────────
# 与 dispatch_task 的区别只有一句话：**移交不要求回报**。
#   dispatch_task = 派子任务，子会话跑完回报父 thread、整波跑完唤醒父 agent 收口；
#   handover_task = 交所有权，上一个 agent 把手工压缩的简报交出去就收工，接手方
#                   直接对用户负责，既不回报也不唤醒移交方（不登记 _DISPATCH_PARENTS）。
# 所以实现上它复用 dispatch_task 建话题/并发 cap/跨 agent/model 的全套机械，只是
# **不传 parent_thread / parent_anchor**，另外补三件移交独有的收尾：
#   ① 简报落盘（接手方自己上下文再爆时能重读）
#   ② 取消原话题挂着的定时唤醒（否则老 agent 会带着爆掉的上下文醒回来抢同一件活）
#   ③ 在原话题贴一条移交标记（告诉用户"后续去新话题"，且移交方崩了也留痕）

_HANDOVER_PROMPT = """【会话移交 · HANDOVER —— 从现在起这项任务由你负责】
上一个 agent（{from_agent}）把这项活**整段移交**给你了（通常是它的上下文太大／不适合再往下接）。
移交规则，务必照做：
· 这项任务的**所有权已经在你手上**：直接在**本话题**向用户汇报进展和结果。
· **不要**回报给移交方、不要试图唤醒原话题——它已经收工，不会再跟进这件事，等它是死等。
· 原话题是 `{from_thread}`；需要更多细节时可以 read_thread 回看，但**别在那边继续干活**。{doc_line}
· 简报里的"已完成"是移交方的自述：**挑关键几条实际核实一遍**（跑测试／看文件／查库），别盲信、也别重做已经好了的部分。
· 你和移交方**不共享上下文**，本简报 + 仓库现状就是你的全部依据；缺信息就自己查，真缺关键决策再问用户。

────────── 移交简报 ──────────
{brief}
──────────────────────────────

请先按简报核实状态，然后接着把「未完成 / 下一步」做完，做完直接向用户交付。"""


async def handover_task(
    bot: BotInstance,
    *,
    user_id: str,
    group_chat_id: str,
    brief: dict,
    title: str = "",
    cap: int = DISPATCH_CONCURRENCY_CAP,
    target_bot: BotInstance | None = None,
    model: str = "",
    effort: str = "",
    from_thread: str = "",
    from_anchor: str = "",
    cwd: str = "",
    workspace: str = "",
    runner: str = "",
) -> dict:
    """把整项任务的所有权移交给一个全新会话（可跨 agent），移交方随后即可收工。

    brief：移交方手工压缩的交接件（goal / completed / remaining 必填，notes / files 选填，
    详见 handover_store）。渲染成 markdown 后**既落盘又内联进接手方的 prompt**——落盘是
    给接手方自己上下文再爆时重读用的，所以写盘失败只降级、不阻断移交。

    from_thread / from_anchor：移交方所在话题及其锚点消息。给了就顺带做两件收尾——
    取消原话题挂着的定时唤醒（否则移交方会醒回来和接手方抢同一件活）、在原话题贴一条
    带新话题 id 的移交标记（用户知道去哪儿继续，移交方当场崩了也留痕）。

    返回 dict 与 dispatch_task 同构，另带 brief_path / cancelled_wakes / from_thread。
    """
    try:
        normalized = handover_store.normalize(brief)
    except ValueError as e:
        log(bot.profile.name, "handover", "warn", f"移交被拒：{e}")
        return {"ok": False, "error": str(e)}
    lacking = handover_store.missing_required(normalized)
    if lacking:
        labels = dict(handover_store.SECTIONS)
        detail = "、".join(f"{k}（{labels[k]}）" for k in lacking)
        log(bot.profile.name, "handover", "warn", f"移交被拒：简报缺 {', '.join(lacking)}")
        return {"ok": False, "error": f"移交简报缺必填项：{detail}。把这几项写全再交，接手方没有你的上下文。"}

    child_bot = target_bot or bot
    topic_title = (title.strip() or normalized["goal"].splitlines()[0].strip())[:48]
    meta = {
        "title": topic_title,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S %z"),
        "from": f"{bot.profile.name}[{bot.profile.runner}]",
        "from_thread": from_thread,
        "to": f"{child_bot.profile.name}[{runner or child_bot.profile.runner}]",
        "chat_id": group_chat_id,
    }
    rendered = handover_store.render(normalized, meta)
    if len(rendered) > handover_store.MAX_BRIEF_CHARS:
        log(bot.profile.name, "handover", "warn", f"移交被拒：简报 {len(rendered)} 字符过长")
        return {
            "ok": False,
            "error": (
                f"移交简报太长（{len(rendered)} 字符 > {handover_store.MAX_BRIEF_CHARS}）。"
                "移交要的是压缩后的交接件，不是上下文转储——再压一轮，细节留给接手方自己查。"
            ),
        }

    # 落盘失败不阻断移交：简报本身还会内联进 prompt，只是接手方少一份可重读的副本。
    brief_path = ""
    try:
        brief_path = await asyncio.to_thread(handover_store.save, rendered, title=topic_title)
    except OSError as e:
        log(bot.profile.name, "handover", "warn", f"简报落盘失败（继续移交）: {type(e).__name__}: {e}")

    prompt = _HANDOVER_PROMPT.format(
        from_agent=meta["from"],
        from_thread=from_thread or "（未知）",
        doc_line=(f"\n· 这份简报也落盘在 `{brief_path}`，你自己上下文变大时可以重读它找回状态。" if brief_path else ""),
        brief=rendered.strip(),
    )

    # 关键差异：**不传 parent_thread / parent_anchor** —— 移交不要回报、不要批次唤醒。
    result = await dispatch_task(
        bot,
        user_id=user_id,
        group_chat_id=group_chat_id,
        title=f"[移交] {topic_title}",
        prompt=prompt,
        cap=cap,
        target_bot=target_bot,
        model=model,
        effort=effort,
        cwd=cwd,
        workspace=workspace,
        runner=runner,
        body_header=(
            f"（🔀 会话移交：本话题由 {meta['to']} 独立负责到底，"
            f"移交自 {meta['from']} 的话题 {from_thread or '（未知）'}）"
        ),
    )
    if not result.get("ok"):
        return result

    new_thread = result.get("thread_id", "")
    handover_store.append_target(brief_path, new_thread)

    # 原话题挂着的定时唤醒必须清掉：移交后老 agent 一旦被唤醒，就会带着已经爆掉的
    # 上下文回来干同一件活，和接手方打对台。
    cancelled = 0
    if from_thread:
        try:
            import scheduler  # 懒 import：scheduler 侧也懒 import dispatcher，避免顶层循环

            res = await asyncio.to_thread(scheduler.cancel_wake, thread_id=from_thread, chat_id=group_chat_id)
            cancelled = int(res.get("count") or 0) if isinstance(res, dict) else 0
        except Exception as e:
            log(bot.profile.name, "handover", "warn", f"取消原话题定时唤醒失败: {type(e).__name__}: {e}")

    if from_anchor:
        note = f"🔀 这项任务已移交给 {meta['to']}，新话题 thread={new_thread}。本话题不再跟进，后续请到新话题继续。"
        if cancelled:
            note += f"（顺带取消了本话题 {cancelled} 个待触发的定时唤醒）"
        await _dispatch_safe_reply(bot, from_anchor, note)

    log(
        bot.profile.name,
        "handover",
        "info",
        f"移交 chat={group_chat_id[:12]}... from={from_thread[:14] or '-'} → thread={new_thread[:14]}... "
        f"agent={meta['to']} wakes_cancelled={cancelled} brief={os.path.basename(brief_path) or '-'}",
    )
    return {**result, "brief_path": brief_path, "cancelled_wakes": cancelled, "from_thread": from_thread}


async def read_thread(bot: BotInstance, *, thread_id: str, limit: int = 50) -> dict:
    """读一条 thread 的全部消息，渲染成 `[seq] sender time: text` 紧凑 transcript。

    给编排 agent 拉回某个 dispatch_task 子会话的进展/结果。复用 thread_context 的
    消息抽取逻辑，不重造轮子。"""
    if not thread_id:
        return {"ok": False, "error": "缺少 thread_id"}
    try:
        msgs = await bot.feishu.list_thread_messages(thread_id, limit=limit)
    except Exception as e:
        return {"ok": False, "error": f"读 thread 失败: {type(e).__name__}: {e}"}
    from thread_context import _extract, _fmt_time, _sender_label, fetch_unreadable_cards

    # 子会话的结果几乎全在卡片里，读不到正文就等于空手而归
    card_texts = await fetch_unreadable_cards(msgs, bot.feishu, bot.profile.lark_cli_profile or bot.profile.name)
    lines: list[str] = []
    for i, m in enumerate(msgs, 1):
        try:
            text, _atts = _extract(m, bot.feishu, card_texts)
        except Exception:
            text = "[unparseable]"
        sender = _sender_label(m)
        ts = _fmt_time(m.create_time)
        lines.append(f"[{i}] {sender} {ts}: {text}".strip())
    transcript = "\n".join(lines) if lines else "(thread 暂无消息)"
    if len(transcript) > 8000:
        transcript = "…(前文截断)\n" + transcript[-8000:]
    return {"ok": True, "count": len(msgs), "transcript": transcript}


# ── 实时插话：追加 / 停止并改指令（append / steer）──────────────────────────
# 两个原语，都作用在一条已有 thread 的 session 上，都走 option B —— resume 现有
# 会话（get_current），不新开，尽力保留已经跑出来的上下文/进度（被打断那半轮已写进
# JSONL 的部分能带多少带多少；pty runner 的 session 认领策略可能让它不完整）：
#   · append —— 不打断当前 run，把新指令排到它后面（当前 run 跑完接着上下文执行）
#   · steer  —— 先停掉当前 run（保留进度卡），再按新指令 resume 续跑（实时纠偏）
# 这组原语只供 MCP 的 append_to_task / steer_task 使用（编排 agent 监工子会话
# 时实时调整方向）。人工 `/stop` 始终是纯取消。lock 天然给 append 提供"排队在后"语义。


async def _resolve_followup_target(
    caller: BotInstance, *, user_id: str, group_chat_id: str, thread_id: str
) -> tuple[BotInstance, str, str, str]:
    """Resolve execution ownership before inspecting a run, taking a lock or writing.

    Old dispatches are recovered from the root message's app ID (not its display name
    or whichever profile happens to have a session). This also repairs threads in which
    the old bug already created a second session under the caller's profile.
    """
    bots = dict(shared.bots)
    bots.setdefault(caller.profile.name, caller)
    route = task_routes.get(group_chat_id, thread_id)
    if route:
        target = bots.get(route["profile"])
        if target is None:
            raise ValueError(f"目标 bot {route['profile']} 未加载，未转交其他执行者")
        thread_id = route["thread_id"]
        if thread_id.startswith("om_"):
            actual = await target.feishu.get_message_thread_id(thread_id)
            if not actual or not actual.startswith("omt_"):
                raise ValueError("无法解析目标任务的 thread_id")
            route = task_routes.bind(**{**route, "thread_id": actual})
        return target, route["user_id"], route["thread_id"], route["anchor"]

    if thread_id.startswith("om_"):
        actual = await caller.feishu.get_message_thread_id(thread_id)
        if not actual or not actual.startswith("omt_"):
            raise ValueError("无法把消息 ID 转为目标 thread_id")
        # Consult the canonical key before attempting legacy recovery.
        return await _resolve_followup_target(caller, user_id=user_id, group_chat_id=group_chat_id, thread_id=actual)
    if not thread_id.startswith("omt_"):
        raise ValueError("目标必须是 dispatch_task 返回的话题或消息 ID")

    messages = await caller.feishu.list_thread_messages(thread_id, limit=1)
    if not messages:
        raise ValueError("目标话题为空，无法确定执行者")
    root = messages[0]
    if getattr(root, "chat_id", None) != group_chat_id:
        raise ValueError("目标话题不属于当前群，未投递指令")
    anchor = getattr(root, "message_id", "") or ""
    if not anchor or getattr(root, "parent_id", None):
        raise ValueError("无法确认话题根消息，未猜测执行者")
    sender = getattr(root, "sender", None)
    chat_id = f"{group_chat_id}:{thread_id}"
    if getattr(sender, "sender_type", "") == "app":
        candidates = [b for b in bots.values() if b.profile.app_id == getattr(sender, "id", None)]
    else:
        # For a human-created thread there is no dispatching app to identify the owner.
        # Only a unique existing owner is safe; a new caller session is never a fallback.
        candidates = [b for b in bots.values() if b.store.thread_owner(chat_id)]
    if len(candidates) != 1:
        raise ValueError("目标执行者未加载或归属不唯一，未创建调用方会话")
    target = candidates[0]
    owner = target.store.thread_owner(chat_id)
    if not owner:
        # A bot-created task can fail before its session is written. Its own primary
        # user is valid; the caller's app-scoped open_id is not.
        if getattr(sender, "sender_type", "") == "app":
            owner = (user_id if target is caller else "") or target.store.find_primary_user()
    if not owner:
        raise ValueError("无法确定目标 bot 侧的会话归属人")
    route = task_routes.bind(
        chat_id=group_chat_id, thread_id=thread_id, profile=target.profile.name, user_id=owner, anchor=anchor
    )
    return target, owner, thread_id, anchor


async def _deliver_followup(bot: BotInstance, **kwargs):
    """见 _deliver_followup_inner；排队等前一轮、或刚要开跑时赶上重启也不丢。"""
    with pending_start.track(
        bot,
        user_id=kwargs["user_id"],
        chat_id=kwargs["chat_id"],
        is_group=kwargs.get("is_group", True),
        thread_id=kwargs["thread_id"],
        anchor=kwargs["anchor_message_id"],
        prompt=kwargs["instruction"],
    ):
        await _deliver_followup_inner(bot, **kwargs)


async def _deliver_followup_inner(
    bot: BotInstance,
    *,
    user_id: str,
    chat_id: str,
    thread_id: str,
    anchor_message_id: str,
    instruction: str,
    stop_first: bool,
    is_group: bool = True,
    expected_run: ActiveRun | None = None,
    on_start: Callable[[], None] | None = None,
):
    """(可选)停当前 run → 抢 per-chat lock → resume 现有 session 跑 instruction。

    以后台 task 方式 fire-and-forget 调用。stop_first=True：先 stop_run（保留进度卡），
    等旧 run 释放 lock 再续跑；stop_first=False：直接抢 lock，天然排在当前 run 之后。
    始终 resume 现有 session（option B），不新开会话。
    on_start：拿到锁（= 前一轮已经结束、这一轮即将开跑）时回调一次；返回 False 就不跑了。"""
    tag = bot.profile.name
    interrupted = False
    if stop_first and bot.active_runs.get_run(user_id, chat_id) is expected_run and expected_run is not None:
        try:
            interrupted = await run_control.stop_run(
                bot.active_runs, user_id, chat_id, on_stopped=lambda run: stopping.announce_stopped_run(bot, run)
            )
        except Exception as e:
            log(tag, "steer", "error", f"停止目标 run 失败，未投递后续指令: {e}")
            try:
                await bot.feishu.reply_text(anchor_message_id, f"❌ 停止目标任务失败，未续跑：{e}")
            except Exception:
                pass
            return

    lock = bot._ensure_chat_lock(chat_id)
    async with lock:
        if on_start is not None:
            try:
                if on_start() is False:
                    pending_start.done()
                    return
            except Exception:
                pass
        try:
            session = await bot.store.get_current(user_id, chat_id)
            card_msg_id = await run_card.open_card(lambda: bot.feishu.reply_card(anchor_message_id, loading=True))
        except Exception as e:
            log(tag, "steer", "error", f"续跑前置失败: {type(e).__name__}: {e}")
            try:
                await bot.feishu.reply_text(anchor_message_id, f"❌ 续跑失败：{type(e).__name__}: {e}")
            except Exception:
                pass
            return
        raw_chat_id = chat_id.split(":", 1)[0] if ":" in chat_id else chat_id
        lark_sys = run_entry.build_lark_system_prompt(
            bot.profile,
            raw_chat_id,
            thread_id,
            anchor_message_id,
            is_group,
            asker_open_id=user_id,
            runner=session.runner,
        )
        run_text = instruction
        if interrupted:
            run_text = (
                "⚠️ 我刚打断了你上一步正在做的事（上一轮任务被显式中止）。"
                "请改按下面的新指令继续，不要重复已经做过的写操作 / 命令 / 文件改动：\n\n" + instruction
            )
        log(
            tag,
            "steer",
            "info",
            f"续跑 chat={raw_chat_id[:10]}... thread={(thread_id or '-')[:10]}... "
            f"stop_first={stop_first} len={len(instruction)}",
        )
        try:
            await run_entry.run_and_display(
                bot,
                user_id,
                chat_id,
                is_group,
                run_text,
                card_msg_id,
                session,
                anchor_message_id,
                preview_text=instruction[:40],
                append_system_prompt=lark_sys,
            )
        except Exception as e:
            log(tag, "steer", "error", f"续跑执行异常: {type(e).__name__}: {e}")


async def steer_or_append_thread(
    bot: BotInstance, *, user_id: str, group_chat_id: str, thread_id: str, instruction: str, stop_first: bool
) -> dict:
    """MCP append_to_task / steer_task 的 bot 侧实现：往某条已有 thread 的 session
    实时插话。stop_first=False=追加（不打断），True=停当前 run 再按新指令续跑。
    仅做锚点解析 + 排后台 task，立即返回（不阻塞等整轮跑完）。"""
    if not (group_chat_id and thread_id):
        return {"ok": False, "error": "缺少 group_chat_id / thread_id"}
    if not (instruction and instruction.strip()):
        return {"ok": False, "error": "instruction 不能为空"}
    caller = bot
    try:
        bot, user, thread_id, anchor = await _resolve_followup_target(
            caller, user_id=user_id, group_chat_id=group_chat_id, thread_id=thread_id
        )
    except Exception as e:
        return {"ok": False, "error": f"任务归属解析失败: {e}"}
    chat_id = f"{group_chat_id}:{thread_id}"
    run = bot.active_runs.get_run(user, chat_id)
    running = run is not None and not run.stop_requested
    busy = running or bot._ensure_chat_lock(chat_id).locked()
    anchor = (run.card_msg_id if run else "") or anchor

    # 目标任务的进程能直接写（claude print + stream 输入 / codex app-server / pi rpc）：不杀进程、不排队，直接写进去。
    # steer = 软中断 + now；append = later（当前这一轮做完再执行）。
    run_input = getattr(run, "input", None) if running else None
    if run_input is not None and getattr(run_input, "open", False):
        if stop_first:
            uid = await run_input.steer(_STEER_FRAME + instruction.strip())
            head, title = "⏹ 已打断当前任务，按新指令接着做（同一进程，上下文完整）", "🛠 打断并改指令"
        else:
            uid = await run_input.send(
                "【编排 agent 追加的指令，当前这一轮做完后执行】\n\n" + instruction.strip(), "later"
            )
            head, title = "📨 已排进正在跑的任务，当前这一轮做完就接着执行", "➕ 追加指令"
        if uid:
            log(
                bot.profile.name,
                "inject",
                "info",
                f"MCP {'steer' if stop_first else 'append'} 已写进运行中的进程 uid={uid[:8]}",
            )
            if run.on_inject is not None:
                try:
                    await run.on_inject(tool_trace.short_arg(instruction.strip(), 60), stop_first)
                except Exception:
                    pass
            # 指令原文里的 <at> 按字面贴（退回纯文本那条路也一样），不把里面提到的人叫起来
            body_text = literal_at_text(f"{head}\n执行者：{bot.profile.name}\n\n【完整指令】\n{instruction.strip()}")
            try:
                await bot.feishu.reply_post(anchor, title=title, body_text=body_text)
            except Exception:
                try:
                    await bot.feishu.reply_text(anchor, body_text)
                except Exception:
                    pass
            return {
                "ok": True,
                "thread_id": thread_id,
                "agent": bot.profile.name,
                "mode": "steer" if stop_first else "append",
                "stopped": False,
                "queued": False,
                "injected": True,
            }

    do_stop = stop_first and running
    if do_stop:
        head, title = "⏹ 正在停止当前任务，随后按新指令续跑（保留已完成的上下文）", "🛠 停止并改指令"
    elif busy:
        head, title = "📬 已把新指令追加到当前任务后面，跑完就接着上下文执行", "➕ 追加指令"
    else:
        head, title = "▶️ 该话题当前空闲，直接按新指令续跑", "➕ 追加指令"
    # 把「完整指令」发进 thread —— MCP 路径的指令来自编排 agent，人在群里看不到，
    # 必须像 dispatch_task 展示 worker prompt 那样把全文贴出来，否则只剩一句状态。
    # 指令原文里的 <at> 按字面贴（退回纯文本那条路也一样），不把里面提到的人叫起来
    body_text = literal_at_text(f"{head}\n执行者：{bot.profile.name}\n\n【完整指令】\n{instruction.strip()}")
    try:
        await bot.feishu.reply_post(anchor, title=title, body_text=body_text)
    except Exception:
        try:
            await bot.feishu.reply_text(anchor, body_text)  # 富文本失败退回纯文本
        except Exception:
            pass

    t = asyncio.create_task(
        _deliver_followup(
            bot,
            user_id=user,
            chat_id=chat_id,
            thread_id=thread_id,
            anchor_message_id=anchor,
            instruction=instruction.strip(),
            stop_first=do_stop,
            is_group=True,
            expected_run=run,
        )
    )
    _DISPATCH_TASKS.add(t)
    t.add_done_callback(_DISPATCH_TASKS.discard)
    return {
        "ok": True,
        "thread_id": thread_id,
        "agent": bot.profile.name,
        "mode": "steer" if stop_first else "append",
        "stopped": do_stop,
        "queued": bool(busy and not stop_first),
    }


# ── agent 自己给本话题换模型 / 推理强度（MCP set_model_effort）────────────────
# 模型和强度是起进程时定的，跑到一半改不了。所以做法是：把新值写进话题设置（和人发
# /effort、/opus 存的是同一处）→ agent 结束当前这一轮 → 这里排的续跑拿到话题锁、
# 用新设置 resume 同一个会话接着干。上下文不丢；换强度不丢 prompt cache，换模型会
# 重写一遍（缓存按模型分）。
#
# 排着还没开跑的续跑，按 (profile, chat_id) 记：同一轮里连调两次（先 effort 再 model）
# 只续一轮。只放内存——工具调用到本轮结束只有几秒，这几秒里 bot 重启的话续跑会丢，
# 用户回一句「继续」即可（新设置已经落库）。
_RETUNE_PENDING: dict[tuple[str, str], asyncio.Task] = {}

_RETUNE_PROMPT = (
    "[🧠 换档续跑] 你上一轮调用 set_model_effort 调整了本话题的模型 / 推理强度，"
    "新设置从这一轮起已经生效（具体换成了什么，见你上一轮那次工具调用的返回）。\n"
    "请接着做用户交代的事：上一轮没做完的现在继续，已经做完的不要重复；"
    "不要再为同一个要求调用 set_model_effort，也不用再向用户确认换档这件事。"
)


def _retune_announce(res: dict, reason: str) -> str:
    """话题里可见的那一行：谁换了什么、为什么、怎么改回去。"""
    parts = []
    if res.get("effort_before") != res.get("effort_after"):
        parts.append(f"推理强度 {res.get('effort_before')} → {res.get('effort_after')}")
    if res.get("model_before") != res.get("model_after"):
        parts.append(f"模型 {res.get('model_before')} → {res.get('model_after')}")
    why = " ".join((reason or "").split())
    if len(why) > 120:
        why = why[:120] + "…"
    tail = f"（{why}）" if why else ""
    return (
        f"🧠 已按要求换档：{'，'.join(parts)}{tail}。"
        f"这一轮收尾后自动用新设置接着干；之后本话题一直用它，"
        f"发 /effort 或 /model 可以改回去。"
    )


async def set_thread_model_effort(
    bot: BotInstance,
    *,
    user_id: str,
    group_chat_id: str,
    thread_id: str,
    anchor_message_id: str = "",
    model: str = "",
    effort: str = "",
    reason: str = "",
) -> dict:
    """MCP set_model_effort 的 bot 侧实现：改本话题的模型 / 推理强度，并排一轮续跑。

    返回 commands.apply_model_effort 的结果，外加 continue_scheduled（是否排了续跑）。
    changed=False（已经是这个设置）时什么都不排，agent 原地接着干即可。
    """
    if not (group_chat_id and thread_id):
        return {"ok": False, "error": "缺少 chat_id / thread_id（只能在话题里用）"}
    if not user_id:
        return {"ok": False, "error": "缺少 user_id"}
    if thread_id in _DISPATCH_CHILD_THREADS:
        return {
            "ok": False,
            "error": (
                "这条话题是 dispatch_task 派出来的子任务，首轮还没结束：换档要先结束本轮，"
                "会被当成任务完成回报给派发方。子任务的模型 / 强度请由派发方在 "
                "dispatch_task(model=, effort=) 里指定；本轮按现有设置把活做完。"
            ),
        }
    chat_id = f"{group_chat_id}:{thread_id}"
    tag = bot.profile.name
    try:
        res = await apply_model_effort(user_id, chat_id, bot.store, bot, model=model, effort=effort)
    except Exception as e:
        return {"ok": False, "error": f"换档失败: {type(e).__name__}: {e}"}
    if not res.get("ok") or not res.get("changed"):
        return {**res, "continue_scheduled": False}

    log(
        tag,
        "retune",
        "info",
        f"agent 换档 thread={thread_id[:12]}... model {res['model_before']}→{res['model_after']} "
        f"effort {res['effort_before']}→{res['effort_after']} reason={' '.join((reason or '').split())[:80]}",
    )

    run = bot.active_runs.get_run(user_id, chat_id)
    anchor = anchor_message_id or (run.card_msg_id if run else "") or ""
    followup_anchor = anchor
    if anchor:
        try:
            mid = await bot.feishu.reply_text(anchor, _retune_announce(res, reason))
            if mid:
                followup_anchor = mid  # 续跑那轮的卡片挂在这行公告底下
        except Exception as e:
            log(tag, "retune", "warn", f"换档公告发送失败: {type(e).__name__}: {e}")

    key = (tag, chat_id)
    pending = _RETUNE_PENDING.get(key)
    if pending is not None and not pending.done():
        # 本轮已经排过续跑（连调两次）：新值已落库，那一轮开跑时读到的就是最新的
        return {**res, "continue_scheduled": True}
    if not followup_anchor:
        # 没有可回复的锚点就发不出续跑卡片：设置已生效，让 agent 自己把本轮做完
        return {**res, "continue_scheduled": False}

    def _on_start():
        # 拿到锁 = 调工具的那一轮结束了：摘掉「排队中」，之后再调工具会另排一轮
        _RETUNE_PENDING.pop(key, None)
        if run is not None and run.stop_requested:
            # 那一轮是被用户点「停止」结束的：人要它停，就别自己又跑起来（新设置照旧留着）
            log(tag, "retune", "info", f"上一轮被停止，不续跑 thread={thread_id[:12]}...")
            return False
        return True

    t = asyncio.create_task(
        _deliver_followup(
            bot,
            user_id=user_id,
            chat_id=chat_id,
            thread_id=thread_id,
            anchor_message_id=followup_anchor,
            instruction=_RETUNE_PROMPT,
            stop_first=False,
            is_group=True,
            on_start=_on_start,
        )
    )
    _RETUNE_PENDING[key] = t
    _DISPATCH_TASKS.add(t)

    def _done(fut, _key=key):
        _DISPATCH_TASKS.discard(fut)
        if _RETUNE_PENDING.get(_key) is fut:
            _RETUNE_PENDING.pop(_key, None)

    t.add_done_callback(_done)
    return {**res, "continue_scheduled": True}
