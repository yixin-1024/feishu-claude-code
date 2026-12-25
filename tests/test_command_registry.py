"""命令注册表：一条命令的名字 / 权限 / 排队规则 / 帮助文本只在 `@command` 声明一次。"""

import re

import pytest

import commands
from command_handlers import help_page, registry
from command_handlers.registry import CommandContext, LockFree, command
from telegram_client import TelegramClient


def test_every_command_has_its_line_in_help_exactly_once():
    slots = re.findall(r"\{(\w+)\}", help_page.LAYOUT)
    assert sorted(slots) == sorted(entry.name for entry in registry.all_commands())
    assert all(entry.help for entry in registry.all_commands())


def test_help_mentions_every_name_and_leaves_no_placeholder():
    text = help_page.render()
    assert "{" not in text and "}" not in text
    # /h 和 /crons 是没写进帮助的顺手别名
    assert {n for n in registry.all_names() if not re.search(rf"`/{n}[` ]", text)} == {"h", "crons"}


def test_registering_the_same_name_twice_is_an_error():
    with pytest.raises(ValueError, match="/clear"):

        @command("clear")
        async def handle_other(ctx):
            return ""


def test_aliases_share_one_entry():
    assert registry.find("ws") is registry.find("workspace")
    assert registry.find("clear").name == "new"
    assert registry.find("commit") is None


def test_admin_only_commands():
    assert {entry.name for entry in registry.all_commands() if entry.admin_only} == {"group", "acl"}


async def test_admin_check_runs_before_the_handler(monkeypatch):
    ran = []

    async def handler(ctx: CommandContext):
        ran.append(ctx.name)
        return "ok"

    entry = registry.Command(names=("secret", "s"), handler=handler, admin_only=True)
    monkeypatch.setitem(registry._COMMANDS, "s", entry)
    bot = type("Bot", (), {"profile": type("P", (), {"admin_open_ids": {"ou_admin"}})()})()

    assert await commands.handle_command("s", "", "ou_x", "oc", None, bot=bot) == "⛔ 只有管理员能用 `/secret`。"
    assert ran == []
    assert await commands.handle_command("s", "", "ou_admin", "oc", None, bot=bot) == "ok"
    assert ran == ["s"]  # 处理函数看到的是用户敲的那个名字


def test_lock_free_modes():
    modes = {entry.name: entry.lock_free for entry in registry.all_commands()}
    assert modes["usage"] is LockFree.ALWAYS
    assert modes["model"] is LockFree.WHEN_BARE
    assert modes["new"] is LockFree.NEVER
    assert commands.is_lock_free_command("MODEL", "  ") and not commands.is_lock_free_command("model", "opus")


def test_telegram_menu_only_lists_real_commands():
    assert {name for name, _ in TelegramClient.MENU_COMMANDS} <= registry.all_names()
