"""卡片按钮 / 下拉框的回调：验签之后交给谁、当场弹什么提示。"""

from __future__ import annotations

import asyncio
import sys
import traceback
import weakref
from collections.abc import Callable

from lark_oapi.event.callback.model.p2_card_action_trigger import (
    CallBackToast,
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

import ask_user
import card_security
import commands
import pending_start
import run_card
from bot_instance import BotInstance
from card_security import card_context_matches, claim_event, verify_action_value
from command_handlers import account_admin, claude_accounts, overview
from commands import parse_command
from log_util import log
from relay import command_cards, restarting, run_entry, shared, stopping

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
        return "info", overview.run_cmd_toast(option)

    if action_type == "switch_usage":
        return press_switch_usage(bot, user_id, chat_id, str(value.get("name") or ""), clicked_msg_id, submit)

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


def press_switch_usage(
    bot: BotInstance, user_id: str, chat_id: str, name: str, card_msg_id: str, submit: Callable
) -> tuple[str, str]:
    """点了 /usage 卡片上的账号按钮。长连接、HTTP、Telegram 三个入口都从这里过，只有管理员能切。
    返回 (toast 类型, 文案)。"""
    if not account_admin.is_account_admin(bot, user_id):
        return "warning", account_admin.BUTTON_ADMIN_ONLY
    if name:
        submit(handle_switch_usage(bot, user_id, chat_id, name, card_msg_id))
    return "info", f"正在切换到 {claude_accounts.switch_target_label(name)}…"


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
        toast.content = overview.run_cmd_toast(cmd_text)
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
    layout = command_cards.command_card_layout(reply, bot, user_id)

    for btn in reply_buttons:
        val = btn.get("value")
        if isinstance(val, dict):
            val.setdefault("profile", bot.profile.name)
            val["_cc_uid"] = user_id

    if reply_buttons or command_cards.has_rich_layout(layout):
        short = all(len(b["text"]) <= 12 for b in reply_buttons)
        await bot.feishu.update_card_with_buttons(card_msg_id, reply_text, reply_buttons, flow=short, **layout)
    else:
        await bot.feishu.update_card(card_msg_id, command_cards.command_plain_text(reply_text, layout))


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
    layout = command_cards.command_card_layout(reply, bot, user_id)
    for btn in reply_buttons:
        val = btn.get("value")
        if isinstance(val, dict):
            val.setdefault("profile", bot.profile.name)
            val["_cc_uid"] = user_id
    try:
        if reply_buttons or command_cards.has_rich_layout(layout):
            short = all(len(b["text"]) <= 12 for b in reply_buttons)
            await bot.feishu.update_card_with_buttons(card_msg_id, reply_text, reply_buttons, flow=short, **layout)
        else:
            await bot.feishu.update_card(card_msg_id, command_cards.command_plain_text(reply_text, layout))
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
    layout = command_cards.command_card_layout(usage, bot, user_id)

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
