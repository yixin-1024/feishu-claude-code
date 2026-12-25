"""/stop 和停止按钮：停在跑的任务、停还没开跑的任务、写停止卡。"""

from __future__ import annotations

import asyncio

import card_ui
import pending_start
import resume_store
import run_control
from bot_instance import BotInstance
from log_util import log
from run_control import ActiveRun, same_chat

# ── /stop 命令处理 ───────────────────────────────────────────


async def acquire_card_lock(active_run: ActiveRun, timeout: float) -> bool:
    """限时抢卡片锁。抢不到返回 False，让调用方自己决定跳过还是硬写。

    /stop 和 /restart 是"救火通道"，绝不能被一次卡住的卡片请求反锁死——那会让
    整个重启流程停在「中断任务」阶段永远出不来。
    """
    try:
        await asyncio.wait_for(active_run.card_update_lock.acquire(), timeout=timeout)
        return True
    except TimeoutError:
        return False


async def announce_stopped_run(bot: BotInstance, active_run: ActiveRun):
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
    # 抢不到锁也照写：此时 stop_requested 已置位，card_pusher 不会再发，不存在
    # 被流式帧覆盖的竞态；持锁的那位多半是一次永远回不来的请求。
    locked = await acquire_card_lock(active_run, PUSH_TIMEOUT)
    if not locked:
        log(bot.profile.name, "stop", "warn", "卡片锁被占住，改为无锁写停止卡")
    try:
        try:
            await bot.feishu.update_card_final(active_run.card_msg_id, content, card=card)
        except Exception as exc:
            log(bot.profile.name, "stop", "warn", f"update stopped card failed: {exc}")
    finally:
        if locked:
            active_run.card_update_lock.release()


def starting_run(bot: BotInstance, user_id: str, chat_id: str) -> dict | None:
    """这个会话里占位卡已经在发、还没开跑（没有 ActiveRun）的那条。"""
    return pending_start.find_begun(
        lambda r: r["bot"] is bot and same_chat((r.get("user_id") or user_id, r["chat_id"]), (user_id, chat_id))
    )


def stop_starting_run(bot: BotInstance, rec: dict) -> None:
    """卡片由那条消息自己的处理流程来改（见 run_card.show_stopped）。"""
    pending_start.stop(rec)
    log(bot.profile.name, "stop", "info", f"停掉还没开跑的任务 chat={rec['chat_id'][:24]}")
    if rec.get("persisted"):  # 重启后自动续跑的：磁盘上那条也销掉，不然下次重启又投一次
        resume_store.drop(resume_store.make_key(bot.profile.name, rec.get("user_id") or "", rec["chat_id"]))


async def handle_stop_command(bot: BotInstance, sender_open_id: str, chat_id: str) -> str:
    active_run = bot.active_runs.get_run(sender_open_id, chat_id)
    if active_run is None:
        starting = starting_run(bot, sender_open_id, chat_id)
        if starting is None:
            return "当前没有正在运行的任务"
        if starting.get("stopped"):
            return "正在停止当前任务，请稍候"
        stop_starting_run(bot, starting)
        return "已发送停止请求"
    if active_run.stop_requested:
        return "正在停止当前任务，请稍候"
    stopped = await run_control.stop_run(
        bot.active_runs, sender_open_id, chat_id, on_stopped=lambda run: announce_stopped_run(bot, run)
    )
    if not stopped:
        return "当前没有正在运行的任务"
    return "已发送停止请求"


# ── 卡片推送的看门狗 ───────────────────────────────────────
# 单帧（含 SDK 内部重试）的硬上限；超时就放弃这一帧并把锁还回去。必须大于
# 一次 SDK 请求的 timeout，否则正常网络下的慢请求会被误判。
PUSH_TIMEOUT = 20.0


# ── 新卡片动作（停止按钮 / 下拉框 / 提问卡 / 定时任务按钮）─────────────────
# WS 长连接（on_card_action）和公网 HTTP 回调（http_server）两条路径共用。验签、白名单、
# 去重都在调用方做完了；这里只认动作、把活扔回 bot 事件循环，3 秒内返回 toast。


async def stop_from_card(bot: BotInstance, user_id: str, chat_id: str, card_msg_id: str) -> None:
    """运行卡上的「⏹ 停止」：只停这张卡对应的那次运行（防止旧卡的按钮停掉后来的新任务）。"""
    run = bot.active_runs.get_run(user_id, chat_id)
    if run is None or run.card_msg_id != card_msg_id or run.stop_requested:
        return
    log(bot.profile.name, "stop", "info", f"运行卡停止按钮 user={user_id[:8]}... chat={chat_id[:24]}")
    await run_control.stop_run(bot.active_runs, user_id, chat_id, on_stopped=lambda r: announce_stopped_run(bot, r))
