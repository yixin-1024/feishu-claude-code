"""跑的时候那张卡：接住 agent 的各种回调，改 run.shown，再交给 CardPusher 按节奏刷新。"""

from __future__ import annotations

import asyncio
import time

import ask_user
from card_pusher import CardPusher
from relay import run_state, run_text, run_view, stopping, tool_trace

# 运行中（和截断的收尾卡）正文最多显示多少字，只留末尾
MAX_STREAM_DISPLAY = 2500

# ── 不流式的后端 ───────────────────────────────────────────
# maka run 把整轮事件写进自己的 Runtime Event Log，只在收尾时一次性 print
# finalOutput——正常干活期间 stdout 就是空的。对这些后端「无输出 N 分钟」是常态，
# 显示成 ⚠️ 会让每个超过 30s 的正常任务看起来像卡死。
_NON_STREAMING_RUNNERS = {"maka"}
# 卡片 footer 上给这些后端的说明
_NON_STREAMING_LABELS = {"maka": "🌀 无流式输出，整轮跑完才出正文"}


def _fmt_duration(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}m{sec:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


class LiveCard:
    """on_* 都是给 runner 的回调，跑在它的读流循环里：只改状态，不等网络。"""

    def __init__(self, run: run_state.Run):
        self.run = run
        # 「⏹ 停止」按钮：只认发起人点（签名绑 _cc_uid），只停这张卡对应的任务
        self._stop_value = {
            "action": "stop_run",
            "cid": run.chat_id,
            "profile": run.bot.profile.name,
            "_cc_uid": run.user_id,
        }
        self.pusher = CardPusher(
            name=run.bot.profile.name,
            render=self._render,
            write=lambda text, card, retry: run.bot.feishu.update_card(run.card_msg_id, text, card=card, retry=retry),
            lock=run.active_run.card_update_lock,
            should_stop=run.stopping,
            timeout=stopping.PUSH_TIMEOUT,
        )

    # ── 画出来 ─────────────────────────────────────────────

    def _stream_text(self) -> str:
        d = self.run.shown.accumulated
        if len(d) > MAX_STREAM_DISPLAY:
            omitted = "…（运行中显示最近进度，结束后展示完整过程）\n\n" if self.run.full_process else "...\n\n"
            d = omitted + d[-MAX_STREAM_DISPLAY:]
        return d

    def _snapshot_body(self) -> str:
        shown = self.run.shown
        parts = []
        if shown.tool_history:
            parts.append("\n".join(shown.tool_history[-tool_trace.TOOL_HISTORY_SHOWN :]))
        if shown.accumulated:
            if parts:
                parts.append("")
            parts.append(self._stream_text())
        body = "\n".join(parts) if parts else "⏳ 思考中..."
        # 快照正文（不含 footer），供 /stop 保留停止前进度用。收到停止后不再
        # 改写快照，避免终止竞态把“自动续跑”分隔等迟到内容混进停止卡。
        if not self.run.stopping():
            self.run.active_run.last_body = body
        return body

    def _idle_note(self, now: float) -> str:
        """footer 里说明「现在在等什么」的那一段，没什么可说就是空串。"""
        shown = self.run.shown
        idle = now - shown.last_output_ts
        ask_id = getattr(self.run.active_run, "pending_ask", "")
        if isinstance(ask_id, str) and ask_id:
            return f"❓ 等你回答 {_fmt_duration(idle)}"
        if shown.compacting:
            # 压缩上下文要 1~3 分钟、期间不出字是正常的：只显示压缩计时，
            # 不再报「无输出」「等待模型回复」。
            return ""
        if not shown.current_tool and shown.tools_done_at and now - shown.tools_done_at >= 3:
            return f"💭 工具已跑完，等待模型回复 {_fmt_duration(now - shown.tools_done_at)}"
        if idle < 30:
            return ""
        runner = (self.run.session.runner or "").strip().lower()
        if runner in _NON_STREAMING_RUNNERS:
            # 这个后端天生不流式，别把常态渲染成"疑似卡死"
            return _NON_STREAMING_LABELS.get(runner, "🌀 无流式输出，整轮跑完才出正文")
        return f"⚠️ 无输出 {_fmt_duration(idle)}"

    def _footer(self) -> str:
        shown = self.run.shown
        now = time.time()
        footer = [f"⏱ {_fmt_duration(now - shown.start_ts)}"]
        if shown.current_tool:
            name, arg, started = shown.current_tool
            footer.append(f"🔧 {f'{name} {arg}' if arg else name} {_fmt_duration(now - started)}")
        if note := self._idle_note(now):
            footer.append(note)
        if shown.warning:
            label, since, level = shown.warning
            # 压缩是正常工作、文字自带图标；🚦 留给限流 / 过载 / 重试这类异常
            footer.append(f"{'' if level == 'compact' else '🚦 '}{label} {_fmt_duration(now - since)}")
        return " · ".join(footer)

    def _render(self) -> tuple[str, dict]:
        """卡片当前这一帧：(纯文字版, 富卡片)。"""
        run = self.run
        body = self._snapshot_body()
        footer = self._footer()
        card = run_view.live_run_card(
            tools_short=run.shown.tool_history,
            tools_full=run.shown.tool_full,
            body=self._stream_text() if run.shown.accumulated else "",
            footer=footer,
            model=run.session.model or "",
            effort=run.effort,
            stop_value=self._stop_value,
        )
        return f"{body}\n\n`{footer}`", card

    # ── 给任务主流程用 ─────────────────────────────────────

    async def changed(self) -> None:
        """卡片内容变了：正文快照当场更新（/stop、重启随时会用到），刷新交给 pusher。

        下面这些回调都跑在 runner 的读流循环里，不能等网络。末尾让出一次事件循环：管道里
        积压很多时读流一路不挂起，别的协程（推卡片、/stop）会一直轮不到。"""
        self._snapshot_body()
        self.pusher.mark()
        await asyncio.sleep(0)

    async def notice(self, content: str) -> None:
        """两次尝试之间的一句话状态（「🔄 重试中」）。pusher 已经停了，不会和它抢。"""
        card = run_view.simple_live_card(
            content, model=self.run.session.model or "", effort=self.run.effort, stop_value=self._stop_value
        )
        await self.pusher.push_now(content, card)

    def restart(self) -> None:
        """换了进程 / 模型 / 账号接着跑：计时和状态从头来，重新开始刷卡片。"""
        shown = self.run.shown
        shown.last_output_ts = shown.start_ts = time.time()
        shown.current_tool = None
        shown.warning = None
        self.pusher.start()

    async def _add(self, text: str) -> None:
        if self.run.stopping():
            return
        self.run.shown.accumulated += text
        await self.changed()

    async def mark_injection(self, preview: str, steer: bool) -> None:
        """在卡片上标出插话的位置（插进正在跑的进程那一刻）。"""
        label = "⏹ **打断，改为**" if steer else "📩 **插话**"
        await self._add(f"\n\n{label}：{preview}\n\n")

    async def mark_note(self, note: str) -> None:
        await self._add(f"\n\n{note}\n\n")

    # ── 工具 ───────────────────────────────────────────────

    async def on_tool_use(self, name: str, inp: dict) -> None:
        if self.run.stopping():
            return
        if not self.run.shown.first_output_ts:
            self.run.shown.first_output_ts = time.time()
        if await self._special_tool(name.lower(), inp):
            return
        self._record_tool(name, inp)
        await self.changed()

    async def _special_tool(self, tool: str, inp: dict) -> bool:
        """改变模式、向用户提问的工具不进工具轨迹。返回 True = 已经处理完。"""
        run = self.run
        if tool == "exitplanmode":
            run.shown.plan_exited = True
        elif tool == "enterplanmode":
            if run.session.permission_mode != "plan":
                run.log("plan", "info", "EnterPlanMode 检测到，切换为 plan")
                await run.bot.store.set_permission_mode(run.user_id, run.chat_id, "plan")
        elif tool == "enterworktree" and inp:
            wt_name = inp.get("name", "")
            if wt_name:
                run.log("worktree", "info", f"进入: {wt_name}")
        elif tool == "exitworktree":
            run.log("worktree", "info", "退出")
        elif tool == "askuserquestion":
            return await self._question_tool(inp)
        else:
            return False
        return True

    async def _question_tool(self, inp: dict) -> bool:
        shown = self.run.shown
        if isinstance(inp, dict) and isinstance(inp.get("questions"), list):
            # 新格式（questions 列表）：能接提问卡时由 asking 出卡，这里不画；
            # 接不了（非全自动模式等）就把问题和选项写到卡上、选项做成收尾按钮。
            if self.run.ask_enabled:
                return True
            qs = ask_user.normalize_questions(inp)
            if qs:
                shown.accumulated += "\n\n❓ **等待回复：**\n" + "\n".join(q["question"] for q in qs)
                labels = [o["label"] for o in qs[0]["options"]]
                if len(labels) >= 2:
                    shown.ask_options[:] = [(lb[:18], lb) for lb in labels]
                await self.changed()
                return True
        question = inp.get("question", inp.get("text", ""))
        if not question:
            return False
        shown.accumulated += f"\n\n❓ **等待回复：**\n{question}"
        if detected := run_text.extract_options(question):
            shown.ask_options[:] = detected
        await self.changed()
        return True

    def _record_tool(self, name: str, inp: dict) -> None:
        """工具轨迹添一行，或者更新已有的那一行；再定下 footer 上「正在跑什么」。"""
        shown = self.run.shown
        line, line_full = tool_trace.format_tool(name, inp), tool_trace.format_tool_full(name, inp)
        ident = tool_trace.tool_identity(name, inp)
        key = ((name or "").lower(), ident)
        end = inp.get("_cc_call_end") is True
        now = time.time()
        row = self._tool_row(key, inp, end, now)
        if row < len(shown.tool_history):
            shown.tool_history[row] = line
            shown.tool_full[row] = line_full
            shown.tool_idents[row] = key
        else:
            shown.tool_history.append(line)
            shown.tool_full.append(line_full)
            shown.tool_idents.append(key)
        self._set_current_tool(name, tool_trace.short_arg(ident, 36), inp, end, now)
        shown.last_output_ts = now

    def _tool_row(self, key: tuple[str, str], inp: dict, end: bool, now: float) -> int:
        """这个事件写在第几行（等于行数 = 新起一行）。"""
        shown = self.run.shown
        row = len(shown.tool_history)
        call_id = inp.get("_cc_call_id")
        # 带 ID 的事件只按 ID 定位，其余后端保留「先报名字后补入参」的旧逻辑。
        if not isinstance(call_id, str) or not call_id:
            last = shown.tool_idents[-1] if shown.tool_idents else None
            same = last is not None and last[0] == key[0] and (not last[1] or last[1] == key[1])
            return row - 1 if same else row
        row, since = shown.running_tools.get(call_id, (row, now))
        if not end:
            shown.running_tools[call_id] = (row, since)
            return row
        legacy = shown.legacy_row
        if (
            row == len(shown.tool_history)
            and legacy is not None
            and legacy < len(shown.tool_idents)
            and shown.tool_idents[legacy] == key
        ):
            row, shown.legacy_row = legacy, None
        shown.running_tools.pop(call_id, None)
        return row

    def _set_current_tool(self, name: str, short: str, inp: dict, end: bool, now: float) -> None:
        shown = self.run.shown
        if shown.running_tools:
            # 最后启动的工具先结束时，切回仍在跑的那个，沿用它原来的起点。
            index, started = next(reversed(shown.running_tools.values()))
            active_name, arg = shown.tool_idents[index]
            shown.current_tool = (active_name, tool_trace.short_arg(arg, 36), started)
            shown.tools_done_at = 0.0
        elif end or inp.get("status") in ("completed", "failed", "error") or inp.get("_agy_state") in ("DONE", "ERROR"):
            if end or shown.current_tool is None or shown.current_tool[:2] == (name, short):
                shown.current_tool = None
                shown.tools_done_at = now
        else:
            shown.current_tool = (name, short, now)
            shown.tools_done_at = 0.0

    # ── 正文、用量、状态 ───────────────────────────────────

    async def on_text_chunk(self, chunk: str) -> None:
        shown = self.run.shown
        if self.run.stopping():
            return
        shown.tools_done_at = 0.0
        if not shown.first_output_ts:
            shown.first_output_ts = time.time()
        if shown.current_tool and not shown.running_tools:
            shown.current_tool = None
        shown.accumulated += chunk
        shown.last_output_ts = time.time()
        await self.changed()

    def on_usage(self, usage: dict) -> None:
        self.run.shown.usage.update(usage)

    async def on_status(self, level: str, label: str) -> None:
        shown = self.run.shown
        if self.run.stopping():
            return
        if level == "clear" or not label:
            if shown.warning is None:
                return
            if shown.compacting:
                took = time.time() - shown.warning[1]
                shown.compact_total += took
                self.run.log("compact", "info", f"上下文压缩结束，用了 {took:.0f}s")
            shown.warning = None
        else:
            if shown.warning and shown.warning[0] == label:
                return  # 同一 label 不刷计时
            if shown.warning and shown.compacting:
                shown.compact_total += time.time() - shown.warning[1]  # 被别的状态顶掉，先结账
            shown.warning = (label, time.time(), level)
            if level == "compact":
                shown.compact_count += 1
                self.run.log("compact", "info", "CLI 开始压缩上下文")
            else:
                self.run.log("pty", "warn", f"PTY 抓到 API 异常: {label}")
        await self.changed()

    # ── 运行中插话（claude print 后端 + CLAUDE_PRINT_STREAM_INPUT / codex app-server / pi rpc / agy acp）──

    def attach_input(self, run_input) -> None:
        self.run.input = run_input
        run_input.on_turn_result = self.on_turn_result
        self.run.active_run.input = run_input

    async def on_turn_result(self, final: str) -> None:
        shown = self.run.shown
        # 中断改道时，Codex 可能直接发 turn/completed，没有逐个补 item/completed。
        # 同一进程的下一轮不能再显示已中断的工具在计时。
        if shown.running_tools or shown.legacy_row is not None:
            shown.running_tools.clear()
            shown.legacy_row = None
            shown.current_tool = None
            shown.tools_done_at = 0.0
        final = (final or "").strip()
        if final:
            shown.turn_results.append(final)
