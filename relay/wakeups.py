"""不经过 Lark、在进程内把一句话投进某个话题：定时唤醒、子任务收口、重启后的续跑。"""

from __future__ import annotations

import asyncio
import json
import time

import pending_start
from bot_instance import BotInstance
from log_util import log
from relay import messages, run_view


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


class SyntheticMsg:
    """进程内直投用的最小消息对象：只带 messages.process_message 真正会读的字段
    （message_id / message_type / content / mentions），其余字段给个合理值防 getattr 踩空。"""

    synthetic = True  # 机器自己投的，不是人发的：并发闸门据此把它排在人后面（run_entry.gate_lane_of）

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
    messages.process_message：resume 该 thread 现有 session、忙时等 per-chat 锁（排队不丢）。

    是 wake_thread_as_user 的兜底——后者靠 `lark-cli --as user` 发消息，要求对应 profile
    的 lark-cli 有 user 身份，线上只有 spx 有。与 handle_spawn 的区别：不开新 session
    （父上下文保留）、话题忙时一直等（spawn 等到上限就放弃）。返回是否成功投递并跑完；异常只 log 不冒泡。"""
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
        msg = SyntheticMsg(anchor_msg_id or "", prompt, chat_id_raw, thread_id)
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
                await messages.process_message(bot, user_id, chat_id, True, thread_id, msg)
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
    """把一条续跑指令在进程内直投给 messages.process_message（群 / 私聊都支持）。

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
        msg = SyntheticMsg(anchor_msg_id or "", prompt, raw_chat_id, thread_id or "")
        if not is_group:
            msg.chat_type = "p2p"
        lock = bot._ensure_chat_lock(chat_id)
        if lock.locked():
            log(tag, "resume", "info", f"续跑：该会话忙，排队等待 chat={chat_id[:24]}")
        # persisted：它的续跑记录还在磁盘上，开跑前又重启的话那条会再投一次，这里别重复落
        with pending_start.track(bot, user_id=user_id, chat_id=chat_id, persisted=True):
            async with lock:
                await messages.process_message(bot, user_id, chat_id, is_group, thread_id or "", msg)
        return True
    except Exception as e:
        log(tag, "resume", "warn", f"续跑直投异常: {type(e).__name__}: {e}")
        return False


async def close_orphaned_card(bot: BotInstance, rec: dict, *, resuming: bool) -> None:
    """上个进程硬死（被杀 / 崩溃 / 断电），没来得及给它那张卡收尾：补成「被中断」。

    不补的话旧卡一直停在「运行中」，续跑又发一张新卡，看着像同一件事有两个在跑。
    """
    mid = str(rec.get("card_msg_id") or "")
    if not mid:
        return
    tail = "会自动接着跑，看下面的新卡片。" if resuming else "没有自动接着跑。"
    note = f"♻️ **服务意外中断，这一轮停在这里**，{tail}"
    try:
        old = await bot.feishu.read_card(mid)
        card = run_view.orphaned_card(old, note) if old else None
        if card:
            await bot.feishu.update_card_final(mid, note, card=card)
    except Exception as e:
        log(bot.profile.name, "resume", "warn", f"旧卡片没收上尾 msg={mid[:16]}: {type(e).__name__}: {e}")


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
