"""派出去的一批子任务：谁派的、还差几个、结果是什么；齐了就唤醒派发方。重启后从磁盘接回来。"""

from __future__ import annotations

import asyncio
import json
import os
import time

import card_ui
from bot_instance import BotInstance
from feishu_client import _err_desc
from lark_prompts import PROMPTS_DIR
from log_util import log
from relay import run_entry, run_text, shared, wakeups

# 批次收口 debounce：一波里最后一个子会话结束后，等这么多秒再唤醒父 agent。
# 窗口内若父又派进新 dispatch（同一 parent_thread），则本次收口作废、并进同一波——
# 修掉"快任务/秒失败的子会话在父把整波 dispatch 落库前就把 pending 打到 0、导致
# 提前用半波结果唤醒父 + 父被唤醒多次"的 wave-split 竞态。
WAVE_DEBOUNCE_SEC = int(os.getenv("DISPATCH_WAVE_DEBOUNCE_SEC", "6") or "6")
DISPATCH_TASKS: set = set()  # 持回报/唤醒等辅助 task 引用，防被 GC
# 父→子批次跟踪：parent_thread -> {bot, thread, anchor, chat, user, pending:int, children:[(title,thread)]}
# 子会话**结束后一定回报父 agent**靠这层工程化（不靠子 agent 自觉 @）：
#   · 每个子会话结束 → 往父 thread 贴一行完成/异常通知（bot 知道 turn 生命周期，子崩了也能报）
#   · 父的最后一个子会话结束 → 唤醒父 agent 一次（handle_spawn 进父 thread，带"去 read_thread 收 N 个结果"）
# 只在 dispatch_task 带了父上下文（parent_thread/parent_anchor）时启用；缺则退化成纯 fire-and-forget。
DISPATCH_PARENTS: dict[str, dict] = {}

# ── 父批次落盘：重启之后照样向父话题交差 ─────────────────────────────
# 以前 DISPATCH_PARENTS 只在内存里：热重启 execve 后子任务进程被接管、照常跑完，
# 但「它属于哪一批、还差几个、跑完叫醒谁」全丢了——父 agent 永远等不到汇总
# （12-20 复盘：一条子任务结果记录停在 running 15 小时）。冷重启时子任务被停掉，
# 旧进程还会把它们当「⚠️ 未完成」报给父话题，可续跑起来以后又没人管。
# 现在每次变动都落盘；新进程启动时读回来，子话题里的任务（接管的 / 续跑的）
# 跑完时由 run_entry.run_and_display 接着交差。
_PARENT_KEYS = ("thread", "anchor", "chat", "user", "pending", "results", "durations", "t0", "children", "created_at")
_RESTORED_CHILDREN: dict[str, dict] = {}  # 子会话 chat_key（oc:omt）-> {ptid, title, thread}
_RESTORED_CHILD_GRACE_SEC = int(os.getenv("CC_LARK_RESTORED_CHILD_GRACE_SEC", str(6 * 3600)))
_PARENT_STATE_MAX_AGE_SEC = 48 * 3600


def _dispatch_parents_path() -> str:
    raw = os.getenv("CC_LARK_DISPATCH_PARENTS")
    if raw:
        return os.path.expanduser(raw)
    return os.path.join(os.path.dirname(PROMPTS_DIR), "data", "dispatch_parents.json")


def persist_dispatch_parents() -> None:
    snap = {}
    for ptid, g in DISPATCH_PARENTS.items():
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
        if ptid in DISPATCH_PARENTS or not isinstance(rec, dict):
            continue
        b = shared.bots.get(str(rec.get("profile") or ""))
        if b is None or now - float(rec.get("created_at") or now) > _PARENT_STATE_MAX_AGE_SEC:
            continue
        grp = {k: rec[k] for k in _PARENT_KEYS if k in rec}
        grp["bot"] = b
        grp["results"] = [tuple(r) for r in grp.get("results") or []]
        grp.setdefault("children", {})
        DISPATCH_PARENTS[ptid] = grp
        restored += 1
        for child_thread, info in list(grp["children"].items()):
            status, result = _task_result_status(child_thread)
            title = str(info.get("title") or child_thread)
            if status in ("completed", "failed", "cancelled"):
                dispatch_child_complete(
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
        if grp.get("pending", 0) <= 0 and ptid in DISPATCH_PARENTS:
            _schedule_wave_wake(ptid)
    if restored:
        log("global", "dispatch", "info", f"重启后接回 {restored} 批子任务，{len(_RESTORED_CHILDREN)} 个还在跑")
        if _RESTORED_CHILDREN:
            t = asyncio.get_event_loop().create_task(_expire_restored_children())
            DISPATCH_TASKS.add(t)
            t.add_done_callback(DISPATCH_TASKS.discard)
    persist_dispatch_parents()
    return restored


async def _expire_restored_children() -> None:
    """重启后迟迟没跑完的子任务（冷重启没续跑、续跑被跳过…）：到点按未完成交差，
    别让父 agent 永远等。"""
    await asyncio.sleep(_RESTORED_CHILD_GRACE_SEC)
    for key, info in list(_RESTORED_CHILDREN.items()):
        _RESTORED_CHILDREN.pop(key, None)
        dispatch_child_complete(
            info["ptid"],
            title=info["title"],
            thread=info["thread"],
            ok=False,
            result_text="",
            fail_reason="重启后一直没跑完（超时按未完成交差）",
        )


def _finish_restored_child(chat_id: str, res) -> None:
    """run_entry.run_and_display 跑完一轮：这个话题若是重启前派出的子任务，就替它交差。"""
    info = _RESTORED_CHILDREN.get(chat_id)
    if info is None or shared.restart_committed:
        return  # 又在重启：留给下一个进程
    _RESTORED_CHILDREN.pop(chat_id, None)
    ok = bool(res)
    dispatch_child_complete(
        info["ptid"],
        title=info["title"],
        thread=info["thread"],
        ok=ok,
        result_text=str(res) if ok else "",
        fail_reason="" if ok else "agent 运行失败或被停止（重启后接上的）",
    )


def _schedule_wave_wake(ptid: str) -> None:
    grp = DISPATCH_PARENTS.get(ptid)
    if grp is None:
        return
    # 不立即收口：挂一个 debounce，给父把整波剩下的 dispatch 落库的时间。
    # 窗口内来了新 dispatch 会 cancel 掉它（并进同一波），否则到点才唤醒父。
    _old = grp.pop("wake_timer", None)
    if _old is not None and not _old.done():
        _old.cancel()
    wt = asyncio.get_event_loop().create_task(_dispatch_wake_parent_debounced(ptid))
    grp["wake_timer"] = wt
    DISPATCH_TASKS.add(wt)
    wt.add_done_callback(DISPATCH_TASKS.discard)


def dispatch_child_complete(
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

    grp = DISPATCH_PARENTS.get(ptid) if ptid else None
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
        rt = asyncio.get_event_loop().create_task(dispatch_safe_reply(bot, parent_anchor, line))
        DISPATCH_TASKS.add(rt)
        rt.add_done_callback(DISPATCH_TASKS.discard)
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
    persist_dispatch_parents()


def _dispatch_summary_card(results: list, durations: dict) -> tuple[dict, str]:
    """一波子任务的汇总：每个任务一段（状态 + 标题 + 耗时，下面一行灰字结果摘要）。

    不用表格：手机上 4 列放不下，结果摘要那列被挤到屏幕外要横滑（12-03 截图）。
    """
    els: list[dict] = []
    lines = []
    n_ok = sum(1 for r in results if r[3])
    for title, thread, text, ok in results:
        dur = durations.get(thread)
        dur_s = run_text.fmt_elapsed(dur) if isinstance(dur, (int, float)) else ""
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


async def dispatch_safe_reply(bot: BotInstance, anchor: str, text: str) -> None:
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
    ok = await wakeups.wake_thread_announced(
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
    # 直投没成（grp 缺 user/chat/thread，或 messages.process_message 抛了）→ 退回老路径
    # send-as-user @bot。它要求该 profile 的 lark-cli 有 user 身份（线上只有 spx 有），
    # 所以多半也救不回来，但比让父 agent 永远不醒强（2026-09-03 16:07 有过实锤断链）。
    log(bot.profile.name, "dispatch", "warn", "批次完成唤醒父 agent：进程内直投未成功，回退 send-as-user")
    ok = await wakeups.wake_thread_as_user(bot, grp.get("anchor", ""), prompt)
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
    grp = DISPATCH_PARENTS.get(ptid)
    if grp is None or grp.get("pending", 0) > 0:
        return  # 已被收口 / 又有在跑的了：交给后续 child 完成时再触发
    DISPATCH_PARENTS.pop(ptid, None)
    persist_dispatch_parents()
    await _dispatch_wake_parent(grp)


run_entry.AFTER_RUN.append(_finish_restored_child)
