"""斜杠命令的入口：解析一行命令、查注册表、过统一的权限检查、交给处理函数。

命令的实现在 command_handlers/（怎么加命令见那个包的说明）。这里只放 dispatcher 要用的三个函数，
别的名字请直接从它所在的模块 import。
"""

import user_acl
from command_handlers import (
    access,
    account_commands,
    crons,
    effort_levels,
    help_page,
    model_panel,
    overview,
    quick_switch,
    registry,
    session_status,
    sessions,
    supervisor,
    system,
    usage_pages,
    workdir,
)
from command_handlers.registry import CommandContext, Reply
from session_store import SessionStore

# 命令在各自模块被 import 时登记，所以有 `@command` 的模块都要列在这里
COMMAND_MODULES = (
    access,
    account_commands,
    crons,
    effort_levels,
    help_page,
    model_panel,
    overview,
    quick_switch,
    session_status,
    sessions,
    supervisor,
    system,
    usage_pages,
    workdir,
)


def parse_command(text: str) -> tuple[str, str] | None:
    """
    尝试解析斜杠命令。
    返回 (command, args) 或 None（不是命令）。
    """
    text = text.strip()
    if not text.startswith("/"):
        return None
    parts = text[1:].split(None, 1)
    if not parts:
        # 裸 "/"（Telegram 手机端点开命令菜单最容易手滑发出来的东西）。
        # 不返回 None 的话 parts[0] 直接越界，异常一路冒出 handler，用户什么都收不到，
        # 连 "/" 的命令菜单也永远出不来。
        return None
    cmd = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    return cmd, args


def is_lock_free_command(cmd: str, args: str = "") -> bool:
    """这条命令能不能绕过 per-chat 锁、和正在跑的任务并行处理（每条命令登记时声明，见 registry.LockFree）。"""
    return registry.is_lock_free(cmd, args)


async def handle_command(cmd: str, args: str, user_id: str, chat_id: str, store: SessionStore, bot=None) -> Reply:
    """处理命令，返回回复文本 / 卡片。返回 None 表示不是 bot 命令，应转发给 Claude（如 /commit 等 skill）。"""
    entry = registry.find(cmd)
    if entry is None:
        return None
    if entry.admin_only and bot is not None and not user_acl.is_admin(bot.profile, user_id):
        return f"⛔ 只有管理员能用 `/{entry.name}`。"
    return await entry.handler(CommandContext(cmd, args, user_id, chat_id, store, bot))
