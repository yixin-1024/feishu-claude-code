"""要在会话锁里做、或者要碰运行中进程的几条命令：/verify、/btw、/rewind、/fork。"""

from __future__ import annotations

import asyncio
import os
import time
import uuid

import session_branch
import session_store
import thread_context
from bot_instance import BotInstance
from feishu_client import _err_desc, ensure_thread
from lark_prompts import PROMPTS_DIR
from log_util import log
from relay import command_cards, run_entry, run_text, tool_trace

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


async def handle_verify_command(
    bot: BotInstance, user_id: str, chat_id: str, is_group: bool, thread_id: str, msg, args: str
):
    """/verify [关注点] — 在话题群里开新 session 审上方整段对话。

    流程：
      1. 校验必须在话题群（有 thread_id），否则一句话报错。
      2. 拉整个 thread 的消息（build_thread_context 已经默认保留 bot 消息和附件）。
      3. new_session + 强制 bypassPermissions（验证完可直接动手改）。
      4. 拼 prompt = prompts/verify.md 替换 ${focus} ${history}。
      5. 走 run_entry.run_and_display 流式审计。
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


_BTW_USAGE = (
    "用法：`/btw 你的问题`\n\n任务在跑时，它会根据当前对话直接回答，"
    "**不打断任务、不写进主对话**。没有任务在跑时就当普通消息处理。"
)


async def handle_btw(bot: BotInstance, user_id: str, chat_id: str, is_group: bool, msg, question: str) -> bool:
    """/btw 旁路提问。返回 True = 已处理；False = 没有能接的进程，交给普通流程。"""
    tag = bot.profile.name
    question = (question or "").strip()
    if not question:
        await command_cards.send_command_reply(bot, user_id, is_group, msg.message_id, _BTW_USAGE)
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
    await command_cards.send_command_reply(bot, user_id, is_group, msg.message_id, reply)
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


async def handle_rewind(bot: BotInstance, user_id: str, chat_id: str, args: str) -> str:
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


async def handle_fork(bot: BotInstance, user_id: str, chat_id: str, is_group: bool, thread_id: str, args: str) -> str:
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
            new_thread = await ensure_thread(bot.feishu, root_mid)  # 普通群里就地开一个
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
