"""/restart：热重启打包交接、冷重启中断在跑的任务、触发重拉。新进程那头见 takeover。"""

from __future__ import annotations

import asyncio
import os
import time

import pending_start
import resume_store
import run_control
import user_acl
from bot_instance import BotInstance
from log_util import log
from relay import resume_records, shared, stopping
from session_store import flush_all as flush_session_stores

_RESTART_MSG = "♻️ cc-lark 服务正在重启 — 本次任务被中断，~5s 后再发一遍。"
_RESTART_RESUME_MSG = "♻️ cc-lark 服务正在重启 — 本次任务被中断，服务起来后我会自动接着跑，不用再发一遍。"


def _restart_tail(run) -> str:
    """重启中断卡末尾那句话：开了自动续跑就别再叫用户手动重发。"""
    if resume_store.enabled() and getattr(run, "resume_key", ""):
        return "♻️ 服务起来后我会自动接着跑（约 20-30s），不用再发一遍。"
    return "~5s 后再发一遍。"


def _restart_card_content(run) -> str:
    """重启中断卡：保留中断前流式渲染出的进度，只在末尾追加重启说明。

    与 /stop（stopping.announce_stopped_run）和报错路径的"保留旧内容 + 追加"一致——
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
    流式帧覆盖。返回受影响数量。调用方负责回 ack + 触发 detach。

    runs：只中断这些 (bot, run)（热重启时接不了的那部分）；None = 全部。
    """

    async def _stop_one(b: BotInstance, prof_name: str, run):
        # 必须在 stop_run 之前打标：stop_run 会杀掉 runner，run 的 finally 随即
        # 跑到 resume_records.drop_resume——keep_resume 晚一步置位，记录就已经被删了。
        # 还没进 run_core.execute_run（= 没有 resume_key）的是排队中被掐掉的，一行都没跑过，
        # 续跑时该"从头执行"而不是"接着上一步"。
        resume_records.record_resume(
            b, run, reason="restart" if getattr(run, "resume_key", "") else "queued", interrupted=True
        )

        async def _announce(r):
            if not r.card_msg_id:
                return
            # 锁被一次挂死的卡片请求占着也要能重启：限时抢，抢不到就无锁写。
            locked = await stopping.acquire_card_lock(r, _RESTART_CARD_LOCK_TIMEOUT)
            if not locked:
                log(prof_name, "restart", "warn", f"卡片锁被占住，改为无锁写中断卡 chat={r.chat_id[:12]}")
            try:
                await asyncio.wait_for(b.feishu.update_card_final(r.card_msg_id, _restart_card_content(r)), timeout=1.5)
            except Exception as e:
                log(prof_name, "restart", "warn", f"中断卡没写上 chat={r.chat_id[:12]}: {e}")
            finally:
                if locked:
                    r.card_update_lock.release()

        try:
            await run_control.stop_run(b.active_runs, run.user_id, run.chat_id, on_stopped=_announce, grace_seconds=1.5)
        except Exception as e:
            log(prof_name, "restart", "warn", f"stop_run 失败 chat={run.chat_id[:12]}: {e}")

    tasks = []
    affected = 0
    if runs is None:
        targets = [(b, run) for b in list(shared.bots.values()) for run in list(b.active_runs._runs.values())]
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


def _active_run_count() -> int:
    """返回所有 profile 当前 active run 数量，供重启前即时回执使用。"""
    total = 0
    for b in list(shared.bots.values()):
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
        # 已经进了 run_core.execute_run（有续跑记录）、马上就要起进程：等一下；还在排队的：中断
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
        "lane": run.gate_lane,  # 并发闸门里算哪一类，新进程照这个记数
        "runner": runner,
        "display": run.hot_display(),
    }


# 建话题 / 发占位卡片这类短动作，重启最多等它们多久
_START_SETTLE_SECONDS = 5.0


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
        recs.append(out)
    keys = resume_store.record_pending(recs)
    if recs:
        log("global", "restart", "info", f"还没开跑的 {len(recs)} 个任务已落盘，起来后接着跑")
    return keys


def _forget_pending_starts(keys: list[str]) -> None:
    for key in keys:
        resume_store.drop(key)


def _hot_runs() -> list:
    return [(b, run) for b in list(shared.bots.values()) for run in list(b.active_runs._runs.values())]


async def _try_hot_restart(bot: BotInstance, user_id: str, is_group: bool, message_id: str, card_msg_id: str) -> bool:
    """热重启。返回 False = 这次做不了热重启，调用方走冷重启；True = 已处理（只有出错
    才会返回：成功时 execve 不返回）。闸门（shared.restart_in_progress）由调用方管。"""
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
    shared.restart_committed = True
    log(
        tag,
        "restart",
        "info",
        f"热重启：交接 {len(records)} 个任务 → execve（{', '.join(r['runner'].get('kind', '?') for r in records) or '无'}）",
    )
    try:
        hot_restart.exec_self(path, flush_session_stores)
    except Exception as exc:
        shared.restart_committed = False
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


def restart_mode_arg(args) -> str:
    """/restart 后面的参数：只认 cold / force，其它（如 "now"）当没写，照默认热重启。"""
    words = str(args or "").strip().lower().split()
    for mode in ("force", "cold"):
        if mode in words:
            return mode
    return ""


async def handle_restart_request(
    bot: BotInstance, user_id: str, is_group: bool, message_id: str, *, card_msg_id: str = "", mode: str = ""
) -> bool:
    """统一编排 /restart：先通知，再立即中断任务，最后触发 supervisor 重拉。

    mode：缺省先试热重启（任务不停，见 _try_hot_restart），做不了再冷重启；
    "cold" 直接冷重启；"force" 冷重启且跳过新代码预检。
    """
    from command_handlers.supervisor import restart_strategy
    from command_handlers.supervisor import trigger_restart as _trigger_restart

    if not user_acl.is_admin(bot.profile, user_id):
        log(bot.profile.name, "restart", "info", f"拒绝非管理员重启 user={user_id[:12]}")
        await _send_restart_notice(
            bot, user_id, is_group, message_id, "⛔ 只有管理员能重启服务。", card_msg_id=card_msg_id
        )
        return True

    # 同一 event loop 内无 await 地 check-and-set，避免两个 /restart 重复 kickstart；
    # 同时阻止“active run 快照之后、进程真正退出之前”再启动新 runner。
    if shared.restart_in_progress:
        await _send_restart_notice(
            bot, user_id, is_group, message_id, "♻️ 重启请求已经在处理中，请稍候。", card_msg_id=card_msg_id
        )
        return True
    shared.restart_in_progress = True

    async def _restart_step(awaitable):
        """Reset the restart gate if the orchestration task is cancelled."""
        try:
            return await awaitable
        except asyncio.CancelledError:
            shared.restart_in_progress = False
            shared.restart_committed = False
            log(bot.profile.name, "restart", "warn", "重启编排被取消，已重置全局闸门")
            raise

    mode = (mode or "").strip().lower()
    import hot_restart

    if mode != "force":
        # 新代码起不来就不重启（不管冷热）：否则 systemd 会每 5 秒拉一次、一直起不来
        ok, err = await _restart_step(asyncio.to_thread(hot_restart.preflight))
        if not ok:
            shared.restart_in_progress = False
            shared.restart_committed = False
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
            shared.restart_in_progress = False
            shared.restart_committed = False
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
        shared.restart_in_progress = False
        shared.restart_committed = False
        log(bot.profile.name, "restart", "error", f"探测 supervisor 失败: {exc}")
        await _restart_step(
            _send_restart_notice(
                bot, user_id, is_group, message_id, f"❌ 无法确认重启方式，已取消：{exc}", card_msg_id=card_msg_id
            )
        )
        return False

    if strat == "bare":
        shared.restart_in_progress = False
        shared.restart_committed = False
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
    shared.restart_committed = True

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
        shared.restart_in_progress = False
        shared.restart_committed = False
        log(bot.profile.name, "restart", "error", f"触发 supervisor 重启失败: {exc}")
        await _restart_step(
            _send_restart_notice(bot, user_id, is_group, message_id, f"❌ 触发重启失败：{exc}", card_msg_id=card_msg_id)
        )
        return False


# /restart 抢卡片锁的上限：重启要快，抢不到就无锁写，别让一个 run 拖住全局。
_RESTART_CARD_LOCK_TIMEOUT = 1.5
