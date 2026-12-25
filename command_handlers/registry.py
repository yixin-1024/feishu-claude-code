"""命令注册表：一条命令的名字、别名、权限、排队规则和帮助文本都在 `@command` 这一处声明。"""

from __future__ import annotations

import enum
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from session_store import SessionStore

Reply = str | dict | None


@dataclass(frozen=True)
class CommandContext:
    """处理函数收到的全部东西。chat_id 是会话键（群 `oc_x[:omt_y]` / 私聊 = user_id，可能为空）。"""

    name: str  # 用户敲的那个名字（可能是别名）
    args: str
    user_id: str
    chat_id: str
    store: SessionStore
    bot: Any = None

    @property
    def profile(self):
        return getattr(self.bot, "profile", None)

    @property
    def profile_name(self) -> str:
        return getattr(self.profile, "name", "") or ""

    def runner_or_default(self, session_runner: str | None) -> str:
        """会话里记的 runner；没记就用这个 bot 的。"""
        return str(session_runner or getattr(self.profile, "runner", "claude")).lower()


class LockFree(enum.Enum):
    """能不能绕过 per-chat 锁、和正在跑的任务并行处理。

    只读当前状态、不改 session、不拉 runner 的命令，和「前面那条消息在跑什么」毫无关系。让它们
    跟在 per-chat 锁后面排队，只会得到"任务跑 20 分钟、想看一眼 /usage 也得等 20 分钟"这种
    纯粹的体验损失，所以 dispatcher 在锁外直接放行。

    判定必须保守：只要**可能写 session**（开新会话 / 换 runner / 换模型 / 改 cwd），就得留在
    锁里 —— 正在跑的那个 run 结束时会把 session_id 写回 store，并发改写会串台。
    """

    NEVER = "never"
    ALWAYS = "always"
    # 不带参数时是纯展示（列当前值 + 给切换按钮），一带参数就落库。
    # 按钮点出去走的是 handle_menu_command，本来就在锁外，行为一致。
    WHEN_BARE = "when_bare"


Handler = Callable[[CommandContext], Awaitable[Reply]]


@dataclass(frozen=True)
class Command:
    names: tuple[str, ...]  # 第一个是正名，后面是别名
    handler: Handler
    help: str = ""  # /help 里的那一行；排在哪由 help_page.LAYOUT 决定
    lock_free: LockFree = LockFree.NEVER
    admin_only: bool = False

    @property
    def name(self) -> str:
        return self.names[0]


_COMMANDS: dict[str, Command] = {}  # 正名和别名都是键


def command(
    *names: str, help: str = "", lock_free: LockFree = LockFree.NEVER, admin_only: bool = False
) -> Callable[[Handler], Handler]:
    """登记一条命令。原样返回被装饰的函数，所以可以叠着用（几组名字共用一个处理函数）。"""

    def register(handler: Handler) -> Handler:
        entry = Command(names=names, handler=handler, help=help, lock_free=lock_free, admin_only=admin_only)
        for name in names:
            if name in _COMMANDS:
                raise ValueError(f"命令 /{name} 重复登记")
            _COMMANDS[name] = entry
        return handler

    return register


def find(name: str) -> Command | None:
    return _COMMANDS.get(name)


def all_names() -> frozenset[str]:
    """bot 自己处理的全部命令（含别名）；其余 /xxx 转发给 agent。"""
    return frozenset(_COMMANDS)


def all_commands() -> list[Command]:
    """每条命令一项（别名不重复出现），按登记顺序。"""
    return list(dict.fromkeys(_COMMANDS.values()))


def is_lock_free(name: str, args: str = "") -> bool:
    entry = find((name or "").lower())
    if entry is None:
        return False
    if entry.lock_free is LockFree.WHEN_BARE:
        return not (args or "").strip()
    return entry.lock_free is LockFree.ALWAYS
