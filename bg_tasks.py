"""不等结果的后台任务统一从这里起。

直接 `asyncio.create_task(...)` 又不留引用有两个坑：事件循环只持有弱引用，任务可能跑到
一半就被回收；抛了异常也没人看，要等回收时才冒一句 "Task exception was never retrieved"。
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from log_util import log

_RUNNING: set[asyncio.Task] = set()


def spawn(coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task:
    """起一个后台任务，跑完前一直留着引用；出错按 name 记一行日志。要在事件循环里调用。"""
    task = asyncio.create_task(coro, name=name)
    _RUNNING.add(task)
    task.add_done_callback(_finished)
    return task


def _finished(task: asyncio.Task) -> None:
    _RUNNING.discard(task)
    if not task.cancelled() and (exc := task.exception()) is not None:
        log("global", "bg", "error", f"后台任务 {task.get_name()} 出错: {type(exc).__name__}: {exc}")
