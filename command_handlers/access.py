"""谁能用 bot：/group 加白群、/add 加白人和 bot、/acl 操作者名单。"""

import os

import group_allowlist
import user_acl
from command_handlers.registry import CommandContext, command


async def _handle_group_command(args: str, bot) -> str:
    """/group add <chat_id> [cwd] — 加白名单 + 设默认 cwd"""
    if bot is None:
        return "❌ 内部错误：handler 缺少 bot 上下文"
    parts = args.split(None, 2)
    if not parts or parts[0].lower() != "add":
        return "⚠️ 用法：`/group add <chat_id> [cwd]`"
    if len(parts) < 2:
        return "⚠️ 用法：`/group add <chat_id> [cwd]`"

    chat_id = parts[1].strip()
    cwd_arg = parts[2].strip() if len(parts) >= 3 else ""
    cwd: str | None = None
    if cwd_arg:
        cwd = os.path.expanduser(cwd_arg)
        if not os.path.isdir(cwd):
            return f"❌ cwd 不存在: `{cwd}`"

    if not chat_id.startswith("oc_"):
        return f"⚠️ chat_id 看起来不对（应以 `oc_` 开头）: `{chat_id}`"

    if not group_allowlist.CHAT_ID_RE.match(chat_id):
        return f"⚠️ chat_id 含非法字符（只允许 `oc_` + 字母数字）: `{chat_id}`"

    profile = bot.profile
    changed, info = group_allowlist.add_chat_to_profile(profile, chat_id, cwd)

    lines = [f"✅ 已加白群 `{chat_id}` 到 profile **{profile.name}** —— 实时生效"]
    if cwd:
        lines.append(f"   默认 cwd: `{cwd}`")
    if changed:
        lines.append(f"   .env 已更新: `{info}`")
    elif info.startswith("❌"):
        lines.append(f"   ⚠️ .env 未落盘（重启后会丢）: {info}")
    else:
        lines.append("   .env 无变化（已存在）")
    lines.append("ℹ️  立即可用，无需 `/restart`。")
    return "\n".join(lines)


@command(
    "group", help="`/group add <chat_id> [cwd]` — 把群加白名单并设默认 cwd（实时生效 + 持久化到 .env）", admin_only=True
)
async def handle_group(ctx: CommandContext) -> str:
    return await _handle_group_command(ctx.args, ctx.bot)


async def _handle_names(ctx: CommandContext, args: str) -> str:
    # 用户发的 /acl /add 在 dispatcher 锁外处理（能拿到 @ 的人）；走到这里的是卡片按钮之类，
    # 没有 @ 目标，只能看名单、开关私聊、或写 ou_ id。
    if ctx.bot is None:
        return "❌ 内部错误：handler 缺少 bot 上下文"
    return await user_acl.handle_acl_command(ctx.bot, ctx.user_id, ctx.chat_id, args)


@command(
    "add",
    help="`/add @某人` — 加白（人和 bot 都行）：群里发只加这个群，私聊发加进全局名单（只有管理员能用）",
    admin_only=True,
)
async def handle_add(ctx: CommandContext) -> str:
    return await _handle_names(ctx, f"add {ctx.args}")


@command(
    "acl",
    help="`/acl` — 看谁能用我；`/acl remove @某人`、`/acl only @某人`、`/acl clear`、`/acl dm on|off`（只有管理员能用）",
    admin_only=True,
)
async def handle_acl(ctx: CommandContext) -> str:
    return await _handle_names(ctx, ctx.args)
