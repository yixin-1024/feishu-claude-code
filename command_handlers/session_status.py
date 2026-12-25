"""/status：当前会话的模型、强度、目录、上下文和额度。"""

import asyncio
import re

import codex_quota
from command_handlers import claude_usage, context_usage, effort_levels, model_panel
from command_handlers.registry import CommandContext, LockFree, Reply, command
from run_control import RUN_GATE


def _status_card_elements(lines: list[str], *, model: str, context_line: str) -> list[dict]:
    """/status 的卡片版：上面 2×2 指标卡（模型 / 推理强度 / 上下文 / 周额度），下面细项。

    细项不用表格：两列表在手机上会把长值（工作目录、并发说明）截成「…」（12-03 截图）。
    """
    import card_ui

    kv: dict[str, str] = {}
    rest: list[tuple[str, str]] = []
    for line in lines[1:]:
        m = re.match(r"^([^:：`]{1,12})[:：]\s*(.*)$", line)
        k, v = (m.group(1).strip(), m.group(2).strip()) if m else ("", line.strip())
        if not v:
            continue
        kv[k] = v
        rest.append((k, v))
    if not rest:
        return []
    plain = lambda v: re.sub(r"[`*]", "", v or "").strip()  # noqa: E731
    effort = plain(kv.get("推理强度", "")).split("（")[0].strip()
    pct = re.search(r"\(([\d.]+)%\)", context_line or "") or re.search(r"([\d.]+)%", context_line or "")
    ctx_val = f"{float(pct.group(1)):.0f}%" if pct else "—"
    ctx_color = (
        "red" if pct and float(pct.group(1)) >= 80 else "orange" if pct and float(pct.group(1)) >= 50 else "green"
    )
    short_model = re.sub(r"^claude-", "", plain(model)) or "—"
    kpis = [("模型", short_model, "", "blue")]
    shown = {"模型", "上下文"}
    if effort:
        kpis.append(("推理强度", effort, "", "violet"))
        shown.add("推理强度")
    ctx_sub = re.sub(r"[`]", "", (context_line or "").split(":", 1)[-1]).split("(")[0].strip()
    kpis.append(("上下文", ctx_val, ctx_sub if pct else "", ctx_color))
    quota = kv.get("Claude 配额", "")
    q7 = re.search(r"7d ([\d.]+)%", quota)
    if q7:
        used = float(q7.group(1))
        q5 = re.search(r"5h ([\d.]+)%", quota)
        kpis.append(
            (
                "周额度已用",
                f"{used:.0f}%",
                f"5 小时 {float(q5.group(1)):.0f}%" if q5 else "",
                "red" if used >= 90 else "orange" if used >= 70 else "green",
            )
        )
        shown.add("Claude 配额")
    if len(kpis) < 4 and kv.get("Runner"):
        kpis.append(("Runner", plain(kv["Runner"]), "", "default"))
        shown.add("Runner")
    detail = [f"<font color='grey'>{k}</font>　{v}" if k else v for k, v in rest if k not in shown]
    return card_ui.md(lines[0]) + [card_ui.kpi_row(kpis)] + (card_ui.md("\n".join(detail)) if detail else [])


async def _status_quota_line(runner: str, session_id: str | None) -> str:
    """额度一行：codex 和 Claude 有，其它后端没有可查的地方。"""
    if runner == "codex":
        return await asyncio.to_thread(codex_quota.format_codex_rate_line, session_id)
    if runner in {"opencode", "mimo", "grok", "maka", "agy", "qoder", "kiro", "pi", "dots"}:
        return ""
    return await asyncio.to_thread(claude_usage.get_quota_compact)


def _status_effort_line(ctx: CommandContext, runner: str, override: str | None) -> str:
    if runner not in {"claude", "codex", "grok", "maka", "agy", "qoder", "kiro", "pi"}:
        return ""
    effort = effort_levels.effective_effort_label(ctx.store, ctx.bot, runner, override, ctx.chat_id)
    if override:
        source = "当前对话覆盖"
    elif effort_levels.default_effort_for(ctx.store, ctx.bot, runner, ctx.chat_id)[1]:
        source = "跟随本群默认"
    else:
        source = "跟随默认"
    return f"推理强度: `{effort}`（{source}）"


@command("status", help="`/status` — 显示当前 session 信息", lock_free=LockFree.ALWAYS)
async def handle_status(ctx: CommandContext) -> Reply:
    chat_id = ctx.chat_id
    cur = await ctx.store.get_current_raw(ctx.user_id, chat_id)
    sid = cur.get("session_id") or "（新 session）"
    runner = cur.get("runner") or getattr(ctx.profile, "runner", "claude")
    model = model_panel.session_model(ctx.store, cur, chat_id, runner)
    cwd = cur.get("cwd", "~")
    workspace = cur.get("workspace") or "（未绑定）"
    started = cur.get("started_at", "")[:16].replace("T", " ")
    mode = cur.get("permission_mode") or "bypassPermissions"
    runner = str(runner).lower()
    context_line = context_usage.format_context_line(
        cur.get("session_id"), model, runner=runner, current_usage=cur.get("last_usage") or None
    )
    quota_line = await _status_quota_line(runner, cur.get("session_id"))
    effort_line = _status_effort_line(ctx, runner, cur.get("effort_override"))

    lines = ["📊 **当前 Session 状态**", f"Session ID: `{sid}`", f"Runner: `{runner}`", f"模型: `{model}`"]
    if effort_line:
        lines.append(effort_line)
    lines.extend(
        [
            f"权限模式: `{mode}`",
            f"工作空间: `{workspace}`",
            f"工作目录: `{cwd}`",
            f"开始时间: {started}",
            # 全局并发闸门现状（跨所有 profile / 群）：卡在"排队中"时看这行就知道
            # 是被上限挡住了，还是真在跑。
            f"全局并发: {RUN_GATE.describe()}",
        ]
    )
    if context_line:
        lines.append(context_line)
    if quota_line:
        lines.append(quota_line)
    text = "\n".join(lines)
    if not chat_id:
        return text
    body = _status_card_elements(lines, model=model, context_line=context_line)
    return {"text": text, "buttons": [], "body": body} if body else text
