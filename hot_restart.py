"""热重启：/restart 时正在跑的任务不停，bot 进程原地换成新代码（execve），新进程把任务接回去。

流程（restarting.handle_restart_request 编排）：
1. 预检：用新代码在子进程里 import 一遍主要模块，起不来就不重启，把报错回给用户。
2. 托管中的任务（run_host.HostedProcess 且 runner 挂了 hot_snapshot）：打包交接信息；
   没法接管的（没托管的后端、还在排队的）照旧走「打断 + 自动续跑」。
3. 交接信息写进 handoff 文件，`os.execv` 换成新代码——PID 不变，systemd 无感，
   托管壳不是我们的子进程，完全不受影响。
4. 新进程启动时（main.py，入站通道连上之前）读 handoff，逐个挂回托管进程接着跑、接着刷卡片。

为什么用 execve 而不是退出后让 systemd 重拉：重拉要改 KillMode（否则 systemd 会把
cgroup 里的托管壳一起杀掉），那会连带改变其它后端的清理行为；execve 不碰 systemd，
崩溃 / systemctl stop 时的清理和以前完全一样。

开关：CC_LARK_HOT_RESTART=0 整体退回冷重启；/restart cold 单次冷重启；
CC_LARK_RESTART_PREFLIGHT=0 关掉预检（/restart force 单次跳过）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable

ENV_HANDOFF = "CC_LARK_HOT_HANDOFF"

# 预检要能 import 的模块：主程序 + 改得最多的几个。import 不应有副作用（不连 WS、不起调度）。
_PREFLIGHT_MODULES = (
    "bot_config",
    "commands",
    "dispatcher",
    # relay 包（tests/test_architecture.py 查有没有漏）
    "relay.asking",
    "relay.batches",
    "relay.card_actions",
    "relay.command_cards",
    "relay.finishing",
    "relay.followups",
    "relay.interject",
    "relay.live_card",
    "relay.messages",
    "relay.recovery",
    "relay.restarting",
    "relay.resume_records",
    "relay.retries",
    "relay.run_core",
    "relay.run_entry",
    "relay.run_metrics",
    "relay.run_state",
    "relay.run_text",
    "relay.run_view",
    "relay.session_commands",
    "relay.shared",
    "relay.spawning",
    "relay.stopping",
    "relay.takeover",
    "relay.tasks",
    "relay.tool_trace",
    "relay.wakeups",
    "http_server",
    "runtime",
    "scheduler",
    "agent_runner",
    "claude_runner",
    "codex_runner",
    "codex_app_server",
    "agy_runner",
    "pi_runner",
    "pi_rpc",
    "run_host",
    "hot_restart",
    "main",
)


def enabled() -> bool:
    raw = (os.getenv("CC_LARK_HOT_RESTART") or "1").strip().lower()
    if raw in ("0", "off", "false", "no"):
        return False
    return hasattr(os, "execv") and (sys.platform.startswith("linux") or sys.platform == "darwin")


def _base_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def handoff_path() -> str:
    override = (os.getenv("CC_LARK_HOT_HANDOFF_PATH") or "").strip()
    if override:
        return override
    return os.path.join(_base_dir(), "data", "hot_handoff.json")


# ── 预检 ───────────────────────────────────────────────────────────────


def preflight(timeout: float = 120.0) -> tuple[bool, str]:
    """用磁盘上的新代码在子进程里 import 一遍。返回 (能不能起来, 报错摘要)。

    子进程带 CC_LARK_PREFLIGHT=1，不读 .env 以外的东西、不连任何外部服务——只验证
    「新代码至少能 import」，挡住语法错 / 缺依赖 / 模块级异常这类一换就崩的错误。
    """
    if (os.getenv("CC_LARK_RESTART_PREFLIGHT") or "1").strip().lower() in ("0", "off", "false", "no"):
        return True, ""
    code = (
        # 和 main.py 一样先裁剪 SDK：验证的就是待会儿真要跑的那条路，也省 3 秒
        "import importlib, bot_config, lark_slim\nlark_slim.install()\n"
        f"for m in {list(_PREFLIGHT_MODULES)!r}:\n    importlib.import_module(m)\nprint('ok')\n"
    )
    env = os.environ.copy()
    env["CC_LARK_PREFLIGHT"] = "1"
    env.pop(ENV_HANDOFF, None)
    try:
        r = subprocess.run(
            [sys.executable, "-c", code],
            cwd=_base_dir(),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"新代码 import 超过 {int(timeout)} 秒没完成"
    except Exception as e:
        return False, f"预检没跑起来：{type(e).__name__}: {e}"
    if r.returncode == 0 and r.stdout.strip().endswith("ok"):
        return True, ""
    tail = (r.stderr or r.stdout or "").strip().splitlines()
    return False, "\n".join(tail[-12:])[-1500:] or f"exit {r.returncode}"


# ── 交接文件 ───────────────────────────────────────────────────────────


def write_handoff(records: list[dict], path: str | None = None) -> str:
    path = path or handoff_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": time.time(), "pid": os.getpid(), "records": records}, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return path


def take_handoff(path: str) -> list[dict]:
    """读出并删掉交接文件（只接管一次：接管途中再崩，就交给续跑兜底）。"""
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"[hot] ⚠️ 读交接文件失败 {path}: {type(e).__name__}: {e}", flush=True)
        return []
    finally:
        try:
            os.replace(path, f"{path}.taken")
        except OSError:
            pass
    recs = data.get("records") if isinstance(data, dict) else None
    return [r for r in (recs or []) if isinstance(r, dict)]


# ── 原地换代码 ─────────────────────────────────────────────────────────


def exec_self(path: str, flush_state: Callable[[], None]) -> None:
    """execve 成新代码。PID 不变，fd 除 0/1/2 外都随 exec 关掉（Python 默认 CLOEXEC）。

    `flush_state`：换掉进程前最后一步要落盘的东西（会话文件），由调用方给，本模块不认识会话层。"""
    if os.getenv("PYTEST_CURRENT_TEST"):
        # 测试里绝不能真 execve：会把 pytest 自己换掉、从头再跑一遍（死循环）
        raise RuntimeError("exec_self called under pytest")
    flush_state()
    os.environ[ENV_HANDOFF] = path
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    argv = [sys.executable] + list(sys.argv)
    os.execv(sys.executable, argv)


# ── 新进程：收养上一个镜像留下的子进程 ─────────────────────────────────


def reap_inherited_children() -> int:
    """exec 前的子进程（lark-cli、被停掉的 runner……）现在是我们的孩子，但新镜像的
    asyncio 不认识它们，退出后会变僵尸。开机时记下它们，后台线程逐个 waitpid。"""
    pids: set[int] = set()
    try:
        for tid in os.listdir("/proc/self/task"):
            try:
                with open(f"/proc/self/task/{tid}/children", encoding="utf-8") as f:
                    pids.update(int(x) for x in f.read().split() if x.isdigit())
            except OSError:
                continue
    except OSError:
        return 0
    for pid in pids:

        def _wait(p=pid):
            try:
                os.waitpid(p, 0)
            except ChildProcessError:
                pass
            except Exception:
                pass

        threading.Thread(target=_wait, name=f"reap-{pid}", daemon=True).start()
    return len(pids)
