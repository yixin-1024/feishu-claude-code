"""一次 agent 调用失败了：能救就救（换模型、换号、续跑、重来），救不了交给 finishing 写报错卡。

认错误、选号、续跑提示都在 recovery；这里只管「这一轮还能不能再来一次」，次数记在 run.tries 里。
"""

from __future__ import annotations

import asyncio
import enum
import traceback
from dataclasses import dataclass

from claude_runner import is_safeguards_error_text
from relay import live_card, recovery, run_state, run_text, shared

# ── Hung 自动重试 ───────────────────────────────────────
# 只对 claude_pty 抛的 "Claude 客户端疑似 hung" RuntimeError 重试；
# 其他错误（wall-clock、JSON、API key、orphan resume 等）一律不重试。
# 写操作 skill 跳过 retry，防止 double-write。
# max=1，硬编码；冷却 10s 让 TLS pool / claude 子进程释放。
AUTO_RETRY_MAX = 1
_HUNG_MARKER = "客户端疑似 hung"
_COOLDOWN_SECONDS = 10


class Next(enum.Enum):
    AGAIN = "again"  # 用 run.message / run.session 再调一次
    GIVE_UP = "give up"  # 交回用户，错误在 run.tries.last_exc
    STOPPED = "stopped"  # 被 /stop 了，卡片已经有人写


@dataclass
class _Failure:
    err: Exception
    hung: bool  # 客户端卡死：服务端 state 已脏，必须清 session 走 fresh
    # 上游中断 / 服务端瞬时错误：崩溃前的 session 干净可 --resume，
    # 直接 resume 同一会话、用「继续」提示补全被截断的最终回复即可恢复
    stalled: bool
    # 涉及写操作：有 session 可 resume 时用「先核实再继续」的提示续跑（同一会话看得到自己
    # 已做过什么，比停在半路更可控）；只有连 session 都没有、只能原样重发时才跳过，避免 double-write。
    write_op: bool
    resumable: str | None  # 能接着跑的 session

    @property
    def safe_to_resend(self) -> bool:
        return bool(self.resumable or not self.write_op)


def _diagnose(run: run_state.Run, err: Exception) -> _Failure:
    crashed = isinstance(err, RuntimeError)
    return _Failure(
        err=err,
        hung=crashed and _HUNG_MARKER in str(err),
        stalled=crashed and getattr(err, "cc_retryable_resume", False) is True,
        # 用原始用户诉求判定（run.message 在续跑后已被换成「继续」提示，
        # 拿它判会让第二次续跑误判成非写操作场景）
        write_op=recovery.is_write_op_context(run.text, run.shown.tool_history),
        resumable=getattr(err, "cc_session_id", None) or run.session.session_id,
    )


async def recover(card: live_card.LiveCard, err: Exception) -> Next:
    """在 except 里调。先停掉推送——无论接着跑还是报错，否则下一帧会把 "🔄 重试中" 或 "❌"
    覆盖回"进行中"画面。"""
    run = card.run
    await card.pusher.stop()
    if run.active_run.stop_requested:
        return Next.STOPPED
    fail = _diagnose(run, err)
    for remedy in (
        _other_model_after_safeguards,
        _other_claude_account,
        _other_codex_account,
        _other_codex_model,
        _resume_after_stall,
        _restart_after_hang,
    ):
        if (nxt := await remedy(card, fail)) is not None:
            return nxt
    _log_giving_up(run, fail)
    run.tries.last_exc = err
    return Next.GIVE_UP


def _go_again(card: live_card.LiveCard) -> Next:
    if card.run.active_run.stop_requested:
        return Next.STOPPED
    card.restart()
    return Next.AGAIN


# 下面每种补救：不适用 / 救不了返回 None，轮到下一种


async def _other_model_after_safeguards(card: live_card.LiveCard, fail: _Failure) -> Next | None:
    """safeguards 拦截 → 不重试，自动降级模型续跑。

    同一模型重发必然再被拦（is_fatal_error_text 已把它挡在 stall 重试外）。切到降级模型
    resume 同一 session 接着跑；override 落盘（不动 session），本对话后续轮次也用降级模型，
    避免复撞。一轮只切一次：切完仍被拦（降级模型也拦）就交回用户。"""
    run, session = card.run, card.run.session
    fallback_model = recovery.safeguards_fallback_model()
    if (
        not is_safeguards_error_text(str(fail.err))
        or run.tries.safeguards_switched
        or (session.model or "") == fallback_model
        or not fail.safe_to_resend
    ):
        return None
    run.tries.safeguards_switched = True
    old_model, session.model = session.model, fallback_model
    if fail.resumable:
        session.session_id = fail.resumable
        run.message = recovery.SAFEGUARDS_RESUME_NUDGE_WRITE if fail.write_op else recovery.SAFEGUARDS_RESUME_NUDGE
    else:
        # 首轮就被拦、连 session 都没有：原样重发用户诉求
        run.message = run.text
    try:
        await run.bot.store.set_model_override(run.user_id, run.chat_id, fallback_model)
    except Exception:
        pass
    run.log(
        "claude",
        "warn",
        f"safeguards 拦截，不重试，模型 {old_model} → {fallback_model} 续跑 "
        f"session={(fail.resumable or 'fresh')[:8]} write_op={fail.write_op}",
    )
    notice = (
        f"⚠️ 本条消息被 `{old_model}` 的 safeguards 拦截"
        f"（重试无益），已自动切换模型为 `{fallback_model}` "
        f"继续本任务（本对话后续也用它，/model default 可恢复）。"
    )
    # 清掉被拦那轮流式出来的残片（可能含 CLI 的 "API Error…"
    # 文本），让降级续跑后的卡片只显示恢复出来的完整回复。
    run.shown.accumulated = ""
    await card.notice(f"🔄 {notice}")
    # 卡片会被后续流式内容覆盖，额外发一条独立消息显式告知
    await run.tell_quietly(notice)
    return _go_again(card)


async def _other_claude_account(card: live_card.LiveCard, fail: _Failure) -> Next | None:
    """撞到 Claude Max 用量墙 / 凭证失效 → 紧急切账户 + resume 续跑。"""
    run, tries, err = card.run, card.run.tries, fail.err
    is_limit = recovery.is_rate_limit_error(err)
    is_auth_fail = not is_limit and recovery.is_auth_failure_error(err) and not recovery.account_pool_pinned(run.bot)
    # 撞墙那次 spawn 实际用的号。任务跑了一阵，池里选中的号可能早被别的任务 /
    # 手动切过了；撞墙的是它，不是池里现在那个（12-04 token6→token4 回切事故）。
    acct = str(getattr(err, "cc_account", "") or "")
    limit_ok = (
        is_limit
        and tries.limit_attempts < recovery.LIMIT_SWITCH_MAX
        and acct not in tries.limit_walled
        and (acct or tries.limit_attempts == 0)  # 认不出是哪个号：只切一次
    )
    wanted = (limit_ok and shared.env_flag("ACCOUNT_SWITCH_ON_LIMIT")) or (
        is_auth_fail and not tries.auth_switched and shared.env_flag("ACCOUNT_SWITCH_ON_AUTH_FAIL")
    )
    if not wanted or (run.session.runner or "claude").lower() != "claude":
        return None
    walled_before = tuple(sorted(tries.limit_walled)) if is_limit else ()
    if is_limit:
        tries.limit_attempts += 1
        if acct:
            tries.limit_walled.add(acct)
    else:
        tries.auth_switched = True
    if recovery.account_pool_pinned(run.bot) and not recovery.env_token_pool_switchable():
        probing = "🔁 撞到 Claude Max 用量墙；凭证被 env 钉死（账户池不生效），正在探测配额恢复时刻…"
    elif is_limit:
        probing = "🔁 撞到 Claude Max 用量墙，正在探测其他账户额度…"
    else:
        probing = "🔁 当前账户凭证已失效（token 被顶掉 / 吊销），正在探测其他账户…"
    await card.notice(probing)
    try:
        info = await asyncio.to_thread(
            recovery.emergency_account_switch, acct, walled_before, str(getattr(err, "cc_tier", "") or "")
        )
    except Exception as sw_err:
        info = {"switched": None, "reason": f"{type(sw_err).__name__}: {sw_err}"}
    tries.limit_info = info
    area, what = ("limit", "用量墙") if is_limit else ("auth", "凭证失效")
    target = info.get("switched")
    if not target:
        run.log(area, "warn", f"{what}但无法切换账户：{info.get('reason') or '未知'}")
        return None
    if not fail.resumable:
        run.message = run.opening_message()
    else:
        run.session.session_id = fail.resumable
        if is_limit:
            run.message = recovery.LIMIT_RESUME_NUDGE_WRITE if fail.write_op else recovery.LIMIT_RESUME_NUDGE
        else:
            run.message = recovery.AUTH_RESUME_NUDGE_WRITE if fail.write_op else recovery.AUTH_RESUME_NUDGE
    run.log(
        area,
        "warn",
        f"{what}：账户 {info.get('from') or '?'} → {target}{'（池里已经是它，没切）' if info.get('kept') else ''}"
        f"（{info.get('reason')}），续跑 session={(fail.resumable or 'fresh')[:8]} write_op={fail.write_op}",
    )
    notice = _claude_switch_notice(info, err, is_limit)
    run.shown.accumulated = ""
    # 话题里只在运行卡片上闪一下（续跑的输出会盖掉），不另发消息；
    # 通报私聊 owner 一条，同一次切号的其他任务不重复发。
    await card.notice(f"🔄 {notice}")
    await recovery.notify_owner_account_switch(
        run.bot,
        f"{area}:{info.get('tier') or ''}:{info.get('from') or '?'}->{target}",
        notice.replace("本任务", "受影响的任务", 1),
    )
    return _go_again(card)


def _claude_switch_notice(info: dict, err: Exception, is_limit: bool) -> str:
    src, target, reason = info.get("from") or "?", info.get("switched"), info.get("reason")
    # token 池分档时只切了撞墙的那一档，Fable 档的要写明
    tier = "Fable 档" if info.get("tier") == "fable" else ""
    if info.get("kept"):
        # 池里选中的号早就不是撞墙那个了（别的任务 / 手动切过），没动池子
        what = f"撞到 Claude Max 用量墙（{recovery.limit_detail(err)}）" if is_limit else "凭证已失效"
        return f"🔁 账户 `{src}` {what}；{tier}现在用的已经是 `{target}`（{reason}），不用再切号，直接续跑本任务。"
    if is_limit:
        return (
            f"🔁 账户 `{src}` 撞到 Claude Max 用量墙（{recovery.limit_detail(err)}），"
            f"{tier}已自动切到 `{target}`（{reason}）并续跑本任务。"
        )
    return (
        f"🔁 账户 `{src}` 凭证已失效（{run_text.format_run_error(err)[:120]}），"
        f"已自动切到 `{target}`（{reason}）并续跑本任务。"
        "\n凭证是两台机器共用同一批订阅号被顶掉的，跑 `~/bin/cc-acct-sync` 可把死掉那份补回来。"
    )


async def _other_codex_account(card: live_card.LiveCard, fail: _Failure) -> Next | None:
    """codex：撞 ChatGPT 额度墙 → 换已存的另一个 codex 号续跑。"""
    run, tries, err = card.run, card.run.tries, fail.err
    acct = str(getattr(err, "cc_account", "") or "")
    if (
        (run.session.runner or "").lower() != "codex"
        or not recovery.is_codex_usage_limit(err)
        or tries.limit_attempts >= recovery.LIMIT_SWITCH_MAX
        or acct in tries.limit_walled
    ):
        return None
    walled_before = tuple(sorted(tries.limit_walled))
    tries.limit_attempts += 1
    if acct:
        tries.limit_walled.add(acct)
    try:
        info = await asyncio.to_thread(recovery.codex_emergency_switch, acct, walled_before)
    except Exception as sw_err:
        info = {"switched": None, "reason": type(sw_err).__name__}
    tries.limit_info = info
    target = info.get("switched")
    if not target:
        run.log("limit", "warn", f"codex 额度墙但没法切号：{info.get('reason') or '未知'}")
        return None
    src = info.get("from") or acct or "?"
    if info.get("from"):
        tries.limit_walled.add(info["from"])
    partial_sid = getattr(err, "cc_session_id", None)
    if partial_sid:
        # 跑到一半撞的墙：同一 thread 用「继续」提示续上
        run.session.session_id = partial_sid
        run.message = recovery.CODEX_LIMIT_RESUME_NUDGE_WRITE if fail.write_op else recovery.CODEX_LIMIT_RESUME_NUDGE
    else:
        # 一开口就被拒、什么都没做：沿用 session 原样重发
        run.message = run.opening_message()
    kept = bool(info.get("kept"))
    run.log(
        "limit",
        "warn",
        f"codex 额度墙：账号 {src} → {target}{'（已经是它，没切）' if kept else ''}（{info.get('reason')}），续跑 "
        f"session={(run.session.session_id or 'fresh')[:8]} write_op={fail.write_op}",
    )
    if kept:
        notice = f"🔁 codex 账号 `{src}` 额度用完；现在用的已经是 `{target}`，直接续跑本任务。"
    else:
        notice = (
            f"🔁 codex 账号 `{src}` 额度用完，已自动切到 `{target}`（{info.get('reason')}）并续跑本任务。"
            "本机所有 codex bot 共用这份登录，一起切过去了。"
        )
    run.shown.accumulated = ""
    await card.notice(f"🔄 {notice}")
    await recovery.notify_owner_account_switch(
        run.bot, f"codex-limit:{src}->{target}", notice.replace("本任务", "受影响的任务", 1)
    )
    return _go_again(card)


async def _other_codex_model(card: live_card.LiveCard, fail: _Failure) -> Next | None:
    """codex：模型被当前账户拒绝 → 换 fallback 模型原样重发。"""
    run, session = card.run, card.run.session
    if (
        not recovery.is_codex_model_unsupported(fail.err)
        or run.tries.codex_model_switched
        or (session.runner or "").lower() != "codex"
    ):
        return None
    fallback = recovery.codex_fallback_model()
    if not fallback or fallback == (session.model or ""):
        return None
    run.tries.codex_model_switched = True
    old_model, session.model = session.model, fallback
    # 请求在第一步就被拒、什么都没做：原样重发（沿用 session）
    run.message = run.opening_message()
    run.log("codex", "warn", f"模型 {old_model} 被拒（{str(fail.err)[:120]}），本轮改用 {fallback} 重发")
    notice = (
        f"⚠️ 模型 `{old_model}` 被 Codex 拒绝（{run_text.format_run_error(fail.err)[:140]}），"
        f"本轮自动改用 `{fallback}` 重跑；下一轮仍按原模型试。"
    )
    run.shown.accumulated = ""
    await card.notice(f"🔄 {notice}")
    await run.tell_quietly(notice)
    return _go_again(card)


async def _resume_after_stall(card: live_card.LiveCard, fail: _Failure) -> Next | None:
    """上游中断：等一会儿，接着同一个会话跑。"""
    run, tries = card.run, card.run.tries
    if not fail.stalled or tries.stalls >= tries.stall_max or not fail.safe_to_resend:
        return None
    tries.stalls += 1
    if fail.resumable:
        run.session.session_id = fail.resumable
        run.message = recovery.STALL_RESUME_NUDGE_WRITE if fail.write_op else recovery.STALL_RESUME_NUDGE
    else:
        # 无 session 可 resume（首轮就断在建会话前）：原样重发用户诉求
        run.message = run.text
    cooldowns = recovery.STALL_COOLDOWNS or (_COOLDOWN_SECONDS,)
    cooldown = cooldowns[min(tries.stalls - 1, len(cooldowns) - 1)]
    nth = f"({tries.stalls}/{tries.stall_max})"
    run.log(
        "claude",
        "warn",
        f"上游中断，{cooldown}s 后自动续跑 {nth} session={(fail.resumable or 'fresh')[:8]} write_op={fail.write_op}",
    )
    # 清掉被中断那轮流式出来的残片（可能含半截回答或 CLI 的
    # "API Error…" 文本），让续跑后的卡片只显示恢复出来的完整回复。
    run.shown.accumulated = ""
    await card.notice(f"🔄 上游响应中断，{cooldown}s 后自动续跑 {nth}...")
    await asyncio.sleep(cooldown)
    return _go_again(card)


async def _restart_after_hang(card: live_card.LiveCard, fail: _Failure) -> Next | None:
    """客户端卡死：清掉会话重来一次。"""
    run, tries = card.run, card.run.tries
    if not fail.hung or tries.retries >= AUTO_RETRY_MAX or fail.write_op:
        return None
    tries.retries += 1
    nth = f"({tries.retries}/{AUTO_RETRY_MAX})"
    run.log("claude", "warn", f"hung 检测，{_COOLDOWN_SECONDS}s 后自动重试 {nth}")
    # 死循环防御：旧 session_id 在 Claude 服务端大概率已经 dirty
    # （上轮 hung 时 API request 发到一半卡死），同一个 id 再 resume
    # 必然撞同一个坑。强制清掉，下一轮 run_claude 走 fresh session。
    # claude_pty 内部也有同样的 fresh-fallback 兜底，这里是双保险。
    if run.session.session_id:
        run.log("claude", "warn", f"清掉 hung session={run.session.session_id[:8]}，下一轮 fresh")
        run.session.session_id = None
    await card.notice(f"🔄 检测到 client hung，{_COOLDOWN_SECONDS}s 冷却后自动重试 {nth}...")
    await asyncio.sleep(_COOLDOWN_SECONDS)
    # _go_again 会重置心跳计时（否则下一轮一启动就报"无输出 N min"）
    return _go_again(card)


def _log_giving_up(run: run_state.Run, fail: _Failure) -> None:
    tries = run.tries
    if fail.hung and fail.write_op and tries.retries == 0:
        run.log("claude", "warn", "hung 但本轮涉及写操作 skill，跳过 auto-retry")
    if fail.stalled and tries.stalls >= tries.stall_max:
        run.log("claude", "warn", f"上游中断已自动续跑 {tries.stalls} 次仍失败，交回用户")
    elif fail.stalled and fail.write_op and not fail.resumable:
        run.log("claude", "warn", "上游中断但无可 resume 的 session 且涉及写操作，跳过自动续跑")
    run.log("claude", "error", f"运行失败: {type(fail.err).__name__}: {fail.err}")
    traceback.print_exception(fail.err)
