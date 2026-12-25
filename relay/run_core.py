"""跑一轮任务的主线：准备 → 调 agent（失败了由 retries 决定要不要再来）→ finishing 写收尾卡。

这一轮的状态全在 run_state.Run 里，运行中的卡片归 live_card.LiveCard 管。
"""

from __future__ import annotations

import os
import time
from functools import partial

import agent_runner
from bot_instance import BotInstance
from passthrough import is_builtin_passthrough
from relay import asking, finishing, live_card, resume_records, retries, run_metrics, run_state, run_text
from run_control import ActiveRun


async def execute_run(
    bot: BotInstance,
    user_id: str,
    chat_id: str,
    is_group: bool,
    text: str,
    card_msg_id: str,
    session,
    notify_msg_id: str,
    *,
    active_run: ActiveRun,
    preview_text: str = "",
    append_system_prompt: str = "",
    adopt: dict | None = None,
) -> str | None:
    """调 agent 并流式展示结果，返回最终文本（出错 / 被停返回 None）。消息处理和按钮回复共用。

    调用方（run_entry.run_and_display）已经拿到并发额度、注册好 active_run。

    adopt：热重启接管（见 takeover.adopt_handoff）。卡片展示状态按交接包原样恢复，第一次调
    runner 时挂回原来那个托管进程，不起新进程；之后的重试 / 续跑照常。
    """
    run = run_state.Run(
        bot,
        user_id,
        chat_id,
        is_group,
        text,
        card_msg_id,
        session,
        notify_msg_id,
        active_run,
        preview_text=preview_text,
        append_system_prompt=append_system_prompt,
        adopt=adopt,
    )
    # 开跑即落一条续跑记录：跑完在 finally 删掉，所以磁盘上残留的记录 == 上个
    # 进程没跑完就没了（/restart、崩溃、机器重启），下次启动照着它自动续跑。
    # 热重启接管的任务沿用旧进程那条记录（同一个 key），别重写成「刚开跑」。
    if adopt and adopt.get("resume_key"):
        active_run.resume_key = adopt["resume_key"]
    else:
        resume_records.record_resume(bot, active_run)
    if adopt:
        run.shown.restore(adopt.get("display") or {})
        active_run.adopted = True
    card = live_card.LiveCard(run)
    card.pusher.start()
    active_run.hot_display = run.shown.snapshot
    active_run.on_inject = card.mark_injection
    active_run.on_note = card.mark_note
    # 透传给 CLI 的内置命令（/compact /goal …）必须在消息最开头，否则 -p 当普通文字
    run.message = text if is_builtin_passthrough(text) else run.opening_message()
    # 外层 try/finally 让 active_run 的生命周期对齐 lock —— 后处理（卡片 patch、发✅、
    # 写 session）期间 lock 仍然 held，active_run 也必须仍可被 /stop 找到，否则会出现
    # "队列说在跑、/stop 说没在跑" 的死区。
    try:
        outcome = await _run_until_settled(run, card)
        if outcome is retries.Next.STOPPED:
            return None
        if not run.success:
            await finishing.show_failure(run)
            return None
        return await finishing.show_result(run, card)
    finally:
        active_run.input = None
        active_run.on_inject = None
        active_run.on_note = None
        resume_records.drop_resume(bot, active_run)
        bot.active_runs.clear_run(user_id, chat_id, active_run)


def _agent_context(run: run_state.Run) -> dict:
    """cc-lark MCP 的会话上下文。透传给 run_agent → claude 的 extra_env，MCP
    server 用这些默认值把 send_text / schedule_wakeup 定向到当前 Lark 话题。"""
    profile = run.bot.profile
    context = {
        "CC_LARK_PROFILE_NAME": profile.name,
        "CC_LARK_CLI_PROFILE": getattr(profile, "lark_cli_profile", None) or profile.name,
        "CC_LARK_MESSAGE_ID": run.notify_msg_id or "",
        "CC_LARK_ANCHOR": run.notify_msg_id or "",
        "CC_LARK_USER_ID": run.user_id or "",
        "CC_LARK_IS_GROUP": "1" if run.is_group else "0",
    }
    if not run.is_group:
        # 私聊：没有话题、不注入运行时 MCP（claude_pty / codex 都按 CC_LARK_THREAD_ID 判），
        # 但 lark-cli 的回复锚点仍要以 env 形式给到 agent——system prompt 里不再嵌本轮
        # 消息 id（会打断 prompt cache，见 lark_prompts._build_lark_commands）。
        return context
    callback_port = str(os.getenv("CALLBACK_PORT", "9981"))
    control_port = str(os.getenv("CC_LARK_CONTROL_PORT", os.getenv("CONTROL_PORT", str(int(callback_port) + 1))))
    return {
        **context,
        "CC_LARK_CHAT_ID": run.raw_chat_id,
        "CC_LARK_THREAD_ID": run.thread_id,
        "CC_LARK_CONTROL_PORT": control_port,
        "CC_LARK_CONTROL_TOKEN": os.getenv("CC_LARK_CONTROL_TOKEN", ""),
        # Backward-compatible alias for the first wake_context draft. It represented
        # the internal HTTP API, so after the split it must follow the control port.
        "CC_LARK_HTTP_PORT": control_port,
        "CC_LARK_PROFILE": profile.name,
        # Keep the real public callback port available for diagnostics only. New MCP
        # clients use CC_LARK_CONTROL_PORT and never POST control actions here.
        "CC_LARK_CALLBACK_PORT": callback_port,
    }


async def _run_until_settled(run: run_state.Run, card: live_card.LiveCard) -> retries.Next | None:
    """一直试到成功（返回 None，run.success）、放弃或被停。返回后不会再有运行中的帧。"""
    context = _agent_context(run)
    # 热重启接管：只有第一次调 runner 挂回旧进程，之后的重试 / 续跑都是新进程
    adopting = (run.adopt or {}).get("runner") or None
    outcome: retries.Next | None = None
    try:
        while True:
            _prepare_try(run, adopting)
            try:
                await _call_agent(run, card, context, adopting)
            except Exception as e:
                outcome = await retries.recover(card, e)
                if outcome is not retries.Next.AGAIN:
                    return outcome
                adopting = None
                continue
            # /stop 或 /restart 已接管最终卡片；runner 被 TERM 后即使带着
            # partial output“成功”返回，也不能再把中断提示覆盖成结果 + ✅。
            if run.active_run.stop_requested:
                return retries.Next.STOPPED
            run.log("agent", "info", f"完成 runner={run.session.runner} session={run.new_session_id}")
            run.success = True
            return None
    finally:
        # 成功/失败路径统一：先停掉推送、等在途的那一帧结束，再动最终卡片。不等的话，
        # 已经发出去的那一帧可能在最终内容之后落地，把 ✅/❌ 覆盖回"进行中"画面。
        await card.pusher.stop()
        run.log(
            "card", "info", f"心跳已停，开始收尾 success={run.success} 耗时={time.time() - run.shown.start_ts:.0f}s"
        )
        _record_metrics(run)


def _prepare_try(run: run_state.Run, adopting: dict | None) -> None:
    """上一个进程意外退出（续跑 / 切号 / 降级重试）时，已经插进去但模型还没
    开始处理的话会跟着进程一起没了——补在这次的消息后面。"""
    if adopting is None:
        run.shown.running_tools.clear()  # 新进程不能继承上一次失败尝试的未完成调用
    previous, run.input = run.input, None
    run.active_run.input = None
    if previous is None:
        return
    run.shown.turn_results.clear()  # 和重试时清正文对齐：卡片从续跑那轮重新画
    if lost := previous.undelivered():
        run.message += run_text.undelivered_block(lost)
        run.log("inject", "info", f"进程重启，补发 {len(lost)} 条未送达的插话")


async def _call_agent(run: run_state.Run, card: live_card.LiveCard, context: dict, adopting: dict | None) -> None:
    session, retried = run.session, run.tries.retries
    # 一轮只写一行（以前"开始调用..."和"开始调用 runner=..."各写一行，纯重复）
    doing = f"重试调用 ({retried}/{retries.AUTO_RETRY_MAX})" if retried else "开始调用"
    run.log("agent", "info", f"{doing} runner={session.runner} model={session.model}")
    extra: dict = {}
    if run.ask_enabled:
        extra["on_ask_user"] = partial(asking.ask, card)
    if adopting:
        extra["adopt"] = adopting
        run.log(
            "hot",
            "info",
            f"接管热重启前的 {adopting.get('kind')} 进程 "
            f"chat={run.chat_id[:24]} dir={os.path.basename(str(adopting.get('host_dir')))}",
        )
    run.full_text, run.new_session_id, run.fresh_session = await agent_runner.run_agent(
        profile=run.bot.profile,
        runner=session.runner,
        message=run.message,
        session_id=session.session_id,
        model=session.model,
        effort=getattr(session, "effort", None),
        cwd=session.cwd,
        permission_mode=session.permission_mode,
        on_text_chunk=card.on_text_chunk,
        on_tool_use=card.on_tool_use,
        on_process_start=lambda proc: run.bot.active_runs.attach_process(run.user_id, run.chat_id, proc),
        on_usage=card.on_usage,
        on_status=card.on_status,
        should_stop=run.stopping,
        append_system_prompt=run.append_system_prompt or None,
        wake_context=context,
        on_input_ready=card.attach_input,
        **extra,
    )


def _record_metrics(run: run_state.Run) -> None:
    shown, tries = run.shown, run.tries
    run_metrics.record_run_metrics(
        run.bot,
        chat_id=run.chat_id,
        session=run.session,
        run_t0=shown.run_t0,
        first_output_ts=shown.first_output_ts,
        success=run.success,
        usage=shown.usage,
        retries=tries.total,
        error=None if run.success else tries.last_exc,
        stopped=run.stopping(),
        adopted=bool(run.adopt),
        wake=run_metrics.is_wake_turn(run.text, run.preview_text),
        session_id=run.new_session_id or getattr(tries.last_exc, "cc_session_id", None) or "",
        effort=run.effort,
        limit_hits=tries.limit_attempts,
        compact_s=shown.compact_spent(),
        compact_n=shown.compact_count,
    )
