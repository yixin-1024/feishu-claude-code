"""进程由谁拉起（launchd / systemd / .app），怎么重启；/restart 和 /stop 的兜底回复。"""

import asyncio
import os
import shlex
import subprocess
import sys

from command_handlers.registry import CommandContext, command

APP_PATH = "/Applications/cc-lark.app"

# launchd 托管时的服务 label（可用 env 覆盖）。生产部署是 `launchctl submit`
# 出来的 KeepAlive 任务，进程退出即被拉起 —— 这才是当前真实的重启入口。
LAUNCHD_LABEL = os.getenv("CC_LARK_LAUNCHD_LABEL", "cc-lark-main")


def _launchd_target() -> str | None:
    """若当前进程由 launchd KeepAlive 托管，返回 `gui/<uid>/<label>`，否则 None。

    判定：label 在 launchd 里可查到（`launchctl print` 成功）。生产部署下
    main.py 由该任务 exec 出来，父进程是 launchd(PID 1)；这里以 label 可查为准，
    PPID 仅作辅助信号（exec 部署下为 1）。

    非 macOS 直接 None：launchd 是 macOS 独有的，Linux 上没必要每次 /restart 都
    去 spawn 一个必然 ENOENT 的 `launchctl`（restart_strategy 会接着探 systemd）。
    """
    if sys.platform != "darwin":
        return None
    target = f"gui/{os.getuid()}/{LAUNCHD_LABEL}"
    try:
        r = subprocess.run(
            ["launchctl", "print", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False
        )
        return target if r.returncode == 0 else None
    except Exception:
        return None


def _systemd_unit() -> str | None:
    """Return the current systemd service unit when it can safely relaunch us.

    The unit name comes from the kernel-owned cgroup path rather than config, then
    ``systemctl show`` must confirm all three safety properties:

    - the unit is active;
    - this process is the unit's MainPID;
    - ``Restart=always`` will relaunch it after a clean exit.

    Any ambiguity is treated as unsupported so ``/restart`` can never turn into
    an accidental service stop.
    """
    if not sys.platform.startswith("linux"):
        return None

    try:
        with open("/proc/self/cgroup", encoding="utf-8") as cgroup_file:
            cgroup_lines = cgroup_file.readlines()
    except OSError:
        return None

    unit = None
    for line in cgroup_lines:
        cgroup_path = line.rstrip("\n").split(":", 2)[-1]
        for component in reversed(cgroup_path.split("/")):
            if component.endswith(".service"):
                unit = component
                break
        if unit:
            break
    if not unit:
        return None

    try:
        result = subprocess.run(
            [
                "systemctl",
                "show",
                "--property=MainPID",
                "--property=ActiveState",
                "--property=Restart",
                "--no-pager",
                "--",
                unit,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None

    properties = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            properties[key] = value
    if (
        properties.get("MainPID") != str(os.getpid())
        or properties.get("ActiveState") != "active"
        or properties.get("Restart") != "always"
    ):
        return None
    return unit


def restart_strategy() -> str:
    """返回当前会走哪条重启路径：launchd / systemd / app / bare。"""
    if _launchd_target():
        return "launchd"
    if _systemd_unit():
        return "systemd"
    if os.path.isdir(APP_PATH):
        return "app"
    return "bare"


def trigger_restart() -> None:
    """重启当前 cc-lark 进程，按部署形态自动选路径：

    1. **launchd**（当前生产形态）：`launchctl kickstart -k <target>` 让 launchd
       原子地杀掉当前进程并重新拉起。**绝不 `open .app`** —— 老逻辑同时 open .app
       又被 KeepAlive 拉起会变双实例抢 9981 端口（历史 bug 根源）。kickstart 没
       生效时 3s 兜底 os._exit，由 KeepAlive 补拉。
    2. **systemd**（Linux）：确认当前进程是 active unit 的 MainPID，且
       `Restart=always`，再正常退出并由 systemd 拉起；不需要 sudo 或 shell。
    3. **app**（旧 .app 部署）：清 .app 残留进程树再 open，保留兼容。
    4. **bare**（手动 `python main.py`，无 supervisor）：拒绝退出，避免停服。
    """
    target = _launchd_target()
    if target:
        # detached：先等我们把 ack 发完，再 kickstart -k（kill + relaunch 原子）。
        script = f"sleep 1; launchctl kickstart -k {shlex.quote(target)}"
        subprocess.Popen(
            ["sh", "-c", script],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        # 兜底：kickstart 若未能杀掉我们，自退让 KeepAlive 拉起（不会双实例：
        # KeepAlive 只维持一个；kickstart 已把旧的杀掉时这个 _die 不会触发）。
        asyncio.get_event_loop().call_later(3.0, lambda: os._exit(0))
        return

    if _systemd_unit():
        # Dispatcher 已经发完回执并中断 active runs；稍作延迟让最后的 Lark
        # 请求落地，然后 clean-exit。Restart=always 会在 RestartSec 后原子拉起。
        asyncio.get_event_loop().call_later(1.0, lambda: os._exit(0))
        return

    if os.path.isdir(APP_PATH):
        quoted_app = shlex.quote(APP_PATH)
        # 按 wrapper 的显式 PID 收尾，**绝不用 `pkill -f <APP_PATH>`** —— 那个
        # pattern 会命中本 detached 脚本自身的命令行（含 `open` 的路径参数），
        # 把脚本在跑到 open 之前就 kill 掉（self-match 自杀，历史隐患）。
        # main.py 一旦 os._exit，wrapper 的 `wait` 返回即自跑 cleanup（杀 ngrok+退出），
        # 这里 kill -TERM 只是 wrapper 卡死时的兜底（不 KILL，留 trap 收 ngrok）；
        # 随后 sleep 让 ngrok 远端 endpoint 释放，再全新 open。
        wrapper_pid = os.getppid()
        script = f"sleep 2; kill -TERM {int(wrapper_pid)} 2>/dev/null || true; sleep 3; open {quoted_app}"
        subprocess.Popen(
            ["sh", "-c", script],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        asyncio.get_event_loop().call_later(2.0, lambda: os._exit(0))
        return

    raise RuntimeError("no supported supervisor; refusing to stop the service")


@command("stop", help="`/stop` — 停止当前正在运行的任务（请单独发送；同条消息后的文字不会执行）")
async def handle_stop(ctx: CommandContext) -> str:
    return "⏹ /stop 命令在消息队列外处理，如果看到这条说明当前没有运行中的任务。"


@command(
    "restart",
    help="`/restart` — 热重启：换上新代码，正在跑的 Claude / Codex / agy 任务不中断（群聊需 @ 当前 bot）；新代码起不来就不重启。`/restart cold` 冷重启（打断任务、起来后自动续跑），`/restart force` 冷重启且跳过预检",
)
async def handle_restart(ctx: CommandContext) -> str:
    # 真正重启必须由 dispatcher 统一编排：先把提醒发出去，再中断 active
    # runs，最后触发 supervisor。这里绝不能先 trigger_restart 再等调用方回复。
    return "⚠️ 请单独发送 `/restart`；重启将由消息分发器安全执行。"
