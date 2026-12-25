"""一轮任务的入口：重启闸门 → 登记在跑 → 全机并发闸门 → 交给 run_core。也管续跑记录的落盘和删除。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

import pending_start
import resume_store
import run_card
import run_control
from bot_config import Profile
from bot_instance import BotInstance
from feishu_client import _err_desc
from lark_prompts import render_lark_prompt
from log_util import log
from relay import resume_records, run_core, shared, stopping
from run_control import ActiveRun

# 重启期间到的任务在闸门前最多等多久（正常几秒；重启卡死了也别永远不给回音）
_RESTART_HOLD_SECONDS = 120.0


def _queued_card_text() -> str:
    return (
        f"📬 **排队中** — 已到全局并发上限（同时最多 {run_control.RUN_GATE.limit} 个任务在跑，"
        f"当前 {run_control.RUN_GATE.describe()}）。\n\n"
        "前面腾出额度就自动开始，不用重发；`/stop` 可直接取消排队。"
    )


async def _push_queued_card(bot: BotInstance, active_run, card_msg_id: str):
    """把「排队中」写进占位卡片。抢不到卡片锁 / 写失败都只 log，不影响排队本身。"""
    locked = await stopping.acquire_card_lock(active_run, stopping.PUSH_TIMEOUT)
    try:
        await asyncio.wait_for(bot.feishu.update_card(card_msg_id, _queued_card_text()), timeout=stopping.PUSH_TIMEOUT)
    except Exception as e:
        log(bot.profile.name, "gate", "warn", f"排队卡片更新失败: {_err_desc(e)}")
    finally:
        if locked:
            active_run.card_update_lock.release()


async def _abandon_queued_run(bot: BotInstance, active_run, card_msg_id: str, state: str):
    """排队没排到就收尾卡片：aborted=被 /stop 或 /restart 取消，timeout=等太久放弃。

    /stop 路径的 `stopping.announce_stopped_run` 已经写过停止卡了，别覆盖它。
    """
    if state == "aborted" and getattr(active_run, "stop_announced", False):
        return
    if state == "aborted":
        content = "⏹ 排队中的任务已取消（被停止或服务重启），未开始执行。"
    else:
        content = f"⚠️ 排队等了 {run_control.RUN_GATE.max_wait:.0f}s 仍没拿到并发额度，本条任务未执行。等前面的任务跑完再重发一次。"
    locked = await stopping.acquire_card_lock(active_run, stopping.PUSH_TIMEOUT)
    try:
        await asyncio.wait_for(bot.feishu.update_card_final(card_msg_id, content), timeout=stopping.PUSH_TIMEOUT)
    except Exception as e:
        log(bot.profile.name, "gate", "warn", f"排队收尾卡片失败: {_err_desc(e)}")
    finally:
        if locked:
            active_run.card_update_lock.release()


async def _hold_for_restart(bot: BotInstance, card_msg_id: str) -> bool:
    """正在重启：先等着。重启做成了，这条已经落盘，新进程用同一张卡片接着跑；重启取消了
    就在这里放行。返回 False = 没法等 / 等太久放弃了（已经写在卡片上）。"""
    if not resume_store.enabled():  # 自动续跑关了，落不了盘：等也是白等，照实说
        try:
            await bot.feishu.update_card_final(card_msg_id, "♻️ 服务正在重启，本条任务未执行；服务恢复后请重新发送。")
        except Exception:
            pass
        return False
    try:
        await bot.feishu.update_card(card_msg_id, "♻️ 服务正在重启，几秒后自动开始，不用重发。")
    except Exception:
        pass
    deadline = time.monotonic() + _RESTART_HOLD_SECONDS
    while shared.restart_in_progress and not pending_start.stopped():
        if time.monotonic() >= deadline:
            log(bot.profile.name, "restart", "warn", "重启迟迟没完成，放弃等待")
            try:
                await bot.feishu.update_card_final(card_msg_id, "⚠️ 服务重启卡住了，这条没有执行，请稍后重新发送。")
            except Exception:
                pass
            return False
        await asyncio.sleep(0.1)
    return True


# 每轮跑完后要做的事 (chat_id, 这轮的最终文本 | None)，由上层登记（派出去的子任务靠它交差）
AFTER_RUN: list[Callable[[str, str | None], None]] = []


async def run_and_display(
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
    """入口层：重启闸门 → 注册 active run → **全局并发闸门** → 交给 run_core.execute_run。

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
        if shared.restart_in_progress and not await _hold_for_restart(bot, card_msg_id):
            return
        if pending_start.stopped():
            await run_card.show_stopped(bot, card_msg_id)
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
        return bool(active_run.stop_requested) or shared.restart_committed

    if run_control.RUN_GATE.full():
        log(
            bot.profile.name, "gate", "info", f"排队等并发额度 chat={chat_id[:24]}（{run_control.RUN_GATE.describe()}）"
        )
        await _push_queued_card(bot, active_run, card_msg_id)

    gate_state = await run_control.RUN_GATE.acquire(abort=_gate_aborted)
    if gate_state == "ok" and _gate_aborted():
        # 前面的任务刚好在被停 / 被重启打断的同时让出名额：闸门先认名额，这里再看一眼，别照样开跑
        run_control.RUN_GATE.release()
        gate_state = "aborted"
    if gate_state != "ok":
        log(bot.profile.name, "gate", "info", f"排队结束但未执行（{gate_state}） chat={chat_id[:24]}")
        # 排队中被重启掐掉的任务一行都没跑过，但用户的指令同样丢了 —— 也落一条
        # 续跑记录（reason=queued，续跑 prompt 是"从头执行"而不是"接着做"）。
        if gate_state == "aborted" and shared.restart_committed and not active_run.stop_requested:
            resume_records.record_resume(bot, active_run, reason="queued", interrupted=True)
        await _abandon_queued_run(bot, active_run, card_msg_id, gate_state)
        bot.active_runs.clear_run(user_id, chat_id, active_run)
        return None

    try:
        res = await run_core.execute_run(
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
        run_control.RUN_GATE.release()
    for done in AFTER_RUN:
        done(chat_id, res)
    return res


def build_lark_system_prompt(
    profile: Profile,
    raw_chat_id: str,
    thread_id: str,
    user_message_id: str,
    is_group: bool,
    asker_open_id: str = "",
    runner: str = "",
    bot_username: str = "",
) -> str:
    """构造注入到 Claude 的 Lark / Telegram 语境系统提示。模板见 prompts/。
    runner 决定运行时 MCP 段落的注入版本（非 claude 后端没有那些工具）。
    bot_username 只有 Telegram 渠道用（"怎样算 @ 到我"要写进提示里）。"""
    return render_lark_prompt(
        profile,
        raw_chat_id=raw_chat_id,
        thread_id=thread_id,
        user_message_id=user_message_id,
        is_group=is_group,
        asker_open_id=asker_open_id,
        runner=runner,
        bot_username=bot_username,
    )
