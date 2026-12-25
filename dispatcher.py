"""消息分发 + 业务核心。

从 WS 收到一条 Lark 消息，到向 Claude 发请求、把流式输出推回飞书，
全部逻辑都在这里。也包括卡片按钮回调、/spawn、/handover、菜单命令等业务路径。

不直接持有 bot_loop / bots 的全局；通过 configure() 注入，避免与 main.py
循环依赖。
"""

from __future__ import annotations

import asyncio
import contextvars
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
import card_ui
import handover_store
import inbox_watcher
import pending_start
import resume_store
import session_branch
import task_routes
import user_acl
from agent_runner import run_agent
from auto_continue import IncompleteTaskError
from bot_config import (
    Profile,
    is_model_compatible_with_runner,
    normalize_effort,
    normalize_model,
    normalize_model_for_runner,
)
from bot_instance import BotInstance
from card_security import card_action_allowed, card_context_matches, claim_event, verify_action_value
from claude_runner import ClaudeConfigError, is_safeguards_error_text
from commands import (
    EFFORT_SHORTCUTS,
    MODEL_SHORTCUTS,
    EffortShortcutUnavailable,
    ModelShortcutUnavailable,
    apply_effort_shortcut,
    apply_model_effort,
    apply_model_shortcut,
    handle_command,
    is_lock_free_command,
    parse_command,
)
from display_pages import publish_full_display
from feishu_client import _err_desc, defuse_at_text, is_message_gone, literal_at_text
from feishu_post import extract_post_image_keys, parse_post_content, strip_lark_mentions
from lark_prompts import render_lark_prompt
from log_util import log
from passthrough import is_builtin_passthrough
from run_control import RUN_GATE, ActiveRun, stop_run
from session_store import _find_session_file
from thread_context import build_chat_context, build_quoted_context, build_thread_context
from trinity_dispatch import TrinityContext, maybe_handle_trinity

# ── 注入点 ────────────────────────────────────────────────────

_bot_loop: asyncio.AbstractEventLoop | None = None
_bots: dict[str, BotInstance] = {}


def configure(*, bot_loop: asyncio.AbstractEventLoop, bots: dict[str, BotInstance]) -> None:
    """main.py 启动时调一次。注入跨 profile 共享的 loop 和 bot 注册表。"""
    global _bot_loop, _bots
    _bot_loop = bot_loop
    _bots = bots


# ── 事件去重 ─────────────────────────────────────────────────
# Lark WS 是 at-least-once：keepalive ping timeout / connection reset 后重连
# 服务端会把未 ack 的 receive_v1 再投一次。同一条 om_ 不能跑两遍 claude，
# 否则用户看到的就是"一条消息收到两次回复"（实际案例：2026-05-22 16:43，
# 16:43:52 WS 断开 → 16:43:59 同事件复推 → 两次完整翻译 + 一次"排队中"）。
#
# 实现：module-level dict (dedupe_key -> first_seen_ts)。所有 handler 都跑在
# 同一个 bot_loop 上（runtime.py:_on_message 用 run_coroutine_threadsafe 投递），
# 单线程访问，不需要锁。TTL 120s 足够覆盖 Lark 重连窗口，又不会无界增长。
_SEEN_MSG_TTL_SEC = 120
_seen_messages: dict[str, float] = {}


def _is_duplicate_event(message_id: str, profile_name: str = "") -> bool:
    """同一 profile 的同一 message_id 在 TTL 内重复送达返回 True。"""
    if not message_id:
        return False
    dedupe_key = f"{profile_name}:{message_id}" if profile_name else message_id
    now = time.time()
    if _seen_messages:
        expired = [k for k, t in _seen_messages.items() if now - t > _SEEN_MSG_TTL_SEC]
        for k in expired:
            _seen_messages.pop(k, None)
    if dedupe_key in _seen_messages:
        return True
    _seen_messages[dedupe_key] = now
    return False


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


# ── /stop 命令处理 ───────────────────────────────────────────


async def _acquire_card_lock(active_run: ActiveRun, timeout: float) -> bool:
    """限时抢卡片锁。抢不到返回 False，让调用方自己决定跳过还是硬写。

    /stop 和 /restart 是"救火通道"，绝不能被一次卡住的卡片请求反锁死——那会让
    整个重启流程停在「中断任务」阶段永远出不来。
    """
    try:
        await asyncio.wait_for(active_run.card_update_lock.acquire(), timeout=timeout)
        return True
    except TimeoutError:
        return False


async def _announce_stopped_run(bot: BotInstance, active_run: ActiveRun):
    # 保留停止前流式渲染出的进度（工具轨迹 + 部分回答），仅在末尾追加「已停止」
    # 标记，而不是整卡覆盖成一句"已停止"。与错误路径的"保留旧内容 + 追加"一致。
    body = (getattr(active_run, "last_body", "") or "").strip()
    if body and body != "⏳ 思考中...":
        content = f"{body}\n\n---\n\n⏹ **任务已被停止**（以上为停止前的进度）"
        card = card_ui.card(
            [card_ui.text_panel("🔍 停止前的进度（点开看）", body)] + card_ui.md("⏹ **任务已被停止**"),
            head=card_ui.header("stopped"),
            summary="⏹ 已停止",
        )
    else:
        content = "⏹ 已停止当前任务（尚无输出）"
        card = card_ui.card(card_ui.md(content), head=card_ui.header("stopped"), summary="⏹ 已停止")
    # 抢不到锁也照写：此时 stop_requested 已置位，push() 会自己 return，不存在
    # 被流式帧覆盖的竞态；持锁的那位多半是一次永远回不来的请求。
    locked = await _acquire_card_lock(active_run, _PUSH_TIMEOUT)
    if not locked:
        log(bot.profile.name, "stop", "warn", "卡片锁被占住，改为无锁写停止卡")
    try:
        try:
            await bot.feishu.update_card(active_run.card_msg_id, content, card=card)
        except Exception as exc:
            log(bot.profile.name, "stop", "warn", f"update stopped card failed: {exc}")
        try:
            await bot.feishu.finalize_streaming_card(active_run.card_msg_id)
        except Exception as exc:
            log(bot.profile.name, "stop", "warn", f"finalize stopped card failed: {exc}")
    finally:
        if locked:
            active_run.card_update_lock.release()


async def _handle_stop_command(bot: BotInstance, sender_open_id: str, chat_id: str) -> str:
    active_run = bot.active_runs.get_run(sender_open_id, chat_id)
    if active_run is None:
        return "当前没有正在运行的任务"
    if active_run.stop_requested:
        return "正在停止当前任务，请稍候"
    stopped = await stop_run(
        bot.active_runs, sender_open_id, chat_id, on_stopped=lambda run: _announce_stopped_run(bot, run)
    )
    if not stopped:
        return "当前没有正在运行的任务"
    return "已发送停止请求"


_RESTART_MSG = "♻️ cc-lark 服务正在重启 — 本次任务被中断，~5s 后再发一遍。"
_RESTART_RESUME_MSG = "♻️ cc-lark 服务正在重启 — 本次任务被中断，服务起来后我会自动接着跑，不用再发一遍。"


def _restart_tail(run) -> str:
    """重启中断卡末尾那句话：开了自动续跑就别再叫用户手动重发。"""
    if resume_store.enabled() and getattr(run, "resume_key", ""):
        return "♻️ 服务起来后我会自动接着跑（约 20-30s），不用再发一遍。"
    return "~5s 后再发一遍。"


def _restart_card_content(run) -> str:
    """重启中断卡：保留中断前流式渲染出的进度，只在末尾追加重启说明。

    与 /stop（_announce_stopped_run）和报错路径的"保留旧内容 + 追加"一致——
    整卡覆盖成一句"正在重启"会把用户已经看到的工具轨迹和半截回答全部抹掉。
    """
    body = (getattr(run, "last_body", "") or "").strip()
    if body and body != "⏳ 思考中...":
        return (
            f"{body}\n\n---\n\n♻️ **cc-lark 服务正在重启，本次任务被中断**（以上为中断前的进度）\n\n{_restart_tail(run)}"
        )
    return _RESTART_RESUME_MSG if resume_store.enabled() and getattr(run, "resume_key", "") else _RESTART_MSG


async def _handle_restart_command(originating_bot: BotInstance, runs: list | None = None) -> int:
    """
    /restart：跨所有 bot 对每个 active run 调 stop_run（terminate PTY → 等子
    进程退出 → on_stopped 改卡片），保证我们的"♻️ 重启"中断消息不被并发的
    push() 流回覆盖。返回受影响数量。调用方负责回 ack + 触发 detach。

    runs：只中断这些 (bot, run)（热重启时接不了的那部分）；None = 全部。
    """

    async def _stop_one(b: BotInstance, prof_name: str, run):
        # 必须在 stop_run 之前打标：stop_run 会杀掉 runner，run 的 finally 随即
        # 跑到 _drop_resume——keep_resume 晚一步置位，记录就已经被删了。
        # 还没进 _execute_run（= 没有 resume_key）的是排队中被掐掉的，一行都没跑过，
        # 续跑时该"从头执行"而不是"接着上一步"。
        _record_resume(b, run, reason="restart" if getattr(run, "resume_key", "") else "queued", interrupted=True)

        async def _announce(r):
            if not r.card_msg_id:
                return
            # 锁被一次挂死的卡片请求占着也要能重启：限时抢，抢不到就无锁写。
            locked = await _acquire_card_lock(r, _RESTART_CARD_LOCK_TIMEOUT)
            if not locked:
                log(prof_name, "restart", "warn", f"卡片锁被占住，改为无锁写中断卡 chat={r.chat_id[:12]}")
            try:
                try:
                    await asyncio.wait_for(b.feishu.update_card(r.card_msg_id, _restart_card_content(r)), timeout=1.5)
                except Exception as e:
                    log(prof_name, "restart", "warn", f"update_card 失败 chat={r.chat_id[:12]}: {e}")
                finally:
                    try:
                        # CardKit 注册表会随进程重启丢失；必须在旧进程里关掉
                        # streaming，否则中断卡可能永久停在流式状态。
                        await asyncio.wait_for(b.feishu.finalize_streaming_card(r.card_msg_id), timeout=1.0)
                    except Exception as e:
                        log(prof_name, "restart", "warn", f"finalize streaming card 失败 chat={r.chat_id[:12]}: {e}")
            finally:
                if locked:
                    r.card_update_lock.release()

        try:
            await stop_run(b.active_runs, run.user_id, run.chat_id, on_stopped=_announce, grace_seconds=1.5)
        except Exception as e:
            log(prof_name, "restart", "warn", f"stop_run 失败 chat={run.chat_id[:12]}: {e}")

    tasks = []
    affected = 0
    if runs is None:
        targets = [(b, run) for b in list(_bots.values()) for run in list(b.active_runs._runs.values())]
    else:
        targets = list(runs)
    for b, run in targets:
        affected += 1
        tasks.append(_stop_one(b, b.profile.name, run))

    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

    log(originating_bot.profile.name, "restart", "info", f"广播完毕（{affected} 个 active run），触发 detach + exit")
    return affected


_RESTART_NOTICE_TIMEOUT_SECONDS = 3.0
_RESTART_DRAIN_TIMEOUT_SECONDS = 4.0
_restart_in_progress = False
_restart_committed = False


def _active_run_count() -> int:
    """返回所有 profile 当前 active run 数量，供重启前即时回执使用。"""
    total = 0
    for b in list(_bots.values()):
        runs = getattr(getattr(b, "active_runs", None), "_runs", None)
        if runs is not None:
            try:
                total += len(runs)
            except TypeError:
                pass
    return total


async def _send_restart_notice(
    bot: BotInstance, user_id: str, is_group: bool, message_id: str, content: str, *, card_msg_id: str = ""
) -> bool:
    """在动任何 runner 之前发送重启提醒；失败可观测，但不阻断用户的重启意图。"""

    async def _send():
        if card_msg_id:
            await bot.feishu.update_card(card_msg_id, content)
        elif is_group and message_id:
            await bot.feishu.reply_text(message_id, content)
        elif user_id:
            await bot.feishu.send_text_to_user(user_id, content)
        else:
            raise RuntimeError("restart notice 缺少 message_id/user_id")

    try:
        await asyncio.wait_for(_send(), timeout=_RESTART_NOTICE_TIMEOUT_SECONDS)
        log(bot.profile.name, "restart", "info", "重启提醒已发送")
        return True
    except Exception as exc:
        anchor = message_id or card_msg_id or "-"
        log(bot.profile.name, "restart", "warn", f"重启提醒发送失败 anchor={anchor[:14]}，仍继续重启: {exc}")
        return False


# ── 热重启（hot_restart.py / run_host.py）────────────────────────────────

# 等「暂时接不了」的任务（刚跑完在收尾 / 正在起进程 / codex 两个 turn 之间）最多多久
_HOT_SETTLE_SECONDS = 20.0


def _hot_classify(b: BotInstance, run) -> str:
    """一个 active run 现在能不能被热重启接管：hot / wait / cold。"""
    import run_host

    if run.stop_requested or not run.card_msg_id:
        return "cold"
    proc = run.proc
    if proc is None:
        # 已经进了 _execute_run（有续跑记录）、马上就要起进程：等一下；还在排队的：中断
        return "wait" if getattr(run, "resume_key", "") else "cold"
    if (
        isinstance(proc, run_host.HostedProcess)
        and callable(proc.hot_snapshot)
        and callable(getattr(run, "hot_display", None))
    ):
        try:
            return "hot" if proc.hot_snapshot() else "wait"
        except Exception:
            return "cold"
    if getattr(proc, "returncode", None) is not None:
        return "wait"  # runner 已结束：在发结果 / 等重试，等它收尾或起下一个进程
    return "cold"  # 没托管的后端（grok 等）


def _hot_record(b: BotInstance, run) -> dict | None:
    """同步打交接包（调完马上 execve，不能 await）。拿不到返回 None。"""
    if b.active_runs.get_run(run.user_id, run.chat_id) is not run:
        return None
    snap_fn = getattr(run.proc, "hot_snapshot", None)
    if not callable(snap_fn) or not callable(getattr(run, "hot_display", None)):
        return None
    runner = snap_fn()
    if not runner:
        return None
    streaming = None
    st = (getattr(b.feishu, "_streaming_cards", None) or {}).get(run.card_msg_id)
    if st:
        streaming = dict(st)
    return {
        "profile": b.profile.name,
        "user_id": run.user_id,
        "chat_id": run.chat_id,
        "is_group": bool(run.is_group),
        "thread_id": run.thread_id,
        "anchor": run.anchor_msg_id,
        "card_msg_id": run.card_msg_id,
        "prompt": run.prompt,
        "resume_key": run.resume_key,
        "runner": runner,
        "display": run.hot_display(),
        "streaming": streaming,
    }


# 建话题 / 发占位卡片这类短动作，重启最多等它们多久
_START_SETTLE_SECONDS = 5.0
# 重启期间到的任务在闸门前最多等多久（正常几秒；重启卡死了也别永远不给回音）
_RESTART_HOLD_SECONDS = 120.0


async def _wait_starts_settled() -> None:
    """等正在建话题 / 发占位卡片的收个尾：断在中间就不知道卡片发没发出去，重启后没法接。"""
    deadline = time.monotonic() + _START_SETTLE_SECONDS
    while pending_start.is_busy() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)


def _save_pending_starts() -> list[str]:
    """重启提交前的最后一步（同步，后面不能再 await）：收到了但还没开跑的任务写进续跑记录。
    返回写进去的 key，重启没做成时用 _forget_pending_starts 撤掉（任务还在本进程里等着跑）。"""
    recs = []
    for rec in pending_start.snapshot():
        out = {k: rec[k] for k in pending_start.FIELDS if rec.get(k)}
        out["profile"] = rec["bot"].profile.name
        cards = getattr(rec["bot"].feishu, "_streaming_cards", None)
        st = cards.get(rec.get("card_msg_id")) if isinstance(cards, dict) else None
        if st:
            out["streaming"] = dict(st)
        recs.append(out)
    keys = resume_store.record_pending(recs)
    if recs:
        log("global", "restart", "info", f"还没开跑的 {len(recs)} 个任务已落盘，起来后接着跑")
    return keys


def _forget_pending_starts(keys: list[str]) -> None:
    for key in keys:
        resume_store.drop(key)


async def replay_pending_start(bot: BotInstance, rec: dict) -> None:
    """重启后把一条「收到了但没来得及开跑」的任务接着跑，用它原来那张占位卡片。"""
    user_id, chat_id = str(rec.get("user_id") or ""), str(rec.get("chat_id") or "")
    is_group, thread_id = bool(rec.get("is_group")), str(rec.get("thread_id") or "")
    fields = {k: rec.get(k) for k in pending_start.FIELDS if k != "chat_id"}
    with pending_start.track(bot, chat_id=chat_id, replay=True, **fields):
        # 登记接手了，磁盘那条就可以销了：又赶上重启的话会重新落一条
        resume_store.drop(rec.get("key") or "")
        cards = getattr(bot.feishu, "_streaming_cards", None)
        st, card = rec.get("streaming"), rec.get("card_msg_id")
        if st and card and isinstance(cards, dict):
            cards[card] = {**st, "seq": int(st.get("seq") or 0) + 20}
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


async def _open_run_card(send: Callable) -> str:
    """发占位卡片。重启后接着跑的任务沿用原来那张，不再多发一张。"""
    rec = pending_start.current()
    if rec is not None and rec.get("replay") and rec.get("card_msg_id"):
        return rec["card_msg_id"]
    with pending_start.busy():
        card_msg_id = await send()
    pending_start.update(card_msg_id=card_msg_id)
    return card_msg_id


def _hot_runs() -> list:
    return [(b, run) for b in list(_bots.values()) for run in list(b.active_runs._runs.values())]


async def _try_hot_restart(bot: BotInstance, user_id: str, is_group: bool, message_id: str, card_msg_id: str) -> bool:
    """热重启。返回 False = 这次做不了热重启，调用方走冷重启；True = 已处理（只有出错
    才会返回：成功时 execve 不返回）。闸门（_restart_in_progress）由调用方管。"""
    global _restart_in_progress, _restart_committed
    import hot_restart

    tag = bot.profile.name
    # 1) 等能接的都到可交接的位置
    deadline = time.monotonic() + _HOT_SETTLE_SECONDS
    while True:
        groups: dict[str, list] = {"hot": [], "wait": [], "cold": []}
        for b, run in _hot_runs():
            groups[_hot_classify(b, run)].append((b, run))
        if not groups["wait"] or time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.5)
    hot, cold = groups["hot"], groups["cold"] + groups["wait"]

    parts = []
    if hot:
        parts.append(f"{len(hot)} 个任务不中断（卡片停几秒再接着刷）")
    if cold:
        parts.append(f"{len(cold)} 个任务照旧中断" + ("，起来后自动接着跑" if resume_store.enabled() else ""))
    if not parts:
        parts.append("当前没有未完成任务")
    await _send_restart_notice(
        bot,
        user_id,
        is_group,
        message_id,
        f"♻️ 收到，正在热重启：{'；'.join(parts)}；约 5-10 秒恢复。",
        card_msg_id=card_msg_id,
    )

    # 2) 接不了的照旧中断（落续跑记录）
    if cold:
        try:
            await asyncio.wait_for(_handle_restart_command(bot, runs=cold), timeout=_RESTART_DRAIN_TIMEOUT_SECONDS)
        except Exception as exc:
            log(tag, "restart", "warn", f"中断接不了的任务时出错，继续: {exc}")

    # 3) 打包 + execve。打包必须是同步的一段：中间一 await，任务状态就又往前走了。
    def _snap(cands):
        recs, retry = [], []
        for b, run in cands:
            if b.active_runs.get_run(run.user_id, run.chat_id) is not run:
                continue  # 刚好跑完了
            rec = _hot_record(b, run)
            if rec:
                recs.append(rec)
            else:
                retry.append((b, run))
        return recs, retry

    await _wait_starts_settled()
    records, retry = _snap(hot)
    for _ in range(5):
        if not retry:
            break
        await asyncio.sleep(0.5)
        records, retry = _snap(hot)
    while retry:
        # 一直到不了可交接的位置（比如 codex 一直在两个 turn 之间）：这几个照旧中断
        hot = [x for x in hot if x not in retry]
        try:
            await asyncio.wait_for(_handle_restart_command(bot, runs=retry), timeout=_RESTART_DRAIN_TIMEOUT_SECONDS)
        except Exception as exc:
            log(tag, "restart", "warn", f"中断接不了的任务时出错，继续: {exc}")
        records, retry = _snap(hot)
    path = hot_restart.write_handoff(records)
    pending_keys = _save_pending_starts()
    _restart_committed = True
    log(
        tag,
        "restart",
        "info",
        f"热重启：交接 {len(records)} 个任务 → execve（{', '.join(r['runner'].get('kind', '?') for r in records) or '无'}）",
    )
    try:
        hot_restart.exec_self(path)
    except Exception as exc:
        _restart_committed = False
        _forget_pending_starts(pending_keys)
        log(tag, "restart", "error", f"execve 失败: {exc}")
        try:
            os.unlink(path)
        except OSError:
            pass
        await _send_restart_notice(
            bot,
            user_id,
            is_group,
            message_id,
            f"❌ 热重启失败（{exc}），服务没换代码，任务照常在跑。可以发 `/restart cold` 冷重启。",
            card_msg_id=card_msg_id,
        )
        return True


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
            b = _bots.get(prof)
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
                st = rec.get("streaming")
                cards = getattr(b.feishu, "_streaming_cards", None)
                if st and isinstance(cards, dict) and rec.get("card_msg_id"):
                    # 流式卡的 sequence 要接着涨；交接瞬间可能还有在途的更新，多跳一段
                    cards[rec["card_msg_id"]] = {**st, "seq": int(st.get("seq") or 0) + 20}
                is_group = bool(rec.get("is_group"))
                raw_chat_id, _, thread_id = chat_id.partition(":")
                try:
                    lark_sys = build_lark_system_prompt(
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
                    await _run_and_display(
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


def _restart_mode_arg(args) -> str:
    """/restart 后面的参数：只认 cold / force，其它（如 "now"）当没写，照默认热重启。"""
    words = str(args or "").strip().lower().split()
    for mode in ("force", "cold"):
        if mode in words:
            return mode
    return ""


async def _handle_restart_request(
    bot: BotInstance, user_id: str, is_group: bool, message_id: str, *, card_msg_id: str = "", mode: str = ""
) -> bool:
    """统一编排 /restart：先通知，再立即中断任务，最后触发 supervisor 重拉。

    mode：缺省先试热重启（任务不停，见 _try_hot_restart），做不了再冷重启；
    "cold" 直接冷重启；"force" 冷重启且跳过新代码预检。
    """
    global _restart_in_progress, _restart_committed
    from commands import _trigger_restart, restart_strategy

    if not user_acl.is_admin(bot.profile, user_id):
        log(bot.profile.name, "restart", "info", f"拒绝非管理员重启 user={user_id[:12]}")
        await _send_restart_notice(
            bot, user_id, is_group, message_id, "⛔ 只有管理员能重启服务。", card_msg_id=card_msg_id
        )
        return True

    # 同一 event loop 内无 await 地 check-and-set，避免两个 /restart 重复 kickstart；
    # 同时阻止“active run 快照之后、进程真正退出之前”再启动新 runner。
    if _restart_in_progress:
        await _send_restart_notice(
            bot, user_id, is_group, message_id, "♻️ 重启请求已经在处理中，请稍候。", card_msg_id=card_msg_id
        )
        return True
    _restart_in_progress = True

    async def _restart_step(awaitable):
        """Reset the restart gate if the orchestration task is cancelled."""
        global _restart_in_progress, _restart_committed
        try:
            return await awaitable
        except asyncio.CancelledError:
            _restart_in_progress = False
            _restart_committed = False
            log(bot.profile.name, "restart", "warn", "重启编排被取消，已重置全局闸门")
            raise

    mode = (mode or "").strip().lower()
    import hot_restart

    if mode != "force":
        # 新代码起不来就不重启（不管冷热）：否则 systemd 会每 5 秒拉一次、一直起不来
        ok, err = await _restart_step(asyncio.to_thread(hot_restart.preflight))
        if not ok:
            _restart_in_progress = False
            _restart_committed = False
            log(bot.profile.name, "restart", "error", f"新代码预检没过，取消重启: {err[:300]}")
            await _restart_step(
                _send_restart_notice(
                    bot,
                    user_id,
                    is_group,
                    message_id,
                    "❌ 新代码起不来，这次没有重启（正在跑的任务都没动）：\n"
                    f"```\n{err}\n```\n修好再发 /restart；确定要硬重启发 `/restart force`。",
                    card_msg_id=card_msg_id,
                )
            )
            return False
    if mode not in ("cold", "force") and hot_restart.enabled():
        if await _restart_step(_try_hot_restart(bot, user_id, is_group, message_id, card_msg_id)):
            _restart_in_progress = False
            _restart_committed = False
            return False
        log(bot.profile.name, "restart", "warn", "热重启没做成，改走冷重启")

    affected = _active_run_count()
    if affected:
        task_note = f"正在中断 {affected} 个未完成任务"
        if resume_store.enabled():
            # 用户最烦的就是重启完还得回来把指令再发一遍 —— 明确告诉他不用。
            task_note += "（服务起来后会自动接着跑，不用重发）"
    else:
        task_note = "当前没有未完成任务"
    await _restart_step(
        _send_restart_notice(
            bot,
            user_id,
            is_group,
            message_id,
            f"♻️ 收到，正在立即重启：{task_note}；约 3-10 秒恢复。",
            card_msg_id=card_msg_id,
        )
    )

    # supervisor 探测含同步 launchctl；放到线程里，至少不阻塞其它 profile 的
    # event loop。提醒已先发出，因此异常慢探测也不会再表现成“完全没回复”。
    try:
        strat = await _restart_step(asyncio.to_thread(restart_strategy))
    except Exception as exc:
        _restart_in_progress = False
        _restart_committed = False
        log(bot.profile.name, "restart", "error", f"探测 supervisor 失败: {exc}")
        await _restart_step(
            _send_restart_notice(
                bot, user_id, is_group, message_id, f"❌ 无法确认重启方式，已取消：{exc}", card_msg_id=card_msg_id
            )
        )
        return False

    if strat == "bare":
        _restart_in_progress = False
        _restart_committed = False
        await _restart_step(
            _send_restart_notice(
                bot,
                user_id,
                is_group,
                message_id,
                "❌ 没找到 supervisor（非 launchd/systemd 任务、无 .app），直接退出会停服，已取消重启。",
                card_msg_id=card_msg_id,
            )
        )
        return False

    # 只有确认 supervisor 能重拉后才把请求升级为“已提交重启”。
    # 探测失败/bare 期间恰好完成的正常任务仍应该能够落卡并发送
    # 结果；否则重启最终取消了，用户的结果却已经被吞掉。
    _restart_committed = True

    try:
        await _restart_step(asyncio.wait_for(_handle_restart_command(bot), timeout=_RESTART_DRAIN_TIMEOUT_SECONDS))
    except TimeoutError:
        log(
            bot.profile.name,
            "restart",
            "warn",
            f"中断 active runs 超过 {_RESTART_DRAIN_TIMEOUT_SECONDS:.0f}s，继续重启",
        )
    except Exception as exc:
        log(bot.profile.name, "restart", "warn", f"中断 active runs 异常，继续重启: {exc}")

    await _restart_step(_wait_starts_settled())
    pending_keys = _save_pending_starts()
    try:
        _trigger_restart()
        return True
    except Exception as exc:
        _forget_pending_starts(pending_keys)
        _restart_in_progress = False
        _restart_committed = False
        log(bot.profile.name, "restart", "error", f"触发 supervisor 重启失败: {exc}")
        await _restart_step(
            _send_restart_notice(bot, user_id, is_group, message_id, f"❌ 触发重启失败：{exc}", card_msg_id=card_msg_id)
        )
        return False


# ── /verify：审计当前 thread ─────────────────────────────────

_VERIFY_TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts", "verify.md")
_verify_template_cache: str | None = None


def _load_verify_template() -> str:
    """读 prompts/verify.md，简单内存缓存（模板基本不会改）"""
    global _verify_template_cache
    if _verify_template_cache is None:
        with open(_VERIFY_TEMPLATE_PATH, encoding="utf-8") as f:
            _verify_template_cache = f.read()
    return _verify_template_cache


def _thread_ctx_error_hint(err: str) -> str:
    """话题历史拉取失败时给用户的兜底提示。

    识别权限类错误（230027 / 缺 scope）给出可操作建议，否则原样带上原因。
    目的：避免新 bot 因读不到历史而"看起来很蠢"——明确告诉用户是读不到，
    不是没内容。
    """
    e = (err or "").lower()
    if "230027" in e or "scope" in e or "permission" in e:
        return (
            "⚠️ 我读不到这个话题的历史消息——本应用缺少群消息读取权限 "
            "`im:message.group_msg`。请到 Lark 开发者后台给本应用加上该权限并发布新版本。\n"
            "在那之前，请把要我做的事**直接贴在消息里**，我就能处理。"
        )
    return f"⚠️ 我读不到这个话题的历史消息（拉取失败：{err}）。请把要我做的事直接贴在消息里。"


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
        context_block, ctx_paths, ctx_err = await build_thread_context(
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
        log(tag, "verify", "error", f"拉 thread 历史失败（缺权限？）: {ctx_err}")
        try:
            await bot.feishu.reply_card(msg.message_id, content=_thread_ctx_error_hint(ctx_err), loading=False)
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
    lark_sys = build_lark_system_prompt(
        bot.profile, raw_chat_id, thread_id, msg.message_id, is_group=True, asker_open_id=user_id, runner=session.runner
    )

    await _run_and_display(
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


# ── Hung 自动重试黑名单 ────────────────────────────────────
# 命中即跳过 auto-retry：这些是写操作（开卡 / 开户 / 扣费类），上一轮可能已经
# commit 了一半，重试会 double-write。user text + tool_history 任一命中即黑名单。
# 部署相关的 skill / endpoint 标记放 env CC_LARK_WRITE_OP_MARKERS（逗号分隔），
# 不进代码库；未设置则为空（通用框架默认无写操作黑名单）。
def _write_op_markers() -> tuple[str, ...]:
    raw = os.environ.get("CC_LARK_WRITE_OP_MARKERS", "")
    return tuple(m.strip() for m in raw.split(",") if m.strip())


def _is_write_op_context(user_text: str, tool_history: list[str]) -> bool:
    blob = (user_text or "") + "\n" + "\n".join(tool_history or [])
    return any(m in blob for m in _write_op_markers())


def _env_int(name: str, default: int) -> int:
    """读 env 里的非负整数，脏值 / 空值一律回落 default（别让配置笔误炸掉一轮对话）。"""
    try:
        return max(0, int(str(os.environ.get(name, "")).strip()))
    except (TypeError, ValueError):
        return default


# ── 上游中断自动续跑预算 ───────────────────────────────────
# 上游中断（流被掐断 / 5xx / 连接关闭 / CLI 进程炸）比 hung 安全得多——崩溃前的
# session 干净，resume 同一会话就能接着跑，所以给独立且更宽的预算，冷却递增避免
# 上游正在抖动时连撞。次数可用 CC_LARK_STALL_RETRY_MAX 调（0 = 关掉自动续跑）。
_STALL_RETRY_MAX_DEFAULT = 3
_STALL_COOLDOWNS = (10, 30, 60)

# ── 不流式的后端 ───────────────────────────────────────────
# maka run 把整轮事件写进自己的 Runtime Event Log，只在收尾时一次性 print
# finalOutput——正常干活期间 stdout 就是空的。对这些后端「无输出 N 分钟」是常态，
# 显示成 ⚠️ 会让每个超过 30s 的正常任务看起来像卡死。
_NON_STREAMING_RUNNERS = {"maka", "dots"}
# 卡片 footer 上给这些后端的说明（dots：Dot 的回复是整条到的，一轮里可能隔几分钟才来下一条）
_NON_STREAMING_LABELS = {"maka": "🌀 无流式输出，整轮跑完才出正文", "dots": "🫧 等豆包回复（整条到达，不逐字）"}

# ── 卡片推送的看门狗 ───────────────────────────────────────
# 单帧（含 SDK 内部重试）的硬上限；超时就放弃这一帧并把锁还回去。必须大于
# 一次 SDK 请求的 timeout，否则正常网络下的慢请求会被误判。
_PUSH_TIMEOUT = 20.0
# 连续失败到这个数就静音一段时间，而不是永久关掉本 run 的卡片刷新。
_PUSH_FAILURE_LIMIT = 3
_PUSH_MUTE_SECONDS = 30.0
# /restart 抢卡片锁的上限：重启要快，抢不到就无锁写，别让一个 run 拖住全局。
_RESTART_CARD_LOCK_TIMEOUT = 1.5

# 上游中断后 resume 续跑用的提示：既补全被截断的回复，又明令别重复已做的副作用。
_STALL_RESUME_NUDGE = (
    "继续。上一轮回复在流式返回时被上游中断（API Error：连接中断 / 响应截断），"
    "请基于已经完成的工作补全最终回复；"
    "不要重复执行上一轮已经做过的写操作 / 命令 / 文件改动。"
)
# 写操作场景（开户 / 发卡 / 部署这类有外部副作用的）不能盲目续跑，但也不该直接
# 断在半路——改成「先核实再继续」，把幂等判断交给带完整上下文的同一个会话。
_STALL_RESUME_NUDGE_WRITE = (
    "继续。上一轮回复在流式返回时被上游中断（API Error：连接中断 / 响应截断）。"
    "本轮涉及写操作 / 外部接口调用：请先核实上一轮最后一步是否已经生效"
    "（查库 / 查接口返回 / 看已有记录），已经生效的绝对不要重复执行，"
    "只补做剩下的步骤，然后给出最终回复。"
)


# ── 模型 safeguards 拦截自动降级 ──────────────────────────────
# Fable 5 的 safeguards 拦截（"...safeguards flagged this message... Try
# rephrasing the request in a new session or change your model."）对同一模型
# 重试 / 续跑必然复现，重试无益。命中时不走 stall 重试，直接把本对话模型切到
# 降级模型（默认 opus[1m]，env CC_LARK_SAFEGUARDS_FALLBACK_MODEL 可改），
# resume 同一 session 接着跑，并显式通知用户「因为这个错误已切换模型」。
_SAFEGUARDS_FALLBACK_MODEL_DEFAULT = "opus[1m]"


def _safeguards_fallback_model() -> str:
    raw = os.environ.get("CC_LARK_SAFEGUARDS_FALLBACK_MODEL", "").strip()
    # 支持 /model 同款别名（opus / sonnet / …）
    return normalize_model(raw) or _SAFEGUARDS_FALLBACK_MODEL_DEFAULT


_SAFEGUARDS_RESUME_NUDGE = (
    "继续。上一轮消息被模型 safeguards 误拦截，已自动切换模型接管本会话；"
    "请基于已经完成的工作继续任务并给出最终回复，"
    "不要重复执行上一轮已经做过的写操作 / 命令 / 文件改动。"
)
_SAFEGUARDS_RESUME_NUDGE_WRITE = (
    "继续。上一轮消息被模型 safeguards 误拦截，已自动切换模型接管本会话。"
    "本轮涉及写操作 / 外部接口调用：请先核实上一轮最后一步是否已经生效"
    "（查库 / 查接口返回 / 看已有记录），已经生效的绝对不要重复执行，"
    "只补做剩下的步骤，然后给出最终回复。"
)


# ── 上游内容安全拦截（Codex / OpenAI）─────────────────────────
# "This content was flagged for possible cybersecurity risk. If this seems wrong, try
# rephrasing your request…"：被拦的内容留在会话里，接着同一个会话问别的照样被拦，所以
# 不能照常提示「发『继续』即可」。线上依据（套利群 larkgpt）：12-20 21:27 被拦的会话，
# 23:04 用户在同一话题问了句别的，resume 这个会话 70 秒后又被拦；12-21 01:17 被拦后
# 用户发 /new，新会话在同一话题连跑 4 轮都正常。
# （Claude 的 safeguards 拦截是另一条路：自动换模型续跑，见上。）
_UPSTREAM_CONTENT_FLAG_MARKERS = ("content was flagged", "flagged for possible")
_UPSTREAM_CONTENT_FLAG_HINT = (
    "🚧 这是上游模型的内容安全拦截，不是 bot 故障。被拦的内容还留在这个会话里，"
    "直接发『继续』或接着问多半还会被拦：发 `/new` 开新会话再问，或换个说法，"
    "或交给别的 bot 接手。"
)

# Claude 自己的 safeguards（内容安全）拦截，而且已经自动换过一次模型（降级 fallback）
# 仍被拦：和上游内容拦截同理，被拦的消息还在会话里，发『继续』会用同一会话 + 同一模型
# 重发、几乎必然再次被拦。所以失败卡绝不能给「发继续即可接着跑」的误导提示（线上实例：
# 12-24 套利/sigma 漏洞分析那条，fable→opus 两个模型都拦，卡片却提示发『继续』）。
_SAFEGUARDS_FINAL_HINT = (
    "🛡 这是模型 safeguards（内容安全）拦截，不是 bot 故障：已自动换过一次模型，仍被拦。"
    "发『继续』会在同一会话里重发、多半再次被拦——换个说法重新提问、发 `/new` 开新会话，"
    "或把这件事交给非 Claude 的 bot 接手。"
)


def _is_upstream_content_flag(exc: BaseException | None) -> bool:
    text = str(exc or "").lower()
    return any(marker in text for marker in _UPSTREAM_CONTENT_FLAG_MARKERS)


# ── 每轮用户消息开头的【本轮】行 ─────────────────────────────
# 本轮消息 id / 提问者不再写进 system prompt（会打断 prompt cache，见
# lark_prompts._build_lark_commands），改为放在用户消息最前面一行 + CC_LARK_* env。
def _turn_header(message_id: str, asker_open_id: str, thread_id: str = "") -> str:
    parts = []
    if message_id:
        parts.append(f"消息 id: {message_id}")
    if asker_open_id:
        parts.append(f"提问者 open_id: {asker_open_id}")
    header = ""
    if parts:
        header = "【本轮 · " + " · ".join(parts) + "】\n\n"

    if thread_id:
        try:
            import scheduler

            wakes = scheduler.get_pending_wakes_for_thread(thread_id)
            if wakes:
                wake_descs = []
                for w in wakes:
                    fire_at = w.get("fire_at", "")
                    time_str = fire_at[11:16] if len(fire_at) >= 16 else fire_at
                    note = (w.get("note") or "").strip()
                    wake_descs.append(f"原定 {time_str} 唤醒（note: {note!r}）")
                header += (
                    "【⏰ 待办唤醒提醒】当前话题存在未触发的排定唤醒："
                    + "；".join(wake_descs)
                    + "。如果本次用户交互已覆盖该待办或不再需要唤醒，请主动调用 `cancel_wake` 取消它，避免后续重复唤醒。\n\n"
                )
        except Exception:
            pass

    return header


# ── Claude Max 用量墙：一次性紧急切账户 + resume 续跑 + 配额恢复自动唤醒 ──
# 线上 7 天里 15 轮直接 ❌ 在用量墙上、用户手点 13 次切账户。这里把三件事自动化：
#   1) 撞墙 → account_switcher.emergency_switch_on_limit() 切到有余量的 saved 账户，
#      resume 崩溃前的 session 接着跑（不受 ACCOUNT_AUTO_SWITCH 影响，单独开关
#      ACCOUNT_SWITCH_ON_LIMIT，默认开）；
#   2) 没有可切的账户 → 在话题里排一个 wake_me_in 到配额重置时刻，醒来自动『继续』
#      （CC_LARK_WAKE_ON_LIMIT，默认开；只在话题群里可用）。
_RATE_LIMIT_MARKERS = (
    "用量已达上限",
    "hit your session limit",
    "hit your weekly limit",
    "hit your limit",
    "usage limit reached",
)
# ── 凭证失效（token 被另一台机器刷新顶掉 / 被吊销）→ 复用同一套紧急切账户 ──
# 本机 Mac 与财务机 spx-pay 共用同一批订阅号，OAuth 是 rolling refresh token：
# 谁刷新，对方手上那份当场作废，之后 refresh 报 400 "Refresh token not found or
# invalid"、请求报 401。这类 auth 死法**不带任何用量墙文案**，所以原来完全不触发
# 切换、一轮直接 ❌（2026-09-09 财务机真炸过一次）。开关 ACCOUNT_SWITCH_ON_AUTH_FAIL。
_AUTH_FAIL_MARKERS = (
    "refresh token not found or invalid",
    "oauth token revoked",
    "invalid bearer token",
    "authentication_error",
    "authentication failed",
    "invalid api key",
    "invalid_api_key",
    "please run /login",
)
# 凭证被 env 钉死时（setup-token CLAUDE_CODE_OAUTH_TOKEN / 三方中转 ANTHROPIC_*），
# 它优先级高于 ~/.claude 的凭证 —— 账户池被架空，切了也白切，直接别切。
_ACCOUNT_POOL_PINNING_ENVS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
_LIMIT_RESUME_NUDGE = (
    "继续。上一轮因 Claude Max 用量墙中断，已自动切换账户接管本会话；"
    "请基于已经完成的工作继续任务并给出最终回复，"
    "不要重复执行上一轮已经做过的写操作 / 命令 / 文件改动。"
)
_LIMIT_RESUME_NUDGE_WRITE = (
    "继续。上一轮因 Claude Max 用量墙中断，已自动切换账户接管本会话。"
    "本轮涉及写操作 / 外部接口调用：请先核实上一轮最后一步是否已经生效"
    "（查库 / 查接口返回 / 看已有记录），已经生效的绝对不要重复执行，"
    "只补做剩下的步骤，然后给出最终回复。"
)
_AUTH_RESUME_NUDGE = (
    "继续。上一轮因当前账户凭证失效中断，已自动切换到另一个账户接管本会话；"
    "请基于已经完成的工作继续任务并给出最终回复，"
    "不要重复执行上一轮已经做过的写操作 / 命令 / 文件改动。"
)
_AUTH_RESUME_NUDGE_WRITE = (
    "继续。上一轮因当前账户凭证失效中断，已自动切换到另一个账户接管本会话。"
    "本轮涉及写操作 / 外部接口调用：请先核实上一轮最后一步是否已经生效"
    "（查库 / 查接口返回 / 看已有记录），已经生效的绝对不要重复执行，"
    "只补做剩下的步骤，然后给出最终回复。"
)
_RESET_TEXT_RE = re.compile(
    r"resets?\s+(?:([A-Z][a-z]{2})\s+(\d{1,2}),?\s+)?(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)"
    r"(?:\s*\(?\s*(UTC|GMT)\s*\)?)?",
    re.IGNORECASE,
)


def _env_flag(name: str, default: str = "1") -> bool:
    return (os.environ.get(name, default) or default).strip().lower() not in ("0", "false", "no", "off")


def _is_rate_limit_error(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    low = str(exc).lower()
    return any(m.lower() in low for m in _RATE_LIMIT_MARKERS)


def _is_auth_failure_error(exc: BaseException | None) -> bool:
    """错误是否为「当前账户凭证已失效」（换个账户就能继续，跟额度无关）。"""
    if exc is None:
        return False
    low = str(exc).lower()
    return any(m in low for m in _AUTH_FAIL_MARKERS)


def _account_pool_pinned(bot=None) -> bool:
    """凭证是否被 env / profile 的 claude_env_file 钉死（钉死则账户池不生效）。"""
    if any((os.environ.get(k) or "").strip() for k in _ACCOUNT_POOL_PINNING_ENVS):
        return True
    return bool((getattr(getattr(bot, "profile", None), "claude_env_file", "") or "").strip())


def _env_token_pool_switchable() -> bool:
    """登记了 ≥2 个 env token：凭证钉死也能在它们之间切（见 account_switcher）。"""
    try:
        from account_switcher import env_token_names

        return len(env_token_names()) > 1
    except Exception:
        return False


def _limit_detail(exc: BaseException) -> str:
    """把「Claude Max 用量已达上限：You've hit your session limit · resets 12:20pm」
    里冒号后的那截抠出来给用户看。"""
    text = str(exc)
    if "：" in text:
        text = text.split("：", 1)[1]
    return text.strip()[:160]


def _parse_reset_minutes(text: str, now: float | None = None) -> int | None:
    """从 Anthropic 的限流文案里解析 "resets 12:20pm" / "resets 11pm" /
    "resets Sep 5 at 3pm" / "resets 5:50am (UTC)" → 距现在多少分钟
    （带 (UTC)/(GMT) 后缀按 UTC，否则按 Asia/Shanghai，与文案一致）。
    解析不出来或超过 24h（wake 上限）返回 None。"""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    m = _RESET_TEXT_RE.search(text or "")
    if not m:
        return None
    mon, day, hh, mm, ampm, tzname = m.groups()
    # 文案大多是本地时区（"resets 12:20pm"），但撞 session limit 时 Anthropic 会给
    # "resets 5:50am (UTC)" —— 按北京解释会把唤醒排晚十几个小时。
    tz = ZoneInfo("UTC") if (tzname or "").upper() in ("UTC", "GMT") else ZoneInfo("Asia/Shanghai")
    now_dt = datetime.fromtimestamp(now if now is not None else time.time(), tz)
    hour = int(hh) % 12 + (12 if ampm.lower() == "pm" else 0)
    minute = int(mm or 0)
    try:
        target = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if mon and day:
            month = datetime.strptime(mon, "%b").month
            target = target.replace(month=month, day=int(day))
            if target < now_dt - timedelta(days=1):
                target = target.replace(year=target.year + 1)
        elif target <= now_dt:
            target += timedelta(days=1)
    except ValueError:
        return None
    return _minutes_until(target.timestamp(), now_dt.timestamp())


def _minutes_until(epoch: float | None, now: float | None = None) -> int | None:
    """epoch → 距现在的分钟数（向上取整 +2 分钟余量），落在 wake_me_in 的 1..1440 内；
    过去 / 超 24h 返回 None。"""
    if not epoch:
        return None
    now = now if now is not None else time.time()
    delta = float(epoch) - now
    if delta > 1440 * 60:
        return None
    minutes = int(delta // 60) + 2
    return max(1, min(1440, minutes))


# 一轮任务里撞用量墙最多切几次号。撞墙的号会记下来不再当候选（limit_walled），
# 所以不会来回切；多给几次是因为「池里已经是别的号、直接续跑」也算一次，那个号也可能没额度。
_LIMIT_SWITCH_MAX = 3


def _emergency_account_switch(run_account: str = "", exclude: tuple = (), tier: str = "") -> dict:
    """同步、走网络（probe 所有账户）；调用方丢到 to_thread 里跑。
    run_account = 撞墙那次 spawn 实际用的号（runner 挂在 exc.cc_account 上），
    exclude = 本轮之前撞过墙的号，
    tier = 撞墙那轮的档位（runner 挂在 exc.cc_tier 上）：token 池分了 Fable / Opus 等两档，
    只切撞墙的那一档。

    notify=False：切号通报统一由 dispatcher 私聊 owner 发（_notify_owner_account_switch），
    这里再发会和它重复。"""
    from account_switcher import TIER_MAIN, emergency_switch_on_limit

    return emergency_switch_on_limit(notify=False, run_account=run_account, exclude=exclude, tier=tier or TIER_MAIN)


# ── 切号通报：私聊 owner 一条，不在每个话题里各发一条（yixin 2026-12-09）──
# 一次撞墙往往同时卡住好几个在跑的任务（12-09 12:22 M2→温泉 一次切号，5 个话题各收到一条
# 「🔁 账户 M2 撞到 Claude Max…」）。现在话题里只在运行卡片上闪一下状态，通报改成私聊
# owner（QUOTA_NOTIFY_PROFILE / QUOTA_NOTIFY_OPEN_ID，和用量通报同一个收件人），
# 同一次切号（原因 + 撞墙的号 + 切到的号）在窗口内只发一条。
_SWITCH_NOTIFY_SENT: dict[str, float] = {}
_SWITCH_NOTIFY_TTL_SEC = 3 * 3600


def _owner_notify_target(bot: BotInstance) -> tuple[BotInstance | None, str]:
    """切号私聊发给谁、用哪个 bot 发。open_id 按 app 隔离，所以 bot 和 open_id 必须配套：
    配了 QUOTA_NOTIFY_PROFILE 就只用那个 bot（没加载就不发）；没配就用本轮的 bot。"""
    prof = (os.getenv("QUOTA_NOTIFY_PROFILE") or "").strip()
    if prof:
        target = _bots.get(prof) or (bot if bot.profile.name == prof else None)
    else:
        target = bot
    if target is None:
        return None, ""
    oid = (os.getenv("QUOTA_NOTIFY_OPEN_ID") or "").strip()
    if not oid:
        # 同 main.py 的用量通报：没钉收件人就退回白名单里排第一的（sorted 保证确定性）
        oid = next(iter(sorted(getattr(target.profile, "allowed_open_ids", None) or ())), "")
    return target, oid


async def _notify_owner_account_switch(bot: BotInstance, key: str, text: str) -> bool:
    """同一 key 在 _SWITCH_NOTIFY_TTL_SEC 内只私聊一次；返回这次是否真发了。"""
    now = time.time()
    for k, ts in list(_SWITCH_NOTIFY_SENT.items()):
        if now - ts > _SWITCH_NOTIFY_TTL_SEC:
            _SWITCH_NOTIFY_SENT.pop(k, None)
    if key in _SWITCH_NOTIFY_SENT:
        return False
    target, oid = _owner_notify_target(bot)
    if target is None or not oid:
        log(bot.profile.name, "limit", "warn", f"切号通报没有收件人，只写日志：{text}")
        return False
    _SWITCH_NOTIFY_SENT[key] = now
    try:
        await target.feishu.send_text_to_user(oid, text)
        return True
    except Exception as e:
        _SWITCH_NOTIFY_SENT.pop(key, None)  # 没发出去，下一个撞墙的任务再试
        log(bot.profile.name, "limit", "warn", f"切号通报私聊失败: {type(e).__name__}: {e}")
        return False


async def _schedule_limit_wake(
    bot: BotInstance,
    raw_chat_id: str,
    thread_id: str,
    anchor: str,
    user_id: str,
    exc: BaseException,
    limit_info: dict,
    original_text: str,
) -> str:
    """撞墙且没切成账户时：在本话题排一个到配额重置时刻的自动唤醒。
    返回写进错误卡片的一行说明；排不了（私聊 / 解析不出重置时间 / 关闭）返回空串。"""
    if not (thread_id and _env_flag("CC_LARK_WAKE_ON_LIMIT")):
        return ""
    minutes = _minutes_until(limit_info.get("current_reset_epoch")) if limit_info else None
    if minutes is None:
        minutes = _parse_reset_minutes(str(exc))
    if minutes is None:
        return ""
    head = (original_text or "").strip().replace("\n", " ")[:300]
    note = (
        f"上一轮任务因 Claude Max 用量墙中断（{_limit_detail(exc)}），现在配额应已恢复。"
        "请续跑上一轮：上下文已保留在本话题 session 里，先看本话题最近的用户消息和卡片里的进度，"
        "已经生效的写操作不要重复，把剩下的做完并给出最终回复。"
        f"原始任务开头：{head}"
    )
    try:
        from scheduler import schedule_wake

        res = schedule_wake(
            profile=bot.profile.name,
            chat_id=raw_chat_id,
            thread_id=thread_id,
            anchor_message_id=anchor or thread_id,
            user_id=user_id,
            minutes=minutes,
            note=note,
        )
    except Exception as e:
        log(bot.profile.name, "limit", "warn", f"排配额恢复唤醒失败: {type(e).__name__}: {e}")
        return ""
    if not res.get("ok"):
        log(bot.profile.name, "limit", "warn", f"排配额恢复唤醒被拒: {res.get('error')}")
        return ""
    log(
        bot.profile.name,
        "limit",
        "info",
        f"已排配额恢复唤醒 +{minutes}min → {res.get('fire_at_local')} thread={thread_id[:12]}...",
    )
    return f"⏰ 已排定 {res.get('fire_at_local')} 配额恢复后自动续跑本话题，无需手动唤醒。"


# ── codex：模型不被当前账户支持（间歇性 400）→ 换 fallback 模型重发 ──
# 实测 gpt-5.6-sol 在 ChatGPT 账户下大多数时候能跑，但会间歇性回
# "The 'gpt-5.6-sol' model is not supported when using Codex with a ChatGPT account."
# 请求在第一步就被拒、什么都没做，原样换个模型重发即可。默认不粘住（下一轮仍用
# 原模型试）；CODEX_MODEL_FALLBACK 可改 fallback，空串 = 关掉。
_CODEX_UNSUPPORTED_MARKERS = ("model is not supported", "model' is not supported", "not supported when using codex")
_CODEX_FALLBACK_MODEL_DEFAULT = "gpt-5.5"


def _is_codex_model_unsupported(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    low = str(exc).lower()
    return any(m in low for m in _CODEX_UNSUPPORTED_MARKERS)


def _codex_fallback_model() -> str:
    raw = os.environ.get("CODEX_MODEL_FALLBACK")
    if raw is None:
        return _CODEX_FALLBACK_MODEL_DEFAULT
    return normalize_model(raw.strip()) or raw.strip()


# ── codex：撞 ChatGPT 周额度墙 → 换一个已存的 codex 号续跑（对齐 Claude 那套）──
# 号存在 ~/.codex/accounts/（codex_account_switcher），本机所有 codex bot 共用一份 auth.json。
# 只有一个已存号 / 其他号也满了 → 什么都不做，照旧报错。开关 CODEX_ACCOUNT_SWITCH_ON_LIMIT。
_CODEX_LIMIT_RESUME_NUDGE = (
    "继续。上一轮因 ChatGPT 额度用完中断，已自动切换 codex 账号接管本会话；"
    "请基于已经完成的工作继续任务并给出最终回复，"
    "不要重复执行上一轮已经做过的写操作 / 命令 / 文件改动。"
)
_CODEX_LIMIT_RESUME_NUDGE_WRITE = (
    "继续。上一轮因 ChatGPT 额度用完中断，已自动切换 codex 账号接管本会话。"
    "本轮涉及写操作 / 外部接口调用：请先核实上一轮最后一步是否已经生效"
    "（查库 / 查接口返回 / 看已有记录），已经生效的绝对不要重复执行，"
    "只补做剩下的步骤，然后给出最终回复。"
)


def _is_codex_usage_limit(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    from codex_account_switcher import is_usage_limit_error

    return is_usage_limit_error(str(exc))


def _codex_emergency_switch(run_account: str = "", exclude: tuple = ()) -> dict:
    """同步、走网络（查各号额度）；调用方丢到 to_thread 里跑。"""
    from codex_account_switcher import emergency_switch_on_limit

    return emergency_switch_on_limit(run_account=run_account, exclude=exclude)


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
        reply = await handle_command(cmd, args, user_id, chat_id, bot.store, bot=bot)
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


# ── Dots：Lark 私聊 ⇄ 豆包 ─────────────────────────────────


async def _dots_ack(bot: BotInstance, message_id: str) -> None:
    """已送达豆包：给用户那条点个 👌（不另发消息，免得私聊里一堆回执）。"""
    try:
        from lark_oapi.api.im.v1 import CreateMessageReactionRequest, CreateMessageReactionRequestBody, Emoji

        req = (
            CreateMessageReactionRequest.builder()
            .message_id(message_id)
            .request_body(
                CreateMessageReactionRequestBody.builder()
                .reaction_type(Emoji.builder().emoji_type("OK").build())
                .build()
            )
            .build()
        )
        # Telegram 那边没有 .client（调用方已经挡掉 Telegram，这里再兜一层）
        lark_client = getattr(bot.feishu, "client", None)
        if lark_client is None:
            return
        resp = await lark_client.im.v1.message_reaction.acreate(req)
        if not resp.success():
            log(bot.profile.name, "dots", "warn", f"加表情失败 code={resp.code} {resp.msg}")
    except Exception as e:
        log(bot.profile.name, "dots", "warn", f"加表情失败: {type(e).__name__}: {e}")


async def _dots_handle_message(bot: BotInstance, user_id: str, is_group: bool, msg) -> bool:
    """RUNNER=dots 的 bot 只是用户和豆包私聊的传话筒。返回 True = 这条已处理完。

    - 群里的消息一律不管（用户原话：「群里 at 他就不需要管了」）；
    - 私聊里除了 / 命令，每条都立刻送进 Dots 网页：不排队、不开卡片、不等回复；
      豆包的回复由 dots_runner 的常驻转发器逐条发回私聊。
    """
    if (getattr(bot.profile, "runner", "") or "").strip().lower() != "dots":
        return False
    if getattr(bot.profile, "is_telegram", False):
        return False
    tag = bot.profile.name
    if is_group:
        log(tag, "dots", "info", "群消息，Dots bot 只在私聊里传话，忽略")
        return True

    mtype = msg.message_type
    try:
        c = json.loads(msg.content or "{}")
    except Exception:
        c = {}
    if mtype == "text" and (c.get("text") or "").strip().startswith("/"):
        return False  # 命令照旧走 cc-lark 自己的处理
    if mtype not in ("text", "post", "image", "file", "audio"):
        return False

    import dots_runner

    async def prepare():
        files: list[str] = []
        if mtype == "text":
            return c.get("text") or "", files
        if mtype == "post":
            for ik in extract_post_image_keys(msg.content):
                files.append(await bot.feishu.download_image(msg.message_id, ik))
            return parse_post_content(msg.content), files
        if mtype == "image":
            files.append(await bot.feishu.download_image(msg.message_id, c.get("image_key", "")))
            return "", files
        if mtype == "file":
            files.append(
                await bot.feishu.download_file(
                    msg.message_id, c.get("file_key", ""), msg_type="file", file_name=c.get("file_name") or "file"
                )
            )
            return "", files
        # 语音：豆包收不了 Lark 的 opus，转成文字再递
        audio_path = await bot.feishu.download_file(
            msg.message_id, c.get("file_key", ""), msg_type="audio", file_name="voice.opus"
        )
        return await bot.feishu.speech_to_text(audio_path, file_id=msg.message_id), files

    try:
        sent = await dots_runner.forward(bot, prepare, user_id=user_id)
    except Exception as e:
        log(tag, "dots", "error", f"发给豆包失败: {type(e).__name__}: {e}")
        try:
            await bot.feishu.reply_text(msg.message_id, f"❌ 没能发给豆包：{e}")
        except Exception:
            pass
        return True
    if sent:
        log(tag, "dots", "info", f"已发给豆包 type={mtype}")
        await _dots_ack(bot, msg.message_id)
    return True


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
    # 直接当新消息处理会跑两遍 claude。在最前面（inbox / trinity / ACL / lock 之前）
    # 拦掉，重复事件完全无副作用。
    if _is_duplicate_event(msg.message_id, tag):
        log(tag, "msg", "info", f"重复事件忽略 mid={msg.message_id[:14]}... (WS at-least-once redelivery)")
        return

    # ── Inbox 旁路 hook（非阻塞）：把源群消息喂给 inbox_watcher 做派单判定。
    # 故意放在 trinity / ACL 之前 — 源群里别的人发的消息可能不在 allowlist，
    # 但 inbox 要看到。inbox_watcher.observe 内部静默 / 非阻塞，不影响主路径。
    try:
        inbox_watcher.observe(bot, event)
    except Exception as e:
        log(tag, "inbox", "warn", f"inbox observe 失败（已忽略）: {e}")

    # ── Trinity 三省体系入口（必须在 allowed_open_ids 检查之前）─────
    # trinity bot 间通信时 sender 是另一个 bot 的 open_id，不会在用户白名单里。
    # maybe_handle_trinity 内部会做角色识别 + transition 校验。
    trinity_ctx: TrinityContext | None = None
    if bot.profile.is_trinity:
        decision = await maybe_handle_trinity(bot.profile, user_id, raw_chat_id, thread_id, msg.message_id)
        if decision.reject_reason:
            try:
                await bot.feishu.reply_text(msg.message_id, decision.reject_reason)
            except Exception as e:
                log(tag, "trinity", "warn", f"拒绝回复失败: {e}")
            return
        if decision.handled and decision.context is None:
            # 静默忽略（非授权发件人）
            return
        trinity_ctx = decision.context
        # trinity 路径通过后跳过常规白名单（同体系 bot 互发不受这两个限制）

    # 访问控制：群聊白名单 + 用户 allowlist（静默忽略，避免泄露 bot 存在）
    if not bot.profile.is_trinity:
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
            reply = await _handle_stop_command(bot, user_id, chat_id)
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
            _rmode = _restart_mode_arg(_parsed_lock_free[1])
            await _handle_restart_request(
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

    # Dots：Lark 只是用户和豆包私聊的传话筒——私聊消息直接送进 Dots（不排队、不开卡片），
    # 豆包的回复由常驻转发器逐条发回私聊；群里的消息一律不管。
    if await _dots_handle_message(bot, user_id, is_group, msg):
        return

    # 群聊只响应 @机器人 的消息。
    # 例外：语音消息没法 @ 人，在已有会话记录的话题 thread 里直接放行
    # （新 thread 首条消息仍要求文字 @，和 text 行为一致）。
    if is_group:
        if not await _is_current_bot_mentioned(bot, msg):
            if not (msg.message_type == "audio" and thread_id and bot.store.has_chat_record(user_id, chat_id)):
                return

    # trinity 的流转状态没法落盘重放，照旧
    if bot.profile.is_trinity:
        await _enter_chat(bot, user_id, chat_id, is_group, thread_id, msg, trinity_ctx)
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


async def _enter_chat(
    bot: BotInstance,
    user_id: str,
    chat_id: str,
    is_group: bool,
    thread_id: str,
    msg,
    trinity_ctx: TrinityContext | None = None,
) -> None:
    """确定是要处理的消息：插进正在跑的任务，或者排队拿会话锁再处理。"""
    tag = bot.profile.name
    lock = bot._ensure_chat_lock(chat_id)

    # 任务在跑时，新消息先试着直接插进正在跑的进程（不排队）；! 开头 = 打断改道
    if lock.locked() and not bot.profile.is_trinity:
        if await _inject_or_steer(bot, user_id, chat_id, is_group, thread_id, msg, lock):
            return

    if lock.locked():
        await _reply_queued_notice(bot, msg.message_id)

    async with lock:
        try:
            await _process_message(bot, user_id, chat_id, is_group, thread_id, msg, trinity_ctx=trinity_ctx)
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
        reply = f"💬 **顺便问**：{_short_arg(question, 60)}\n\n{answer or '（没有回答内容）'}"
    await _send_command_reply(bot, user_id, is_group, msg.message_id, reply)
    return True


# ── /rewind 回退 · /fork 分叉（改下一次 resume 的参数，见 session_branch）────────


async def _claude_session_or_reason(bot: BotInstance, user_id: str, chat_id: str):
    """当前话题的 Claude 会话 + 记录文件；不行就返回 (None, None, 原因)。"""
    session = await bot.store.get_current(user_id, chat_id)
    if session.runner != "claude" or not session.session_id:
        return None, None, "ℹ️ 这个话题还没有 Claude 会话（或者用的不是 Claude），没有可操作的对话。"
    fpath = _find_session_file(session.session_id)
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
    preview = _short_arg((preview_text or raw or "[附件]").strip(), 60)

    # 判断和写入之间有好几次网络请求（下载附件、拉话题历史），进程可能已经收尾——重新取
    run = bot.active_runs.get_run(user_id, chat_id)
    run_input = getattr(run, "input", None) if run is not None else None
    if run is not None and not run.stop_requested and run_input is not None:
        body = (
            _turn_header(msg.message_id, user_id, thread_id=thread_id)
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
            await stop_run(bot.active_runs, user_id, chat_id, on_stopped=lambda r: _announce_stopped_run(bot, r))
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


def _queued_card_text() -> str:
    return (
        f"📬 **排队中** — 已到全局并发上限（同时最多 {RUN_GATE.limit} 个任务在跑，"
        f"当前 {RUN_GATE.describe()}）。\n\n"
        "前面腾出额度就自动开始，不用重发；`/stop` 可直接取消排队。"
    )


async def _push_queued_card(bot: BotInstance, active_run, card_msg_id: str):
    """把「排队中」写进占位卡片。抢不到卡片锁 / 写失败都只 log，不影响排队本身。"""
    locked = await _acquire_card_lock(active_run, _PUSH_TIMEOUT)
    try:
        await asyncio.wait_for(bot.feishu.update_card(card_msg_id, _queued_card_text()), timeout=_PUSH_TIMEOUT)
    except Exception as e:
        log(bot.profile.name, "gate", "warn", f"排队卡片更新失败: {_err_desc(e)}")
    finally:
        if locked:
            active_run.card_update_lock.release()


async def _abandon_queued_run(bot: BotInstance, active_run, card_msg_id: str, state: str):
    """排队没排到就收尾卡片：aborted=被 /stop 或 /restart 取消，timeout=等太久放弃。

    /stop 路径的 `_announce_stopped_run` 已经写过停止卡了，别覆盖它。
    """
    if state == "aborted" and getattr(active_run, "stop_announced", False):
        return
    if state == "aborted":
        content = "⏹ 排队中的任务已取消（被停止或服务重启），未开始执行。"
    else:
        content = f"⚠️ 排队等了 {RUN_GATE.max_wait:.0f}s 仍没拿到并发额度，本条任务未执行。等前面的任务跑完再重发一次。"
    locked = await _acquire_card_lock(active_run, _PUSH_TIMEOUT)
    try:
        for coro in (bot.feishu.update_card(card_msg_id, content), bot.feishu.finalize_streaming_card(card_msg_id)):
            try:
                await asyncio.wait_for(coro, timeout=_PUSH_TIMEOUT)
            except Exception as e:
                log(bot.profile.name, "gate", "warn", f"排队收尾卡片失败: {_err_desc(e)}")
    finally:
        if locked:
            active_run.card_update_lock.release()


def _record_resume(bot: BotInstance, active_run: ActiveRun, *, reason: str = "", interrupted: bool = False) -> str:
    """给一个 run 落 / 更新一条续跑记录（见 resume_store）。

    interrupted=True 时同时打断点标记 + 把中断前卡片上的进度存下来，并置
    keep_resume 让 run 的 finally 别把记录删掉（留给下一个进程续跑）。
    整个函数 best-effort：续跑是增强能力，绝不能反过来把正常 run 弄挂。
    """
    try:
        key = resume_store.record(
            profile=bot.profile.name,
            user_id=getattr(active_run, "user_id", ""),
            chat_id=getattr(active_run, "chat_id", ""),
            is_group=bool(getattr(active_run, "is_group", False)),
            thread_id=getattr(active_run, "thread_id", ""),
            anchor=getattr(active_run, "anchor_msg_id", ""),
            card_msg_id=getattr(active_run, "card_msg_id", ""),
            prompt=getattr(active_run, "prompt", ""),
            reason=reason,
        )
        active_run.resume_key = key
        if key and interrupted:
            active_run.keep_resume = True
            resume_store.mark_interrupted(key, reason=reason or "crash", progress=getattr(active_run, "last_body", ""))
        return key
    except Exception as e:
        log(bot.profile.name, "resume", "warn", f"落盘续跑记录失败: {type(e).__name__}: {e}")
        return ""


def _drop_resume(bot: BotInstance, active_run: ActiveRun) -> None:
    """run 收尾（跑完 / 报错 / 被 /stop）→ 删掉续跑记录。

    keep_resume=True（重启中断）时保留：磁盘上残留的记录就是"上个进程没跑完"的
    唯一凭据，删了就等于放弃续跑。
    """
    if not getattr(active_run, "resume_key", "") or getattr(active_run, "keep_resume", False):
        return
    try:
        resume_store.drop(active_run.resume_key)
    except Exception as e:
        log(bot.profile.name, "resume", "warn", f"清理续跑记录失败: {type(e).__name__}: {e}")


async def _hold_for_restart(bot: BotInstance, card_msg_id: str) -> bool:
    """正在重启：先等着。重启做成了，这条已经落盘，新进程用同一张卡片接着跑；重启取消了
    就在这里放行。返回 False = 没法等 / 等太久放弃了（已经写在卡片上）。"""
    if not resume_store.enabled():  # 自动续跑关了，落不了盘：等也是白等，照实说
        try:
            await bot.feishu.update_card(card_msg_id, "♻️ 服务正在重启，本条任务未执行；服务恢复后请重新发送。")
            await bot.feishu.finalize_streaming_card(card_msg_id)
        except Exception:
            pass
        return False
    try:
        await bot.feishu.update_card(card_msg_id, "♻️ 服务正在重启，几秒后自动开始，不用重发。")
    except Exception:
        pass
    deadline = time.monotonic() + _RESTART_HOLD_SECONDS
    while _restart_in_progress:
        if time.monotonic() >= deadline:
            log(bot.profile.name, "restart", "warn", "重启迟迟没完成，放弃等待")
            try:
                await bot.feishu.update_card(card_msg_id, "⚠️ 服务重启卡住了，这条没有执行，请稍后重新发送。")
                await bot.feishu.finalize_streaming_card(card_msg_id)
            except Exception:
                pass
            return False
        await asyncio.sleep(0.1)
    return True


async def _run_and_display(
    bot: BotInstance,
    user_id: str,
    chat_id: str,
    is_group: bool,
    text: str,
    card_msg_id: str,
    session,
    notify_msg_id: str,
    preview_text: str = "",
    append_system_prompt: str = "",
    adopt: dict | None = None,
    active_run: ActiveRun | None = None,
):
    """入口层：重启闸门 → 注册 active run → **全局并发闸门** → 交给 _execute_run。

    并发闸门只在这一层：整机同时真正在跑的 run 不超过 RUN_GATE.limit（默认 4，
    CC_LARK_MAX_CONCURRENT_RUNS 可调，0=不限）。超额的 run 在这里 FIFO 排队 ——
    消息不丢也不拒，卡片上写明"排队中"，排队期间 /stop、/restart 都能取消它
    （active run 先注册再排队，就是为了这两条救火通道在排队态也能生效）。
    """
    with pending_start.track(
        bot,
        user_id=user_id,
        chat_id=chat_id,
        is_group=is_group,
        thread_id=chat_id.partition(":")[2] if is_group else "",
        anchor=notify_msg_id or "",
        card_msg_id=card_msg_id,
        prompt=text,
    ):
        if _restart_in_progress and not await _hold_for_restart(bot, card_msg_id):
            return
        if active_run is None:
            active_run = bot.active_runs.start_run(user_id, chat_id, card_msg_id)
        # 重启续跑要的原始上下文挂在 run 上：/restart 广播时只拿得到 ActiveRun。
        active_run.prompt = text
        active_run.anchor_msg_id = notify_msg_id or ""
        active_run.is_group = is_group
        active_run.thread_id = chat_id.partition(":")[2] if is_group else ""
        pending_start.done()  # 从这里起由 ActiveRun（排队中断 / 续跑记录 / 热重启接管）负责

    def _gate_aborted() -> bool:
        return bool(active_run.stop_requested) or _restart_committed

    if RUN_GATE.full():
        log(bot.profile.name, "gate", "info", f"排队等并发额度 chat={chat_id[:24]}（{RUN_GATE.describe()}）")
        await _push_queued_card(bot, active_run, card_msg_id)

    gate_state = await RUN_GATE.acquire(abort=_gate_aborted)
    if gate_state != "ok":
        log(bot.profile.name, "gate", "info", f"排队结束但未执行（{gate_state}） chat={chat_id[:24]}")
        # 排队中被重启掐掉的任务一行都没跑过，但用户的指令同样丢了 —— 也落一条
        # 续跑记录（reason=queued，续跑 prompt 是"从头执行"而不是"接着做"）。
        if gate_state == "aborted" and _restart_committed and not active_run.stop_requested:
            _record_resume(bot, active_run, reason="queued", interrupted=True)
        await _abandon_queued_run(bot, active_run, card_msg_id, gate_state)
        bot.active_runs.clear_run(user_id, chat_id, active_run)
        return None

    try:
        res = await _execute_run(
            bot,
            user_id,
            chat_id,
            is_group,
            text,
            card_msg_id,
            session,
            notify_msg_id,
            preview_text=preview_text,
            append_system_prompt=append_system_prompt,
            active_run=active_run,
            adopt=adopt,
        )
    finally:
        RUN_GATE.release()
    if _RESTORED_CHILDREN:
        _finish_restored_child(chat_id, res)
    return res


# ── 每轮运行记录（runs.jsonl）────────────────────────────────────
# 以前跑完只记一行「完成 runner=claude session=…」：没有耗时、首响、token、成败，
# 「哪个群最费额度 / 最近是不是变慢了」答不上来。每轮收尾追加一行 JSON：
#   ~/.feishu-claude/runs.jsonl（CC_LARK_RUNS_LOG 改路径；设成空串关掉）
# 超过 50MB 滚一代（.1），不用另配 logrotate。


def _runs_log_path() -> str:
    raw = os.getenv("CC_LARK_RUNS_LOG")
    if raw is None:
        raw = "~/.feishu-claude/runs.jsonl"
    return os.path.expanduser(raw.strip()) if raw.strip() else ""


_WAKE_PROMPT_MARK = "[⏰ 自动唤醒]"  # scheduler._build_wake_prompt 的开头

# 话题（oc:omt）-> 触发它的定时任务名。_handle_spawn 登记，这条话题的第一轮收尾时取走，
# 写进 runs.jsonl 的 cron 列：哪条定时任务最费、是不是经常白跑，按这一列一加就知道。
# 只放内存：热重启接管的那一轮会丢标记，按 thread 还能和同话题别的行对上。
_RUN_CRON: dict[str, str] = {}


def _is_wake_turn(text: str, preview_text: str = "") -> bool:
    """这一轮是不是 wake_me_in 到点的自动唤醒。

    text 进到 _execute_run 时前面已经拼好了话题上下文 / 别的 bot 的工作过程，唤醒标记
    常排在几千字之后——只看 text 开头会漏（2026-12-20 当天 58 次唤醒全记成了 False）。
    preview_text 是这条消息的原文，有它就只看它；全文搜不行，话题历史里上一次的唤醒
    消息会把普通轮次也算进去。
    """
    return _WAKE_PROMPT_MARK in (preview_text or text or "")[:200]


def _record_run_metrics(
    bot,
    *,
    chat_id: str,
    session,
    run_t0: float,
    first_output_ts: float,
    success: bool,
    usage: dict | None,
    retries: int,
    error,
    stopped: bool,
    adopted: bool,
    wake: bool,
    session_id: str = "",
    effort: str = "",
    limit_hits: int = 0,
    compact_s: float = 0.0,
    compact_n: int = 0,
) -> None:
    """session_id / effort：这一轮实际用的。session 对象上的 session_id 要到收尾之后才
    写回（话题第一轮还是空的），effort 没在话题里钉过时也是空的（跟默认走），所以由
    调用方把跑完拿到的 id 和卡片上显示的那个档位传进来。

    limit_hits：这一轮撞了几次用量墙（撞墙后切号续跑不算进 retries；2026-12-22 晚 14 个
    会话同时撞墙、全部自动续上，runs.jsonl 里却一点痕迹没有，只能去翻 cc-lark.log）。

    compact_s：这一轮花在压缩上下文上的秒数。压缩排在开口之前时首响会多出 1~3 分钟，
    看首响离群先看这一列（以前只能去翻会话记录里的 compact_boundary）。

    compact_n：这一轮压了几次。压缩线设得低的 bot 会一轮里连着压（2026-12-23 夜 research
    的 100k 线：一轮 30 分钟压 7 次、22 分钟在压缩，压完上下文已有 7~9 万，离线只剩一两次
    工具调用），compact_n ≥ 3 或 compact_s 占了大半轮就是压缩线偏低。

    context_tokens / context_limit：收尾时卡片 footer 上的「上下文 X / Y」，Y 是这个 bot
    的压缩线（没设就是模型窗口）。"""
    path = _runs_log_path()
    if not path:
        return
    try:
        now = time.time()
        u = usage or {}
        raw_chat, _, thread = (chat_id or "").partition(":")
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "profile": bot.profile.name,
            "chat": raw_chat,
            "thread": thread,
            "runner": getattr(session, "runner", "") or "",
            "model": getattr(session, "model", "") or "",
            "effort": effort or getattr(session, "effort", "") or "",
            "session": str(session_id or getattr(session, "session_id", "") or "")[:36],
            "elapsed_s": round(now - run_t0, 1),
            "first_output_s": round(first_output_ts - run_t0, 1) if first_output_ts else None,
            "ok": bool(success) and not stopped,
            "stopped": bool(stopped),
            "retries": int(retries or 0),
            "limit_hits": int(limit_hits or 0),
            "compact_s": round(float(compact_s or 0.0), 1),
            "compact_n": int(compact_n or 0),
            "error": f"{type(error).__name__}: {str(error)[:160]}" if error else "",
            "input_tokens": u.get("input_tokens"),
            "output_tokens": u.get("output_tokens"),
            "cache_read_tokens": u.get("cache_read_input_tokens", u.get("_cached_input_tokens")),
            "cache_write_tokens": u.get("cache_creation_input_tokens"),
            "context_tokens": _usage_context_tokens(u) or None,
            "context_limit": int(u.get("_context_window") or 0) or None,
            "cost_usd": u.get("total_cost_usd") or u.get("cost_usd"),
            "adopted": adopted,
            "wake": wake,
            "cron": _RUN_CRON.pop(chat_id or "", ""),
        }
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        try:
            if os.path.getsize(path) > 50 * 1024 * 1024:
                os.replace(path, path + ".1")
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        log(bot.profile.name, "metrics", "warn", f"runs.jsonl 写入失败: {type(e).__name__}: {e}")


async def _execute_run(  # noqa: C901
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
):
    """调用 Claude 并流式展示结果。消息处理和按钮回复共用此函数。

    调用方（_run_and_display）已经拿到并发额度、注册好 active_run。

    adopt：热重启接管（见 adopt_handoff）。卡片展示状态按交接包原样恢复，第一次调
    runner 时挂回原来那个托管进程，不起新进程；之后的重试 / 续跑照常。
    """

    def _stopping() -> bool:
        # committed gate is raised once a supervisor is confirmed, before active
        # runs are drained. Re-check it after every potentially slow Lark request
        # so an old run cannot append a success/error notification after restart.
        return active_run.stop_requested or _restart_committed

    # 开跑即落一条续跑记录：跑完在 finally 删掉，所以磁盘上残留的记录 == 上个
    # 进程没跑完就没了（/restart、崩溃、机器重启），下次启动照着它自动续跑。
    # 热重启接管的任务沿用旧进程那条记录（同一个 key），别重写成「刚开跑」。
    if adopt and adopt.get("resume_key"):
        active_run.resume_key = adopt["resume_key"]
    else:
        _record_resume(bot, active_run)

    # cc-lark MCP 的会话上下文。透传给 run_agent → claude 的 extra_env，MCP
    # server 用这些默认值把 send_text / schedule_wakeup 定向到当前 Lark 话题。
    wake_context: dict | None = None
    raw_chat_id, _, thread_id = chat_id.partition(":")
    cli_profile = getattr(bot.profile, "lark_cli_profile", None) or bot.profile.name
    if not is_group:
        # 私聊：没有话题、不注入运行时 MCP（claude_pty / codex 都按 CC_LARK_THREAD_ID 判），
        # 但 lark-cli 的回复锚点仍要以 env 形式给到 agent——system prompt 里不再嵌本轮
        # 消息 id（会打断 prompt cache，见 lark_prompts._build_lark_commands）。
        wake_context = {
            "CC_LARK_PROFILE_NAME": bot.profile.name,
            "CC_LARK_CLI_PROFILE": cli_profile,
            "CC_LARK_MESSAGE_ID": notify_msg_id or "",
            "CC_LARK_ANCHOR": notify_msg_id or "",
            "CC_LARK_USER_ID": user_id or "",
            "CC_LARK_IS_GROUP": "0",
        }
    if is_group:
        callback_port = str(os.getenv("CALLBACK_PORT", "9981"))
        control_port = str(os.getenv("CC_LARK_CONTROL_PORT", os.getenv("CONTROL_PORT", str(int(callback_port) + 1))))
        wake_context = {
            "CC_LARK_PROFILE_NAME": bot.profile.name,
            "CC_LARK_CLI_PROFILE": cli_profile,
            "CC_LARK_CHAT_ID": raw_chat_id,
            "CC_LARK_THREAD_ID": thread_id,
            "CC_LARK_MESSAGE_ID": notify_msg_id or "",
            "CC_LARK_USER_ID": user_id or "",
            "CC_LARK_IS_GROUP": "1",
            "CC_LARK_CONTROL_PORT": control_port,
            "CC_LARK_CONTROL_TOKEN": os.getenv("CC_LARK_CONTROL_TOKEN", ""),
            # Backward-compatible alias for the first wake_context draft. It represented
            # the internal HTTP API, so after the split it must follow the control port.
            "CC_LARK_HTTP_PORT": control_port,
            "CC_LARK_PROFILE": bot.profile.name,
            "CC_LARK_ANCHOR": notify_msg_id or "",
            # Keep the real public callback port available for diagnostics only. New MCP
            # clients use CC_LARK_CONTROL_PORT and never POST control actions here.
            "CC_LARK_CALLBACK_PORT": callback_port,
        }

    accumulated = ""
    tool_history: list[str] = []
    # 与 tool_history 一一对应：不截断入参的完整版，进卡片的折叠面板
    tool_full: list[str] = []
    # 与 tool_history 一一对应的 (工具名, 入参标识)，用于判断覆盖还是新起一行
    tool_idents: list[tuple[str, str]] = []
    # Pi / Codex 的调用 ID → (原行号, 起始时间)，只保留在跑的工具。
    # 同名同参仍可并发，完成顺序与调用顺序无关。
    running_tools: dict[str, tuple[int, float]] = {}
    # 运行卡上的「⏹ 停止」按钮：只认发起人点（签名绑 _cc_uid），只停这张卡对应的任务
    stop_value = {"action": "stop_run", "cid": chat_id, "profile": bot.profile.name, "_cc_uid": user_id}
    ask_options: list[tuple[str, str]] = []
    plan_exited = False
    final_usage: dict = {}
    last_push_time = 0.0
    push_failures = 0
    push_muted_until = 0.0
    # 卡片被撤回 / 话题被删（230011）：之后的帧、终态卡、回退都不再往这条消息上推
    card_gone = False
    _PUSH_INTERVAL = 0.4
    _MAX_STREAM_DISPLAY = 2500
    full_process = (session.runner or "").strip().lower() == "agy"
    # 标题栏模型旁边的推理强度标签；一轮里 effort 不会变，开跑算一次
    card_effort = _card_effort(bot, session)

    start_ts = time.time()
    run_t0 = start_ts  # 整轮起点（start_ts 在重试 / 切模型时会被重置，标题栏的总耗时看这个）
    last_output_ts = start_ts
    first_output_ts = 0.0  # 第一次有输出（工具调用或正文）——runs.jsonl 的首响时间
    # 2026-08-27 实测：一次 maka 轮次里 runner 已返回、"完成"已落日志，卡片却被心跳
    # 一路刷到 12 分钟且始终停在流式帧（无终态、无 ✅），/stop 才解开。cancel 路径看不
    # 出问题，所以这里加一道与取消无关的闸门：收尾一开始就置位，心跳自己退出。
    run_finished = False
    # (工具名, 主参数短文本, 起始时间)——footer 显示「正在跑什么」
    current_tool: tuple[str, str, float] | None = None
    # 工具都跑完了、模型还没出正文：从这一刻起算「等待模型回复」（codex 会分开报开始 / 结束）
    tools_done_at = 0.0
    # (label, since_ts, level) — runner 报上来的状态，footer 上带计时显示。
    # level="warn"：PTY / codex 抓到的 API 限流、过载、重试；"compact"：CLI 正在压缩上下文。
    pty_warning: tuple[str, float, str] | None = None
    compact_total = 0.0  # 这一轮花在压缩上下文上的秒数（进 runs.jsonl 的 compact_s）
    compact_count = 0  # 这一轮压了几次（compact_n）
    _adopt_display = (adopt or {}).get("display") or {}
    if adopt:
        # 热重启接管：卡片上已经展示的东西原样接回来（正文、工具步骤、计时），
        # runner 那边只重放状态、不再回调，所以这里不恢复就会从空卡重新画。
        accumulated = str(_adopt_display.get("accumulated") or "")
        tool_history = [str(x) for x in (_adopt_display.get("tool_history") or [])]
        tool_full = [str(x) for x in (_adopt_display.get("tool_full") or [])]
        tool_idents = [tuple(x) for x in (_adopt_display.get("tool_idents") or [])]
        for call_id, row, since in _adopt_display.get("running_tools") or []:
            running_tools[call_id] = (row, since)
        ask_options = [tuple(x) for x in (_adopt_display.get("ask_options") or [])]
        plan_exited = bool(_adopt_display.get("plan_exited"))
        final_usage = dict(_adopt_display.get("final_usage") or {})
        run_t0 = float(_adopt_display.get("run_t0") or run_t0)
        start_ts = float(_adopt_display.get("start_ts") or start_ts)
        # 首响时间也接回来：run_t0 是旧进程的起点，这里不恢复的话，接管后的第一段输出会被
        # 当成「首响」，runs.jsonl 记成几千秒（12-20 三个接管轮次记了 668 / 4268 / 4514 秒）。
        first_output_ts = float(_adopt_display.get("first_output_ts") or 0.0)
        # 重启前已经压过的也接回来：被接管的都是长任务，压得最多的就是它们
        compact_total = float(_adopt_display.get("compact_s") or 0.0)
        compact_count = int(_adopt_display.get("compact_n") or 0)
        _ct = _adopt_display.get("current_tool")
        if isinstance(_ct, (list, tuple)) and len(_ct) == 3:
            current_tool = (str(_ct[0]), str(_ct[1]), float(_ct[2]))
        active_run.adopted = True

    def _fmt_duration(seconds: float) -> str:
        s = int(seconds)
        if s < 60:
            return f"{s}s"
        m, sec = divmod(s, 60)
        if m < 60:
            return f"{m}m{sec:02d}s"
        h, m = divmod(m, 60)
        return f"{h}h{m:02d}m"

    async def push(content: str, card: dict | None = None):
        """推一帧卡片。三条硬约束，缺一个就会出现"任务还在跑、卡片永久定格"：

        1. 拿锁要有上限 —— 上一帧还挂在网络里时，直接跳过这一帧，绝不能把调用方
           （心跳 / on_text_chunk，后者跑在 runner 的读流循环里）一起堵死。
        2. 单帧要有上限 —— SDK 侧已配 timeout，这里再兜一层，保证锁一定还得回来。
        3. 连续失败只"静音"一段时间，不永久关掉 —— 网络抖 10 秒不该让接下来
           40 分钟的卡片全哑掉（老逻辑 push_failures>=3 后此 run 再不推送）。
        """
        nonlocal push_failures, push_muted_until, card_gone
        if _stopping() or card_gone:
            return
        if push_failures >= _PUSH_FAILURE_LIMIT and time.time() < push_muted_until:
            return
        try:
            await asyncio.wait_for(active_run.card_update_lock.acquire(), timeout=_PUSH_TIMEOUT)
        except TimeoutError:
            log(bot.profile.name, "stream", "warn", f"push 跳过：上一帧仍未返回（等锁 >{_PUSH_TIMEOUT:.0f}s）")
            return
        try:
            if _stopping():
                return
            if card is None:
                card = _simple_live_card(content, model=session.model or "", effort=card_effort, stop_value=stop_value)
            await asyncio.wait_for(bot.feishu.update_card(card_msg_id, content, card=card), timeout=_PUSH_TIMEOUT)
            push_failures = 0
        except Exception as push_err:
            if is_message_gone(push_err):
                card_gone = True
                log(
                    bot.profile.name,
                    "stream",
                    "info",
                    "卡片已被撤回 / 话题已删除，本轮不再刷新这张卡（任务照常跑完，结果落 outbox）",
                )
                return
            push_failures += 1
            if push_failures >= _PUSH_FAILURE_LIMIT:
                push_muted_until = time.time() + _PUSH_MUTE_SECONDS
            log(
                bot.profile.name,
                "stream",
                "warn",
                f"push 失败 ({push_failures}): {_err_desc(push_err)}"
                + (f"，静音 {_PUSH_MUTE_SECONDS:.0f}s 后重试" if push_failures >= _PUSH_FAILURE_LIMIT else ""),
            )
        finally:
            active_run.card_update_lock.release()

    def _stream_text() -> str:
        d = accumulated
        if len(d) > _MAX_STREAM_DISPLAY:
            d = ("…（运行中显示最近进度，结束后展示完整过程）\n\n" if full_process else "...\n\n") + d[
                -_MAX_STREAM_DISPLAY:
            ]
        return d

    def _snapshot_body() -> str:
        parts = []
        if tool_history:
            parts.append("\n".join(tool_history[-_TOOL_HISTORY_SHOWN:]))
        if accumulated:
            if parts:
                parts.append("")
            parts.append(_stream_text())
        body = "\n".join(parts) if parts else "⏳ 思考中..."
        # 快照正文（不含 footer），供 /stop 保留停止前进度用。收到停止后不再
        # 改写快照，避免终止竞态把“自动续跑”分隔等迟到内容混进停止卡。
        if not _stopping():
            active_run.last_body = body
        return body

    def _build_display() -> str:
        body = _snapshot_body()
        now = time.time()
        footer = [f"⏱ {_fmt_duration(now - start_ts)}"]
        if current_tool:
            tname, targ, t_started = current_tool
            label = f"{tname} {targ}" if targ else tname
            footer.append(f"🔧 {label} {_fmt_duration(now - t_started)}")
        idle = now - last_output_ts
        _ask_id = getattr(active_run, "pending_ask", "")
        if isinstance(_ask_id, str) and _ask_id:
            footer.append(f"❓ 等你回答 {_fmt_duration(idle)}")
        elif pty_warning and pty_warning[2] == "compact":
            # 压缩上下文要 1~3 分钟、期间不出字是正常的：只显示下面那条压缩计时，
            # 不再报「无输出」「等待模型回复」。
            pass
        elif not current_tool and tools_done_at and now - tools_done_at >= 3:
            footer.append(f"💭 工具已跑完，等待模型回复 {_fmt_duration(now - tools_done_at)}")
        elif idle >= 30:
            _r = (session.runner or "").strip().lower()
            if _r in _NON_STREAMING_RUNNERS:
                # 这个后端天生不流式，别把常态渲染成"疑似卡死"
                footer.append(_NON_STREAMING_LABELS.get(_r, "🌀 无流式输出，整轮跑完才出正文"))
            else:
                footer.append(f"⚠️ 无输出 {_fmt_duration(idle)}")
        if pty_warning:
            label, since, level = pty_warning
            # 压缩是正常工作、文字自带图标；🚦 留给限流 / 过载 / 重试这类异常
            footer.append(
                f"{label} {_fmt_duration(now - since)}"
                if level == "compact"
                else f"🚦 {label} {_fmt_duration(now - since)}"
            )
        footer_text = " · ".join(footer)
        nonlocal live_card
        live_card = _live_run_card(
            tools_short=tool_history,
            tools_full=tool_full,
            body=_stream_text() if accumulated else "",
            footer=footer_text,
            model=session.model or "",
            effort=card_effort,
            stop_value=stop_value,
        )
        return f"{body}\n\n`{footer_text}`"

    # _build_display 顺手拼好的同一帧富卡片（标题栏 / 折叠面板 / 停止按钮）
    live_card: dict | None = None

    async def push_live():
        text = _build_display()
        await push(text, live_card)

    # 升级前的接管包没有调用 ID，只能认回最后一个仍在计时的工具。
    legacy_row = (
        len(tool_history) - 1 if current_tool and tool_history and "running_tools" not in _adopt_display else None
    )

    async def on_tool_use(name: str, inp: dict):  # noqa: C901
        nonlocal legacy_row
        nonlocal accumulated, last_push_time, plan_exited, current_tool, last_output_ts
        nonlocal first_output_ts, tools_done_at
        if _stopping():
            return
        if not first_output_ts:
            first_output_ts = time.time()
        if name.lower() == "exitplanmode":
            plan_exited = True
            return
        if name.lower() == "enterplanmode":
            if session.permission_mode != "plan":
                log(bot.profile.name, "plan", "info", "EnterPlanMode 检测到，切换为 plan")
                await bot.store.set_permission_mode(user_id, chat_id, "plan")
            return
        if name.lower() == "enterworktree" and inp:
            wt_name = inp.get("name", "")
            if wt_name:
                log(bot.profile.name, "worktree", "info", f"进入: {wt_name}")
            return
        if name.lower() == "exitworktree":
            log(bot.profile.name, "worktree", "info", "退出")
            return
        if name.lower() == "askuserquestion":
            if isinstance(inp, dict) and isinstance(inp.get("questions"), list):
                # 新格式（questions 列表）：能接提问卡时由 on_ask_user 出卡，这里不画；
                # 接不了（非全自动模式等）就把问题和选项写到卡上、选项做成收尾按钮。
                if ask_enabled:
                    return
                qs = ask_user.normalize_questions(inp)
                if qs:
                    accumulated += "\n\n❓ **等待回复：**\n" + "\n".join(q["question"] for q in qs)
                    labels = [o["label"] for o in qs[0]["options"]]
                    if len(labels) >= 2:
                        ask_options.clear()
                        ask_options.extend((lb[:18], lb) for lb in labels)
                    await push_live()
                    return
            question = inp.get("question", inp.get("text", ""))
            if question:
                accumulated += f"\n\n❓ **等待回复：**\n{question}"
                detected = _extract_options(question)
                if detected:
                    ask_options.clear()
                    ask_options.extend(detected)
                await push_live()
                return
        tool_line = _format_tool(name, inp)
        tool_line_full = _format_tool_full(name, inp)
        ident = _tool_identity(name, inp)
        key = ((name or "").lower(), ident)
        call_id = inp.get("_cc_call_id")
        if not isinstance(call_id, str):
            call_id = ""
        end = inp.get("_cc_call_end") is True
        now = time.time()
        # 带 ID 的事件只按 ID 定位，其余后端保留「先报名字后补入参」的旧逻辑。
        row = len(tool_history)
        if call_id:
            row, since = running_tools.get(call_id, (row, now))
            if end:
                if (
                    row == len(tool_history)
                    and legacy_row is not None
                    and legacy_row < len(tool_idents)
                    and tool_idents[legacy_row] == key
                ):
                    row, legacy_row = legacy_row, None
                running_tools.pop(call_id, None)
            else:
                running_tools[call_id] = (row, since)
        elif tool_idents and tool_idents[-1][0] == key[0] and (not tool_idents[-1][1] or tool_idents[-1][1] == ident):
            row -= 1
        if row < len(tool_history):
            tool_history[row] = tool_line
            tool_full[row] = tool_line_full
            tool_idents[row] = key
        else:
            tool_history.append(tool_line)
            tool_full.append(tool_line_full)
            tool_idents.append(key)
        short = _short_arg(ident, 36)
        if running_tools:
            # 最后启动的工具先结束时，切回仍在跑的那个，沿用它原来的起点。
            index, started = next(reversed(running_tools.values()))
            active_name, arg = tool_idents[index]
            current_tool = (active_name, _short_arg(arg, 36), started)
            tools_done_at = 0.0
        elif end or inp.get("status") in ("completed", "failed", "error") or inp.get("_agy_state") in ("DONE", "ERROR"):
            if end or current_tool is None or (current_tool[0], current_tool[1]) == (name, short):
                current_tool = None
                tools_done_at = now
        else:
            current_tool = (name, short, now)
            tools_done_at = 0.0
        last_output_ts = now
        # 快速并发时合并中间帧，首次开工和全部结束仍立即推送。
        if call_id and running_tools and (end or len(running_tools) > 1) and now - last_push_time < _PUSH_INTERVAL:
            _snapshot_body()  # 此刻 /stop 或重启也要保留最新一步，只省网络刷新。
            return
        await push_live()
        last_push_time = time.time()

    async def on_text_chunk(chunk: str):
        nonlocal accumulated, last_push_time, current_tool, last_output_ts
        nonlocal first_output_ts, tools_done_at
        if _stopping():
            return
        tools_done_at = 0.0
        if not first_output_ts:
            first_output_ts = time.time()
        if current_tool and not running_tools:
            current_tool = None
        accumulated += chunk
        last_output_ts = time.time()
        now = time.time()
        if now - last_push_time >= _PUSH_INTERVAL:
            await push_live()
            # 水位线必须取 push **返回后**的时间。取发起前的 now 会让节流在
            # 「单帧耗时 > _PUSH_INTERVAL」时彻底失效：push 一返回就已经超阈值，
            # 于是每个 text_delta 都推一整卡。而 on_text_chunk 是在 runner 读
            # stdout 的循环里被 await 的，一帧就把读流堵住，循环退化成
            # 「读 1 个 delta → 堵一帧 → 读 1 个 delta」——一个 delta 才 2~3 个字。
            # 2026-09-14 实测：Lark 整卡 PATCH 稳定 850ms（与正文体积无关）> 0.4s
            # 阈值，正好踩在这条线上：模型 38 字/秒，卡片只画出 2.3 字/秒，且 reader
            # 越落越远（90 字的回答滞后 35s），stream-json 在管道里堆积到写阻塞后
            # 会反过来把模型真拖慢。取返回后的时间 → 帧间隔 = 阈值 + 单帧耗时，
            # 期间积压的 delta 在下一帧一次性画出。同 on_tool_use / on_status 写法。
            last_push_time = time.time()

    def on_usage(usage: dict):
        final_usage.update(usage)

    def _compact_spent() -> float:
        """这一轮到现在为止压缩上下文用掉的秒数（含还没结束的那一次）。"""
        if pty_warning and pty_warning[2] == "compact":
            return compact_total + (time.time() - pty_warning[1])
        return compact_total

    async def on_status(level: str, label: str):
        nonlocal pty_warning, last_push_time, compact_total, compact_count
        if _stopping():
            return
        if level == "clear" or not label:
            if pty_warning is None:
                return
            if pty_warning[2] == "compact":
                took = time.time() - pty_warning[1]
                compact_total += took
                log(bot.profile.name, "compact", "info", f"上下文压缩结束，用了 {took:.0f}s")
            pty_warning = None
        else:
            if pty_warning and pty_warning[0] == label:
                return  # 同一 label 不刷计时
            if pty_warning and pty_warning[2] == "compact":
                compact_total += time.time() - pty_warning[1]  # 被别的状态顶掉，先结账
            pty_warning = (label, time.time(), level)
            if level == "compact":
                compact_count += 1
                log(bot.profile.name, "compact", "info", "CLI 开始压缩上下文")
            else:
                log(bot.profile.name, "pty", "warn", f"PTY 抓到 API 异常: {label}")
        await push_live()
        last_push_time = time.time()

    async def _heartbeat():
        nonlocal last_push_time
        try:
            while True:
                await asyncio.sleep(1.0)
                if run_finished or _stopping():
                    return
                if time.time() - last_push_time >= 1.5:
                    await push_live()
                    last_push_time = time.time()
        except asyncio.CancelledError:
            pass

    heartbeat_task = asyncio.create_task(_heartbeat())

    # ── 运行中插话（claude print 后端 + CLAUDE_PRINT_STREAM_INPUT / codex app-server / pi rpc）──
    # 一个进程可能跑好几轮（插话没赶上工具间隙 / 被 ! 打断改道），每轮的最终文本都收着，
    # 收尾时一起展示，别让前一轮的完整回答被挤进「过程」区截掉。
    turn_results: list[str] = []
    if adopt:
        turn_results.extend(str(x) for x in (_adopt_display.get("turn_results") or []))
    cur_input = None  # 这次 run_agent 拿到的 RunInput（进程意外退出时从它取没送达的插话）

    def _display_snapshot() -> dict:
        """热重启交接：卡片当前的展示状态（同步、可 JSON 化）。"""
        return {
            "accumulated": accumulated,
            "tool_history": list(tool_history),
            "tool_full": list(tool_full),
            "tool_idents": [list(x) for x in tool_idents],
            "running_tools": [[key, row, since] for key, (row, since) in running_tools.items()],
            "ask_options": [list(x) for x in ask_options],
            "plan_exited": plan_exited,
            "final_usage": dict(final_usage),
            "turn_results": list(turn_results),
            "run_t0": run_t0,
            "start_ts": start_ts,
            "first_output_ts": first_output_ts,
            "current_tool": list(current_tool) if current_tool else None,
            # 正压到一半的那次：时间先算到这一刻；次数不算，接管后 runner 会补报一次再加上
            "compact_s": _compact_spent(),
            "compact_n": compact_count - (1 if pty_warning and pty_warning[2] == "compact" else 0),
        }

    active_run.hot_display = _display_snapshot

    async def _on_turn_result(final: str):
        nonlocal current_tool, tools_done_at, legacy_row
        # 中断改道时，Codex 可能直接发 turn/completed，没有逐个补 item/completed。
        # 同一进程的下一轮不能再显示已中断的工具在计时。
        if running_tools or legacy_row is not None:
            running_tools.clear()
            legacy_row = None
            current_tool = None
            tools_done_at = 0.0
        final = (final or "").strip()
        if final:
            turn_results.append(final)

    def _attach_input(run_input):
        nonlocal cur_input
        cur_input = run_input
        run_input.on_turn_result = _on_turn_result
        active_run.input = run_input

    async def _mark_injection(preview: str, steer: bool):
        """在卡片上标出插话的位置（插进正在跑的进程那一刻）。"""
        nonlocal accumulated, last_push_time
        if _stopping():
            return
        label = "⏹ **打断，改为**" if steer else "📩 **插话**"
        accumulated += f"\n\n{label}：{preview}\n\n"
        await push_live()
        last_push_time = time.time()

    active_run.on_inject = _mark_injection

    # ── AskUserQuestion → 提问卡（见 ask_user.py）────────────────────────
    from claude_runner import ask_user_supported

    ask_enabled = (
        (session.runner or bot.profile.runner or "claude").strip().lower() == "claude"
        and not getattr(bot.profile, "is_telegram", False)
        and ask_user_supported(session.permission_mode, None)
    )

    async def on_ask_user(inp: dict) -> dict | None:
        nonlocal accumulated, last_output_ts, last_push_time
        questions = ask_user.normalize_questions(inp)
        if not questions or _stopping():
            return None
        ask = ask_user.create(questions, user_id=user_id, chat_id=chat_id, profile=bot.profile.name)
        q_card, q_text = ask_user.question_card(ask), ask_user.question_text(ask)
        try:
            if is_group and notify_msg_id:
                ask.card_msg_id = await bot.feishu.reply_rich_card(notify_msg_id, q_card, q_text)
            else:
                ask.card_msg_id = await bot.feishu.send_rich_card_to_user(user_id, q_card, q_text)
        except Exception as e:
            log(bot.profile.name, "ask", "error", f"提问卡发送失败: {_err_desc(e)}")
            ask_user.discard(ask.ask_id)
            return None
        log(bot.profile.name, "ask", "info", f"AskUserQuestion → 提问卡 {ask.card_msg_id[:14]} 共 {len(questions)} 题")
        active_run.pending_ask = ask.ask_id
        accumulated += "\n\n❓ **等你回答**（问题在下面那张卡片里，也可以直接在话题里打字回答）\n\n"
        last_output_ts = time.time()
        await push_live()
        last_push_time = time.time()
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
            active_run.pending_ask = ""
            if answers is None:
                try:
                    card, text = ask_user.expired_card(ask, reason or "⌛ 这个问题失效了。")
                    await bot.feishu.update_card(ask.card_msg_id, text, card=card)
                except Exception as e:
                    log(bot.profile.name, "ask", "warn", f"提问卡标失效失败: {_err_desc(e)}")
        if answers is None:
            log(bot.profile.name, "ask", "info", "提问超时没人回答，回 deny 让模型改用文字问")
            return None
        try:
            card, text = ask_user.answered_card(ask, answers)
            await bot.feishu.update_card(ask.card_msg_id, text, card=card)
        except Exception as e:
            log(bot.profile.name, "ask", "warn", f"提问卡标已回答失败: {_err_desc(e)}")
        log(
            bot.profile.name,
            "ask",
            "info",
            f"提问已回答 via={ask.answered_via} {ask_user.answers_brief(answers, 60)!r}",
        )
        accumulated += f"✅ **你的回答：** {ask_user.answers_brief(answers, 200)}\n\n"
        last_output_ts = time.time()
        await push_live()
        last_push_time = time.time()
        return answers

    async def _mark_note(note: str):
        nonlocal accumulated, last_push_time
        if _stopping():
            return
        accumulated += f"\n\n{note}\n\n"
        await push_live()
        last_push_time = time.time()

    active_run.on_note = _mark_note

    # 本轮消息 id / 提问者写在用户消息最前面（system prompt 里不放每轮都变的字段）
    # 透传给 CLI 的内置命令（/compact /goal …）必须在消息最开头，否则 -p 当普通文字
    claude_msg = (
        text if is_builtin_passthrough(text) else (_turn_header(notify_msg_id, user_id, thread_id=thread_id) + text)
    )
    # 外层 try/finally 让 active_run 的生命周期对齐 lock —— 后处理（卡片 patch、发✅、
    # 写 session）期间 lock 仍然 held，active_run 也必须仍可被 /stop 找到，否则会出现
    # "队列说在跑、/stop 说没在跑" 的死区。
    try:
        # ── Hung 自动重试 ───────────────────────────────────────
        # 只对 claude_pty 抛的 "Claude 客户端疑似 hung" RuntimeError 重试；
        # 其他错误（wall-clock、JSON、API key、orphan resume 等）一律不重试。
        # 写操作 skill 跳过 retry，防止 double-write。
        # max=1，硬编码；冷却 10s 让 TLS pool / claude 子进程释放。
        _AUTO_RETRY_MAX = 1
        _HUNG_MARKER = "客户端疑似 hung"
        _COOLDOWN_SECONDS = 10
        # 上游中断续跑预算（次数 env 可调，冷却见模块常量 _STALL_COOLDOWNS）
        _stall_max = _env_int("CC_LARK_STALL_RETRY_MAX", _STALL_RETRY_MAX_DEFAULT)
        retry_count = 0
        stall_count = 0
        safeguards_switched = False
        limit_walled: set[str] = set()  # 本轮撞过用量墙的号，不再切回去（防来回切）
        limit_attempts = 0  # 本轮用量墙切号次数，上限 _LIMIT_SWITCH_MAX
        auth_switched = False  # 凭证失效紧急切账户，一轮只切一次
        limit_info: dict = {}  # 切换探测结果（含当前账户 5h 重置时刻）
        codex_model_switched = False  # codex 模型被拒 → fallback，一轮只换一次
        last_exc: Exception | None = None
        success = False
        full_text = ""
        new_session_id = ""
        used_fresh_session_fallback = False
        # 热重启接管：只有第一次调 runner 挂回旧进程，之后的重试 / 续跑都是新进程
        adopt_runner: dict | None = (adopt or {}).get("runner") or None

        try:
            while True:
                # 上一个进程意外退出（续跑 / 切号 / 降级重试）时，已经插进去但模型还没
                # 开始处理的话会跟着进程一起没了——补在这次的消息后面。
                if adopt_runner is None:
                    running_tools.clear()  # 新进程不能继承上一次失败尝试的未完成调用
                prev_input, cur_input = cur_input, None
                active_run.input = None
                if prev_input is not None:
                    turn_results.clear()  # 和重试分支清 accumulated 对齐：卡片从续跑那轮重新画
                lost = prev_input.undelivered() if prev_input is not None else []
                if lost:
                    claude_msg += _undelivered_block(lost)
                    log(bot.profile.name, "inject", "info", f"进程重启，补发 {len(lost)} 条未送达的插话")
                try:
                    # 一轮只写一行（以前"开始调用..."和"开始调用 runner=..."各写一行，纯重复）
                    if retry_count == 0:
                        log(
                            bot.profile.name, "agent", "info", f"开始调用 runner={session.runner} model={session.model}"
                        )
                    else:
                        log(
                            bot.profile.name,
                            "agent",
                            "info",
                            f"重试调用 ({retry_count}/{_AUTO_RETRY_MAX}) runner={session.runner} model={session.model}",
                        )
                    _adopt_now, adopt_runner = adopt_runner, None
                    if _adopt_now:
                        log(
                            bot.profile.name,
                            "hot",
                            "info",
                            f"接管热重启前的 {_adopt_now.get('kind')} 进程 "
                            f"chat={chat_id[:24]} dir={os.path.basename(str(_adopt_now.get('host_dir')))}",
                        )
                    full_text, new_session_id, used_fresh_session_fallback = await run_agent(
                        profile=bot.profile,
                        runner=session.runner,
                        message=claude_msg,
                        session_id=session.session_id,
                        model=session.model,
                        effort=getattr(session, "effort", None),
                        cwd=session.cwd,
                        permission_mode=session.permission_mode,
                        on_text_chunk=on_text_chunk,
                        on_tool_use=on_tool_use,
                        on_process_start=lambda proc: bot.active_runs.attach_process(user_id, chat_id, proc),
                        on_usage=on_usage,
                        on_status=on_status,
                        should_stop=_stopping,
                        append_system_prompt=append_system_prompt or None,
                        wake_context=wake_context,
                        on_input_ready=_attach_input,
                        **({"on_ask_user": on_ask_user} if ask_enabled else {}),
                        **({"adopt": _adopt_now} if _adopt_now else {}),
                    )
                    # /stop 或 /restart 已接管最终卡片；runner 被 TERM 后即使带着
                    # partial output“成功”返回，也不能再把中断提示覆盖成结果 + ✅。
                    if active_run.stop_requested:
                        return
                    log(bot.profile.name, "agent", "info", f"完成 runner={session.runner} session={new_session_id}")
                    success = True
                    break
                except Exception as e:
                    # 先杀心跳——无论后续 retry 还是 ❌，都要先让心跳停，再 update_card，
                    # 否则下一次心跳 push 会把 "🔄 重试中" 或 "❌" 覆盖回"进行中"画面。
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except (asyncio.CancelledError, Exception):
                        pass

                    if active_run.stop_requested:
                        return

                    is_hung = isinstance(e, RuntimeError) and _HUNG_MARKER in str(e)
                    is_stall = isinstance(e, RuntimeError) and getattr(e, "cc_retryable_resume", False) is True
                    # 用原始用户诉求判定（claude_msg 在续跑后已被换成「继续」提示，
                    # 拿它判会让第二次续跑误判成非写操作场景）
                    blacklisted = _is_write_op_context(text, tool_history)

                    # 上游中断 / 服务端瞬时错误：崩溃前的 session 干净可 --resume，
                    # 直接 resume 同一会话、用「继续」提示补全被截断的最终回复即可恢复
                    # （不像 hung 那样服务端 state 已脏、必须清 session 走 fresh）。
                    # 写操作场景不再直接放弃——有 session 可 resume 时用「先核实再继续」
                    # 的提示续跑（同一会话看得到自己已做过什么，比停在半路更可控）；
                    # 只有连 session 都没有、只能原样重发时才跳过，避免 double-write。
                    resumable = getattr(e, "cc_session_id", None) or session.session_id

                    # ── safeguards 拦截 → 不重试，自动降级模型续跑 ──
                    # 同一模型重发必然再被拦（is_fatal_error_text 已把它挡在 stall
                    # 重试外）。切到降级模型 resume 同一 session 接着跑；override 落
                    # 盘（不动 session），本对话后续轮次也用降级模型，避免复撞。
                    # 一轮只切一次：切完仍被拦（降级模型也拦）就交回用户。
                    is_safeguards = is_safeguards_error_text(str(e))
                    fallback_model = _safeguards_fallback_model()
                    if (
                        is_safeguards
                        and not safeguards_switched
                        and (session.model or "") != fallback_model
                        and (resumable or not blacklisted)
                    ):
                        safeguards_switched = True
                        old_model = session.model
                        session.model = fallback_model
                        if resumable:
                            session.session_id = resumable
                            claude_msg = _SAFEGUARDS_RESUME_NUDGE_WRITE if blacklisted else _SAFEGUARDS_RESUME_NUDGE
                        else:
                            # 首轮就被拦、连 session 都没有：原样重发用户诉求
                            claude_msg = text
                        try:
                            await bot.store.set_model_override(user_id, chat_id, fallback_model)
                        except Exception:
                            pass
                        log(
                            bot.profile.name,
                            "claude",
                            "warn",
                            f"safeguards 拦截，不重试，模型 {old_model} → "
                            f"{fallback_model} 续跑 "
                            f"session={(resumable or 'fresh')[:8]} "
                            f"write_op={blacklisted}",
                        )
                        notice = (
                            f"⚠️ 本条消息被 `{old_model}` 的 safeguards 拦截"
                            f"（重试无益），已自动切换模型为 `{fallback_model}` "
                            f"继续本任务（本对话后续也用它，/model default 可恢复）。"
                        )
                        # 清掉被拦那轮流式出来的残片（可能含 CLI 的 "API Error…"
                        # 文本），让降级续跑后的卡片只显示恢复出来的完整回复。
                        accumulated = ""
                        await push(f"🔄 {notice}")
                        # 卡片会被后续流式内容覆盖，额外发一条独立消息显式告知
                        try:
                            if is_group and notify_msg_id:
                                await bot.feishu.reply_text(notify_msg_id, notice)
                            else:
                                await bot.feishu.send_text_to_user(user_id, notice)
                        except Exception:
                            pass
                        if active_run.stop_requested:
                            return
                        last_output_ts = time.time()
                        last_push_time = 0.0
                        start_ts = time.time()
                        current_tool = None
                        pty_warning = None
                        heartbeat_task = asyncio.create_task(_heartbeat())
                        continue

                    # ── Claude Max 用量墙 → 紧急切账户 + resume 续跑 ──
                    is_rate_limit = _is_rate_limit_error(e)
                    is_auth_fail = not is_rate_limit and _is_auth_failure_error(e) and not _account_pool_pinned(bot)
                    # 撞墙那次 spawn 实际用的号。任务跑了一阵，池里选中的号可能早被别的任务 /
                    # 手动切过了；撞墙的是它，不是池里现在那个（12-04 token6→token4 回切事故）。
                    run_acct = str(getattr(e, "cc_account", "") or "")
                    run_tier = str(getattr(e, "cc_tier", "") or "")
                    limit_ok = (
                        is_rate_limit
                        and limit_attempts < _LIMIT_SWITCH_MAX
                        and run_acct not in limit_walled
                        and (run_acct or limit_attempts == 0)  # 认不出是哪个号：只切一次
                    )
                    if (
                        (limit_ok and _env_flag("ACCOUNT_SWITCH_ON_LIMIT"))
                        or (is_auth_fail and not auth_switched and _env_flag("ACCOUNT_SWITCH_ON_AUTH_FAIL"))
                    ) and (session.runner or "claude").lower() == "claude":
                        walled_before = tuple(sorted(limit_walled))
                        if is_rate_limit:
                            limit_attempts += 1
                            if run_acct:
                                limit_walled.add(run_acct)
                        else:
                            auth_switched = True
                        if _account_pool_pinned(bot) and not _env_token_pool_switchable():
                            await push(
                                "🔁 撞到 Claude Max 用量墙；凭证被 env 钉死（账户池不生效），正在探测配额恢复时刻…"
                            )
                        else:
                            await push(
                                "🔁 撞到 Claude Max 用量墙，正在探测其他账户额度…"
                                if is_rate_limit
                                else "🔁 当前账户凭证已失效（token 被顶掉 / 吊销），正在探测其他账户…"
                            )
                        try:
                            limit_info = await asyncio.to_thread(
                                _emergency_account_switch, run_acct, walled_before if is_rate_limit else (), run_tier
                            )
                        except Exception as sw_err:
                            limit_info = {"switched": None, "reason": f"{type(sw_err).__name__}: {sw_err}"}
                        target = limit_info.get("switched")
                        if target:
                            if resumable:
                                session.session_id = resumable
                                if is_rate_limit:
                                    claude_msg = _LIMIT_RESUME_NUDGE_WRITE if blacklisted else _LIMIT_RESUME_NUDGE
                                else:
                                    claude_msg = _AUTH_RESUME_NUDGE_WRITE if blacklisted else _AUTH_RESUME_NUDGE
                            else:
                                claude_msg = _turn_header(notify_msg_id, user_id, thread_id=thread_id) + text
                            kept = bool(limit_info.get("kept"))
                            log(
                                bot.profile.name,
                                "limit" if is_rate_limit else "auth",
                                "warn",
                                f"{'用量墙' if is_rate_limit else '凭证失效'}："
                                f"账户 {limit_info.get('from') or '?'} → {target}"
                                f"{'（池里已经是它，没切）' if kept else ''}"
                                f"（{limit_info.get('reason')}），续跑 "
                                f"session={(resumable or 'fresh')[:8]} write_op={blacklisted}",
                            )
                            src = limit_info.get("from") or "?"
                            # token 池分档时只切了撞墙的那一档，Fable 档的要写明
                            tier_tag = "Fable 档" if limit_info.get("tier") == "fable" else ""
                            what = f"撞到 Claude Max 用量墙（{_limit_detail(e)}）" if is_rate_limit else "凭证已失效"
                            notice = (
                                (
                                    # 池里选中的号早就不是撞墙那个了（别的任务 / 手动切过），没动池子
                                    f"🔁 账户 `{src}` {what}；{tier_tag}现在用的已经是 `{target}`"
                                    f"（{limit_info.get('reason')}），不用再切号，直接续跑本任务。"
                                )
                                if kept
                                else (
                                    f"🔁 账户 `{src}` 撞到 Claude Max 用量墙"
                                    f"（{_limit_detail(e)}），{tier_tag}已自动切到 `{target}`"
                                    f"（{limit_info.get('reason')}）并续跑本任务。"
                                    if is_rate_limit
                                    else f"🔁 账户 `{limit_info.get('from') or '?'}` 凭证已失效"
                                    f"（{_format_run_error(e)[:120]}），已自动切到 `{target}`"
                                    f"（{limit_info.get('reason')}）并续跑本任务。"
                                    "\n凭证是两台机器共用同一批订阅号被顶掉的，跑 `~/bin/cc-acct-sync` 可把死掉那份补回来。"
                                )
                            )
                            accumulated = ""
                            # 话题里只在运行卡片上闪一下（续跑的输出会盖掉），不另发消息；
                            # 通报私聊 owner 一条，同一次切号的其他任务不重复发。
                            await push(f"🔄 {notice}")
                            cause = "limit" if is_rate_limit else "auth"
                            dm = notice.replace("本任务", "受影响的任务", 1)
                            await _notify_owner_account_switch(
                                bot, f"{cause}:{limit_info.get('tier') or ''}:{src}->{target}", dm
                            )
                            if active_run.stop_requested:
                                return
                            last_output_ts = time.time()
                            last_push_time = 0.0
                            start_ts = time.time()
                            current_tool = None
                            pty_warning = None
                            heartbeat_task = asyncio.create_task(_heartbeat())
                            continue
                        log(
                            bot.profile.name,
                            "limit" if is_rate_limit else "auth",
                            "warn",
                            f"{'用量墙' if is_rate_limit else '凭证失效'}但无法切换账户："
                            f"{limit_info.get('reason') or '未知'}",
                        )

                    # ── codex：撞 ChatGPT 额度墙 → 换已存的另一个 codex 号续跑 ──
                    codex_run_acct = str(getattr(e, "cc_account", "") or "")
                    if (
                        (session.runner or "").lower() == "codex"
                        and _is_codex_usage_limit(e)
                        and limit_attempts < _LIMIT_SWITCH_MAX
                        and codex_run_acct not in limit_walled
                    ):
                        walled_before = tuple(sorted(limit_walled))
                        limit_attempts += 1
                        if codex_run_acct:
                            limit_walled.add(codex_run_acct)
                        try:
                            limit_info = await asyncio.to_thread(_codex_emergency_switch, codex_run_acct, walled_before)
                        except Exception as sw_err:
                            limit_info = {"switched": None, "reason": type(sw_err).__name__}
                        target = limit_info.get("switched")
                        if target:
                            src = limit_info.get("from") or codex_run_acct or "?"
                            if limit_info.get("from"):
                                limit_walled.add(limit_info["from"])
                            partial_sid = getattr(e, "cc_session_id", None)
                            if partial_sid:
                                # 跑到一半撞的墙：同一 thread 用「继续」提示续上
                                session.session_id = partial_sid
                                claude_msg = (
                                    _CODEX_LIMIT_RESUME_NUDGE_WRITE if blacklisted else _CODEX_LIMIT_RESUME_NUDGE
                                )
                            else:
                                # 一开口就被拒、什么都没做：沿用 session 原样重发
                                claude_msg = _turn_header(notify_msg_id, user_id, thread_id=thread_id) + text
                            kept = bool(limit_info.get("kept"))
                            log(
                                bot.profile.name,
                                "limit",
                                "warn",
                                f"codex 额度墙：账号 {src} → {target}"
                                f"{'（已经是它，没切）' if kept else ''}"
                                f"（{limit_info.get('reason')}），续跑 "
                                f"session={(session.session_id or 'fresh')[:8]} write_op={blacklisted}",
                            )
                            notice = (
                                f"🔁 codex 账号 `{src}` 额度用完；现在用的已经是 `{target}`，直接续跑本任务。"
                                if kept
                                else f"🔁 codex 账号 `{src}` 额度用完，已自动切到 `{target}`"
                                f"（{limit_info.get('reason')}）并续跑本任务。"
                                "本机所有 codex bot 共用这份登录，一起切过去了。"
                            )
                            accumulated = ""
                            await push(f"🔄 {notice}")
                            await _notify_owner_account_switch(
                                bot, f"codex-limit:{src}->{target}", notice.replace("本任务", "受影响的任务", 1)
                            )
                            if active_run.stop_requested:
                                return
                            last_output_ts = time.time()
                            last_push_time = 0.0
                            start_ts = time.time()
                            current_tool = None
                            pty_warning = None
                            heartbeat_task = asyncio.create_task(_heartbeat())
                            continue
                        log(
                            bot.profile.name,
                            "limit",
                            "warn",
                            f"codex 额度墙但没法切号：{limit_info.get('reason') or '未知'}",
                        )

                    # ── codex：模型被当前账户拒绝 → 换 fallback 模型原样重发 ──
                    if (
                        _is_codex_model_unsupported(e)
                        and not codex_model_switched
                        and (session.runner or "").lower() == "codex"
                    ):
                        fallback = _codex_fallback_model()
                        if fallback and fallback != (session.model or ""):
                            codex_model_switched = True
                            old_model = session.model
                            session.model = fallback
                            # 请求在第一步就被拒、什么都没做：原样重发（沿用 session）
                            claude_msg = _turn_header(notify_msg_id, user_id, thread_id=thread_id) + text
                            log(
                                bot.profile.name,
                                "codex",
                                "warn",
                                f"模型 {old_model} 被拒（{str(e)[:120]}），本轮改用 {fallback} 重发",
                            )
                            notice = (
                                f"⚠️ 模型 `{old_model}` 被 Codex 拒绝（{_format_run_error(e)[:140]}），"
                                f"本轮自动改用 `{fallback}` 重跑；下一轮仍按原模型试。"
                            )
                            accumulated = ""
                            await push(f"🔄 {notice}")
                            try:
                                if is_group and notify_msg_id:
                                    await bot.feishu.reply_text(notify_msg_id, notice)
                                else:
                                    await bot.feishu.send_text_to_user(user_id, notice)
                            except Exception:
                                pass
                            if active_run.stop_requested:
                                return
                            last_output_ts = time.time()
                            last_push_time = 0.0
                            start_ts = time.time()
                            current_tool = None
                            pty_warning = None
                            heartbeat_task = asyncio.create_task(_heartbeat())
                            continue

                    if is_stall and stall_count < _stall_max and (resumable or not blacklisted):
                        stall_count += 1
                        if resumable:
                            session.session_id = resumable
                            claude_msg = _STALL_RESUME_NUDGE_WRITE if blacklisted else _STALL_RESUME_NUDGE
                        else:
                            # 无 session 可 resume（首轮就断在建会话前）：原样重发用户诉求
                            claude_msg = text
                        _cds = _STALL_COOLDOWNS or (_COOLDOWN_SECONDS,)
                        cooldown = _cds[min(stall_count - 1, len(_cds) - 1)]
                        log(
                            bot.profile.name,
                            "claude",
                            "warn",
                            f"上游中断，{cooldown}s 后自动续跑 "
                            f"({stall_count}/{_stall_max}) "
                            f"session={(resumable or 'fresh')[:8]} "
                            f"write_op={blacklisted}",
                        )
                        # 清掉被中断那轮流式出来的残片（可能含半截回答或 CLI 的
                        # "API Error…" 文本），让续跑后的卡片只显示恢复出来的完整回复。
                        accumulated = ""
                        await push(f"🔄 上游响应中断，{cooldown}s 后自动续跑 ({stall_count}/{_stall_max})...")
                        await asyncio.sleep(cooldown)
                        if active_run.stop_requested:
                            return
                        last_output_ts = time.time()
                        last_push_time = 0.0
                        start_ts = time.time()
                        current_tool = None
                        pty_warning = None
                        heartbeat_task = asyncio.create_task(_heartbeat())
                        continue

                    can_retry = is_hung and retry_count < _AUTO_RETRY_MAX and not blacklisted

                    if can_retry:
                        retry_count += 1
                        log(
                            bot.profile.name,
                            "claude",
                            "warn",
                            f"hung 检测，{_COOLDOWN_SECONDS}s 后自动重试 ({retry_count}/{_AUTO_RETRY_MAX})",
                        )
                        # 死循环防御：旧 session_id 在 Claude 服务端大概率已经 dirty
                        # （上轮 hung 时 API request 发到一半卡死），同一个 id 再 resume
                        # 必然撞同一个坑。强制清掉，下一轮 run_claude 走 fresh session。
                        # claude_pty 内部也有同样的 fresh-fallback 兜底，这里是双保险。
                        if session.session_id:
                            log(
                                bot.profile.name,
                                "claude",
                                "warn",
                                f"清掉 hung session={session.session_id[:8]}，下一轮 fresh",
                            )
                            session.session_id = None
                        await push(
                            f"🔄 检测到 client hung，{_COOLDOWN_SECONDS}s 冷却后自动重试 "
                            f"({retry_count}/{_AUTO_RETRY_MAX})..."
                        )
                        await asyncio.sleep(_COOLDOWN_SECONDS)
                        if active_run.stop_requested:
                            return
                        # 重置心跳计时（否则下一轮一启动就报"无输出 N min"）
                        last_output_ts = time.time()
                        last_push_time = 0.0
                        start_ts = time.time()
                        current_tool = None
                        pty_warning = None
                        heartbeat_task = asyncio.create_task(_heartbeat())
                        continue

                    if is_hung and blacklisted and retry_count == 0:
                        log(bot.profile.name, "claude", "warn", "hung 但本轮涉及写操作 skill，跳过 auto-retry")
                    if is_stall and stall_count >= _stall_max:
                        log(bot.profile.name, "claude", "warn", f"上游中断已自动续跑 {stall_count} 次仍失败，交回用户")
                    elif is_stall and blacklisted and not resumable:
                        log(
                            bot.profile.name,
                            "claude",
                            "warn",
                            "上游中断但无可 resume 的 session 且涉及写操作，跳过自动续跑",
                        )
                    log(bot.profile.name, "claude", "error", f"运行失败: {type(e).__name__}: {e}")
                    traceback.print_exc()
                    last_exc = e
                    break
        finally:
            # 成功/失败路径统一：先等心跳协程完全退出再动最终卡片。只 cancel 不 await
            # 的话，一个 in-flight 的心跳 push（HTTP 已发出）可能在最终内容之后落地，
            # 把 ✅/❌ 覆盖回"进行中"画面（错误路径此前修过同款竞态，这里补齐成功路径）。
            run_finished = True  # 先置闸门，再 cancel：两条路谁先生效都行
            if not heartbeat_task.done():
                heartbeat_task.cancel()
            try:
                await heartbeat_task
            except (asyncio.CancelledError, Exception):
                pass
            log(
                bot.profile.name,
                "card",
                "info",
                f"心跳已停，开始收尾 success={success} 耗时={time.time() - start_ts:.0f}s",
            )
            _record_run_metrics(
                bot,
                chat_id=chat_id,
                session=session,
                run_t0=run_t0,
                first_output_ts=first_output_ts,
                success=success,
                usage=final_usage,
                retries=retry_count + stall_count,
                error=None if success else last_exc,
                stopped=_stopping(),
                adopted=bool(adopt),
                wake=_is_wake_turn(text, preview_text),
                session_id=new_session_id or getattr(last_exc, "cc_session_id", None) or "",
                effort=card_effort,
                limit_hits=limit_attempts,
                compact_s=_compact_spent(),
                compact_n=compact_count,
            )

        if not success:
            # claude_pty 撞用量上限 / API 错误时，会把崩溃前的 session id 挂在异常上
            # （cc_session_id）。这个 session 的 JSONL 完整、可 --resume，必须存进 store，
            # 否则用户下一轮"继续"会 fresh 一个空 session，整段上下文丢失。
            # watchdog hung 的异常不带这个属性（其服务端 conversation state 已脏，
            # 故意不复用，见上方 hung-retry 分支清掉 session.session_id 的逻辑）。
            resumable_sid = getattr(last_exc, "cc_session_id", None)
            if resumable_sid:
                try:
                    await bot.store.on_agent_response(user_id, chat_id, resumable_sid, preview_text or text)
                    log(
                        bot.profile.name,
                        "claude",
                        "info",
                        f"崩溃前 session={resumable_sid[:8]} 已保存，下一轮『继续』可 resume",
                    )
                except Exception:
                    pass
            clean = _format_run_error(last_exc)
            lost = cur_input.undelivered() if cur_input is not None else []
            attempts = retry_count + stall_count
            err_brief = f"❌ 自动重试 {attempts} 次后仍失败：{clean}" if attempts > 0 else f"❌ Agent 执行出错：{clean}"
            incomplete = isinstance(last_exc, IncompleteTaskError)
            if incomplete:
                err_brief = f"⚠️ 任务未完成：{clean}"
            if _is_upstream_content_flag(last_exc):
                err_brief += "\n\n" + _UPSTREAM_CONTENT_FLAG_HINT
            elif is_safeguards_error_text(str(last_exc or "")):
                # safeguards 拦截走到失败卡 = 已自动换过模型仍被拦（或当前就是降级模型）。
                # 发『继续』会用同一会话 + 同一模型重发、必再被拦，别给 resume 的误导提示。
                err_brief += "\n\n" + _SAFEGUARDS_FINAL_HINT
            elif resumable_sid:
                err_brief += (
                    "\n\n💾 上下文已保留，发『继续』即可接着上次进度跑。"
                    if incomplete or not _is_rate_limit_error(last_exc)
                    else "\n\n💾 上下文已保留，配额恢复后发『继续』即可接着上次进度跑。"
                )
            if _is_auth_failure_error(last_exc) and not _account_pool_pinned(bot):
                err_brief += (
                    "\n\n🔑 这是**凭证失效**（不是额度）：两台机器共用同一批订阅号，"
                    "谁刷新对方那份就作废。跑 `~/bin/cc-acct-sync`（skill `claude-account-sync`）"
                    "把活的那份同步回来，或换一个账户再重试。"
                )
            if _is_rate_limit_error(last_exc):
                wake_line = await _schedule_limit_wake(
                    bot, raw_chat_id, thread_id, notify_msg_id, user_id, last_exc, limit_info, text
                )
                if wake_line:
                    err_brief += "\n\n" + wake_line
            # 出错前流式渲染出的内容（工具轨迹 + 部分回答）对用户仍有价值，
            # 不能整卡覆盖成错误信息——保留旧内容，把错误追加在末尾。
            partial_parts = []
            if tool_history:
                partial_parts.append("\n".join(tool_history[-_TOOL_HISTORY_SHOWN:]))
            if accumulated:
                d = accumulated
                if not full_process and len(d) > _MAX_STREAM_DISPLAY:
                    d = "...\n\n" + d[-_MAX_STREAM_DISPLAY:]
                partial_parts.append(d)
            if partial_parts:
                progress_label = (
                    "⚠️ **任务尚未完成**（以上为已执行的进度）"
                    if incomplete
                    else "⚠️ **任务没有执行完，中途报错了**（以上为出错前的进度）"
                )
                err_card = "\n\n".join(partial_parts) + f"\n\n---\n\n{progress_label}\n\n" + err_brief
            else:
                err_card = err_brief
            lost_block = ""
            if lost:
                lost_block = "\n\n📭 任务中途补充的这些话还没来得及处理，需要的话请重发：\n" + "\n".join(
                    f"- {_short_arg(t.strip(), 60)}" for t in lost
                )
                err_card += lost_block
            # 富卡片版：出错前的工具轨迹 + 半截输出收进折叠面板，报错原因放在明面上
            err_parts = _final_run_parts(
                status="incomplete" if incomplete else "error",
                elapsed=time.time() - run_t0,
                model=session.model or "",
                effort=card_effort,
                tools_full=tool_full,
                process_text=(accumulated[-_MAX_STREAM_DISPLAY:] if accumulated else ""),
                body_md=err_brief + lost_block,
                panel_title="🔍 已执行的进度" if incomplete else "🔍 出错前的进度",
            )
            async with active_run.card_update_lock:
                if _stopping():
                    return
                try:
                    # 终态（报错）卡同样走确认写，防止停在流式快照（见 update_card_final）。
                    if full_process:
                        await publish_full_display(
                            bot.feishu,
                            err_card,
                            card_id=card_msg_id,
                            reply_to=notify_msg_id if is_group else None,
                            user_id=user_id,
                            stopped=_stopping,
                        )
                    else:
                        await bot.feishu.update_card_final(card_msg_id, err_card, card=_assemble(err_parts))
                except Exception:
                    pass
                if _stopping():
                    return
                # 流式卡若开着，关掉它恢复交互（非流式/未登记则 no-op，且永不抛）
                await bot.feishu.finalize_streaming_card(card_msg_id)
                if _stopping():
                    return
                # 卡片是 in-place patch，不会触发 Lark 新消息通知。异常退出时额外发一条
                # 独立 ❌ 短消息，与成功路径下的独立 ✅ 对齐。
                err_notify = "❌ 异常退出" + (f"（已自动重试 {retry_count} 次）" if retry_count > 0 else "")
                if incomplete:
                    err_notify = "⚠️ 任务未完成，自动续跑已停止（详情见卡片）"
                elif isinstance(last_exc, ClaudeConfigError):
                    err_notify = "❌ Claude 配置解析失败，请在修复后重发原消息。"
                try:
                    if is_group and notify_msg_id:
                        await bot.feishu.reply_text(notify_msg_id, err_notify)
                    else:
                        await bot.feishu.send_text_to_user(user_id, err_notify)
                except Exception:
                    pass
            return

        # 收尾卡片 = 中间过程（去掉工具执行行）+ 分隔 + 最终产出。process 为空
        # （单段自包含回复）时退回只显示干净结论，不给简单回答强加过程区。
        if len(turn_results) > 1:
            process_text, result_text = _compose_multi_turn(accumulated, turn_results)
            full_text = result_text
        else:
            process_text, result_text = _split_process_and_result(accumulated, full_text)
        process_text = _strip_fake_usage_footer(process_text)
        result_text = _strip_fake_usage_footer(result_text)
        final = result_text or "（无输出）"
        # 选项只从最终产出里认，别被过程叙述里的候选文本污染。
        options = _extract_options(result_text) or ask_options
        if process_text:
            if not full_process and len(process_text) > _MAX_STREAM_DISPLAY:
                process_text = "…（过程较长，仅显示末段）\n\n" + process_text[-_MAX_STREAM_DISPLAY:]
            final = f"🔍 **过程**\n\n{process_text}\n\n---\n\n📌 **最终结论**\n\n{result_text}"
        if used_fresh_session_fallback:
            final = "⚠️ 无法接续上一轮会话（resume 失败），已自动开新会话继续——之前的上下文没有带过来。\n\n" + final
        footer = _format_usage_footer(final_usage, session.model)
        compact_note = _compact_footer_note(compact_count, _compact_spent(), time.time() - run_t0)
        if footer and compact_note:
            footer = f"{footer} · {compact_note}"
        if footer:
            final = f"{final}\n\n{footer}"
        # 富卡片版：「过程」（完整工具轨迹 + 中间叙述）收进折叠面板，结论放明面上
        if used_fresh_session_fallback:
            result_md = "⚠️ 无法接续上一轮会话（resume 失败），已自动开新会话继续——之前的上下文没有带过来。\n\n" + (
                result_text or "（无输出）"
            )
        else:
            result_md = result_text or "（无输出）"
        final_parts = _final_run_parts(
            status="done",
            elapsed=time.time() - run_t0,
            model=session.model or "",
            effort=card_effort,
            tools_full=tool_full,
            process_text=process_text,
            body_md=result_md,
            footer_md=footer,
        )
        card_patched = False
        async with active_run.card_update_lock:
            if _stopping():
                return
            try:
                if full_process:
                    buttons = [
                        {
                            "text": display,
                            "value": {"reply": value, "cid": chat_id, "profile": bot.profile.name, "_cc_uid": user_id},
                        }
                        for display, value in options
                    ]
                    card_patched = await publish_full_display(
                        bot.feishu,
                        final,
                        card_id=card_msg_id,
                        reply_to=notify_msg_id if is_group else None,
                        user_id=user_id,
                        stopped=_stopping,
                        buttons=buttons,
                    )
                elif options:
                    buttons = [
                        {
                            "text": display,
                            "value": {"reply": value, "cid": chat_id, "profile": bot.profile.name, "_cc_uid": user_id},
                        }
                        for display, value in options
                    ]
                    short = all(len(b["text"]) <= 10 for b in buttons)
                    # 流式卡：update_card_with_buttons 内部会推最终文本 + 关流式 + 加按钮
                    await bot.feishu.update_card_with_buttons(
                        card_msg_id,
                        final,
                        buttons,
                        flow=short,
                        head=final_parts["head"],
                        summary=final_parts["summary"],
                        lead=final_parts["lead"],
                        body=final_parts["body"],
                    )
                else:
                    # 终态卡走确认写：抗飞书对紧邻两次 patch 的乱序/合并，防止卡片
                    # 停在带 `⏱ 计时` 的流式快照不翻完成态（见 update_card_final）。
                    await bot.feishu.update_card_final(card_msg_id, final, card=_assemble(final_parts))
                    if _stopping():
                        return
                    # 无按钮的流式卡推完最终文本后需手动关流式（非流式则 no-op）
                    await bot.feishu.finalize_streaming_card(card_msg_id)
                if _stopping():
                    return
                if not full_process:
                    card_patched = True
            except Exception as e:
                if _stopping():
                    return
                if card_gone or is_message_gone(e):
                    # 卡片 / 话题被人撤回删除了：用户不想在那儿看到它，别换个地方再发一遍。
                    # 结果照样落 outbox，绝不丢。
                    log(bot.profile.name, "card", "warn", "卡片已被撤回 / 话题已删除，不回退发送，结果落 outbox")
                    saved = bot.feishu.save_outbox(
                        final,
                        kind="result",
                        error=str(e),
                        meta={
                            "chat_id": chat_id,
                            "user": user_id,
                            "card_msg_id": card_msg_id,
                            "session": new_session_id or "",
                        },
                    )
                    if saved:
                        log(bot.profile.name, "outbox", "info", f"结果已落 outbox: {saved}")
                    fallback_to_text = False
                else:
                    fallback_to_text = True
                    log(bot.profile.name, "card", "error", f"卡片更新失败，回退发文本: {e}")
                    # 卡片更新失败时流式卡可能仍开着，先收尾
                    await bot.feishu.finalize_streaming_card(card_msg_id)
                if _stopping():
                    return
                try:
                    # 回退发真正的纯文本：卡片多半是渲染 / 体积 / WAF 出的问题，再发一张卡
                    # 大概率同样失败（以前这里是 reply_card，名为「回退发文本」实际又是卡片）
                    if fallback_to_text and is_group and notify_msg_id:
                        await bot.feishu.reply_text(notify_msg_id, final)
                    elif fallback_to_text:
                        await bot.feishu.send_text_to_user(user_id, final)
                except Exception as fallback_err:
                    if _stopping():
                        return
                    log(bot.profile.name, "card", "error", f"文本回退也失败: {fallback_err}")
                    # 卡片 + 文本回退都失败（额度耗尽 / 渲染故障等）：结果落 outbox，绝不丢
                    saved = bot.feishu.save_outbox(
                        final,
                        kind="result",
                        error=str(fallback_err),
                        meta={
                            "chat_id": chat_id,
                            "user": user_id,
                            "card_msg_id": card_msg_id,
                            "session": new_session_id or "",
                        },
                    )
                    if saved:
                        log(bot.profile.name, "outbox", "warn", f"结果已落 outbox: {saved}")

            if card_patched and not _stopping():
                try:
                    if is_group and notify_msg_id:
                        await bot.feishu.reply_text(notify_msg_id, "✅")
                    else:
                        await bot.feishu.send_text_to_user(user_id, "✅")
                except Exception:
                    pass
            log(
                bot.profile.name,
                "card",
                "info",
                f"收尾完成 patched={card_patched} 总耗时={time.time() - start_ts:.0f}s",
            )

        if _stopping():
            return

        if new_session_id:
            await bot.store.on_agent_response(
                user_id, chat_id, new_session_id, preview_text or text, usage=final_usage or None
            )

        if _stopping():
            return

        if plan_exited and session.permission_mode == "plan":
            log(bot.profile.name, "plan", "info", "ExitPlanMode 检测到，切换为 bypassPermissions")
            await bot.store.set_permission_mode(user_id, chat_id, "bypassPermissions")
            if _stopping():
                return
            try:
                notice = "🚀 已退出规划模式，发送任意消息开始执行。"
                if is_group and notify_msg_id:
                    await bot.feishu.reply_text(notify_msg_id, notice)
                else:
                    await bot.feishu.send_text_to_user(user_id, notice)
            except Exception:
                pass

        # 把本轮最终响应文本作为返回值交回（成功路径）。dispatch_task 的子会话靠它把结果
        # **内联**进给主 agent 的唤醒消息——不必再 read_thread（而 read_thread 受 Lark
        # interactive 卡"初始快照"限制，本来也拿不到子的最终答案文本）。错误路径上面已 return（→None）。
        return _strip_fake_usage_footer(full_text)
    finally:
        active_run.input = None
        active_run.on_inject = None
        active_run.on_note = None
        _drop_resume(bot, active_run)
        bot.active_runs.clear_run(user_id, chat_id, active_run)


async def _process_message(
    bot: BotInstance,
    user_id: str,
    chat_id: str,
    is_group: bool,
    thread_id: str,
    msg,
    trinity_ctx: TrinityContext | None = None,
):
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
            _rmode = _restart_mode_arg(args)
            await _handle_restart_request(
                bot, user_id, is_group, msg.message_id, **({"mode": _rmode} if _rmode else {})
            )
            return
        if cmd == "verify":
            log(tag, "cmd", "info", f"执行 /verify args={args!r}")
            await _handle_verify_command(bot, user_id, chat_id, is_group, thread_id, msg, args)
            return
        log(tag, "cmd", "info", f"执行 {cmd}")
        reply = await handle_command(cmd, args, user_id, chat_id, bot.store, bot=bot)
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
    if is_builtin_passthrough(text):
        log(tag, "thread", "info", "透传内置命令，跳过话题/群聊上下文注入")
    elif thread_id:
        text = await _attach_thread_context(bot, user_id, chat_id, thread_id, msg, text)
        if text is None:
            return
    elif is_group:
        text = await _attach_chat_context(bot, chat_id, msg, text)

    await _start_agent_run(
        bot, user_id, chat_id, is_group, thread_id, msg, text, preview_text, session=session, trinity_ctx=trinity_ctx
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
        snaps = peer_transcripts.snapshot(chat_id, tag, list(_bots.values()))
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
    bot: BotInstance, user_id: str, chat_id: str, thread_id: str, msg, text: str
) -> str | None:
    """把上次读到之后的话题消息（含先发的图片 / 文件）拼到 text 前面，并推进 last_seen。

    返回拼好的正文；None = 已经回了用户提示（拉历史失败又没有正文），不用再跑。
    """
    tag = bot.profile.name
    try:
        last_seen = await bot.store.get_last_seen(user_id, chat_id)
        context_block, ctx_paths, ctx_err = await build_thread_context(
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
            log(tag, "thread", "warn", f"拉取话题历史失败（缺权限？）: {ctx_err}")
            hint = _thread_ctx_error_hint(ctx_err)
            if text.strip():
                text = f"{hint}\n\n【用户说】\n{text}"
            else:
                # 只 @ 没正文，本来就指望历史 → 直接回提示，不浪费一次 runner 调用
                try:
                    await bot.feishu.reply_card(msg.message_id, content=hint, loading=False)
                except Exception:
                    pass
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
            block, paths, err = await build_quoted_context(bot.feishu, parent_id, cli_profile=cli_profile)
        else:
            block, paths, err = await build_chat_context(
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
    trinity_ctx: TrinityContext | None = None,
):
    """开占位卡片、拼系统提示，交给 _run_and_display 跑。调用方须已持有 per-chat lock。"""
    tag = bot.profile.name
    if session is None:
        session = await bot.store.get_current(user_id, chat_id)
    if not text.strip():
        try:
            await bot.feishu.reply_card(
                msg.message_id,
                content="ℹ️ 只 @ 了我但没有正文，也读不到前面的消息。请补一句说明你想做什么。",
                loading=False,
            )
        except Exception:
            pass
        return

    pending_start.set_prompt(text)
    try:
        card_msg_id = await _open_run_card(
            lambda: (
                bot.feishu.reply_card(msg.message_id, loading=True)
                if is_group
                else bot.feishu.send_card_to_user(user_id, loading=True)
            )
        )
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
    lark_sys = build_lark_system_prompt(
        bot.profile,
        raw_chat_id,
        thread_id,
        msg.message_id,
        is_group,
        asker_open_id=user_id,
        trinity_ctx=trinity_ctx,
        runner=session.runner,
        bot_username=getattr(bot.feishu, "bot_username", ""),
    )

    await _run_and_display(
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


# ── Lark 系统提示词（薄包装到 lark_prompts.render_lark_prompt） ──


def _context_window_for(model: str) -> int:
    m = (model or "").lower()
    if "[1m]" in m or "1m" in m:
        return 1_000_000
    if m.startswith("gpt-5") or "codex" in m:
        return 258_400
    return 200_000


def build_lark_system_prompt(
    profile: Profile,
    raw_chat_id: str,
    thread_id: str,
    user_message_id: str,
    is_group: bool,
    asker_open_id: str = "",
    trinity_ctx: TrinityContext | None = None,
    runner: str = "",
    bot_username: str = "",
) -> str:
    """构造注入到 Claude 的 Lark / Telegram 语境系统提示。模板见 prompts/。
    runner 决定运行时 MCP 段落的注入版本（非 claude 后端没有那些工具）。
    bot_username 只有 Telegram 渠道用（"怎样算 @ 到我"要写进提示里）。"""
    ticket_state = trinity_ctx.new_state.value if trinity_ctx else None
    ticket_id = trinity_ctx.ticket.ticket_id if trinity_ctx else ""
    ticket_history = trinity_ctx.history_text if trinity_ctx else ""
    return render_lark_prompt(
        profile,
        raw_chat_id=raw_chat_id,
        thread_id=thread_id,
        user_message_id=user_message_id,
        is_group=is_group,
        asker_open_id=asker_open_id,
        ticket_state=ticket_state,
        ticket_id=ticket_id,
        ticket_history=ticket_history,
        runner=runner,
        bot_username=bot_username,
    )


# 模型会照抄它在话题历史里看到的旧卡片尾巴（lark-cli 读回来的卡片正文带着
# 「— 📊 上下文 56.4k / 1M (5.6%)」），自己在回答末尾编一行假的；bot 再追加真的，
# 卡片底部就出现两行、数字还对不上（11-10 prod 告警分诊：假 48k + 真 59.1k）。
# 只认整行就是 footer 的写法（行首是破折号），反引号里引用的不算。
_FAKE_FOOTER_LINE_RE = re.compile(r"^[ \t]*[—–-]+[ \t]*📊[ \t]*上下文[^\n]*$", re.M)


def _strip_fake_usage_footer(text: str) -> str:
    """去掉模型仿写的「— 📊 上下文 …」行（真 footer 由 _format_usage_footer 统一追加）。"""
    if not text or "📊" not in text:
        return text
    cleaned = _FAKE_FOOTER_LINE_RE.sub("", text)
    if cleaned == text:
        return text
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _usage_context_tokens(usage: dict | None) -> int:
    """卡片 footer 上「上下文」那个数：最后一次请求的 prompt + 输出。
    qoder 不回 token 数，只给上下文占比：runner 按「占比 × 模型窗口」估出 _context_tokens。"""
    u = usage or {}
    total = sum(
        int(u.get(k, 0) or 0)
        for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    )
    return total if total > 0 else int(u.get("_context_tokens") or 0)


# 压缩上下文占了这一轮多大比例，才在跑完的卡片上交代一句
_COMPACT_NOTE_SHARE = 0.25


def _compact_footer_note(count: int, seconds: float, elapsed: float) -> str:
    """跑完的卡片上交代压缩上下文花掉的时间：「🗜 压缩 7 次 21m46s」。

    压缩期间卡片有提示，跑完就没痕迹了，回头看只知道这一轮慢。只在它确实拖慢了这一轮时
    才写：一轮里压了两次以上，或者压缩占了四分之一以上的时间；长任务里顺带压一次的不写。"""
    if count <= 0 or seconds < 1:
        return ""
    if count < 2 and seconds < max(0.0, elapsed) * _COMPACT_NOTE_SHARE:
        return ""
    return f"🗜 压缩 {count} 次 {_fmt_elapsed(seconds)}"


def _format_usage_footer(usage: dict, model: str) -> str:
    if not usage:
        return ""
    total_context = _usage_context_tokens(usage)
    ratio = usage.get("_context_ratio")
    if total_context <= 0:
        if not isinstance(ratio, (int, float)) or ratio <= 0:
            return ""
        line = f"— 📊 上下文 {ratio * 100:.1f}%"
        credits = _credits_suffix(usage)
        return f"{line} · {credits}" if credits else line
    window = int(usage.get("_context_window") or 0) or _context_window_for(model)
    pct = ratio * 100 if isinstance(ratio, (int, float)) and ratio > 0 else total_context / window * 100

    def fmt(n: int) -> str:
        if n >= 1_000_000:
            s = f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".")
            return f"{s}M"
        if n >= 1000:
            s = f"{n / 1000:.1f}".rstrip("0").rstrip(".")
            return f"{s}k"
        return str(n)

    line = f"— 📊 上下文 {fmt(total_context)} / {fmt(window)} ({pct:.1f}%)"
    # 有些后端（agy）一轮里会为每次工具调用重新发一次完整请求，累计消耗远大于
    # 上下文占用。两个数分开显示：百分比只反映上下文，本轮总消耗单独挂后面。
    turn_tokens = int(usage.get("_turn_tokens") or 0)
    if turn_tokens > total_context:
        line += f" · 本轮消耗 {fmt(turn_tokens)}"
    credits = _credits_suffix(usage)
    if credits:
        line += f" · {credits}"
    # 按 token 计价、runner 自己算了钱的后端（pi）：本轮花了多少
    cost = usage.get("_turn_cost_usd")
    if isinstance(cost, (int, float)) and cost > 0:
        line += f" · 本轮 ${cost:.4f}" if cost < 0.01 else f" · 本轮 ${cost:.2f}"
    return line


def _credits_suffix(usage: dict) -> str:
    """按 credits 计费的后端（qoder）：本轮扣了多少 / 会话累计。"""
    if not any(k in usage for k in ("_turn_credits", "_session_credits")):
        return ""
    from qoder_runner import format_credits_suffix

    # 升级前落盘的 last_usage 把会话累计记在 _turn_credits 里，没有 _session_credits
    return format_credits_suffix(usage)


def _split_process_and_result(accumulated: str, result: str) -> tuple[str, str]:
    """把流式累积的 assistant 文字拆成「中间过程」和「最终产出」。

    `accumulated` 是整段跑下来所有 assistant 文字的拼接，尾部通常就是 `result`
    ——最终那条消息本身也是流式吐出来的，所以会重复出现在末尾。把尾部的 result
    抠掉，剩下的就是工具调用之间的叙述（中间过程）。工具执行轨迹（tool_history）
    从来没进 accumulated，所以天然不含"执行指令"那些 🔧 行。

    返回 (process, result)：process 为空表示这是一条自包含的单段回复，收尾时
    照旧只显示干净结论、不加过程区。"""
    from agy_runner import clean_leaked_system_output

    proc = clean_leaked_system_output((accumulated or "").strip())
    res = clean_leaked_system_output((result or "").strip())
    if not proc:
        return "", res
    if not res or proc == res:
        return "", res or proc
    if proc.endswith(res):
        proc = proc[: len(proc) - len(res)].strip()
    return proc, res


def _compose_multi_turn(accumulated: str, turn_results: list[str]) -> tuple[str, str]:
    """一个进程跑了好几轮（插话 / 打断改道）时的收尾拆分。

    结论区 = 每一轮的最终文本依次排开（后面几轮是对插话的回复）；过程区 = 流式
    累积的文字里抠掉这些最终文本，剩下的叙述和插话标记。"""
    from agy_runner import clean_leaked_system_output

    proc = accumulated or ""
    for res in reversed(turn_results):
        i = proc.rfind(res)
        if i >= 0:
            proc = proc[:i] + proc[i + len(res) :]
    proc = clean_leaked_system_output(re.sub(r"\n{3,}", "\n\n", proc).strip())
    cleaned = [clean_leaked_system_output(r) for r in turn_results]
    result = cleaned[0] + "".join(f"\n\n---\n\n📩 **插话的回复**\n\n{r}" for r in cleaned[1:])
    return proc, result


def _undelivered_block(texts: list[str]) -> str:
    return "\n\n【任务中途用户还补充了下面这些话，进程中断前没来得及处理，请一并处理】\n\n" + "\n\n---\n\n".join(
        t.strip() for t in texts
    )


# Claude CLI TUI 输出的 ANSI 控制序列（CSI / OSC / DEC private mode / 单字符）。
# PTY runner 抛 RuntimeError 时 detail 里会原样夹带这些，不清洗的话直接 dump 到
# Lark 卡片会变成"[22m [32m ▓▓ shift+tab"这种乱码淹没用户。
_ANSI_RE = re.compile(
    r"\x1b\[[?]?[0-9;]*[a-zA-Z]"  # CSI: ESC [ ... letter
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC: ESC ] ... BEL / ST
    r"|\x1b[=>]"  # 简单单字符
)
_CTRL_CHARS = "".join(chr(c) for c in range(32) if c not in (9, 10))  # 留 \t \n


def _format_run_error(exc: BaseException | None) -> str:
    """把 PTY runner / Claude 子进程的异常清洗成给用户看的短文本。

    - ANSI 控制序列 strip 掉（CSI / OSC / DEC private mode）
    - 控制字符 strip（保留 \\t \\n）
    - 折叠空白 / 多余空行
    - 截断到 400 字符，给真正有用的报错头部留位置
    - "new session jsonl never appeared" 加一句业务友好提示
    """
    if exc is None:
        return "（未知错误）"
    raw = str(exc) if isinstance(exc, (IncompleteTaskError, ClaudeConfigError)) else f"{type(exc).__name__}: {exc}"
    s = _ANSI_RE.sub("", raw)
    s = s.translate({ord(c): None for c in _CTRL_CHARS})
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{2,}", "\n", s).strip()
    if len(s) > 400:
        s = s[:400] + "…"
    if "new session jsonl never appeared" in s:
        s += (
            "\n💡 Claude Code TUI 已启动，但没有接收本轮输入或没有创建会话 JSONL。"
            "请重试；如果连续出现，先用备用 runner 承接或重启 bot。"
        )
    return s


def _extract_options(text: str) -> list[tuple[str, str]]:
    """从文本中提取选项，适配 Claude Code 原生输出格式。"""
    lines = text.strip().split("\n")

    option_lines = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            if option_lines:
                break
            continue
        m = re.match(r"^(\d+|[a-zA-Z])[.）\)、]\s*(.+)", line)
        if m:
            option_lines.append((m.group(1), m.group(2).strip()))
        elif option_lines:
            break
        else:
            break
    option_lines.reverse()
    if len(option_lines) >= 2:
        return [(f"{key}. {desc}" if len(desc) <= 18 else f"{key}. {desc[:16]}..", key) for key, desc in option_lines]

    tail = "\n".join(lines[-3:]) if len(lines) >= 3 else text
    if re.search(r"\by\b.*\bn\b|Y/N|yes.*no|是/否|确认/取消", tail, re.IGNORECASE):
        return [("Yes", "yes"), ("No", "no")]

    return []


# 卡片上工具轨迹保留几条。5 条太少——一轮里 agent 常连着跑十来个命令，
# 用户回看时只剩最后几个就等于看不见过程。
_TOOL_HISTORY_SHOWN = 10

# 各后端"主参数"的字段名（Claude / agy / 常见变体混在一起按优先级取第一个命中）。
# 通用兜底靠它把 `⚙️ some_tool` 变成 `⚙️ some_tool `真实入参``。
_TOOL_PRIMARY_KEYS = (
    "command",
    "CommandLine",  # shell
    "file_path",
    "path",
    "AbsolutePath",
    "TargetFile",
    "target_file",
    "notebook_path",
    "image_path",
    "image_paths",  # 图片读取
    "pattern",
    "Pattern",
    "query",
    "Query",  # 搜索
    "DirectoryPath",
    "SearchDirectory",
    "SearchPath",
    "url",
    "Url",
    "description",
    "prompt",
    "tool_name",
    "name",
)


# 折叠面板里要看完整命令：_format_tool_full 临时把 _short_arg 的截断放宽到这么长
_TOOL_ARG_LIMIT: contextvars.ContextVar[int] = contextvars.ContextVar("_TOOL_ARG_LIMIT", default=0)
_TOOL_FULL_ARG_LIMIT = 300


def _short_arg(value: object, limit: int = 96) -> str:
    """把入参压成一行短文本：家目录换 ~、去掉换行、超长中间省略。"""
    wide = _TOOL_ARG_LIMIT.get()
    if wide and limit < wide:
        limit = wide
    text = str(value or "").replace("\n", " ").strip()
    if not text:
        return ""
    home = os.path.expanduser("~")
    if text.startswith(home):
        text = "~" + text[len(home) :]
    if len(text) > limit:
        head = text[: limit - 24]
        text = f"{head}…{text[-20:]}"
    return text


def _tool_primary_arg(inp: dict) -> str:
    """按 _TOOL_PRIMARY_KEYS 优先级取一个能说明"在干什么"的入参。"""
    if not isinstance(inp, dict):
        return ""
    for key in _TOOL_PRIMARY_KEYS:
        val = inp.get(key)
        if isinstance(val, (str, int, float)) and str(val).strip():
            return _short_arg(val)
        if isinstance(val, list) and val:
            strs = [str(x).strip() for x in val if isinstance(x, (str, int, float)) and str(x).strip()]
            if strs:
                return _short_arg(", ".join(strs))
    # 支持 Kiro CLI 等将参数放在 operations: [{mode: ..., path: ..., image_paths: [...]}] 里的结构
    ops = inp.get("operations")
    if isinstance(ops, list) and ops:
        targets: list[str] = []
        for op in ops:
            if not isinstance(op, dict):
                continue
            for key in _TOOL_PRIMARY_KEYS:
                v = op.get(key)
                if isinstance(v, (str, int, float)) and str(v).strip():
                    targets.append(str(v).strip())
                    break
                if isinstance(v, list) and v:
                    strs = [str(x).strip() for x in v if isinstance(x, (str, int, float)) and str(x).strip()]
                    if strs:
                        targets.extend(strs)
                        break
            else:
                for k, val in op.items():
                    if not k.startswith("_") and isinstance(val, str) and val.strip() and k not in ("mode",):
                        targets.append(val.strip())
                        break
        if targets:
            return _short_arg(", ".join(targets))
    # 没命中已知字段名时，退而取第一个非空短字符串（未知后端的新工具也能有内容）。
    # 跳过 _ 开头的键——那是 runner 塞进来的内部标记（如 _agy_state），
    # 不能进 identity，否则 ACTIVE→DONE 会被当成两个不同的工具各占一行。
    for key, val in inp.items():
        if key.startswith("_"):
            continue
        if isinstance(val, str) and val.strip():
            return _short_arg(val)
        if isinstance(val, list) and val:
            strs = [str(x).strip() for x in val if isinstance(x, (str, int, float)) and str(x).strip()]
            if strs:
                return _short_arg(", ".join(strs))
    return ""


def _pick(inp: dict, *keys: str) -> str:
    """按 keys 优先级取入参；都没命中就回落到通用主参数。

    各后端字段名不统一（Claude=file_path、agy=AbsolutePath/TargetFile、
    grok=target_file、opencode/mimo 把入参压成一个 command 字符串、
    kiro 把读取放在 operations: [{mode: ..., path: ..., image_paths: [...]}]），
    这里统一兜住，卡片上就不会出现「读取：``」这种空壳。
    """
    for key in keys:
        val = inp.get(key)
        if isinstance(val, (str, int, float)) and str(val).strip():
            return _short_arg(val)
        if isinstance(val, list) and val:
            strs = [str(x).strip() for x in val if isinstance(x, (str, int, float)) and str(x).strip()]
            if strs:
                return _short_arg(", ".join(strs))
    # 支持 Kiro CLI 等将参数放在 operations: [{mode: ..., path: ..., image_paths: [...]}] 里的结构
    ops = inp.get("operations")
    if isinstance(ops, list) and ops:
        targets: list[str] = []
        for op in ops:
            if not isinstance(op, dict):
                continue
            found = False
            for k in keys:
                v = op.get(k)
                if isinstance(v, (str, int, float)) and str(v).strip():
                    targets.append(str(v).strip())
                    found = True
                    break
                if isinstance(v, list) and v:
                    strs = [str(x).strip() for x in v if isinstance(x, (str, int, float)) and str(x).strip()]
                    if strs:
                        targets.extend(strs)
                        found = True
                        break
            if not found:
                for subk in ("path", "file_path", "image_paths", "image_path", "AbsolutePath", "target_file"):
                    v = op.get(subk)
                    if isinstance(v, (str, int, float)) and str(v).strip():
                        targets.append(str(v).strip())
                        break
                    if isinstance(v, list) and v:
                        strs = [str(x).strip() for x in v if isinstance(x, (str, int, float)) and str(x).strip()]
                        if strs:
                            targets.extend(strs)
                            break
        if targets:
            return _short_arg(", ".join(targets))
    return _tool_primary_arg(inp)


def _tool_identity(name: str, inp: dict) -> str:
    """同一工具名下"这次调用"的标识（= 主参数），空串表示"还没拿到入参"。

    调用方拿它判断新事件是"同一个工具的后续状态"（覆盖上一行）还是
    "下一个工具/下一条命令"（新起一行）：名字相同 且（上一条没入参 或
    入参一致）→ 覆盖。

    ⚠️ 这是 2026-09-03 修掉的一个真 bug：老逻辑是 `if inp and tool_history:
    tool_history[-1] = tool_line`，只对"先报名字(inp 空)再补入参"的 Claude 有效；
    agy / 任何一次就带全参数上报的后端，每个新工具都会覆盖掉上一行，
    卡片上永远只剩一条工具记录。name 只为可读性保留，不参与标识。
    """
    del name
    return _tool_primary_arg(inp)


def _format_tool_full(name: str, inp: dict) -> str:
    """同 _format_tool，但入参不截到 96 字（运行卡折叠面板里看完整命令）。"""
    token = _TOOL_ARG_LIMIT.set(_TOOL_FULL_ARG_LIMIT)
    try:
        return _format_tool(name, inp)
    finally:
        _TOOL_ARG_LIMIT.reset(token)


# ── 任务卡的富排版（标题栏状态色 / 工具轨迹折叠 / 停止按钮）─────────────
# 运行卡的工具步骤也收进默认不展开的「过程」面板（12-04 yixin：手机上一屏全是步骤）。
# 代价：卡片每 1.5 秒整卡刷新一次，运行中点开的面板会被刷新弹回去（12-03 实测「会收」）；
# 正在跑哪一步 footer 里有，完整轨迹跑完在收尾卡的同款面板里看。
# 折叠面板里的工具轨迹最多放多少字（Lark 卡片整体有体积上限，超了只留最近的）
_PANEL_TOOLS_MAX_CHARS = 6000


def _model_tag(model: str) -> str:
    m = (model or "").strip()
    return m[len("claude-") :] if m.startswith("claude-") else m


def _header_tags(model: str, effort: str = "") -> list[str]:
    """标题栏右边的标签：模型 + 这一轮实际的推理强度（12-07 yixin：要看得出当前 effort）。"""
    return [_model_tag(model), (effort or "").strip()]


def _card_effort(bot, session) -> str:
    """这一轮实际跑的推理强度，给卡片标题栏看。

    话题 /effort（含 `/medium xxx` 快捷）或群级默认已经在 session.effort 里；没有就按
    runner 落到 profile/全局默认（Claude 是 profile env 文件 > CLAUDE_EFFORT，和
    claude_runner 取值同序）。都没配 = CLI 自己的默认，档位不知道，返回空串不显示。
    """
    eff = getattr(session, "effort", None)
    if isinstance(eff, str) and eff.strip():
        return eff.strip().lower()
    runner = getattr(session, "runner", None)
    try:
        from commands import _profile_default_effort

        eff = _profile_default_effort(bot.store, bot, runner if isinstance(runner, str) else "")
    except Exception:
        return ""
    return eff if isinstance(eff, str) else ""


def _tools_panel_text(lines: list[str]) -> str:
    """工具轨迹拼成面板正文；太长就只留最近的，前面注明省略了几步。"""
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        size += len(line) + 1
        if kept and size > _PANEL_TOOLS_MAX_CHARS:
            break
        kept.append(line)
    kept.reverse()
    dropped = len(lines) - len(kept)
    head = f"<font color='grey'>…更早的 {dropped} 步省略</font>\n" if dropped else ""
    return head + "\n".join(kept)


def _stop_button(stop_value: dict | None) -> dict | None:
    if not stop_value:
        return None
    return card_ui.button(
        "⏹ 停止", stop_value, type="danger", confirm=("停止这个任务？", "已经跑出来的进度会留在卡片上。")
    )


def _live_run_card(
    *,
    tools_short: list[str],
    tools_full: list[str],
    body: str,
    footer: str,
    model: str = "",
    effort: str = "",
    stop_value: dict | None = None,
) -> dict:
    """运行中的任务卡：蓝色标题栏 + 折起来的「过程」面板 + 正文 + 计时 / 停止按钮。

    tools_short 运行中不用了（步骤全进面板，跟收尾卡一个样），留着参数给调用方对齐。
    """
    els: list[dict] = _process_panel("🔍 过程", tools_full or tools_short, "")
    if body:
        els += card_ui.md(body)
    if not els:
        els += card_ui.md("⏳ 思考中...")
    els.append(card_ui.footer_row(footer, _stop_button(stop_value)))
    return card_ui.card(els, head=card_ui.header("running", tags=_header_tags(model, effort)), summary="⏳ 运行中…")


def _simple_live_card(text: str, *, model: str = "", effort: str = "", stop_value: dict | None = None) -> dict:
    """运行中途的一句话状态（「🔄 重试中」之类）：同样的标题栏 + 停止按钮。"""
    els = card_ui.md(text or "⏳ 思考中...")
    btn = _stop_button(stop_value)
    if btn:
        els.append(card_ui.button_row([btn]))
    return card_ui.card(els, head=card_ui.header("running", tags=_header_tags(model, effort)), summary="⏳ 运行中…")


def _fmt_elapsed(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}m{sec:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def _process_panel(title: str, tools_full: list[str], process_text: str) -> list[dict]:
    """「过程」折叠面板：完整工具轨迹 + 中间叙述。两样都没有就不出面板。"""
    parts = []
    if tools_full:
        parts.append(_tools_panel_text(tools_full))
    if process_text and process_text.strip():
        parts.append(process_text.strip())
    if not parts:
        return []
    n = len(tools_full)
    label = f"{title} · {n} 步（点开看）" if n else f"{title}（点开看）"
    inner: list[dict] = []
    for i, part in enumerate(parts):
        if i:
            inner.append(card_ui.hr())
        inner += card_ui.md(part)
    return [card_ui.panel(label, inner)]


def _final_run_parts(
    *,
    status: str,
    elapsed: float,
    model: str,
    tools_full: list[str],
    process_text: str,
    body_md: str,
    footer_md: str = "",
    panel_title: str = "🔍 过程",
    effort: str = "",
) -> dict:
    """收尾卡的各部分（给 update_card_with_buttons 的 head/summary/lead/body 用）。"""
    title = f"{card_ui.STATUS_STYLES[status][1]} · {_fmt_elapsed(elapsed)}"
    body = card_ui.md(body_md or "（无输出）")
    if footer_md:
        body.append(card_ui.note(footer_md))
    prefix = {"done": "✅ ", "error": "❌ ", "incomplete": "⚠️ ", "stopped": "⏹ "}.get(status, "")
    return {
        "head": card_ui.header(status, title, tags=_header_tags(model, effort)),
        "summary": prefix + (card_ui.summary_text(body_md) or card_ui.STATUS_STYLES[status][1]),
        "lead": _process_panel(panel_title, tools_full, process_text),
        "body": body,
    }


def _assemble(parts: dict) -> dict:
    return card_ui.card(parts["lead"] + parts["body"], head=parts["head"], summary=parts["summary"])


def _split_usage_footer(text: str) -> tuple[str, str]:
    """把 _format_usage_footer 拼在末尾的「— 📊 上下文 …」拆出来，单独做成灰色小字。"""
    marker = "\n\n— 📊"
    i = text.rfind(marker)
    if i < 0:
        return text, ""
    return text[:i], text[i + 2 :].strip()


def _format_tool(name: str, inp: dict) -> str:
    """过程区的一行步骤。命令 / 入参是原文照贴给人看的，里面的 <at> 不能让卡片当成真 @：
    id 无效整张卡被拒（12-22 定格在「运行中」），id 有效就真把人叫了。"""
    return defuse_at_text(_format_tool_raw(name, inp))


def _format_tool_raw(name: str, inp: dict) -> str:
    n = (name or "").lower()
    inp = inp if isinstance(inp, dict) else {}
    # 完成态两个来源：agy_runner 塞的 _agy_state（DONE/ERROR），
    # 以及 codex/opencode/mimo 自带的 status（in_progress/completed/error）。
    agy_state = str(inp.get("_agy_state") or "").upper()
    status = str(inp.get("status") or "").lower()

    def mark(running: str) -> str:
        if agy_state == "DONE" or status == "completed":
            return "✅"
        if agy_state == "ERROR" or status in ("error", "failed"):
            return "❌"
        return running

    if n == "askuserquestion":
        # 只会是 content_block_start 那一下（入参还没到）；带问题的那次在 on_tool_use 里另走
        return "❓ **向你提问**"
    if n in ("bash", "run_command", "shell"):
        cmd = _short_arg(inp.get("command") or inp.get("CommandLine") or "")
        status = str(inp.get("status") or "").lower()
        exit_code = inp.get("exit_code")
        if status == "completed":
            prefix = "✅" if exit_code in (0, "0", None) else "⚠️"
            suffix = "" if exit_code in (0, "0", None) else f"（exit {exit_code}）"
            return f"{prefix} **执行命令：** `{cmd}`{suffix}" if cmd else f"{prefix} **执行命令完成**{suffix}"
        cwd_hint = _short_arg(inp.get("Cwd") or "", 40)
        tail = f"  ·  `{cwd_hint}`" if cwd_hint else ""
        return f"{mark('🔧')} **执行命令：** `{cmd}`{tail}" if cmd else f"{mark('🔧')} **执行命令...**"
    elif n in ("read_file", "read", "view_file", "view_code_item", "notebook_read"):
        target = _pick(inp, "file_path", "path", "AbsolutePath", "target_file", "image_path", "image_paths")
        return f"{mark('📄')} **读取：** `{target}`" if target else f"{mark('📄')} **读取文件...**"
    elif n in ("write_file", "write", "write_to_file"):
        target = _pick(inp, "file_path", "path", "TargetFile", "target_file")
        return f"{mark('✏️')} **写入：** `{target}`" if target else f"{mark('✏️')} **写入文件...**"
    elif n in ("edit_file", "edit", "replace_file_content", "multi_replace_file_content", "sed_file", "notebook_edit"):
        target = _pick(inp, "file_path", "path", "TargetFile", "target_file")
        return f"{mark('✂️')} **编辑：** `{target}`" if target else f"{mark('✂️')} **编辑文件...**"
    elif n in ("glob", "find_by_name"):
        pat = _pick(inp, "pattern", "Pattern", "SearchDirectory")
        return f"{mark('🔍')} **搜索文件：** `{pat}`" if pat else f"{mark('🔍')} **搜索文件...**"
    elif n in ("grep", "grep_search"):
        pat = _pick(inp, "pattern", "Query", "query")
        where = _short_arg(inp.get("path") or inp.get("SearchPath") or "", 40)
        tail = f"  ·  `{where}`" if where else ""
        return f"{mark('🔎')} **搜索内容：** `{pat}`{tail}" if pat else f"{mark('🔎')} **搜索内容...**"
    elif n in ("list_dir",):
        dir_path = _pick(inp, "DirectoryPath", "path")
        return f"{mark('📁')} **列目录：** `{dir_path}`" if dir_path else f"{mark('📁')} **列目录...**"
    elif n in ("task", "invoke_subagent", "define_subagent", "manage_subagents"):
        detail = _pick(inp, "description", "prompt", "name")[:60]
        return f"{mark('🤖')} **子任务：** {detail}" if detail else f"{mark('🤖')} **子任务**"
    elif n in ("webfetch", "read_url_content", "open_browser_url"):
        url = _pick(inp, "url", "Url")
        return f"{mark('🌐')} **抓取网页：** `{url}`" if url else f"{mark('🌐')} **抓取网页...**"
    elif n in ("websearch", "search_web"):
        q = _pick(inp, "query", "Query")
        return f"{mark('🔍')} **搜索：** {q}" if q else f"{mark('🔍')} **网络搜索...**"
    elif n == "call_mcp_tool":
        server = _short_arg(inp.get("ServerName") or inp.get("server") or "", 30)
        tool = _short_arg(inp.get("ToolName") or inp.get("tool_name") or inp.get("tool") or "", 40)
        label = " / ".join(x for x in (server, tool) if x)
        return f"{mark('🔌')} **MCP：** `{label}`" if label else f"{mark('🔌')} **MCP 调用**"
    else:
        arg = _tool_primary_arg(inp)
        return f"{mark('⚙️')} **{name}** `{arg}`" if arg else f"{mark('⚙️')} **{name}**"


# ── 卡片按钮点击处理 ─────────────────────────────────────────


def _resolve_bot_from_value(value: dict) -> BotInstance | None:
    """从按钮 value.profile 取 BotInstance；兼容老卡片（无 profile 字段）时取第一个 profile。"""
    name = value.get("profile") if isinstance(value, dict) else None
    if name and name in _bots:
        return _bots[name]
    if len(_bots) == 1:
        return next(iter(_bots.values()))
    return None


# ── 新卡片动作（停止按钮 / 下拉框 / 提问卡 / 定时任务按钮）─────────────────
# WS 长连接（on_card_action）和公网 HTTP 回调（http_server）两条路径共用。验签、白名单、
# 去重都在调用方做完了；这里只认动作、把活扔回 bot 事件循环，3 秒内返回 toast。


async def _stop_from_card(bot: BotInstance, user_id: str, chat_id: str, card_msg_id: str) -> None:
    """运行卡上的「⏹ 停止」：只停这张卡对应的那次运行（防止旧卡的按钮停掉后来的新任务）。"""
    run = bot.active_runs.get_run(user_id, chat_id)
    if run is None or run.card_msg_id != card_msg_id or run.stop_requested:
        return
    log(bot.profile.name, "stop", "info", f"运行卡停止按钮 user={user_id[:8]}... chat={chat_id[:24]}")
    await stop_run(bot.active_runs, user_id, chat_id, on_stopped=lambda r: _announce_stopped_run(bot, r))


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
        asyncio.run_coroutine_threadsafe(coro, _bot_loop)

    if action_type == "stop_run":
        run = bot.active_runs.get_run(user_id, chat_id)
        if run is None or run.card_msg_id != clicked_msg_id:
            return "info", "这个任务已经结束了"
        if run.stop_requested:
            return "info", "正在停止，请稍候"
        submit(_stop_from_card(bot, user_id, chat_id, clicked_msg_id))
        return "info", "正在停止…"

    if action_type == "run_cmd_select":
        opts = value.get("opts") or []
        if not option or option not in opts:
            return "warning", "选项无效，请重新打开菜单"
        submit(handle_menu_command(bot, user_id, chat_id, option, clicked_msg_id))
        from commands import run_cmd_toast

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
    if not verified or not context_valid or not card_action_allowed(bot.profile, user_id, chat_id):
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
            asyncio.run_coroutine_threadsafe(handle_set_mode(bot, user_id, chat_id, mode, clicked_msg_id), _bot_loop)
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
                handle_menu_command(bot, user_id, chat_id, cmd_text, clicked_msg_id), _bot_loop
            )
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "info"
        from commands import run_cmd_toast

        toast.content = run_cmd_toast(cmd_text)
        resp.toast = toast
        return resp

    if action_type == "switch_usage":
        name = value.get("name", "")
        if name:
            asyncio.run_coroutine_threadsafe(
                handle_switch_usage(bot, user_id, chat_id, name, clicked_msg_id), _bot_loop
            )
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        toast.type = "info"
        from commands import switch_target_label

        toast.content = f"正在切换到 {switch_target_label(name)}…"
        resp.toast = toast
        return resp

    if action_type == "resume_session":
        sid = value.get("sid", "")
        if sid:
            asyncio.run_coroutine_threadsafe(
                handle_resume_session(bot, user_id, chat_id, sid, clicked_msg_id), _bot_loop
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
            handle_button_reply(bot, user_id, chat_id, reply_text, clicked_msg_id), _bot_loop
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
        reply_text = await _handle_stop_command(bot, user_id, chat_id)
        if card_msg_id:
            try:
                await bot.feishu.update_card(card_msg_id, reply_text)
            except Exception:
                pass
        return

    if cmd == "restart":
        await _handle_restart_request(bot, user_id, is_group, "", card_msg_id=card_msg_id)
        return

    async def _run() -> None:
        reply = await handle_command(cmd, args, user_id, chat_id, bot.store, bot=bot)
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
    if not card_action_allowed(bot.profile, user_id, user_id):
        raise PermissionError("这人已不在可用名单里")
    lock = _all_card_lock(card_msg_id)
    async with lock:
        reply = await handle_command("all", "", user_id, user_id, bot.store, bot=bot)
        if reply is not None:
            await _render_command_card(bot, user_id, card_msg_id, reply)


# main.py 启动时填：改完定时任务 yaml 后重载 scheduler（同 http /reload）
CRON_RELOAD = None


async def handle_cron_op(bot: BotInstance, user_id: str, chat_id: str, op: str, name: str, card_msg_id: str) -> None:
    """/cron 卡片上的暂停 / 恢复 / 删除：改完原地把卡片刷新成最新列表。"""
    import cron_store
    from commands import cron_overview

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
    from commands import (
        _CODEX_ADMIN_ONLY,
        _codex_is_admin,
        _get_usage,
        _switch_agy_account,
        _switch_claude_account,
        _switch_codex_account,
        handle_command,
    )

    cur = await bot.store.get_current_raw(user_id, chat_id)
    runner = str(cur.get("runner") or getattr(getattr(bot, "profile", None), "runner", "claude")).lower()

    if runner == "agy":
        switch_result = await asyncio.to_thread(_switch_agy_account, name)
        usage = await handle_command("usage", "", user_id, chat_id, bot.store, bot)
    elif runner == "codex":
        # codex 切的是本机全局 ~/.codex/auth.json（所有 codex bot 共用），只放管理员
        if _codex_is_admin(bot, user_id):
            switch_result = await asyncio.to_thread(_switch_codex_account, name)
        else:
            switch_result = _CODEX_ADMIN_ONLY
        usage = await handle_command("usage", "", user_id, chat_id, bot.store, bot)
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
    from commands import VALID_MODES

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
                card_msg_id = await _open_run_card(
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
            lark_sys = build_lark_system_prompt(
                bot.profile,
                raw_chat_id,
                btn_thread_id,
                clicked_msg_id or "",
                is_group,
                asker_open_id=user_id,
                runner=session.runner,
            )
            await _run_and_display(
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
        bot = _bots.get(profile_name)
    if bot is None:
        if not _bots:
            return {"ok": False, "error": "no bot profile loaded"}
        bot = next(iter(_bots.values()))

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
        _RUN_CRON[chat_id] = cron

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
                card_msg_id = await _open_run_card(lambda: bot.feishu.reply_card(anchor_message_id, loading=True))
            except Exception as e:
                log(tag, "spawn", "error", f"占位卡片发送失败: {e}")
                try:
                    await bot.feishu.reply_text(anchor_message_id, f"❌ spawn 失败：{e}")
                except Exception:
                    pass
                return (False, f"占位卡片发送失败：{e}")

            lark_sys = build_lark_system_prompt(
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
            res = await _run_and_display(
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
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "dispatch_parents.json")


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
        b = _bots.get(str(rec.get("profile") or ""))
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
    if info is None or _restart_committed:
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


_BOT_OPEN_ID_CACHE: dict[str, str] = {}  # app_id -> bot 自身 open_id（@自己触发用）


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
    否则向 Lark 要 /bot/v3/info 自动发现并按 app_id 缓存。失败返回空串（调用方降级）。"""
    if getattr(bot.profile, "bot_open_id", ""):
        return bot.profile.bot_open_id
    app_id = bot.profile.app_id
    if app_id in _BOT_OPEN_ID_CACHE:
        return _BOT_OPEN_ID_CACHE[app_id]

    def _fetch() -> str:
        import urllib.request as _u

        dom = (bot.profile.domain or "https://open.larksuite.com").rstrip("/")
        req = _u.Request(
            f"{dom}/open-apis/auth/v3/tenant_access_token/internal",
            data=json.dumps({"app_id": app_id, "app_secret": bot.profile.app_secret}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        tok = json.loads(_u.urlopen(req, timeout=10).read())["tenant_access_token"]
        req2 = _u.Request(f"{dom}/open-apis/bot/v3/info", headers={"Authorization": f"Bearer {tok}"})
        info = json.loads(_u.urlopen(req2, timeout=10).read())
        return (info.get("bot") or {}).get("open_id") or ""

    try:
        oid = await asyncio.to_thread(_fetch)
    except Exception as e:
        log(bot.profile.name, "wake", "warn", f"取 bot open_id 失败: {type(e).__name__}: {e}")
        oid = ""
    if oid:
        _BOT_OPEN_ID_CACHE[app_id] = oid
    return oid


async def wake_thread_as_user(bot: BotInstance, anchor_msg_id: str, prompt: str) -> bool:
    """以 **user 身份** 在 anchor_msg_id 所在 thread 里 @bot 自己发一条 prompt。

    走的是正常 WS 入站路径（owner 发的 @bot 消息）——和 /spawn 不同：忙时 **排队** 而非
    "已忽略" 丢弃，且会 **resume 该 thread 的现有 session**（带上下文）。这才是稳的唤醒姿势。
    返回是否发送成功（失败仅 log，调用方不崩）。"""
    if not anchor_msg_id:
        log(bot.profile.name, "wake", "warn", "缺 anchor，无法 send-as-user 唤醒")
        return False
    if getattr(bot.profile, "is_telegram", False):
        # Telegram 没有"user 身份发消息"这回事（Bot API 只能以 bot 身份发），而
        # _resolve_bot_open_id 会照着 profile.domain 去 POST Lark 的 tenant_access_token
        # ——那是 https://api.telegram.org 上一个不存在的路径，白等 10s 还把 bot token
        # 塞进请求体。直接让调用方走进程内直投兜底（wake_thread_internal）。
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
        with pending_start.track(bot, chat_id=chat_id, persisted=True):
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
        dur_s = _fmt_elapsed(dur) if isinstance(dur, (int, float)) else ""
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
        if _restart_committed and not ok:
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
    target = dict(_bots).get(route["profile"]) or (bot if bot.profile.name == route["profile"] else None)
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
    from thread_context import _extract, _fetch_card_texts_as_user, _fmt_time, _needs_user_fetch, _sender_label

    # 子会话的结果几乎全在卡片里，而卡片正文 Lark 不回传：先吃 bot 自己的卡片缓存，
    # 缓存没有的（重启前发的 / 别的 bot 发的）借 user 身份捞回来，否则这里读到的
    # 全是占位提示——read_thread 的主用途就是收子会话结果，不能空手而归。
    need = [(m.message_id or "") for m in msgs if _needs_user_fetch(m, bot.feishu)]
    cli_profile = bot.profile.lark_cli_profile or bot.profile.name
    card_texts = await _fetch_card_texts_as_user(need, cli_profile) if need and cli_profile else {}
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
    bots = dict(_bots)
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
            interrupted = await stop_run(
                bot.active_runs, user_id, chat_id, on_stopped=lambda run: _announce_stopped_run(bot, run)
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
            card_msg_id = await _open_run_card(lambda: bot.feishu.reply_card(anchor_message_id, loading=True))
        except Exception as e:
            log(tag, "steer", "error", f"续跑前置失败: {type(e).__name__}: {e}")
            try:
                await bot.feishu.reply_text(anchor_message_id, f"❌ 续跑失败：{type(e).__name__}: {e}")
            except Exception:
                pass
            return
        raw_chat_id = chat_id.split(":", 1)[0] if ":" in chat_id else chat_id
        lark_sys = build_lark_system_prompt(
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
            await _run_and_display(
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
                    await run.on_inject(_short_arg(instruction.strip(), 60), stop_first)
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
