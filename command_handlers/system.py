"""本机状态：/server /skills /mcp。"""

import asyncio
import os
import subprocess

from bot_config import CLAUDE_CLI
from command_handlers import card_buttons
from command_handlers.registry import CommandContext, LockFree, Reply, command


@command("server", "sys", help="`/server` 或 `/sys` — 本机 CPU / 负载 / 内存 / 磁盘 / 进程一屏看")
async def handle_server(ctx: CommandContext) -> Reply:
    import server_stats

    if not ctx.chat_id:
        return await asyncio.to_thread(server_stats.get_report)
    text, elements = await asyncio.to_thread(server_stats.get_report_rich)
    reply = {"text": text, "buttons": [card_buttons.run_cmd_button("🔄 刷新", "/server", ctx.chat_id)]}
    if elements:
        reply["body"] = elements  # 卡片上画指标卡 + 表格，text 是文字版
    return reply


PLUGINS_DIR = os.path.expanduser("~/.claude/plugins")


def _list_skills(chat_id: str = ""):
    """扫描 ~/.claude/plugins + ~/.claude/skills 目录，返回 dict(text, buttons) 或 str"""
    skills = []
    # 扫描 plugins (旧格式)
    if os.path.isdir(PLUGINS_DIR):
        for root, _dirs, files in os.walk(PLUGINS_DIR):
            if os.path.basename(root) != "commands":
                continue
            for fname in files:
                if not fname.endswith(".md"):
                    continue
                name = fname[:-3]
                fpath = os.path.join(root, fname)
                desc = _read_skill_desc(fpath)
                skills.append((name, desc))

    # 扫描 skills (新格式)
    skills_dir = os.path.expanduser("~/.claude/skills")
    if os.path.isdir(skills_dir):
        for entry in os.listdir(skills_dir):
            skill_md = os.path.join(skills_dir, entry, "SKILL.md")
            if os.path.isfile(skill_md):
                desc = _read_skill_desc(skill_md)
                skills.append((entry, desc))

    if not skills:
        return "暂无已安装的 skills。"

    skills.sort(key=lambda x: x[0])
    # 去重
    seen = set()
    unique = []
    for name, desc in skills:
        if name not in seen:
            seen.add(name)
            unique.append((name, desc))

    buttons = [
        {"text": f"/{name}", "value": {"action": "reply", "reply": f"/{name}", "cid": chat_id}}
        for name, desc in unique[:15]
    ]
    return {"text": f"🛠 **可用 Skills** ({len(unique)} 个)", "buttons": buttons}


def _read_skill_desc(fpath: str) -> str:
    """从 skill/command 的 md 文件中提取 description"""
    try:
        with open(fpath, encoding="utf-8") as f:
            in_frontmatter = False
            for line in f:
                line = line.strip()
                if line == "---" and not in_frontmatter:
                    in_frontmatter = True
                    continue
                if line == "---" and in_frontmatter:
                    break
                if in_frontmatter and line.startswith("description:"):
                    return line[len("description:") :].strip().strip('"')
    except OSError:
        pass
    return ""


@command("skills", help="`/skills` — 列出已安装的 Claude Skills", lock_free=LockFree.ALWAYS)
async def handle_skills(ctx: CommandContext) -> Reply:
    # 走线程：要 os.walk 整个 plugins/skills 目录树，插件多时能卡住事件循环
    return await asyncio.to_thread(_list_skills, ctx.chat_id)


def _list_mcp() -> str:
    """调用 claude mcp list 获取已配置的 MCP servers"""
    try:
        result = subprocess.run([CLAUDE_CLI, "mcp", "list"], capture_output=True, text=True, timeout=10, check=False)
        output = result.stdout.strip()
    except Exception as e:
        return f"❌ 获取 MCP 列表失败：{e}"

    if not output:
        return "暂无已配置的 MCP servers。\n\n用 `claude mcp add` 在终端添加。"

    return f"🔌 **已配置的 MCP Servers**\n\n{output}"


@command("mcp", help="`/mcp` — 列出已配置的 MCP Servers", lock_free=LockFree.ALWAYS)
async def handle_mcp(ctx: CommandContext) -> str:
    # 走线程：内部是 `claude mcp list` 子进程，最长 10s
    return await asyncio.to_thread(_list_mcp)
