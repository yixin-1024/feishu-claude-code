"""派活（dispatch_task）、移交（handover_task）、读子任务话题。"""

from __future__ import annotations

import asyncio
import os
import time
from functools import partial

import handover_store
import pending_start
import task_results
import task_routes
import user_acl
from bot_config import is_model_compatible_with_runner, normalize_effort, normalize_model, normalize_model_for_runner
from bot_instance import BotInstance
from feishu_client import ensure_thread
from log_util import log
from relay import batches, shared, spawning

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
DISPATCH_CHILD_THREADS: set = set()


def format_dispatch_body(prompt: str, header: str = "", show_prompt: bool = True) -> str:
    """子任务话题里的任务说明：状态 + 完整 worker prompt（新话题的第一条回帖、续跑回帖都用它）。

    header 可换掉默认那行状态说明（外部触发 API 用它标出 route / client / 来源），
    让群里一眼看出这条话题是谁派的。

    show_prompt=False：只要 header 那一行，不贴提示词全文（外部触发 API 用——提示词是
    route 里写死的固定流程，贴进业务群只会刷屏。agent 照样拿到完整提示词，只是不展示）。
    """
    if not show_prompt:
        return header.strip() or "（正在处理…）"
    return f"{header.strip() or '（cc-lark 子任务已派发，正在独立处理…）'}\n\n【完整任务提示词】\n{prompt.strip()}"


# (目标 bot, 派活人在派发方 bot 这边的 id) → 同一个人在目标 bot 那边的 id
_SAME_PERSON: dict[tuple[str, str], str] = {}


async def _same_person(bot: BotInstance, target: BotInstance, user: str, chat_id: str) -> str:
    """派活的人在 target 那边的 id；对不上返回空串，不猜。

    Lark 的 open_id 每个应用各一套。两个 bot 列同一个群的成员，同一个人的名字是一样的，就按
    名字对；群里有重名的算对不上。Telegram 的 id 各 bot 通用，原样返回。"""
    if not user.startswith("ou_"):
        return user if getattr(target.profile, "platform", "") == "telegram" else ""
    key = (target.profile.name, user)
    if key not in _SAME_PERSON:
        try:
            here, there = await asyncio.wait_for(
                asyncio.gather(bot.feishu.chat_member_names(chat_id), target.feishu.chat_member_names(chat_id)), 10
            )
        except Exception as e:  # 只影响 @ 谁，不能拦住派活
            log(bot.profile.name, "dispatch", "warn", f"查不到派活人在 {target.profile.name} 的 id: {e!r}")
            return ""
        name = here.get(user, "")
        same = [uid for uid, n in there.items() if n == name]
        if not name or len(same) != 1 or list(here.values()).count(name) != 1:
            log(bot.profile.name, "dispatch", "info", f"派活人在 {target.profile.name} 那边对不上号，顶楼不 @ 人")
            return ""
        _SAME_PERSON[key] = same[0]
    return _SAME_PERSON[key]


@pending_start.busy_call  # 建话题 → 登记 → 起子会话，一气做完再让重启走
async def dispatch_task(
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
    "子会话结束→回报父 thread + 批次全完→唤醒父 agent"的工程化闭环（见 batches.DISPATCH_PARENTS）。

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
    route 配置钉死并强制落到子会话，body_header 换掉那行状态说明以标出触发来源。

    话题顶楼只放标题（+ @ 派活的人），任务说明贴成话题里的第一条回帖：群列表里一眼看出
    话题是干什么的，不会被长提示词刷屏（yixin 2026-12-28）。show_prompt=False 本来就
    只有一行，照旧放顶楼。
    """

    def refuse(error: str, why: str = "") -> dict:
        log(bot.profile.name, "dispatch", "warn", f"派发被拒：{why or error}")
        return {"ok": False, "error": error}

    if not group_chat_id:
        return refuse("缺少 group_chat_id（派发目标群）", "缺少 group_chat_id")
    if not (prompt and prompt.strip()):
        return refuse("prompt 不能为空", f"prompt 为空 chat={group_chat_id[:12]}...")
    # 先归一 model/effort 再建话题：非法值不该留下一条空话题在群里。
    try:
        model = normalize_model(model)
        effort = normalize_effort(effort, "dispatch_task")
    except ValueError as e:
        return refuse(str(e))
    active = _dispatch_active(group_chat_id)
    if active >= cap:
        return refuse(
            f"并发已达上限 {cap}（本群在跑/在启动的子会话 {active}），等已派的跑完再派下一波",
            f"并发达上限 chat={group_chat_id[:12]}... active={active}/{cap}",
        )
    user = user_id or bot.store.find_primary_user() or ""
    if not user:
        return refuse("无法确定归属人 user_id")

    # 跨 agent：子会话在 child_bot 名下跑；缺省同 bot（原行为）。
    child_bot = target_bot or bot
    cross = child_bot is not bot
    # open_id 是按 app 维度的——父的 open_id 在异 app 子 bot 里无效，要换成子 bot 那边的。
    # 换不出来时会话归子 bot 的 primary user，但不 @ 他：那只是第一个私聊过这个 bot 的人，
    # 不一定是派活的人（2027-01-01 Charlie 派活，每次都 @ 了 yixin）。
    mention = user if not cross else await _same_person(bot, child_bot, user, group_chat_id)
    child_user = mention or child_bot.store.find_primary_user() or ""
    if not child_user:
        return {"ok": False, "error": "无法确定目标 bot 侧的 user_id，不能复用调用方 open_id"}

    # runner：子话题换个后端跑（agent 点名的后端本机没有专门的 bot，由同一个 bot 代跑）
    child_runner = runner or child_bot.profile.runner
    model = _child_model(bot, child_bot, model, runner)
    topic_title = (title.strip() if (title and title.strip()) else prompt.strip().splitlines()[0])[:60]
    if cross or runner:
        topic_title = f"[{child_runner}] {topic_title}"[:60]
    try:
        anchor = await child_bot.feishu.send_post_to_chat(
            chat_id=group_chat_id,
            title=f"🤖 {topic_title}",
            body_text="" if show_prompt else format_dispatch_body(prompt, body_header, show_prompt),
            mention_open_id=mention,
        )
    except Exception as e:
        hint = ""
        if cross:
            hint = f"（跨 agent 派发：确认 {child_bot.profile.name}[{child_bot.profile.runner}] 这个 bot 已被拉进本群）"
        return {"ok": False, "error": f"建话题失败: {type(e).__name__}: {e}{hint}"}
    # 先拿话题再贴说明：普通群里顶楼还没有话题，_topic_of 会就地开一个，之后的回复才落在话题里
    thread_id = await _topic_of(child_bot, anchor)
    if show_prompt:  # 先于子会话贴出来，话题里的顺序就是：标题 → 任务说明 → 运行卡片
        await _post_brief(child_bot, anchor, format_dispatch_body(prompt, body_header))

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

    if parent_thread and parent_anchor:  # 带父上下文才启用回报闭环
        # 父在哪个群：跨群派发时**不是** group_chat_id（那是子会话的群）
        _join_batch(
            bot, user, parent_thread, parent_anchor, parent_chat or group_chat_id, thread_id, topic_title, group_chat_id
        )
    # Local completion mailbox is independent of Lark parent-thread notifications.
    # In particular, cc voice intentionally disables those notifications.
    try:
        task_results.begin(
            thread_id=thread_id, profile=bot.profile.name, user_id=user_id, title=topic_title, chat_id=group_chat_id
        )
    except Exception as e:
        log(bot.profile.name, "dispatch", "warn", f"completion mailbox unavailable: {type(e).__name__}")

    # fire-and-forget：子会话独立跑，不阻塞派发返回。进目标群的 _DISPATCH_CHILDREN
    # 桶（per-chat cap 依据）兼防 GC。
    t = asyncio.create_task(
        spawning.handle_spawn(
            child_bot,
            user_id=child_user,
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
    DISPATCH_CHILD_THREADS.add(thread_id)
    t.add_done_callback(
        partial(
            _on_child_done,
            bot=bot,
            title=topic_title,
            thread_id=thread_id,
            group_chat_id=group_chat_id,
            parent_thread=parent_thread,
            parent_anchor=parent_anchor,
        )
    )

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


def _child_model(bot: BotInstance, child_bot: BotInstance, model: str, runner: str) -> str:
    """子会话用哪个模型。model 属于跑它的那个后端，所以默认值取 child_bot 的。"""
    child_runner = runner or child_bot.profile.runner
    # 下面直接读子 bot 的 DISPATCH_MODEL / DEFAULT_MODEL：先看一眼 .env 改没改（不用重启）
    user_acl.refresh(child_bot.profile)
    if model and is_model_compatible_with_runner(model, child_runner):
        model = normalize_model_for_runner(model, child_runner)
    elif model:
        fallback = "" if runner else (child_bot.profile.dispatch_model or child_bot.profile.default_model or "")
        corrected = normalize_model_for_runner("", child_runner, fallback=fallback)
        log(
            bot.profile.name,
            "dispatch",
            "warn",
            f"派发指定模型 {model!r} 与目标 runner={child_runner} 不兼容，已自动修正为 {corrected!r}",
        )
        model = corrected
    # 没显式指定就用**子 bot** profile 的 dispatch 默认模型（DISPATCH_MODEL）——
    # 让"主对话用便宜模型聊天、派出去的活用最强模型"成为配置保证，而不是靠派发方
    # 每次记得传 model。
    if not model and not runner:
        model = normalize_model(child_bot.profile.dispatch_model)
    return model


async def _post_brief(bot: BotInstance, anchor: str, body: str) -> None:
    """把任务说明贴进刚开的话题。它只是给人看的，贴不上子任务照跑。"""
    try:
        await bot.feishu.reply_post(anchor, title="📋 任务说明", body_text=body)
    except Exception as e:
        log(bot.profile.name, "dispatch", "warn", f"话题里贴任务说明失败（子任务照跑）: {type(e).__name__}: {e}")


async def _topic_of(bot: BotInstance, anchor: str) -> str:
    try:
        return await ensure_thread(bot.feishu, anchor) or anchor
    except Exception:
        return anchor


def _join_batch(
    bot: BotInstance,
    user: str,
    parent_thread: str,
    parent_anchor: str,
    parent_chat: str,
    thread_id: str,
    title: str,
    group_chat_id: str,
) -> None:
    """登记进派发方的这一批：全跑完时唤醒它一次。"""
    grp = batches.DISPATCH_PARENTS.setdefault(
        parent_thread,
        {
            "bot": bot,
            "thread": parent_thread,
            "anchor": parent_anchor,
            "chat": parent_chat,
            "user": user,
            "pending": 0,
            "results": [],
            "created_at": time.time(),
        },
    )
    grp["pending"] += 1
    grp.setdefault("t0", {})[thread_id] = time.time()
    grp.setdefault("children", {})[thread_id] = {"title": title, "chat": group_chat_id}
    batches.persist_dispatch_parents()
    batches.refresh_batch_card(grp)
    # 新 dispatch 进来 → 作废上一次"疑似收口"的 debounce（把这一波并进来），
    # 修 wave-split：不让先跑完的子会话提前用半波结果唤醒父 agent。
    timer = grp.pop("wake_timer", None)
    if timer is not None and not timer.done():
        timer.cancel()


def _child_result(fut: asyncio.Future) -> tuple[bool, str, str]:
    """子会话的结局：(成没成, 最终文本, 失败原因)。

    handle_spawn 返回 (ok, text)：ok=False 时 text 是失败原因。
    掉活（忙被拒/卡片失败/agent 出错）必须报 ⚠️，不能装 ✅。"""
    if fut.cancelled():
        return False, "", "子任务已取消"
    if (exc := fut.exception()) is not None:
        return False, "", f"{type(exc).__name__}: {exc}"
    got = fut.result()
    if isinstance(got, tuple) and len(got) == 2:
        ok, text = got
        return (True, text or "", "") if ok else (False, "", text or "子会话未跑完（原因未知）")
    if got is None:  # 兼容旧契约（裸文本/None）
        return False, "", "子会话未返回结果"
    return True, got or "", ""


def _on_child_done(
    fut: asyncio.Future,
    *,
    bot: BotInstance,
    title: str,
    thread_id: str,
    group_chat_id: str,
    parent_thread: str,
    parent_anchor: str,
) -> None:
    DISPATCH_CHILD_THREADS.discard(thread_id)
    bucket = _DISPATCH_CHILDREN.get(group_chat_id)
    if bucket is not None:
        bucket.discard(fut)
        if not bucket:
            _DISPATCH_CHILDREN.pop(group_chat_id, None)
    ok, result_text, fail_reason = _child_result(fut)
    if shared.restart_committed and not ok:
        # 是重启把它停掉的：新进程会接管 / 续跑它，到时再交差（父批次已落盘）。
        # 这里别报「⚠️ 未完成」，也别把结果记成 failed。
        log(bot.profile.name, "dispatch", "info", f"子任务 {thread_id[:14]} 因重启中断，留给重启后的进程交差")
        return
    batches.dispatch_child_complete(
        parent_thread,
        title=title,
        thread=thread_id,
        ok=ok,
        result_text=result_text,
        fail_reason=fail_reason,
        cancelled=fut.cancelled(),
        bot=bot,
        parent_anchor=parent_anchor,
    )


# ── 会话移交（handover）───────────────────────────────────────────────────
# 与 dispatch_task 的区别只有一句话：**移交不要求回报**。
#   dispatch_task = 派子任务，子会话跑完回报父 thread、整波跑完唤醒父 agent 收口；
#   handover_task = 交所有权，上一个 agent 把手工压缩的简报交出去就收工，接手方
#                   直接对用户负责，既不回报也不唤醒移交方（不登记 batches.DISPATCH_PARENTS）。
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
        await batches.dispatch_safe_reply(bot, from_anchor, note)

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
    from thread_context import _extract, _fmt_time, _sender_label, fetch_unreadable_cards

    # 子会话的结果几乎全在卡片里，读不到正文就等于空手而归
    card_texts = await fetch_unreadable_cards(msgs, bot.feishu, bot.profile.lark_cli_profile or bot.profile.name)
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
