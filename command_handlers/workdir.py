"""工作目录：/cd /ls /exec /workspace。"""

import asyncio
import os
import shlex

from bot_config import DEFAULT_CWD
from command_handlers import card_buttons
from command_handlers.registry import CommandContext, LockFree, Reply, command
from session_store import SessionStore


@command("cd", help="`/cd [路径]` — 切换工具执行的工作目录")
async def handle_cd(ctx: CommandContext) -> str:
    if not ctx.args:
        return "⚠️ 用法：`/cd [路径]`"
    path = os.path.expanduser(ctx.args)
    if not os.path.isdir(path):
        return f"❌ 路径不存在：`{path}`"
    old_name = (await ctx.store.get_current_raw(ctx.user_id, ctx.chat_id)).get("workspace", "")
    await ctx.store.set_cwd(ctx.user_id, ctx.chat_id, path)
    suffix = "，并解除原工作空间绑定" if old_name else ""
    return f"✅ 工作目录已切换为 `{path}`{suffix}"


async def _list_directory(user_id: str, chat_id: str, store: SessionStore, args: str) -> str:
    cur = await store.get_current_raw(user_id, chat_id)
    base_dir = cur.get("cwd", DEFAULT_CWD)
    raw_target = args.strip()

    if not raw_target:
        target = base_dir
        display_target = "."
    elif os.path.isabs(raw_target):
        target = os.path.expanduser(raw_target)
        display_target = target
    else:
        target = os.path.abspath(os.path.join(base_dir, os.path.expanduser(raw_target)))
        display_target = raw_target

    if not os.path.exists(target):
        return f"❌ 路径不存在：`{display_target}`\n当前工作目录：`{base_dir}`"

    if not os.path.isdir(target):
        return f"❌ 目标不是目录：`{display_target}`"

    try:
        entries = []
        with os.scandir(target) as it:
            for entry in it:
                suffix = "/" if entry.is_dir() else ""
                entries.append((not entry.is_dir(), entry.name.lower(), f"`{entry.name}{suffix}`"))
    except OSError as e:
        return f"❌ 读取目录失败：{e}"

    entries.sort()
    preview = [item[2] for item in entries[:50]]
    hidden_count = max(0, len(entries) - len(preview))

    lines = ["📁 **目录内容**", f"请求路径：`{display_target}`", f"绝对路径：`{target}`"]
    if not preview:
        lines.append("（空目录）")
        return "\n".join(lines)

    lines.append("")
    lines.extend(preview)
    if hidden_count:
        lines.append("")
        lines.append(f"…… 还有 {hidden_count} 项未显示")
    return "\n".join(lines)


@command("ls", help="`/ls [路径]` — 查看当前工作目录下的文件/目录", lock_free=LockFree.ALWAYS)
async def handle_ls(ctx: CommandContext) -> str:
    return await _list_directory(ctx.user_id, ctx.chat_id, ctx.store, ctx.args)


_EXEC_TIMEOUT_SEC = 30
_EXEC_MAX_OUTPUT = 3000


async def _exec_shell(user_id: str, chat_id: str, store: SessionStore, args: str) -> str:
    if not args:
        return "⚠️ 用法：`/exec <shell命令>`，例如：`/exec git status`"
    cur = await store.get_current_raw(user_id, chat_id)
    cwd = cur.get("cwd", DEFAULT_CWD)
    if not os.path.isdir(cwd):
        return f"❌ 当前 cwd 不存在：`{cwd}`"

    try:
        proc = await asyncio.create_subprocess_shell(
            args, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except Exception as e:
        return f"❌ 启动失败：{type(e).__name__}: {e}"

    timed_out = False
    try:
        out_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=_EXEC_TIMEOUT_SEC)
    except TimeoutError:
        timed_out = True
        try:
            proc.kill()
        except Exception:
            pass
        out_bytes = b""

    output = (out_bytes or b"").decode("utf-8", errors="replace")
    truncated = len(output) > _EXEC_MAX_OUTPUT
    if truncated:
        output = output[:_EXEC_MAX_OUTPUT] + f"\n...（输出超过 {_EXEC_MAX_OUTPUT} 字符已截断）"
    if not output.strip():
        output = "（无输出）"

    header = [f"💻 `$ {args}`", f"📂 cwd: `{cwd}`"]
    if timed_out:
        header.append(f"⏱ 超时（>{_EXEC_TIMEOUT_SEC}s），已终止")
    else:
        header.append(f"返回码：`{proc.returncode}`")
    return "\n".join(header) + f"\n```\n{output}\n```"


@command("exec", help="`/exec <命令>` — 在当前 cwd 执行 shell 命令（30s 超时）")
async def handle_exec(ctx: CommandContext) -> str:
    return await _exec_shell(ctx.user_id, ctx.chat_id, ctx.store, ctx.args)


async def _format_workspace_list(user_id: str, chat_id: str, store: SessionStore):
    cur = await store.get_current_raw(user_id, chat_id)
    current_name = cur.get("workspace", "")
    current_cwd = cur.get("cwd", "~")
    workspaces = store.list_workspaces(user_id)

    lines = ["🗂 **工作空间**"]
    lines.append(f"当前：`{current_name or '（未命名）'}` → `{current_cwd}`")

    buttons = []
    if workspaces:
        for name, _path in workspaces.items():
            marker = " ✓" if name == current_name else ""
            buttons.append(card_buttons.run_cmd_button(f"📁 {name}{marker}", f"/ws use {name}", chat_id))

    if buttons:
        lines.append(f"已保存 {len(workspaces)} 个，点击切换：")
        return {"text": "\n".join(lines), "buttons": buttons}

    lines.append("还没有已保存的工作空间。")
    lines.append("`/ws save 名称 [路径]` 保存")
    return "\n".join(lines)


async def _handle_workspace_command(args: str, user_id: str, chat_id: str, store: SessionStore) -> str:
    if not args:
        return await _format_workspace_list(user_id, chat_id, store)

    try:
        parts = shlex.split(args)
    except ValueError as e:
        return f"❌ 参数解析失败：{e}"

    if not parts:
        return await _format_workspace_list(user_id, chat_id, store)

    action = parts[0].lower()

    if action in {"list", "ls"}:
        return await _format_workspace_list(user_id, chat_id, store)

    if action in {"save", "add"}:
        if len(parts) < 2:
            return "⚠️ 用法：`/ws save 名称 [路径]`"
        name = parts[1]
        path = (await store.get_current_raw(user_id, chat_id)).get("cwd", DEFAULT_CWD)
        if len(parts) >= 3:
            path = os.path.expanduser(parts[2])
        if not os.path.isdir(path):
            return f"❌ 路径不存在：`{path}`"
        await store.save_workspace(user_id, name, path)
        return f"✅ 已保存工作空间 `{name}` → `{path}`"

    if action == "use":
        if len(parts) != 2:
            return "⚠️ 用法：`/ws use 名称`"
        name = parts[1]
        path = await store.bind_workspace(user_id, chat_id, name)
        if not path:
            return f"❌ 未找到工作空间：`{name}`，先用 `/ws save {name} 路径` 保存。"
        return f"✅ 当前群组已绑定工作空间 `{name}`\n工作目录：`{path}`\n如需清空旧上下文，可继续发送 `/new`。"

    if action == "set":
        if len(parts) != 2:
            return "⚠️ 用法：`/ws set 路径`"
        path = os.path.expanduser(parts[1])
        if not os.path.isdir(path):
            return f"❌ 路径不存在：`{path}`"
        old_name = (await store.get_current_raw(user_id, chat_id)).get("workspace", "")
        await store.set_cwd(user_id, chat_id, path)
        suffix = "，并解除原工作空间绑定" if old_name else ""
        return f"✅ 当前群组工作目录已切换为 `{path}`{suffix}"

    if action in {"remove", "delete", "rm"}:
        if len(parts) != 2:
            return "⚠️ 用法：`/ws remove 名称`"
        name = parts[1]
        if not await store.delete_workspace(user_id, name):
            return f"❌ 未找到工作空间：`{name}`"
        return f"✅ 已删除工作空间 `{name}`"

    return f"❌ 未知子命令：`{action}`\n可用：`list`、`save`、`use`、`set`、`remove`"


@command("workspace", "ws", help="`/workspace` 或 `/ws` — 保存/切换群组工作空间", lock_free=LockFree.WHEN_BARE)
async def handle_workspace(ctx: CommandContext) -> Reply:
    return await _handle_workspace_command(ctx.args, ctx.user_id, ctx.chat_id, ctx.store)
