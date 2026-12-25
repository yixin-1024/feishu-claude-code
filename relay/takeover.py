"""重启之后：接管热重启交过来的任务，重放收到了还没开跑的消息。"""

from __future__ import annotations

import asyncio

import pending_start
import resume_store
from bot_instance import BotInstance
from log_util import log
from passthrough import is_builtin_passthrough
from relay import batches, messages, run_entry, shared, spawning, wakeups


async def replay_pending_start(bot: BotInstance, rec: dict) -> None:
    """重启后把一条「收到了但没来得及开跑」的任务接着跑，用它原来那张占位卡片。"""
    user_id, chat_id = str(rec.get("user_id") or ""), str(rec.get("chat_id") or "")
    is_group, thread_id = bool(rec.get("is_group")), str(rec.get("thread_id") or "")
    fields = {k: rec.get(k) for k in pending_start.FIELDS if k != "chat_id"}
    with pending_start.track(bot, chat_id=chat_id, replay=True, **fields):
        # 登记接手了，磁盘那条就可以销了：又赶上重启的话会重新落一条
        resume_store.drop(rec.get("key") or "")
        log(bot.profile.name, "resume", "info", f"接着跑重启前没来得及开跑的任务 chat={chat_id[:24]}")
        try:
            if rec.get("spawn"):
                await spawning.handle_spawn(bot, user_id=user_id, **rec["spawn"])
                return
            prompt = str(rec.get("prompt") or "")
            if prompt:
                text = prompt if is_builtin_passthrough(prompt) else resume_store.build_resume_prompt(rec)
                msg = wakeups.SyntheticMsg(str(rec.get("anchor") or ""), text, chat_id.partition(":")[0], thread_id)
                if not is_group:
                    msg.chat_type = "p2p"
            else:
                msg = pending_start.unpack_message(rec.get("raw") or {})
            async with bot._ensure_chat_lock(chat_id):
                resume_store.remember_original(bot.profile.name, user_id, chat_id, prompt)
                await messages.process_message(bot, user_id, chat_id, is_group, thread_id, msg)
        except Exception as e:
            log(bot.profile.name, "resume", "error", f"接着跑失败: {type(e).__name__}: {e}")
            await wakeups.notify_resume_skipped(bot, rec, f"出错了（{type(e).__name__}: {e}）")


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
        batches.restore_dispatch_parents()
    except Exception as e:
        log("global", "dispatch", "warn", f"恢复父批次失败: {type(e).__name__}: {e}")
    adopted: set = set()
    keep_dirs: set = set()
    for rec in recs:
        prof = str(rec.get("profile") or "")
        try:
            b = shared.bots.get(prof)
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
                is_group = bool(rec.get("is_group"))
                raw_chat_id, _, thread_id = chat_id.partition(":")
                try:
                    lark_sys = run_entry.build_lark_system_prompt(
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
                    await run_entry.run_and_display(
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
