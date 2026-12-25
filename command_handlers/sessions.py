"""会话：/new /defaults /resume /mode。"""

from bg_tasks import spawn
from command_handlers import effort_levels
from command_handlers.registry import CommandContext, LockFree, Reply, command
from session_store import SessionStore, scan_cli_sessions

VALID_MODES = {
    "default": "每次工具调用需确认",
    "acceptEdits": "自动接受文件编辑，其余需确认",
    "plan": "只规划不执行工具",
    "bypassPermissions": "全部自动执行（无确认）",
    "dontAsk": "全部自动执行（静默）",
}
MODE_ALIASES = {"bypass": "bypassPermissions", "accept": "acceptEdits", "auto": "bypassPermissions"}


def _mode_buttons(chat_id: str) -> list[dict]:
    """切权限模式的四个按钮（/new 的回执和裸 /mode 共用）。"""
    return [
        {"text": text, "value": {"action": "set_mode", "mode": mode, "cid": chat_id}}
        for text, mode in (
            ("📋 规划", "plan"),
            ("✏️ 接受编辑", "acceptEdits"),
            ("🚀 全自动", "bypassPermissions"),
            ("🔒 需确认", "default"),
        )
    ]


async def _build_session_list(
    user_id: str, chat_id: str, store: SessionStore, cli_all: list[dict] | None = None
) -> list[dict]:
    """构建合并、去重、排序后的 session 列表（不含当前 session）。
    /resume 列表展示和 /resume N 选择都用这一个函数，保证索引一致。"""
    cur_sid = (await store.get_current_raw(user_id, chat_id)).get("session_id")

    if cli_all is None:
        cli_all = scan_cli_sessions(30)
    cli_preview_map = {s["session_id"]: s for s in cli_all}

    feishu_sessions = [{**s, "source": "feishu"} for s in await store.list_sessions(user_id, chat_id)]
    for s in feishu_sessions:
        cli_info = cli_preview_map.get(s["session_id"])
        if cli_info and cli_info.get("preview"):
            s["preview"] = cli_info["preview"]

    feishu_ids = {s["session_id"] for s in feishu_sessions}
    cli_sessions = [s for s in cli_all if s["session_id"] not in feishu_ids and len(s.get("preview", "")) > 5]
    all_sessions = feishu_sessions + cli_sessions

    seen = set()
    if cur_sid:
        seen.add(cur_sid)
    deduped = []
    for s in all_sessions:
        sid = s["session_id"]
        if sid not in seen:
            seen.add(sid)
            deduped.append(s)

    deduped.sort(key=lambda s: s.get("started_at", ""), reverse=True)
    return deduped[:15]


def _strip_md(text: str) -> str:
    """去除 markdown 格式 + 压成单行纯文本"""
    text = " ".join(text.split())
    while text.startswith("#"):
        text = text.lstrip("#").lstrip()
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = text.replace("<", "").replace(">", "")
    return text.strip()


async def _format_session_list(user_id: str, chat_id: str, store: SessionStore):
    """生成历史 sessions 列表，每个会话一个按钮。返回 dict(text, buttons) 或 str。"""
    from session_store import _clean_preview

    cur = await store.get_current_raw(user_id, chat_id)
    cur_sid = cur.get("session_id")

    cli_all = scan_cli_sessions(30)
    cli_preview_map = {s["session_id"]: s for s in cli_all}
    all_sessions = await _build_session_list(user_id, chat_id, store, cli_all=cli_all)

    if not cur_sid and not all_sessions:
        return "暂无历史 sessions。"

    # 收集已缓存的摘要，缺失的后台生成（不阻塞列表展示）
    summaries = {}
    missing = []
    all_sids = [cur_sid] if cur_sid else []
    all_sids += [s["session_id"] for s in all_sessions]
    for sid in all_sids:
        cached = store.get_summary(user_id, sid)
        if cached:
            summaries[sid] = cached
        else:
            missing.append(sid)
    if missing:
        for sid in missing[:5]:
            spawn(store._bg_generate_summary(user_id, sid), name="session-summary")

    def _desc(sid: str, preview_raw: str) -> str:
        s = summaries.get(sid, "")
        if s:
            s = _strip_md(s)
            return s if len(s) <= 30 else s[:28] + ".."
        p = _clean_preview(preview_raw or "")
        if not p:
            return "（无预览）"
        p = _strip_md(p)
        return p if len(p) <= 30 else p[:28] + ".."

    def _fmt_time(raw: str) -> str:
        t = raw[:16].replace("T", " ")
        if len(t) >= 16:
            t = t[5:16].replace("-", "/")
        return t

    # 当前 session 信息
    lines = []
    if cur_sid:
        cli_info = cli_preview_map.get(cur_sid)
        preview = cli_info.get("preview") if cli_info and cli_info.get("preview") else cur.get("preview") or ""
        lines.append(f"当前：{_desc(cur_sid, preview)} ({_fmt_time(cur.get('started_at', ''))})")

    lines.append(f"共 {len(all_sessions)} 个历史会话")

    # 每个历史会话一个按钮
    buttons = []
    for s in all_sessions[:10]:
        sid = s["session_id"]
        preview = s.get("preview", "")
        desc = _desc(sid, preview)
        time_str = _fmt_time(s.get("started_at", ""))
        buttons.append(
            {"text": f"{desc} ({time_str})", "value": {"action": "resume_session", "sid": sid, "cid": chat_id}}
        )

    if buttons:
        return {"text": "\n".join(lines), "buttons": buttons}
    return "\n".join(lines)


@command("new", "clear", help="`/new` 或 `/clear` — 开始新 session")
async def handle_new(ctx: CommandContext) -> dict:
    """/new [mode] — 开新 session，可选指定模式"""
    store, user_id, chat_id = ctx.store, ctx.user_id, ctx.chat_id
    new_mode = None
    if ctx.args:
        alias = MODE_ALIASES.get(ctx.args.lower(), ctx.args)
        if alias in VALID_MODES:
            new_mode = alias

    old_title = await store.new_session(user_id, chat_id)
    if new_mode:
        await store.set_permission_mode(user_id, chat_id, new_mode)

    cur = await store.get_current(user_id, chat_id)
    parts = []
    if old_title:
        parts.append(f"✅ 已开始新 session。\n上个会话：「{old_title}」")
    else:
        parts.append("✅ 已开始新 session。")
    parts.append(f"Runner：**{cur.runner}**")
    parts.append(f"模型：**{cur.model}**")
    if cur.runner in {"claude", "codex"}:
        parts.append(f"推理强度：**{effort_levels.effective_effort_label(store, ctx.bot, cur.runner, cur.effort)}**")
    parts.append(f"当前模式：**{cur.permission_mode}**")
    return {"text": "\n".join(parts), "buttons": _mode_buttons(chat_id)}


@command("defaults", help="`/defaults` — 新开 session，并把当前 chat 参数重置为配置默认值")
async def handle_defaults(ctx: CommandContext) -> str:
    store = ctx.store
    old_title = await store.reset_current_to_defaults(ctx.user_id, ctx.chat_id)
    cur = await store.get_current(ctx.user_id, ctx.chat_id)
    lines = ["✅ 已重置为配置默认参数，并开始新 session。"]
    if old_title:
        lines.append(f"上个会话：「{old_title}」")
    lines.extend([f"Runner: `{cur.runner}`", f"模型: `{cur.model}`"])
    if cur.runner in {"claude", "codex"}:
        lines.append(f"推理强度: `{effort_levels.effective_effort_label(store, ctx.bot, cur.runner, cur.effort)}`")
    lines.extend([f"权限模式: `{cur.permission_mode}`", f"工作目录: `{cur.cwd}`"])
    return "\n".join(lines)


@command("resume", help="`/resume` — 查看历史 sessions / `/resume [序号]` 恢复", lock_free=LockFree.WHEN_BARE)
async def handle_resume(ctx: CommandContext) -> Reply:
    store, user_id, chat_id, args = ctx.store, ctx.user_id, ctx.chat_id, ctx.args
    if not args:
        return await _format_session_list(user_id, chat_id, store)
    # 如果是数字序号，先在合并列表中找到对应 session_id
    try:
        idx = int(args) - 1
        all_sessions = await _build_session_list(user_id, chat_id, store)
        if 0 <= idx < len(all_sessions):
            args = all_sessions[idx]["session_id"]
        else:
            return f"❌ 序号 {int(args)} 超出范围（共 {len(all_sessions)} 条）。"
    except ValueError:
        pass  # 直接用 session ID 字符串
    session_id, old_title = await store.resume_session(user_id, chat_id, args)
    if not session_id:
        return f"❌ 未找到 session：`{args}`，用 `/resume` 查看列表。"
    # 用摘要作为会话名，没有就用 ID 前缀
    name = store.get_summary(user_id, session_id) or f"#{session_id[:8]}"
    reply = f"✅ 已恢复会话「{name}」，继续对话吧。"
    if old_title:
        reply += f"\n上个会话：「{old_title}」"
    return reply


@command(
    "mode",
    help="`/mode [模式]` — 切换权限模式（default / plan / acceptEdits / bypassPermissions）",
    lock_free=LockFree.WHEN_BARE,
)
async def handle_mode(ctx: CommandContext) -> Reply:
    if not ctx.args:
        cur = await ctx.store.get_current(ctx.user_id, ctx.chat_id)
        return {
            "text": f"当前模式：**{cur.permission_mode}**\n{VALID_MODES.get(cur.permission_mode, '')}",
            "buttons": _mode_buttons(ctx.chat_id),
        }
    mode = MODE_ALIASES.get(ctx.args.lower(), ctx.args)
    if mode not in VALID_MODES:
        return f"❌ 未知模式：`{ctx.args}`\n可选：{', '.join(f'`{m}`' for m in VALID_MODES)}"
    await ctx.store.set_permission_mode(ctx.user_id, ctx.chat_id, mode)
    return f"✅ 已切换为 **{mode}** — {VALID_MODES[mode]}"
