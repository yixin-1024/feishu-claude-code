"""结果已经到手、进程还在退的会话。

codex app-server 关掉 stdin 后要 2 秒才退（12-25 线上 285 轮，末条记录到收尾 p50 2.5 秒），
这段时间没有任何新内容，用户却在干等。现在拿到结果就先收尾，退出放到后台看着；同一个会话
再开新进程之前必须等旧的退干净（wait_gone），两个进程不能同时写一份会话文件。
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from bg_tasks import spawn
from log_util import log

_LEAVING: dict[str, asyncio.Task] = {}

# 收尾最多 5 秒等自己退 + SIGTERM 3 秒 + SIGKILL 3 秒（codex_app_server._shutdown），留点余量
_WAIT_SECONDS = 20.0


class FinishedProcess:
    """交给上层的替身：对 /stop 和热重启来说，这一轮的进程已经结束了。

    不换的话，收尾发卡片的这两秒里进程还活着，/restart 会把它当成「接不了的任务」打断、
    重启后整轮重跑一遍。"""

    returncode = 0

    def __init__(self, proc: Any):
        self.pid = getattr(proc, "pid", None)

    async def wait(self) -> int:
        return 0


def leave(session_id: str, coro: Coroutine[Any, Any, None]) -> None:
    """coro 负责等这个会话的进程退出并清理；在后台跑完它。"""
    task = spawn(coro, name=f"process-exit-{session_id[:13]}")
    _LEAVING[session_id] = task

    def _done(t: asyncio.Task) -> None:
        if _LEAVING.get(session_id) is t:
            del _LEAVING[session_id]

    task.add_done_callback(_done)


async def wait_gone(session_id: str | None) -> None:
    """这个会话上一轮的进程还没退完就等它。起新进程之前调。"""
    task = _LEAVING.get(session_id or "")
    if task is None or task.get_loop() is not asyncio.get_running_loop():
        return
    # asyncio.wait 不会把取消传给 task：等的人被 /stop 取消了，清理照样做完
    _done, pending = await asyncio.wait({task}, timeout=_WAIT_SECONDS)
    if pending:
        log("global", "process", "warn", f"会话 {str(session_id)[:13]} 的旧进程 {_WAIT_SECONDS:.0f} 秒还没退完，先继续")
