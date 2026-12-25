"""一个进程有没有活跃的子进程。

各 runner 每静默 30 秒都要在事件循环里问一次，用来区分「在跑长命令」和「卡死」。以前每次
同步起一个 pgrep：实测一次 46~98ms，这段时间所有 bot 都停着。Linux 直接读 /proc，不起进程；
没有 /proc 的机器（Mac）照旧用 pgrep。
"""

from __future__ import annotations

import os
import subprocess


def _from_proc(pid: int) -> bool | None:
    """读 /proc/<pid>/task/*/children。None = 这台机器上读不到，换 pgrep。"""
    try:
        tids = os.listdir(f"/proc/{pid}/task")
    except FileNotFoundError:
        # 进程没了：没有子进程。整个 /proc 都没有（Mac）才是「读不到」
        return False if os.path.exists("/proc/self/task") else None
    except OSError:
        return None
    readable = False
    for tid in tids:
        try:
            with open(f"/proc/{pid}/task/{tid}/children", encoding="ascii") as f:
                if f.read().strip():
                    return True
            readable = True
        except ProcessLookupError:
            readable = True  # 线程刚退出
        except OSError:
            # 线程刚退出时也是 ENOENT；一个都读不到（内核没编 CONFIG_PROC_CHILDREN）才算读不到
            continue
    return False if readable or not os.path.exists(f"/proc/{pid}") else None


def has_children(pid: int) -> bool:
    """进程是否有活跃子进程（说明在跑 bash 命令、编译等）。查不出来当没有。"""
    found = _from_proc(pid)
    if found is not None:
        return found
    try:
        return subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, timeout=5, check=False).returncode == 0
    except Exception:
        return False
