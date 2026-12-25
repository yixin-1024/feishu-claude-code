"""跑一轮任务：调 agent、边跑边刷卡片、失败了重试 / 续跑、最后写收尾卡。"""

from __future__ import annotations

import asyncio
import os
import time
import traceback

import agent_runner
import ask_user
from auto_continue import IncompleteTaskError
from bot_instance import BotInstance
from card_pusher import CardPusher
from claude_runner import ClaudeConfigError, is_safeguards_error_text
from display_pages import publish_full_display
from feishu_client import _err_desc, is_message_gone
from log_util import log
from passthrough import is_builtin_passthrough
from relay import recovery, resume_records, run_metrics, run_text, run_view, shared, stopping, tool_trace
from run_control import ActiveRun

# ── 不流式的后端 ───────────────────────────────────────────
# maka run 把整轮事件写进自己的 Runtime Event Log，只在收尾时一次性 print
# finalOutput——正常干活期间 stdout 就是空的。对这些后端「无输出 N 分钟」是常态，
# 显示成 ⚠️ 会让每个超过 30s 的正常任务看起来像卡死。
_NON_STREAMING_RUNNERS = {"maka"}
# 卡片 footer 上给这些后端的说明
_NON_STREAMING_LABELS = {"maka": "🌀 无流式输出，整轮跑完才出正文"}


async def execute_run(  # noqa: C901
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

    调用方（run_entry.run_and_display）已经拿到并发额度、注册好 active_run。

    adopt：热重启接管（见 adopt_handoff）。卡片展示状态按交接包原样恢复，第一次调
    runner 时挂回原来那个托管进程，不起新进程；之后的重试 / 续跑照常。
    """

    def _stopping() -> bool:
        # committed gate is raised once a supervisor is confirmed, before active
        # runs are drained. Re-check it after every potentially slow Lark request
        # so an old run cannot append a success/error notification after restart.
        return active_run.stop_requested or shared.restart_committed

    # 开跑即落一条续跑记录：跑完在 finally 删掉，所以磁盘上残留的记录 == 上个
    # 进程没跑完就没了（/restart、崩溃、机器重启），下次启动照着它自动续跑。
    # 热重启接管的任务沿用旧进程那条记录（同一个 key），别重写成「刚开跑」。
    if adopt and adopt.get("resume_key"):
        active_run.resume_key = adopt["resume_key"]
    else:
        resume_records.record_resume(bot, active_run)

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
    _MAX_STREAM_DISPLAY = 2500
    full_process = (session.runner or "").strip().lower() == "agy"
    # 标题栏模型旁边的推理强度标签；一轮里 effort 不会变，开跑算一次
    card_effort = run_view.card_effort(bot, session)

    start_ts = time.time()
    run_t0 = start_ts  # 整轮起点（start_ts 在重试 / 切模型时会被重置，标题栏的总耗时看这个）
    last_output_ts = start_ts
    first_output_ts = 0.0  # 第一次有输出（工具调用或正文）——runs.jsonl 的首响时间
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
            parts.append("\n".join(tool_history[-tool_trace.TOOL_HISTORY_SHOWN :]))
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

    def _build_display() -> tuple[str, dict]:
        """卡片当前这一帧：(纯文字版, 富卡片)。"""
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
        card = run_view.live_run_card(
            tools_short=tool_history,
            tools_full=tool_full,
            body=_stream_text() if accumulated else "",
            footer=footer_text,
            model=session.model or "",
            effort=card_effort,
            stop_value=stop_value,
        )
        return f"{body}\n\n`{footer_text}`", card

    pusher = CardPusher(
        name=bot.profile.name,
        render=_build_display,
        write=lambda text, card, retry: bot.feishu.update_card(card_msg_id, text, card=card, retry=retry),
        lock=active_run.card_update_lock,
        should_stop=_stopping,
        timeout=stopping.PUSH_TIMEOUT,
    )

    async def changed():
        """卡片内容变了：正文快照当场更新（/stop、重启随时会用到），刷新交给 pusher。

        下面这些回调都跑在 runner 的读流循环里，不能等网络。末尾让出一次事件循环：管道里
        积压很多时读流一路不挂起，别的协程（推卡片、/stop）会一直轮不到。"""
        _snapshot_body()
        pusher.mark()
        await asyncio.sleep(0)

    async def push_notice(content: str):
        """两次尝试之间的一句话状态（「🔄 重试中」）。pusher 已经停了，不会和它抢。"""
        card = run_view.simple_live_card(content, model=session.model or "", effort=card_effort, stop_value=stop_value)
        await pusher.push_now(content, card)

    def restart_live():
        """换了进程 / 模型 / 账号接着跑：计时和状态从头来，重新开始刷卡片。"""
        nonlocal last_output_ts, start_ts, current_tool, pty_warning
        last_output_ts = start_ts = time.time()
        current_tool = None
        pty_warning = None
        pusher.start()

    # 升级前的接管包没有调用 ID，只能认回最后一个仍在计时的工具。
    legacy_row = (
        len(tool_history) - 1 if current_tool and tool_history and "running_tools" not in _adopt_display else None
    )

    async def on_tool_use(name: str, inp: dict):
        nonlocal legacy_row
        nonlocal accumulated, plan_exited, current_tool, last_output_ts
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
                    await changed()
                    return
            question = inp.get("question", inp.get("text", ""))
            if question:
                accumulated += f"\n\n❓ **等待回复：**\n{question}"
                detected = run_text.extract_options(question)
                if detected:
                    ask_options.clear()
                    ask_options.extend(detected)
                await changed()
                return
        tool_line = tool_trace.format_tool(name, inp)
        tool_line_full = tool_trace.format_tool_full(name, inp)
        ident = tool_trace.tool_identity(name, inp)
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
        short = tool_trace.short_arg(ident, 36)
        if running_tools:
            # 最后启动的工具先结束时，切回仍在跑的那个，沿用它原来的起点。
            index, started = next(reversed(running_tools.values()))
            active_name, arg = tool_idents[index]
            current_tool = (active_name, tool_trace.short_arg(arg, 36), started)
            tools_done_at = 0.0
        elif end or inp.get("status") in ("completed", "failed", "error") or inp.get("_agy_state") in ("DONE", "ERROR"):
            if end or current_tool is None or (current_tool[0], current_tool[1]) == (name, short):
                current_tool = None
                tools_done_at = now
        else:
            current_tool = (name, short, now)
            tools_done_at = 0.0
        last_output_ts = now
        await changed()

    async def on_text_chunk(chunk: str):
        nonlocal accumulated, current_tool, last_output_ts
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
        await changed()

    def on_usage(usage: dict):
        final_usage.update(usage)

    def _compact_spent() -> float:
        """这一轮到现在为止压缩上下文用掉的秒数（含还没结束的那一次）。"""
        if pty_warning and pty_warning[2] == "compact":
            return compact_total + (time.time() - pty_warning[1])
        return compact_total

    async def on_status(level: str, label: str):
        nonlocal pty_warning, compact_total, compact_count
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
        await changed()

    pusher.start()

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
        nonlocal accumulated
        if _stopping():
            return
        label = "⏹ **打断，改为**" if steer else "📩 **插话**"
        accumulated += f"\n\n{label}：{preview}\n\n"
        await changed()

    active_run.on_inject = _mark_injection

    # ── AskUserQuestion → 提问卡（见 ask_user.py）────────────────────────
    from claude_runner import ask_user_supported

    ask_enabled = (
        (session.runner or bot.profile.runner or "claude").strip().lower() == "claude"
        and not getattr(bot.profile, "is_telegram", False)
        and ask_user_supported(session.permission_mode, None)
    )

    async def on_ask_user(inp: dict) -> dict | None:
        nonlocal accumulated, last_output_ts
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
        await changed()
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
        await changed()
        return answers

    async def _mark_note(note: str):
        nonlocal accumulated
        if _stopping():
            return
        accumulated += f"\n\n{note}\n\n"
        await changed()

    active_run.on_note = _mark_note

    # 本轮消息 id / 提问者写在用户消息最前面（system prompt 里不放每轮都变的字段）
    # 透传给 CLI 的内置命令（/compact /goal …）必须在消息最开头，否则 -p 当普通文字
    claude_msg = (
        text
        if is_builtin_passthrough(text)
        else (run_text.turn_header(notify_msg_id, user_id, thread_id=thread_id) + text)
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
        # 上游中断续跑预算（次数 env 可调，冷却见模块常量 recovery.STALL_COOLDOWNS）
        _stall_max = shared.env_int("CC_LARK_STALL_RETRY_MAX", recovery.STALL_RETRY_MAX_DEFAULT)
        retry_count = 0
        stall_count = 0
        safeguards_switched = False
        limit_walled: set[str] = set()  # 本轮撞过用量墙的号，不再切回去（防来回切）
        limit_attempts = 0  # 本轮用量墙切号次数，上限 recovery.LIMIT_SWITCH_MAX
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
                    claude_msg += run_text.undelivered_block(lost)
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
                    full_text, new_session_id, used_fresh_session_fallback = await agent_runner.run_agent(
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
                    # 先停掉推送——无论后续 retry 还是 ❌，否则下一帧会把 "🔄 重试中" 或 "❌"
                    # 覆盖回"进行中"画面。
                    await pusher.stop()

                    if active_run.stop_requested:
                        return

                    is_hung = isinstance(e, RuntimeError) and _HUNG_MARKER in str(e)
                    is_stall = isinstance(e, RuntimeError) and getattr(e, "cc_retryable_resume", False) is True
                    # 用原始用户诉求判定（claude_msg 在续跑后已被换成「继续」提示，
                    # 拿它判会让第二次续跑误判成非写操作场景）
                    blacklisted = recovery.is_write_op_context(text, tool_history)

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
                    fallback_model = recovery.safeguards_fallback_model()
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
                            claude_msg = (
                                recovery.SAFEGUARDS_RESUME_NUDGE_WRITE
                                if blacklisted
                                else recovery.SAFEGUARDS_RESUME_NUDGE
                            )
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
                        await push_notice(f"🔄 {notice}")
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
                        restart_live()
                        continue

                    # ── Claude Max 用量墙 → 紧急切账户 + resume 续跑 ──
                    is_rate_limit = recovery.is_rate_limit_error(e)
                    is_auth_fail = (
                        not is_rate_limit
                        and recovery.is_auth_failure_error(e)
                        and not recovery.account_pool_pinned(bot)
                    )
                    # 撞墙那次 spawn 实际用的号。任务跑了一阵，池里选中的号可能早被别的任务 /
                    # 手动切过了；撞墙的是它，不是池里现在那个（12-04 token6→token4 回切事故）。
                    run_acct = str(getattr(e, "cc_account", "") or "")
                    run_tier = str(getattr(e, "cc_tier", "") or "")
                    limit_ok = (
                        is_rate_limit
                        and limit_attempts < recovery.LIMIT_SWITCH_MAX
                        and run_acct not in limit_walled
                        and (run_acct or limit_attempts == 0)  # 认不出是哪个号：只切一次
                    )
                    if (
                        (limit_ok and shared.env_flag("ACCOUNT_SWITCH_ON_LIMIT"))
                        or (is_auth_fail and not auth_switched and shared.env_flag("ACCOUNT_SWITCH_ON_AUTH_FAIL"))
                    ) and (session.runner or "claude").lower() == "claude":
                        walled_before = tuple(sorted(limit_walled))
                        if is_rate_limit:
                            limit_attempts += 1
                            if run_acct:
                                limit_walled.add(run_acct)
                        else:
                            auth_switched = True
                        if recovery.account_pool_pinned(bot) and not recovery.env_token_pool_switchable():
                            await push_notice(
                                "🔁 撞到 Claude Max 用量墙；凭证被 env 钉死（账户池不生效），正在探测配额恢复时刻…"
                            )
                        else:
                            await push_notice(
                                "🔁 撞到 Claude Max 用量墙，正在探测其他账户额度…"
                                if is_rate_limit
                                else "🔁 当前账户凭证已失效（token 被顶掉 / 吊销），正在探测其他账户…"
                            )
                        try:
                            limit_info = await asyncio.to_thread(
                                recovery.emergency_account_switch,
                                run_acct,
                                walled_before if is_rate_limit else (),
                                run_tier,
                            )
                        except Exception as sw_err:
                            limit_info = {"switched": None, "reason": f"{type(sw_err).__name__}: {sw_err}"}
                        target = limit_info.get("switched")
                        if target:
                            if resumable:
                                session.session_id = resumable
                                if is_rate_limit:
                                    claude_msg = (
                                        recovery.LIMIT_RESUME_NUDGE_WRITE
                                        if blacklisted
                                        else recovery.LIMIT_RESUME_NUDGE
                                    )
                                else:
                                    claude_msg = (
                                        recovery.AUTH_RESUME_NUDGE_WRITE if blacklisted else recovery.AUTH_RESUME_NUDGE
                                    )
                            else:
                                claude_msg = run_text.turn_header(notify_msg_id, user_id, thread_id=thread_id) + text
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
                            what = (
                                f"撞到 Claude Max 用量墙（{recovery.limit_detail(e)}）"
                                if is_rate_limit
                                else "凭证已失效"
                            )
                            notice = (
                                (
                                    # 池里选中的号早就不是撞墙那个了（别的任务 / 手动切过），没动池子
                                    f"🔁 账户 `{src}` {what}；{tier_tag}现在用的已经是 `{target}`"
                                    f"（{limit_info.get('reason')}），不用再切号，直接续跑本任务。"
                                )
                                if kept
                                else (
                                    f"🔁 账户 `{src}` 撞到 Claude Max 用量墙"
                                    f"（{recovery.limit_detail(e)}），{tier_tag}已自动切到 `{target}`"
                                    f"（{limit_info.get('reason')}）并续跑本任务。"
                                    if is_rate_limit
                                    else f"🔁 账户 `{limit_info.get('from') or '?'}` 凭证已失效"
                                    f"（{run_text.format_run_error(e)[:120]}），已自动切到 `{target}`"
                                    f"（{limit_info.get('reason')}）并续跑本任务。"
                                    "\n凭证是两台机器共用同一批订阅号被顶掉的，跑 `~/bin/cc-acct-sync` 可把死掉那份补回来。"
                                )
                            )
                            accumulated = ""
                            # 话题里只在运行卡片上闪一下（续跑的输出会盖掉），不另发消息；
                            # 通报私聊 owner 一条，同一次切号的其他任务不重复发。
                            await push_notice(f"🔄 {notice}")
                            cause = "limit" if is_rate_limit else "auth"
                            dm = notice.replace("本任务", "受影响的任务", 1)
                            await recovery.notify_owner_account_switch(
                                bot, f"{cause}:{limit_info.get('tier') or ''}:{src}->{target}", dm
                            )
                            if active_run.stop_requested:
                                return
                            restart_live()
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
                        and recovery.is_codex_usage_limit(e)
                        and limit_attempts < recovery.LIMIT_SWITCH_MAX
                        and codex_run_acct not in limit_walled
                    ):
                        walled_before = tuple(sorted(limit_walled))
                        limit_attempts += 1
                        if codex_run_acct:
                            limit_walled.add(codex_run_acct)
                        try:
                            limit_info = await asyncio.to_thread(
                                recovery.codex_emergency_switch, codex_run_acct, walled_before
                            )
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
                                    recovery.CODEX_LIMIT_RESUME_NUDGE_WRITE
                                    if blacklisted
                                    else recovery.CODEX_LIMIT_RESUME_NUDGE
                                )
                            else:
                                # 一开口就被拒、什么都没做：沿用 session 原样重发
                                claude_msg = run_text.turn_header(notify_msg_id, user_id, thread_id=thread_id) + text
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
                            await push_notice(f"🔄 {notice}")
                            await recovery.notify_owner_account_switch(
                                bot, f"codex-limit:{src}->{target}", notice.replace("本任务", "受影响的任务", 1)
                            )
                            if active_run.stop_requested:
                                return
                            restart_live()
                            continue
                        log(
                            bot.profile.name,
                            "limit",
                            "warn",
                            f"codex 额度墙但没法切号：{limit_info.get('reason') or '未知'}",
                        )

                    # ── codex：模型被当前账户拒绝 → 换 fallback 模型原样重发 ──
                    if (
                        recovery.is_codex_model_unsupported(e)
                        and not codex_model_switched
                        and (session.runner or "").lower() == "codex"
                    ):
                        fallback = recovery.codex_fallback_model()
                        if fallback and fallback != (session.model or ""):
                            codex_model_switched = True
                            old_model = session.model
                            session.model = fallback
                            # 请求在第一步就被拒、什么都没做：原样重发（沿用 session）
                            claude_msg = run_text.turn_header(notify_msg_id, user_id, thread_id=thread_id) + text
                            log(
                                bot.profile.name,
                                "codex",
                                "warn",
                                f"模型 {old_model} 被拒（{str(e)[:120]}），本轮改用 {fallback} 重发",
                            )
                            notice = (
                                f"⚠️ 模型 `{old_model}` 被 Codex 拒绝（{run_text.format_run_error(e)[:140]}），"
                                f"本轮自动改用 `{fallback}` 重跑；下一轮仍按原模型试。"
                            )
                            accumulated = ""
                            await push_notice(f"🔄 {notice}")
                            try:
                                if is_group and notify_msg_id:
                                    await bot.feishu.reply_text(notify_msg_id, notice)
                                else:
                                    await bot.feishu.send_text_to_user(user_id, notice)
                            except Exception:
                                pass
                            if active_run.stop_requested:
                                return
                            restart_live()
                            continue

                    if is_stall and stall_count < _stall_max and (resumable or not blacklisted):
                        stall_count += 1
                        if resumable:
                            session.session_id = resumable
                            claude_msg = (
                                recovery.STALL_RESUME_NUDGE_WRITE if blacklisted else recovery.STALL_RESUME_NUDGE
                            )
                        else:
                            # 无 session 可 resume（首轮就断在建会话前）：原样重发用户诉求
                            claude_msg = text
                        _cds = recovery.STALL_COOLDOWNS or (_COOLDOWN_SECONDS,)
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
                        await push_notice(f"🔄 上游响应中断，{cooldown}s 后自动续跑 ({stall_count}/{_stall_max})...")
                        await asyncio.sleep(cooldown)
                        if active_run.stop_requested:
                            return
                        restart_live()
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
                        await push_notice(
                            f"🔄 检测到 client hung，{_COOLDOWN_SECONDS}s 冷却后自动重试 "
                            f"({retry_count}/{_AUTO_RETRY_MAX})..."
                        )
                        await asyncio.sleep(_COOLDOWN_SECONDS)
                        if active_run.stop_requested:
                            return
                        # 重置心跳计时（否则下一轮一启动就报"无输出 N min"）
                        restart_live()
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
            # 成功/失败路径统一：先停掉推送、等在途的那一帧结束，再动最终卡片。不等的话，
            # 已经发出去的那一帧可能在最终内容之后落地，把 ✅/❌ 覆盖回"进行中"画面。
            await pusher.stop()
            log(
                bot.profile.name,
                "card",
                "info",
                f"心跳已停，开始收尾 success={success} 耗时={time.time() - start_ts:.0f}s",
            )
            run_metrics.record_run_metrics(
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
                wake=run_metrics.is_wake_turn(text, preview_text),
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
            clean = run_text.format_run_error(last_exc)
            lost = cur_input.undelivered() if cur_input is not None else []
            attempts = retry_count + stall_count
            err_brief = f"❌ 自动重试 {attempts} 次后仍失败：{clean}" if attempts > 0 else f"❌ Agent 执行出错：{clean}"
            incomplete = isinstance(last_exc, IncompleteTaskError)
            if incomplete:
                err_brief = f"⚠️ 任务未完成：{clean}"
            if recovery.is_upstream_content_flag(last_exc):
                err_brief += "\n\n" + recovery.UPSTREAM_CONTENT_FLAG_HINT
            elif is_safeguards_error_text(str(last_exc or "")):
                # safeguards 拦截走到失败卡 = 已自动换过模型仍被拦（或当前就是降级模型）。
                # 发『继续』会用同一会话 + 同一模型重发、必再被拦，别给 resume 的误导提示。
                err_brief += "\n\n" + recovery.SAFEGUARDS_FINAL_HINT
            elif resumable_sid:
                err_brief += (
                    "\n\n💾 上下文已保留，发『继续』即可接着上次进度跑。"
                    if incomplete or not recovery.is_rate_limit_error(last_exc)
                    else "\n\n💾 上下文已保留，配额恢复后发『继续』即可接着上次进度跑。"
                )
            if recovery.is_auth_failure_error(last_exc) and not recovery.account_pool_pinned(bot):
                err_brief += (
                    "\n\n🔑 这是**凭证失效**（不是额度）：两台机器共用同一批订阅号，"
                    "谁刷新对方那份就作废。跑 `~/bin/cc-acct-sync`（skill `claude-account-sync`）"
                    "把活的那份同步回来，或换一个账户再重试。"
                )
            if recovery.is_rate_limit_error(last_exc):
                wake_line = await recovery.schedule_limit_wake(
                    bot, raw_chat_id, thread_id, notify_msg_id, user_id, last_exc, limit_info, text
                )
                if wake_line:
                    err_brief += "\n\n" + wake_line
            elif run_metrics.is_wake_turn(text, preview_text) and not _stopping():
                wake_line = await recovery.schedule_failed_wake_retry(
                    bot,
                    raw_chat_id,
                    thread_id,
                    notify_msg_id,
                    user_id,
                    last_exc,
                    preview_text or text,
                    write_op=recovery.is_write_op_context(text, tool_history),
                    has_session=bool(resumable_sid or session.session_id),
                )
                if wake_line:
                    err_brief += "\n\n" + wake_line
            # 出错前流式渲染出的内容（工具轨迹 + 部分回答）对用户仍有价值，
            # 不能整卡覆盖成错误信息——保留旧内容，把错误追加在末尾。
            partial_parts = []
            if tool_history:
                partial_parts.append("\n".join(tool_history[-tool_trace.TOOL_HISTORY_SHOWN :]))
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
                    f"- {tool_trace.short_arg(t.strip(), 60)}" for t in lost
                )
                err_card += lost_block
            # 富卡片版：出错前的工具轨迹 + 半截输出收进折叠面板，报错原因放在明面上
            err_parts = run_view.final_run_parts(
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
                        await bot.feishu.update_card_final(card_msg_id, err_card, card=run_view.assemble(err_parts))
                except Exception:
                    pass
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
            process_text, result_text = run_text.compose_multi_turn(accumulated, turn_results)
            full_text = result_text
        else:
            process_text, result_text = run_text.split_process_and_result(accumulated, full_text)
        process_text = run_text.strip_fake_usage_footer(process_text)
        result_text = run_text.strip_fake_usage_footer(result_text)
        final = result_text or "（无输出）"
        # 选项只从最终产出里认，别被过程叙述里的候选文本污染。
        options = run_text.extract_options(result_text) or ask_options
        if process_text:
            if not full_process and len(process_text) > _MAX_STREAM_DISPLAY:
                process_text = "…（过程较长，仅显示末段）\n\n" + process_text[-_MAX_STREAM_DISPLAY:]
            final = f"🔍 **过程**\n\n{process_text}\n\n---\n\n📌 **最终结论**\n\n{result_text}"
        if used_fresh_session_fallback:
            final = "⚠️ 无法接续上一轮会话（resume 失败），已自动开新会话继续——之前的上下文没有带过来。\n\n" + final
        footer = run_text.format_usage_footer(final_usage, session.model)
        compact_note = run_text.compact_footer_note(compact_count, _compact_spent(), time.time() - run_t0)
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
        final_parts = run_view.final_run_parts(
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
                    await bot.feishu.update_card_final(card_msg_id, final, card=run_view.assemble(final_parts))
                if _stopping():
                    return
                if not full_process:
                    card_patched = True
            except Exception as e:
                if _stopping():
                    return
                if pusher.gone or is_message_gone(e):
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
        return run_text.strip_fake_usage_footer(full_text)
    finally:
        active_run.input = None
        active_run.on_inject = None
        active_run.on_note = None
        resume_records.drop_resume(bot, active_run)
        bot.active_runs.clear_run(user_id, chat_id, active_run)
