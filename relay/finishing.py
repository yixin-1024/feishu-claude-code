"""一轮跑完了：写收尾卡（结果或报错）、另发一条提醒、存会话。写不上卡片就换成纯文本，再不行落 outbox。"""

from __future__ import annotations

import time
from dataclasses import dataclass

from auto_continue import IncompleteTaskError
from claude_runner import ClaudeConfigError, is_safeguards_error_text
from display_pages import publish_full_display
from feishu_client import is_message_gone
from relay import live_card, recovery, run_metrics, run_state, run_text, run_view, tool_trace

_FRESH_SESSION_NOTE = "⚠️ 无法接续上一轮会话（resume 失败），已自动开新会话继续——之前的上下文没有带过来。\n\n"


# ── 报错 ─────────────────────────────────────────────────────


async def show_failure(run: run_state.Run) -> None:
    err = run.tries.last_exc
    # claude_pty 撞用量上限 / API 错误时，会把崩溃前的 session id 挂在异常上
    # （cc_session_id）。这个 session 的 JSONL 完整、可 --resume，必须存进 store，
    # 否则用户下一轮"继续"会 fresh 一个空 session，整段上下文丢失。
    # watchdog hung 的异常不带这个属性（其服务端 conversation state 已脏，
    # 故意不复用，见 retries._restart_after_hang 清掉 session 的逻辑）。
    resumable_sid = getattr(err, "cc_session_id", None)
    if resumable_sid:
        try:
            await run.bot.store.on_agent_response(run.user_id, run.chat_id, resumable_sid, run.preview_text or run.text)
            run.log("claude", "info", f"崩溃前 session={resumable_sid[:8]} 已保存，下一轮『继续』可 resume")
        except Exception:
            pass
    incomplete = isinstance(err, IncompleteTaskError)
    brief = _error_brief(run, err, resumable_sid)
    lost = run.input.undelivered() if run.input is not None else []
    if wake_line := await _schedule_wake(run, err, resumable_sid):
        brief += "\n\n" + wake_line
    lost_block = ""
    if lost:
        lost_block = "\n\n📭 任务中途补充的这些话还没来得及处理，需要的话请重发：\n" + "\n".join(
            f"- {tool_trace.short_arg(t.strip(), 60)}" for t in lost
        )
    text = _failure_text(run, brief, incomplete) + lost_block
    # 富卡片版：出错前的工具轨迹 + 半截输出收进折叠面板，报错原因放在明面上
    accumulated = run.shown.accumulated
    parts = run_view.final_run_parts(
        status="incomplete" if incomplete else "error",
        elapsed=time.time() - run.shown.run_t0,
        model=run.session.model or "",
        effort=run.effort,
        tools_full=run.shown.tool_full,
        process_text=(accumulated[-live_card.MAX_STREAM_DISPLAY :] if accumulated else ""),
        body_md=brief + lost_block,
        panel_title="🔍 已执行的进度" if incomplete else "🔍 出错前的进度",
    )
    async with run.active_run.card_update_lock:
        if run.stopping():
            return
        patched = False
        try:
            # 终态（报错）卡同样走确认写，防止停在流式快照（见 update_card_final）。
            if run.full_process:
                patched = await _publish_full(run, text)
            else:
                await run.bot.feishu.update_card_final(run.card_msg_id, text, card=run_view.assemble(parts))
                patched = True
        except Exception as e:
            run.log("card", "warn", f"报错卡没写上: {type(e).__name__}: {e}")
        # 和成功路径同一句：日志里数「收尾完成 patched=False」就知道哪几轮的卡没翻成终态
        run.log("card", "info", f"收尾完成 patched={patched} 总耗时={time.time() - run.shown.start_ts:.0f}s（报错卡）")
        if run.stopping():
            return
        # 卡片是 in-place patch，不会触发 Lark 新消息通知。异常退出时额外发一条
        # 独立 ❌ 短消息，与成功路径下的独立 ✅ 对齐。
        if incomplete:
            ping = "⚠️ 任务未完成，自动续跑已停止（详情见卡片）"
        elif isinstance(err, ClaudeConfigError):
            ping = "❌ Claude 配置解析失败，请在修复后重发原消息。"
        else:
            retries = run.tries.retries
            ping = "❌ 异常退出" + (f"（已自动重试 {retries} 次）" if retries > 0 else "")
        await run.tell_quietly(ping)


def _error_brief(run: run_state.Run, err: Exception | None, resumable_sid: str | None) -> str:
    """报错原因 + 用户接下来能做什么。"""
    clean = run_text.format_run_error(err)
    incomplete = isinstance(err, IncompleteTaskError)
    if incomplete:
        brief = f"⚠️ 任务未完成：{clean}"
    elif run.tries.total > 0:
        brief = f"❌ 自动重试 {run.tries.total} 次后仍失败：{clean}"
    else:
        brief = f"❌ Agent 执行出错：{clean}"
    if recovery.is_upstream_content_flag(err):
        brief += "\n\n" + recovery.UPSTREAM_CONTENT_FLAG_HINT
    elif is_safeguards_error_text(str(err or "")):
        # safeguards 拦截走到失败卡 = 已自动换过模型仍被拦（或当前就是降级模型）。
        # 发『继续』会用同一会话 + 同一模型重发、必再被拦，别给 resume 的误导提示。
        brief += "\n\n" + recovery.SAFEGUARDS_FINAL_HINT
    elif resumable_sid:
        brief += (
            "\n\n💾 上下文已保留，发『继续』即可接着上次进度跑。"
            if incomplete or not recovery.is_rate_limit_error(err)
            else "\n\n💾 上下文已保留，配额恢复后发『继续』即可接着上次进度跑。"
        )
    if recovery.is_auth_failure_error(err) and not recovery.account_pool_pinned(run.bot):
        brief += (
            "\n\n🔑 这是**凭证失效**（不是额度）：两台机器共用同一批订阅号，"
            "谁刷新对方那份就作废。跑 `~/bin/cc-acct-sync`（skill `claude-account-sync`）"
            "把活的那份同步回来，或换一个账户再重试。"
        )
    return brief


async def _schedule_wake(run: run_state.Run, err: Exception | None, resumable_sid: str | None) -> str:
    """能等的错（配额墙、自动唤醒那轮没跑成）→ 排一个到点再来。返回卡片上说明的那句话。"""
    where = (run.bot, run.raw_chat_id, run.thread_id, run.notify_msg_id, run.user_id, err)
    if recovery.is_rate_limit_error(err):
        return await recovery.schedule_limit_wake(*where, run.tries.limit_info, run.text)
    if run_metrics.is_wake_turn(run.text, run.preview_text) and not run.stopping():
        return await recovery.schedule_failed_wake_retry(
            *where,
            run.preview_text or run.text,
            write_op=recovery.is_write_op_context(run.text, run.shown.tool_history),
            has_session=bool(resumable_sid or run.session.session_id),
        )
    return ""


def _failure_text(run: run_state.Run, brief: str, incomplete: bool) -> str:
    """纯文字版。出错前流式渲染出的内容（工具轨迹 + 部分回答）对用户仍有价值，
    不能整卡覆盖成错误信息——保留旧内容，把错误追加在末尾。"""
    parts = []
    if run.shown.tool_history:
        parts.append("\n".join(run.shown.tool_history[-tool_trace.TOOL_HISTORY_SHOWN :]))
    if done := run.shown.accumulated:
        if not run.full_process and len(done) > live_card.MAX_STREAM_DISPLAY:
            done = "...\n\n" + done[-live_card.MAX_STREAM_DISPLAY :]
        parts.append(done)
    if not parts:
        return brief
    label = (
        "⚠️ **任务尚未完成**（以上为已执行的进度）"
        if incomplete
        else "⚠️ **任务没有执行完，中途报错了**（以上为出错前的进度）"
    )
    return "\n\n".join(parts) + f"\n\n---\n\n{label}\n\n" + brief


# ── 结果 ─────────────────────────────────────────────────────


@dataclass
class _Final:
    text: str  # 纯文字版整卡：过程 + 结论 + 用量
    parts: dict  # 富卡片版
    buttons: list[dict]  # 从结论里认出来的选项


async def show_result(run: run_state.Run, card: live_card.LiveCard) -> str | None:
    """返回这一轮的最终文本；中途被停了返回 None。dispatch_task 的子会话靠它把结果
    **内联**进给主 agent 的唤醒消息——不必再 read_thread（而 read_thread 受 Lark
    interactive 卡"初始快照"限制，本来也拿不到子的最终答案文本）。"""
    final = _compose(run)
    async with run.active_run.card_update_lock:
        if not await _deliver(run, card, final):
            return None
    if run.stopping():
        return None
    if run.new_session_id:
        await run.bot.store.on_agent_response(
            run.user_id, run.chat_id, run.new_session_id, run.preview_text or run.text, usage=run.shown.usage or None
        )
    if run.stopping():
        return None
    if run.shown.plan_exited and run.session.permission_mode == "plan":
        run.log("plan", "info", "ExitPlanMode 检测到，切换为 bypassPermissions")
        await run.bot.store.set_permission_mode(run.user_id, run.chat_id, "bypassPermissions")
        if run.stopping():
            return None
        await run.tell_quietly("🚀 已退出规划模式，发送任意消息开始执行。")
    return run_text.strip_fake_usage_footer(run.full_text)


def _compose(run: run_state.Run) -> _Final:
    """收尾卡片 = 中间过程（去掉工具执行行）+ 分隔 + 最终产出。process 为空
    （单段自包含回复）时退回只显示干净结论，不给简单回答强加过程区。"""
    shown = run.shown
    if len(shown.turn_results) > 1:
        process, result = run_text.compose_multi_turn(shown.accumulated, shown.turn_results)
        run.full_text = result
    else:
        process, result = run_text.split_process_and_result(shown.accumulated, run.full_text)
    process = run_text.strip_fake_usage_footer(process)
    result = run_text.strip_fake_usage_footer(result)
    # 选项只从最终产出里认，别被过程叙述里的候选文本污染。
    options = run_text.extract_options(result) or shown.ask_options
    body = result or "（无输出）"
    text = body
    if process:
        if not run.full_process and len(process) > live_card.MAX_STREAM_DISPLAY:
            process = "…（过程较长，仅显示末段）\n\n" + process[-live_card.MAX_STREAM_DISPLAY :]
        text = f"🔍 **过程**\n\n{process}\n\n---\n\n📌 **最终结论**\n\n{result}"
    if run.fresh_session:
        text, body = _FRESH_SESSION_NOTE + text, _FRESH_SESSION_NOTE + body
    footer = run_text.format_usage_footer(shown.usage, run.session.model)
    compact_note = run_text.compact_footer_note(shown.compact_count, shown.compact_spent(), time.time() - shown.run_t0)
    if footer and compact_note:
        footer = f"{footer} · {compact_note}"
    if footer:
        text = f"{text}\n\n{footer}"
    # 富卡片版：「过程」（完整工具轨迹 + 中间叙述）收进折叠面板，结论放明面上
    parts = run_view.final_run_parts(
        status="done",
        elapsed=time.time() - shown.run_t0,
        model=run.session.model or "",
        effort=run.effort,
        tools_full=shown.tool_full,
        process_text=process,
        body_md=body,
        footer_md=footer,
    )
    return _Final(text, parts, [_option_button(run, display, value) for display, value in options])


def _option_button(run: run_state.Run, display: str, value: str) -> dict:
    return {
        "text": display,
        "value": {"reply": value, "cid": run.chat_id, "profile": run.bot.profile.name, "_cc_uid": run.user_id},
    }


async def _deliver(run: run_state.Run, card: live_card.LiveCard, final: _Final) -> bool:
    """拿着卡片锁调。返回 False = 被停了，后面的都别做。"""
    if run.stopping():
        return False
    patched = False
    try:
        patched = await _write_card(run, final)
        if run.stopping():
            return False
    except Exception as e:
        if run.stopping() or not await _fall_back(run, card, final, e):
            return False
    if patched and not run.stopping():
        await run.tell_quietly("✅")
    run.log("card", "info", f"收尾完成 patched={patched} 总耗时={time.time() - run.shown.start_ts:.0f}s")
    return True


async def _write_card(run: run_state.Run, final: _Final) -> bool:
    feishu = run.bot.feishu
    if run.full_process:
        return await _publish_full(run, final.text, buttons=final.buttons)
    if final.buttons:
        await feishu.update_card_with_buttons(
            run.card_msg_id,
            final.text,
            final.buttons,
            flow=all(len(b["text"]) <= 10 for b in final.buttons),
            head=final.parts["head"],
            summary=final.parts["summary"],
            lead=final.parts["lead"],
            body=final.parts["body"],
        )
    else:
        # 终态卡走确认写：抗飞书对紧邻两次 patch 的乱序/合并，防止卡片
        # 停在带 `⏱ 计时` 的流式快照不翻完成态（见 update_card_final）。
        await feishu.update_card_final(run.card_msg_id, final.text, card=run_view.assemble(final.parts))
    return True


async def _publish_full(run: run_state.Run, text: str, **kwargs) -> bool:
    return await publish_full_display(
        run.bot.feishu,
        text,
        card_id=run.card_msg_id,
        reply_to=run.notify_msg_id if run.is_group else None,
        user_id=run.user_id,
        stopped=run.stopping,
        gone=is_message_gone,
        **kwargs,
    )


async def _fall_back(run: run_state.Run, card: live_card.LiveCard, final: _Final, err: Exception) -> bool:
    """收尾卡写不上去。返回 False = 这期间被停了。"""
    gone = card.pusher.gone or is_message_gone(err)
    if gone:
        # 卡片 / 话题被人撤回删除了：用户不想在那儿看到它，别换个地方再发一遍。
        # 结果照样落 outbox，绝不丢。
        run.log("card", "warn", "卡片已被撤回 / 话题已删除，不回退发送，结果落 outbox")
        _save_outbox(run, final.text, err, "info")
    else:
        run.log("card", "error", f"卡片更新失败，回退发文本: {err}")
    if run.stopping():
        return False
    if gone:
        return True
    try:
        # 回退发真正的纯文本：卡片多半是渲染 / 体积 / WAF 出的问题，再发一张卡
        # 大概率同样失败（以前这里是 reply_card，名为「回退发文本」实际又是卡片）
        await run.tell(final.text)
    except Exception as fallback_err:
        if run.stopping():
            return False
        run.log("card", "error", f"文本回退也失败: {fallback_err}")
        # 卡片 + 文本回退都失败（额度耗尽 / 渲染故障等）：结果落 outbox，绝不丢
        _save_outbox(run, final.text, fallback_err, "warn")
    return True


def _save_outbox(run: run_state.Run, text: str, err: Exception, level: str) -> None:
    saved = run.bot.feishu.save_outbox(
        text,
        kind="result",
        error=str(err),
        meta={
            "chat_id": run.chat_id,
            "user": run.user_id,
            "card_msg_id": run.card_msg_id,
            "session": run.new_session_id or "",
        },
    )
    if saved:
        run.log("outbox", level, f"结果已落 outbox: {saved}")
