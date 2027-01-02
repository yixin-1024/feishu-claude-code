"""在指定话题里强制开一个新会话跑：/spawn、定时任务、派出去的子任务；以及 CLI 会话接入。"""

from __future__ import annotations

import asyncio
import sys
import time
import traceback
from collections.abc import Callable

import pending_start
import run_card
import run_control
import user_acl
from bot_config import is_model_compatible_with_runner, normalize_model_for_runner
from bot_instance import BotInstance
from feishu_client import ensure_thread
from log_util import log
from relay import run_entry, run_metrics, shared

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
    失败原因（话题一直忙、等到上限 / 卡片失败 / agent 出错等）。此前所有失败路径都裸 return None，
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
                # 普通群里刚发的顶楼还没有话题：就地开一个（见 FeishuClient.open_thread）
                actual = await ensure_thread(bot.feishu, thread_id)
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
                # 不说「下个 cron 会重试」：一次性任务和派出去的子任务没有下一次
                await bot.feishu.reply_text(
                    anchor_message_id, f"⚠️ 没能在这条消息下面开出话题（{reason}），这一次没跑起来。"
                )
            except Exception:
                pass
            return (False, f"thread_id 转换失败：{reason}")

    chat_id = f"{chat_id_raw}:{thread_id}"
    pending_start.update(chat_id=chat_id, thread_id=thread_id)
    if cron:
        run_metrics.RUN_CRON[chat_id] = cron

    lock = bot._ensure_chat_lock(chat_id)
    if not await _acquire_topic(
        bot,
        lock,
        chat_id_raw,
        thread_id,
        anchor_message_id,
        ahead_is_queued=lambda: _ahead_is_queued(bot, user_id, chat_id),
    ):
        return (False, "目标话题已有任务在跑，spawn 被拒（忙）")

    try:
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
            # run_entry.run_and_display：成功返回 full_text，错误/被停止路径返回 None。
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
                lane=run_control.LANE_AUTO,  # 派出去的子任务 / 定时任务：排在人发的消息后面
            )
            if res is None:
                # scheduler._spawn_never_started 靠开头这几个字认「会话起来过」，改文案两边一起改
                return (False, "agent 运行失败或被停止（详见子话题卡片）")
            return (True, res)
        except Exception as e:
            log(tag, "spawn", "error", f"异常: {type(e).__name__}: {e}")
            traceback.print_exc(file=sys.stdout)
            sys.stdout.flush()
            return (False, f"内部异常：{type(e).__name__}: {e}")
    finally:
        lock.release()


def _busy_wait_s() -> int:
    """目标话题正忙时最多等多久（秒）。0 = 不等，当场拒绝（2026-12-30 之前的行为）。"""
    return shared.env_int("CC_LARK_SPAWN_BUSY_WAIT_S", 600)


def _ahead_is_queued(bot: BotInstance, user_id: str, chat_id: str) -> bool:
    """话题里拿着会话锁的那个任务，是不是还在全机并发闸门前排队（一行都没跑）。"""
    registry = getattr(bot, "active_runs", None)
    run = registry.get_run(user_id, chat_id) if registry is not None else None
    return getattr(run, "gate_waiting", False) is True


# 等话题锁的时候隔多久看一眼「前面那个是在跑还是在排队」
_TURN_POLL_S = 1.0


async def _wait_turn(
    lock: asyncio.Lock, wait_s: float, ahead_is_queued: Callable[[], bool]
) -> tuple[bool, float, float]:
    """排队等话题锁。返回（拿到没有，一共等了几秒，其中前面的任务在排并发的几秒）。

    wait_s 只算「前面的任务真在跑」的时间，它在并发闸门前排队的那段不算；wait_s <= 0 = 一直等。
    全程只排一次队（中途重排会把位置让给后来的）。放弃时把排队位撤掉，锁要是正好在那一刻
    到手就还回去，否则这条话题以后谁也进不来。
    """
    acquiring = asyncio.ensure_future(lock.acquire())
    started = last = time.monotonic()
    ran = queued = 0.0
    try:
        while not acquiring.done() and (wait_s <= 0 or ran < wait_s):
            step = _TURN_POLL_S if wait_s <= 0 else min(_TURN_POLL_S, wait_s - ran)
            await asyncio.wait([acquiring], timeout=step)
            now = time.monotonic()
            if ahead_is_queued():
                queued += now - last
            else:
                ran += now - last
            last = now
    except BaseException:
        _leave_turn(lock, acquiring)  # 等的这个任务自己被取消了
        raise
    got = acquiring.done() and not acquiring.cancelled()
    if not got:
        _leave_turn(lock, acquiring)
    return got, time.monotonic() - started, queued


def _leave_turn(lock: asyncio.Lock, acquiring: asyncio.Future) -> None:
    if acquiring.cancel():
        return  # 还在排：取消后 asyncio.Lock 自己会把位置让给下一个
    if not acquiring.cancelled() and acquiring.exception() is None:
        lock.release()  # 锁刚好到手


async def _acquire_topic(
    bot: BotInstance,
    lock: asyncio.Lock,
    chat_id_raw: str,
    thread_id: str,
    anchor_message_id: str,
    ahead_is_queued: Callable[[], bool] = lambda: False,
) -> bool:
    """拿到这条话题的会话锁才返回 True（调用方负责 release）。话题正忙就排队等它跑完。

    以前忙了当场拒绝，而 /spawn 接口早已回了 ok，调用方不知道这一条没跑：套利群预警核实
    12-20~12-30 有 13 批预警这样丢了，调用方还以为在跑、干等 15 分钟才发下一批。唤醒一直是
    排队等锁（wakeups.wake_thread_internal），这里跟它一样，只多一个上限：话题里要是有跑
    几小时的任务，等到那时再跑已经没用，还会攒下一串过期的一起开跑。

    上限只算前面的任务真在跑的时间。它拿着话题锁、自己却在全机并发闸门前排队时不算：
    2027-01-02 早上机器起的 12 路全满，预警话题里排在前面的唤醒在闸门前排了 580 秒，后面
    那批预警的 600 秒就这样耗光被丢了，其实话题里一行都没在跑。闸门排队从不丢活，这里也一样。
    """
    tag = bot.profile.name
    where = f"chat={chat_id_raw[:10]}... thread={thread_id[:10]}..."
    busy = lock.locked()
    wait_s = _busy_wait_s()
    if busy and wait_s <= 0:
        await _reply_quietly(bot, anchor_message_id, "⚠️ 这条话题里已有任务在跑，这一条没有处理。")
        log(tag, "spawn", "warn", f"拒绝：目标话题忙 {where}")
        return False
    if busy:
        log(tag, "spawn", "info", f"目标话题忙，排队等它跑完（最多 {wait_s}s） {where}")
        # 先排上队再说话：回复要等网络，等它回来再排的话，晚到的会插到前面
        _in_background(_reply_quietly(bot, anchor_message_id, "⏳ 这条话题里有任务在跑，等它跑完就接着处理这一条。"))

    # 没人在跑也带着上限：锁刚放开、排在前面的还没接手的那一瞬间进来，同样是排队
    got, waited, queued = await _wait_turn(lock, wait_s, ahead_is_queued)
    in_queue = f"（其中前面的任务排并发 {queued:.0f}s，不算在上限里）" if queued >= 1 else ""
    if not got:
        await _reply_quietly(
            bot, anchor_message_id, f"⚠️ 等了 {_minutes(waited)}，这条话题里的任务还没跑完，这一条没有处理。"
        )
        log(tag, "spawn", "warn", f"拒绝：目标话题忙，等了 {waited:.0f}s 还没轮到{in_queue} {where}")
        return False
    if busy:
        log(tag, "spawn", "info", f"排到了，等了 {waited:.0f}s{in_queue} {where}")
    return True


def _minutes(seconds: float) -> str:
    return f"{round(seconds / 60)} 分钟" if seconds >= 60 else f"{round(seconds)} 秒"


_BACKGROUND: set[asyncio.Future] = set()  # 留个引用，免得还没跑完就被回收


def _in_background(coro) -> None:
    task = asyncio.ensure_future(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def _reply_quietly(bot: BotInstance, anchor_message_id: str, text: str) -> None:
    try:
        await bot.feishu.reply_text(anchor_message_id, text)
    except Exception:
        pass
