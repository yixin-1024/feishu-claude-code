"""/all：用量 + 服务器状态一张卡，切号和改默认值的按钮也在上面。"""

import asyncio
from dataclasses import replace
from datetime import datetime

import quota_format
import user_acl
from command_handlers import (
    account_admin,
    agy_accounts,
    card_buttons,
    claude_accounts,
    claude_usage,
    codex_accounts,
    default_settings,
    usage_pages,
)
from command_handlers.registry import CommandContext, LockFree, Reply, command

# /all 卡片上切号按钮发的命令：`/all switch <名字>`，切完原地重出整张 /all
ALL_SWITCH_PREFIX = "/all switch "


def _all_buttons(buttons: list[dict], chat_id: str) -> list[dict]:
    """把 /usage 的按钮改成 /all 用的：刷新 → 重跑 /all，切号 → `/all switch <名字>`
    （切完还是这张 /all 卡，不会被换成 /usage）。没有刷新按钮就补一个。"""
    out: list[dict] = []
    for b in buttons or []:
        val = dict(b.get("value") or {})
        if val.get("action") == "switch_usage" and val.get("name"):
            val = {"action": "run_cmd", "cmd": ALL_SWITCH_PREFIX + val["name"], "cid": chat_id}
        elif val.get("action") == "run_cmd" and val.get("cmd") == "/usage":
            val = {**val, "cmd": "/all"}
        out.append({**b, "value": val})
    if not any((b["value"] or {}).get("cmd") == "/all" for b in out):
        out.append(card_buttons.run_cmd_button("🔄 刷新", "/all", chat_id))
    return out


def _is_group_chat(chat_id: str, user_id: str) -> bool:
    """和 dispatcher 同一个判定：私聊的会话键就是 user_id。"""
    return bool(chat_id) and chat_id.split(":", 1)[0] != user_id


def _codex_left_line(row: dict) -> str:
    """codex /all 的一个号一行：`● `gulibowa` 剩 **95%** · 12/23 14:04 重置 (6天13小时后)`。
    有两个窗口时按更紧的那个算剩余和重置时刻。"""
    head = ("● " if row.get("active") else "") + f"`{row['name']}`"
    u = row.get("usage") or {}
    if not u.get("ok"):
        return f"{head} ⚠️ 查不到：{u.get('error') or '?'}"
    used, reset = u.get("used"), u.get("reset_at")
    sec = u.get("secondary_used")
    if sec is not None and (used is None or sec > used):
        used, reset = sec, u.get("secondary_reset_at") or reset
    parts = [f"剩 **{quota_format.fmt_left_pct(None if used is None else used / 100)}**"]
    if u.get("limit_reached"):
        parts.append("⛔ 已撞墙")
    if reset:
        parts.append(quota_format.fmt_reset(reset, countdown=True))
    return f"{head} " + " · ".join(parts)


def _codex_all_view(chat_id: str) -> tuple[str, list[dict]]:
    """codex runner 的 /all（用户 2026-12-17：「只显示俩账户剩多少并且可以点击切换就行，简单点」）：
    每个保存的号一行剩余，按钮一个号一个（● 是正在用的）+ 刷新。
    不放上下文 / Runner / 模型 / 服务器状态。"""
    from codex_account_switcher import list_accounts_summary

    rows = list_accounts_summary(with_usage=True)
    lines = ["📊 **Codex 账号**", ""]
    lines += [_codex_left_line(r) for r in rows]
    if not rows:
        lines.append("还没有保存任何 codex 账号：先发 `/switch save` 把当前号存下来")
    elif not any(r.get("active") for r in rows):
        lines.append("⚠️ 当前登录的号没保存，切走就回不来了——先发 `/switch save`")
    buttons = (
        [
            card_buttons.run_cmd_button(
                ("● " if r.get("active") else "") + r["name"], ALL_SWITCH_PREFIX + r["name"], chat_id
            )
            for r in rows
        ]
        if len(rows) > 1
        else []
    )
    buttons.append(card_buttons.run_cmd_button("🔄 刷新", "/all", chat_id))
    return "\n".join(lines), buttons


async def _apply_all_action(ctx: CommandContext, runner: str, in_group: bool, is_admin: bool) -> str:
    """执行 `/all switch|model|effort …`（都是卡片上的按钮），返回要写在标题下面的一行；成功是空串。"""
    bot = ctx.bot
    sub = (ctx.args or "").split(None, 1)
    kind = sub[0].lower() if sub else ""
    if kind == "switch" and len(sub) == 2:
        switch = {"agy": agy_accounts.switch_agy_account, "codex": codex_accounts.switch_codex_account}.get(
            runner, claude_accounts.switch_claude_account
        )
        if not account_admin.is_account_admin(bot, ctx.user_id):
            result = account_admin.admin_only_text(runner)
        else:
            result = await asyncio.to_thread(switch, sub[1].strip())
        first = (result or "").split("\n", 1)[0].strip()
        # 切成功了卡上自然能看出来（● 换了），只有失败才写一行
        return "" if first.startswith("✅") else first
    if kind in ("model", "effort"):
        # 私聊里改全局（所有 Claude bot、所有群），群里只改本群。都只给管理员。
        value = sub[1] if len(sub) == 2 else ""
        if bot is None:
            return "❌ 内部错误：缺少 bot 上下文"
        if not is_admin:
            scope, what = "本群" if in_group else "全局", "模型" if kind == "model" else "推理强度"
            return f"⛔ 只有管理员能改{scope}默认{what}"
        if in_group:
            return await asyncio.to_thread(default_settings.set_chat_default, bot, ctx.chat_id, kind, value)
        setter = (
            default_settings.set_global_default_model if kind == "model" else default_settings.set_global_default_effort
        )
        return await asyncio.to_thread(setter, bot, value)
    return ""


def _with_headline(text: str, headline: str) -> str:
    """把 headline 插到标题行下面（标题要留在第一行，右上角的刷新时间靠它对齐）。"""
    if not headline:
        return text
    title, _, rest = text.partition("\n")
    return f"{title}\n\n{headline}\n{rest}"


async def _codex_all_reply(chat_id: str, headline: str) -> Reply:
    import server_stats

    try:
        text, buttons = await asyncio.to_thread(_codex_all_view, chat_id)
    except Exception as e:
        text = f"📊 **Codex 账号**\n\n❌ 读取账号失败：{type(e).__name__}"
        buttons = [card_buttons.run_cmd_button("🔄 刷新", "/all", chat_id)]
    text = _with_headline(text, headline)
    if not chat_id:
        return text
    return {"text": text, "buttons": buttons, "corner": datetime.now(server_stats._TZ).strftime("%m-%d %H:%M:%S 刷新")}


# `/all switch <token>`、`/all model …` 是卡片上的按钮，会改本机全局凭证 / 配置，所以带参数要排队
@command(
    "all",
    help="`/all` — 用量 + 服务器状态一张卡（刷新按钮两块一起刷）；管理员还能在卡上一键换默认模型（Fable / Opus / Sonnet / Haiku）和默认推理强度（Low ~ Max）：**私聊里改全局**（所有 Claude bot），**群里改只对本群生效**（有「跟随全局」按钮）；也可发 `/all model fable`、`/all effort high`、`/all model global`",
    lock_free=LockFree.WHEN_BARE,
)
async def handle_all(ctx: CommandContext) -> Reply:
    """/all：用量 + 服务器状态一张卡，刷新按钮两块一起刷，右上角是刷新时间。

    样式按用户 2026-11-04 给的样板：用量用精简版（见 claude_usage._get_env_token_usage compact），
    服务器用 server_stats 的精简版；切号按钮紧跟在用量下面，服务器状态在按钮下面。
    返回 dict 多两个键给卡片排版：`corner`（右上角小字）、`after`（按钮下面的正文）。
    """
    import server_stats

    chat_id, bot = ctx.chat_id, ctx.bot
    cur = await ctx.store.get_current_raw(ctx.user_id, chat_id)
    runner = ctx.runner_or_default(cur.get("runner"))
    is_admin = bot is not None and user_acl.is_admin(bot.profile, ctx.user_id)
    in_group = _is_group_chat(chat_id, ctx.user_id)
    headline = await _apply_all_action(ctx, runner, in_group, is_admin)

    if runner == "codex":
        return await _codex_all_reply(chat_id, headline)

    async def _usage():
        if runner == "claude":
            # 走线程：会给每个 token 发一次真实 API 探测（见 /usage 的说明）
            return await asyncio.to_thread(claude_usage.get_usage, chat_id, True)
        return await usage_pages.handle_usage(replace(ctx, name="usage", args=""))

    usage, server = await asyncio.gather(_usage(), asyncio.to_thread(server_stats.get_report, True))
    if isinstance(usage, dict):
        usage_text, buttons = usage.get("text") or "", usage.get("buttons") or []
    else:
        usage_text, buttons = usage or "", []
    usage_text = _with_headline(usage_text, headline)

    if not chat_id:
        return f"{usage_text}\n\n{server}"
    all_buttons = _all_buttons(buttons, chat_id)
    if is_admin and str(getattr(bot.profile, "runner", "")).lower() == "claude":
        if in_group:
            all_buttons += default_settings.chat_model_buttons(bot, chat_id) + default_settings.chat_effort_buttons(
                bot, chat_id
            )
        else:
            all_buttons += default_settings.all_model_buttons(bot, chat_id) + default_settings.all_effort_buttons(
                chat_id
            )
    now = datetime.now(server_stats._TZ)
    return {"text": usage_text, "buttons": all_buttons, "after": server, "corner": now.strftime("%m-%d %H:%M:%S 刷新")}


def run_cmd_toast(cmd_text: str) -> str:
    """点 run_cmd 按钮后弹的 toast。"""
    if cmd_text == "/usage":
        return "正在刷新用量…"
    if cmd_text == "/all":
        return "正在刷新…"
    if cmd_text.startswith(ALL_SWITCH_PREFIX):
        return f"正在切换到 {claude_accounts.switch_target_label(cmd_text[len(ALL_SWITCH_PREFIX) :])}…"
    for prefix, what in ((default_settings.ALL_MODEL_PREFIX, "模型"), (default_settings.ALL_EFFORT_PREFIX, "推理强度")):
        if cmd_text.startswith(prefix):
            value = cmd_text[len(prefix) :].strip().lower()
            if value in default_settings.FOLLOW_GLOBAL_WORDS:
                return f"正在把默认{what}改成跟随全局…"
            name = (
                default_settings.effort_name(value)
                if prefix == default_settings.ALL_EFFORT_PREFIX
                else value.capitalize()
            )
            return f"正在把默认{what}改成 {name}…"
    return cmd_text
