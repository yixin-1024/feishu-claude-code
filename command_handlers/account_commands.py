"""/accounts 和 /switch：按当前 runner 分给 Claude / codex / agy 各自的实现。"""

import asyncio

from command_handlers import account_admin, agy_accounts, claude_accounts, codex_accounts
from command_handlers.registry import CommandContext, LockFree, Reply, command


@command(
    "accounts",
    help="`/accounts` — 账户全景（Claude runner：Max 用量 + 智能切换状态；agy runner：Antigravity 账号；codex runner：ChatGPT 账号的套餐 / 7 天用量 / 重置时间）",
    lock_free=LockFree.ALWAYS,
)
async def handle_accounts(ctx: CommandContext) -> Reply:
    cur = await ctx.store.get_current(ctx.user_id, ctx.chat_id)
    runner = ctx.runner_or_default(getattr(cur, "runner", ""))
    if runner == "agy":
        return await asyncio.to_thread(agy_accounts.get_agy_accounts, ctx.chat_id)
    if runner == "codex":
        return await asyncio.to_thread(codex_accounts.get_codex_accounts, ctx.chat_id)
    return await asyncio.to_thread(claude_accounts.get_accounts)


@command(
    "switch",
    help="`/switch <账户>` — 切换本机全局账户，只限管理员（Claude Code；agy runner 下切 Antigravity 账号，`/switch save [名字]` 存当前号；codex runner 下切 ChatGPT 账号，本机所有 codex bot 共用，`/switch add` 手机设备码登录加新号、`/switch remove <名字>` 删快照）",
)
async def handle_switch(ctx: CommandContext) -> Reply:
    cur = await ctx.store.get_current(ctx.user_id, ctx.chat_id)
    runner = ctx.runner_or_default(getattr(cur, "runner", ""))
    # agy 也有多号切换（凭证在 keychain 的 gemini/antigravity 条目里）
    if runner == "agy":
        return await asyncio.to_thread(agy_accounts.handle_agy_switch, ctx.args, ctx.user_id, ctx.chat_id, ctx.bot)
    # codex 也能切 ChatGPT 号（本机所有 codex bot 共用 ~/.codex/auth.json）
    if runner == "codex":
        return await codex_accounts.handle_codex_switch(ctx.args, ctx.user_id, ctx.chat_id, ctx.bot)
    if runner != "claude":
        return (
            "⚠️ `/switch` 只用于 Claude Code / agy / codex 账号切换。\n"
            f"当前 chat runner 是 `{runner}`；可先发送 `/runner claude` 或 `/runner agy`。"
        )
    name = ctx.args.strip()
    if not name:
        return await asyncio.to_thread(claude_accounts.get_account_switch_picker, ctx.chat_id)
    if not account_admin.is_account_admin(ctx.bot, ctx.user_id):
        return account_admin.admin_only_text("claude")
    return await asyncio.to_thread(claude_accounts.switch_claude_account, name)
