"""往已有的话题里追加指令：接着做、改道，以及 agent 自己换模型 / 强度后续一轮。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pending_start
import run_card
import run_control
import task_routes
from bot_config import normalize_effort, normalize_model, normalize_model_for_runner
from bot_instance import BotInstance
from command_handlers.quick_switch import apply_model_effort
from feishu_client import literal_at_text
from log_util import log
from relay import batches, interject, run_entry, shared, stopping, tasks, tool_trace
from run_control import ActiveRun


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
    target = dict(shared.bots).get(route["profile"]) or (bot if bot.profile.name == route["profile"] else None)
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
            anchor, title=f"🔁 {topic_title}", body_text=tasks.format_dispatch_body(prompt, body_header, show_prompt)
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
    batches.DISPATCH_TASKS.add(t)
    t.add_done_callback(batches.DISPATCH_TASKS.discard)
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
    bots = dict(shared.bots)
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
            interrupted = await run_control.stop_run(
                bot.active_runs, user_id, chat_id, on_stopped=lambda run: stopping.announce_stopped_run(bot, run)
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
            card_msg_id = await run_card.open_card(lambda: bot.feishu.reply_card(anchor_message_id, loading=True))
        except Exception as e:
            log(tag, "steer", "error", f"续跑前置失败: {type(e).__name__}: {e}")
            try:
                await bot.feishu.reply_text(anchor_message_id, f"❌ 续跑失败：{type(e).__name__}: {e}")
            except Exception:
                pass
            return
        raw_chat_id = chat_id.split(":", 1)[0] if ":" in chat_id else chat_id
        lark_sys = run_entry.build_lark_system_prompt(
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
            await run_entry.run_and_display(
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
                lane=run_control.LANE_AUTO,  # 别的 agent 追加 / 改道的指令，不是人在等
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

    # 目标任务的进程能直接写（claude print + stream 输入 / codex app-server / pi rpc / agy acp）：不杀进程、不排队，直接写进去。
    # steer = 软中断 + now；append = later（当前这一轮做完再执行）。
    run_input = getattr(run, "input", None) if running else None
    if run_input is not None and getattr(run_input, "open", False):
        if stop_first:
            uid = await run_input.steer(interject.STEER_FRAME + instruction.strip())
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
                    await run.on_inject(tool_trace.short_arg(instruction.strip(), 60), stop_first)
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
    batches.DISPATCH_TASKS.add(t)
    t.add_done_callback(batches.DISPATCH_TASKS.discard)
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
    if thread_id in tasks.DISPATCH_CHILD_THREADS:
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
    batches.DISPATCH_TASKS.add(t)

    def _done(fut, _key=key):
        batches.DISPATCH_TASKS.discard(fut)
        if _RETUNE_PENDING.get(_key) is fut:
            _RETUNE_PENDING.pop(_key, None)

    t.add_done_callback(_done)
    return {**res, "continue_scheduled": True}
