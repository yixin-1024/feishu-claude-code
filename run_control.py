import asyncio
import os
import signal
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from bot_config import THREAD_SHARED_SESSION

_KILL_WAIT_TIMEOUT_SECONDS = 1.0


def _kill_pgroup(proc, sig: int) -> bool:
    """仅终止 proc 自己领导的独立进程组。

    runner 正常应以 start_new_session=True 启动，满足 pid == pgid。这里仍做
    fail-closed 校验：共享 bot 进程组或不是组长时绝不 killpg，交给调用方退回
    单 PID terminate/kill，避免一个 runner 配置遗漏把 main.py / wrapper 一起杀掉。
    """
    try:
        pid = int(proc.pid)
        pgid = os.getpgid(pid)
        if pgid != pid or pgid == os.getpgrp():
            return False
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError, AttributeError, TypeError, ValueError):
        return False


def _descendant_pids(pid) -> list[int]:
    """pid 的整棵子孙进程（pgrep -P 逐层找；Linux / macOS 通用）。拿不到就空列表。"""
    try:
        root = int(pid)
    except (TypeError, ValueError):
        return []
    if root <= 1:
        return []
    found: list[int] = []
    frontier = [root]
    while frontier and len(found) < 500:
        try:
            out = subprocess.run(
                ["pgrep", "-P", ",".join(str(p) for p in frontier)],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            ).stdout
        except Exception:
            break
        frontier = [int(x) for x in out.split() if x.isdigit() and int(x) not in found]
        found.extend(frontier)
    return found


def _terminate_pids(pids: list[int]) -> None:
    """SIGTERM 还活着的进程（已经退出的忽略）。只用于刚记下的 runner 子孙进程。"""
    me = os.getpid()
    for pid in pids:
        if pid in (me, os.getppid()) or pid <= 1:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def _kill_orphaned_group(proc) -> None:
    """组长已经退出后，SIGTERM 它留下的同组进程。

    组长被回收后 getpgid(pid) 会失败，_kill_pgroup 用不了；runner 都是
    start_new_session=True 起的，pgid == 组长 pid，直接按 pid killpg。绝不碰 bot
    自己所在的组。组里已经没人时 ProcessLookupError，忽略。
    """
    try:
        pgid = int(proc.pid)
        if pgid <= 1 or pgid == os.getpgrp():
            return
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, AttributeError, TypeError, ValueError):
        pass


@dataclass
class ActiveRun:
    user_id: str
    chat_id: str
    card_msg_id: str
    proc: object | None = None
    stop_requested: bool = False
    stop_announced: bool = False
    # 最近一次流式渲染的正文（不含计时 footer）。/stop 用它把「已停止」标记
    # 追加在已展示内容之后，而不是整卡覆盖，从而保留停止前的进度。
    last_body: str = ""
    # 流式 push、最终落卡与 /stop|/restart 中断提示共用这把锁。
    # 中断提示会等待已在途的旧写入结束后最后落卡，后续写入看到 stop flag 跳过。
    card_update_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # ── 重启后自动续跑用（resume_store）──────────────────────
    # /restart 广播时只拿得到 ActiveRun，续跑需要的原始指令 / 回复锚点都得挂在这里。
    prompt: str = ""
    anchor_msg_id: str = ""
    is_group: bool = False
    thread_id: str = ""
    resume_key: str = ""
    # True = 收尾时别删落盘记录（重启中断，留给下个进程续跑）。
    keep_resume: bool = False
    # ── 运行中插话（claude print 后端 + CLAUDE_PRINT_STREAM_INPUT / codex app-server / pi rpc / agy acp）──
    # input：claude_runner.RunInput（或 codex / pi / agy 那边同接口的对象），进程开着时可往里补消息 / 软中断；其他后端为 None。
    # on_inject(preview, steer)：run_core 挂的回调，在卡片上标出插话位置。
    input: object | None = None
    on_inject: Callable[[str, bool], Awaitable[None]] | None = field(default=None, repr=False)
    # on_note(text)：在卡片上补一行说明（如「撤回了一条插话」）。
    on_note: Callable[[str], Awaitable[None]] | None = field(default=None, repr=False)
    # 模型调了 AskUserQuestion、正在等用户在提问卡上回答时 = 那个提问的 ask_id
    # （ask_user.py）。这期间用户在话题里打的字直接当作回答。
    pending_ask: str = ""
    # ── 热重启（hot_restart.py）──────────────────────────────
    # hot_display()：run_core 挂的，返回卡片要原样带到新进程的展示状态（正文、工具步骤、计时…）。
    hot_display: Callable[[], dict] | None = field(default=None, repr=False)
    # 这是热重启后接管回来的任务（日志 / 排障用）
    adopted: bool = False
    # ── 全局并发闸门（RunGate）────────────────────────────────
    # gate_lane：算在哪一类里（LANE_AUTO / LANE_HUMAN），热重启接管后照原来的类记数。
    # gate_waiting：正在闸门前排队。jump_queue：有人对它发了 `/now`，别排了。
    gate_lane: str = ""
    gate_waiting: bool = False
    jump_queue: bool = False


def _key(user_id: str, chat_id: str) -> str:
    # 话题群共享模式：thread 复合 chat_id（"oc_xxx:omt_yyy"）按话题聚合，
    # 与 SessionStore 的共享 session 语义一致 —— 同话题里任何人都能 /stop
    # 正在跑的任务（不管是谁发起的）。
    if THREAD_SHARED_SESSION and ":" in chat_id and chat_id != user_id:
        return f"__thread__::{chat_id}"
    return f"{user_id}::{chat_id}"


def same_chat(a: tuple[str, str], b: tuple[str, str]) -> bool:
    """两个 (user_id, chat_id) 是不是同一个会话（话题里谁发的都算同一个）。"""
    return _key(*a) == _key(*b)


class ActiveRunRegistry:
    """按 (user_id, chat_id) 索引 — 同一用户在不同 chat/话题里的任务互不干扰。
    话题群共享模式下话题维度聚合（见 _key）。"""

    def __init__(self):
        self._runs: dict[str, ActiveRun] = {}

    def start_run(self, user_id: str, chat_id: str, card_msg_id: str) -> ActiveRun:
        active_run = ActiveRun(user_id=user_id, chat_id=chat_id, card_msg_id=card_msg_id)
        self._runs[_key(user_id, chat_id)] = active_run
        return active_run

    def get_run(self, user_id: str, chat_id: str) -> ActiveRun | None:
        return self._runs.get(_key(user_id, chat_id))

    def attach_process(self, user_id: str, chat_id: str, proc) -> ActiveRun | None:
        active_run = self._runs.get(_key(user_id, chat_id))
        if active_run is None:
            return None
        active_run.proc = proc
        if active_run.stop_requested and getattr(proc, "returncode", None) is None:
            if not _kill_pgroup(proc, signal.SIGTERM):
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
        return active_run

    def clear_run(self, user_id: str, chat_id: str, active_run: ActiveRun | None = None):
        k = _key(user_id, chat_id)
        current = self._runs.get(k)
        if current is None:
            return
        if active_run is not None and current is not active_run:
            return
        self._runs.pop(k, None)


async def _maybe_await(result):
    if asyncio.iscoroutine(result):
        await result


async def stop_run(
    registry: ActiveRunRegistry,
    user_id: str,
    chat_id: str,
    on_stopped: Callable[[ActiveRun], Awaitable[None] | None] | None = None,
    grace_seconds: float = 2.0,
) -> bool:
    active_run = registry.get_run(user_id, chat_id)
    if active_run is None:
        return False

    active_run.stop_requested = True
    proc = active_run.proc
    run_input = getattr(active_run, "input", None)
    if (
        proc is not None
        and getattr(proc, "returncode", None) is None
        and run_input is not None
        and getattr(run_input, "open", False)
    ):
        # stream-json 输入的 claude 进程先软中断再关 stdin：正在跑的工具当场结束，
        # 进程自己退出，session 里留下标准的「被用户打断」记录（之后 resume 不会
        # 接到半截的轮次）。退不掉再走下面的 SIGTERM / SIGKILL。
        # Bash 工具跑的命令在各自独立的 session / 进程组里（实测 sid≠claude），killpg
        # 打不到；先记下整棵进程树，CLI 退出后还活着的逐个补刀。
        tree = _descendant_pids(getattr(proc, "pid", None))
        try:
            await run_input.stop()
            await asyncio.wait_for(proc.wait(), timeout=grace_seconds)
        except Exception:
            pass
        if getattr(proc, "returncode", None) is not None:
            _kill_orphaned_group(proc)
            _terminate_pids(tree)
    if proc is not None and getattr(proc, "returncode", None) is None:
        if not _kill_pgroup(proc, signal.SIGTERM):
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace_seconds)
        except TimeoutError:
            if not _kill_pgroup(proc, signal.SIGKILL):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            # SIGKILL 后理论上会立即退出，但磁盘/内核异常时 wait 仍可能卡死。
            # /restart 不能因此永远停在“中断任务”阶段。
            try:
                await asyncio.wait_for(proc.wait(), timeout=max(_KILL_WAIT_TIMEOUT_SECONDS, grace_seconds))
            except TimeoutError:
                pass

    if on_stopped is not None and not active_run.stop_announced:
        await _maybe_await(on_stopped(active_run))
        active_run.stop_announced = True

    return True


# ── 全局并发闸门 ─────────────────────────────────────────────────────────
# per-chat lock 只保证「同一话题串行」，整机层面没有任何刹车：定时任务批量到点、
# 一波 dispatch_task 派 7 个子会话、多个群/多个 profile 同时来人，都能瞬间拉起十
# 几个 agent 进程，把 CPU / 内存 / API 额度一起打满（实测 14 并发全卡死）。
# 这里给所有 run 加一道跨 profile、跨群的全局上限：超额的 run 在闸门前 **排队**
# —— 不丢消息、不拒绝，卡片上明示"排队中"，排队期间照样能 /stop。
# CC_LARK_MAX_CONCURRENT_RUNS=0（或负数）= 不限，回到无闸门的老行为。
# ⚠️ 别设成 1：编排 agent 若在同一轮里派子会话又等子会话结果，1 个额度会真锁死
#    （≥2 时父占一个、子仍有额度跑，只是慢）。
#
# 人发的消息和机器自己起的任务分两类排（2026-12-27：15 路全被一个群跑两三小时的
# 子任务占着，别人 @ bot 的消息排了 22 分钟，连「停几个任务」这句话也排了 7 分钟）：
#   · auto  = 派出去的子任务、定时任务、唤醒 / 子任务收口 / 重启续跑、别的 bot @ 过来的消息：
#             最多占 limit - reserved 路，剩下 reserved 路只给人用
#   · human = 人发的消息、点的按钮：用得到全部 limit 路，有空位时排在 auto 前面
#   · urgent（`/now`）：排在最前面，还能在上限之外再借 extra 路
def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.getenv(name, "")).strip() or default)
    except ValueError:
        return default


MAX_CONCURRENT_RUNS = _env_int("CC_LARK_MAX_CONCURRENT_RUNS", 4)
# 排队最长等待秒数，超时就放弃本次 run 并在卡片上说明；0 = 一直等（默认，保证不丢活）。
QUEUE_MAX_WAIT_SECONDS = _env_int("CC_LARK_QUEUE_MAX_WAIT_SEC", 0)
# 留给人的路数：不写 = 上限的五分之一（15 → 3，4 → 0）；0 = 不留，只保留「人排在前面」。
HUMAN_RESERVED_RUNS = _env_int("CC_LARK_HUMAN_RESERVED_RUNS", max(0, MAX_CONCURRENT_RUNS) // 5)
# `/now` 最多能在上限之外再借几路（借满了就排在队伍最前面）；0 = 不许超过上限。
NOW_EXTRA_RUNS = _env_int("CC_LARK_NOW_EXTRA_RUNS", 3)

_ABORT_POLL_INTERVAL_SECONDS = 0.5

LANE_AUTO = "auto"
LANE_HUMAN = "human"


@dataclass(eq=False)
class _Waiter:
    lane: str
    slot: asyncio.Future  # 排到了就 set_result
    urgent: bool = False


class RunGate:
    """全局 run 并发闸门（进程内、跨所有 profile）。

    同一类里先排队的先跑；人发的排在机器自己起的前面，`/now` 排在最前面（规则见上）。
    等待可被 abort 谓词打断（/stop、/restart），打断时把排队位撤掉；撤销与"名额刚好
    到手"的竞态会把名额还回去，绝不漏额度。limit <= 0 时整个闸门退化成无操作。

    只建闸门不传 reserved / extra（单测、别处临时建的）= 不分类的老行为。
    """

    def __init__(self, limit: int, max_wait: float = 0, *, reserved: int = 0, extra: int = 0):
        self.limit = limit
        self.max_wait = max_wait  # 排队上限秒数，0 = 一直等
        # 至少给机器留一路，否则派出去的活永远跑不了
        self.reserved = max(0, min(reserved, limit - 1)) if limit > 0 else 0
        self.extra = max(0, extra)
        self.running = 0
        self._running_auto = 0
        self._waiters: list[_Waiter] = []

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    @property
    def waiting(self) -> int:
        return len(self._waiters)

    @property
    def auto_limit(self) -> int:
        """机器自己起的任务最多同时跑几个。"""
        return self.limit - self.reserved

    def _has_room(self, lane: str, urgent: bool = False) -> bool:
        if urgent:
            return self.running < self.limit + self.extra
        if self.running >= self.limit:
            return False
        return lane != LANE_AUTO or self._running_auto < self.auto_limit

    def full(self, lane: str = LANE_AUTO, urgent: bool = False) -> bool:
        """这一类的 run 现在来是不是得排队。"""
        return self.enabled and not self._has_room(lane, urgent)

    def describe(self) -> str:
        if not self.enabled:
            return "并发不限"
        s = f"{self.running}/{self.limit} 在跑"
        if self.waiting:
            s += f"，{self.waiting} 排队"
        return s

    def _take(self, lane: str) -> None:
        self.running += 1
        if lane == LANE_AUTO:
            self._running_auto += 1

    def _admit_waiting(self) -> None:
        """有空位了：`/now` 的先放，再放人发的，最后放机器自己起的；同一类先来的先放。"""
        for w in sorted(self._waiters, key=lambda w: 0 if w.urgent else 1 if w.lane != LANE_AUTO else 2):
            if self._has_room(w.lane, w.urgent):
                self._waiters.remove(w)
                self._take(w.lane)
                w.slot.set_result(True)

    def _leave(self, me: _Waiter) -> None:
        """不等了：撤掉排队位。名额要是正好在这一刻到手就还回去，否则这个额度永久漏掉
        （并发上限跑久了自己越缩越小）。"""
        if me in self._waiters:
            self._waiters.remove(me)
        elif me.slot.done() and not me.slot.cancelled():
            self.release(me.lane)

    async def acquire(
        self,
        *,
        timeout: float | None = None,
        abort: Callable[[], bool] | None = None,
        lane: str = LANE_AUTO,
        urgent: bool = False,
        jump: Callable[[], bool] | None = None,
        held: bool = False,
    ) -> str:
        """占一个名额。返回 "ok" / "timeout" / "aborted"。只有 "ok" 才需要 release(lane)。

        timeout 不传时用 self.max_wait（0 = 一直等）。
        urgent：`/now`，排最前、可以借上限以外的名额。jump：排队期间轮询，返回真就当场升成 urgent。
        held：进程早就在跑了（热重启接管），只记数、不排队。
        """
        if not self.enabled or held or self._has_room(lane, urgent):
            self._take(lane)
            return "ok"
        if timeout is None:
            timeout = self.max_wait
        deadline = asyncio.get_running_loop().time() + timeout if timeout and timeout > 0 else None

        me = _Waiter(lane, asyncio.get_running_loop().create_future(), urgent)
        self._waiters.append(me)
        try:
            while True:
                watch_jump = jump if not me.urgent else None
                watcher = (
                    asyncio.ensure_future(self._watch(abort, watch_jump))
                    if abort is not None or watch_jump is not None
                    else None
                )
                try:
                    left = None if deadline is None else max(0.0, deadline - asyncio.get_running_loop().time())
                    await asyncio.wait(
                        [me.slot] + ([watcher] if watcher else []), timeout=left, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    if watcher is not None:
                        watcher.cancel()
                if me.slot.done():
                    return "ok"
                why = watcher.result() if watcher is not None and watcher.done() and not watcher.cancelled() else ""
                if why == "jump":
                    me.urgent = True
                    self._admit_waiting()
                    if me.slot.done():
                        return "ok"
                    continue  # 上限以外的名额也借完了：排到最前面接着等
                self._leave(me)
                return "aborted" if why == "abort" else "timeout"
        except BaseException:
            self._leave(me)  # 等的这个任务自己被取消了
            raise

    def release(self, lane: str = LANE_AUTO) -> None:
        self.running = max(0, self.running - 1)
        if lane == LANE_AUTO:
            self._running_auto = max(0, self._running_auto - 1)
        if self.enabled:
            self._admit_waiting()

    async def _watch(self, abort: Callable[[], bool] | None, jump: Callable[[], bool] | None) -> str:
        """轮询两个谓词，返回 "abort"（别等了）或 "jump"（插队）。用轮询而不是 Event，
        是为了不给 ActiveRun 加状态、也让 mock 出来的 run 照样能走这条路径。"""
        while True:
            try:
                if abort is not None and abort():
                    return "abort"
            except Exception:
                return "abort"
            try:
                if jump is not None and jump():
                    return "jump"
            except Exception:
                jump = None
            await asyncio.sleep(_ABORT_POLL_INTERVAL_SECONDS)


RUN_GATE = RunGate(
    MAX_CONCURRENT_RUNS, max_wait=QUEUE_MAX_WAIT_SECONDS, reserved=HUMAN_RESERVED_RUNS, extra=NOW_EXTRA_RUNS
)
