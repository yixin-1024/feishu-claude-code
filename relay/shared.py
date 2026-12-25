"""分发层各模块共用的东西：事件循环、bot 注册表、重启闸门。

由 `dispatcher.configure()` 在启动时填好。读写都写成 `shared.xxx`，别 `from ... import`（会拿到旧值）。"""

from __future__ import annotations

import asyncio
import os

from bot_instance import BotInstance

# ── 注入点 ────────────────────────────────────────────────────

bot_loop: asyncio.AbstractEventLoop | None = None
bots: dict[str, BotInstance] = {}
restart_in_progress = False
restart_committed = False


def env_int(name: str, default: int) -> int:
    """读 env 里的非负整数，脏值 / 空值一律回落 default（别让配置笔误炸掉一轮对话）。"""
    try:
        return max(0, int(str(os.environ.get(name, "")).strip()))
    except (TypeError, ValueError):
        return default


def env_flag(name: str, default: str = "1") -> bool:
    return (os.environ.get(name, default) or default).strip().lower() not in ("0", "false", "no", "off")
