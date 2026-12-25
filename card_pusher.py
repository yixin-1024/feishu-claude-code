"""运行中的任务卡：谁都可以说「有新东西了」，由一个协程按节奏推最新的一帧。

以前每个工具事件 / 文字片段都在回调里直接 `await` 一次卡片更新，而这些回调跑在 runner 的
读流循环里：一帧 0.8 秒（Lark 卡住时到 20 秒），读流就停多久，卡片上的进度、「无输出」计时、
压缩提示全跟着落后（12-23 对会话记录：滞后 p90 8.4 秒，最长 50 秒）。心跳又固定 1.5 秒整卡
刷一次，长任务的大部分请求只是在走计时。

现在：
- `mark()` 只记「有新内容」，不发请求、不等待。推送协程发现有新内容就推，两帧之间至少隔
  interval 秒；正在发的时候来了多少次 mark 都只补一帧（最多 1 个在发、1 个待发），而且到真要
  发的那一刻才渲染，所以发出去的总是最新内容。
- 没有新内容时只为走计时，静默越久刷得越慢（heartbeat_interval）。
- 一帧没推上去，过一会儿带着最新内容再推，连续失败越隔越久（不会永久停掉）。
- `stop()` 返回后保证不会再有运行中的帧发出去，之后才能写终态卡 / 重试提示。否则旧帧后到，
  会把 ✅ / ❌ 盖回「进行中」（2026-05-17、07-04 两次事故）。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import bg_tasks
from feishu_client import _err_desc, is_message_gone, is_message_rate_limited
from log_util import log

# 两帧之间至少隔多久（从上一帧发完算起）
MIN_INTERVAL = 0.4
# 开跑后没等到任何内容也先推一帧，把占位卡换成带计时和停止按钮的运行卡
FIRST_FRAME_DELAY = 1.0
# (静默不到多少秒, 心跳间隔)；都不满足用 HEARTBEAT_MAX
HEARTBEAT_STEPS = ((30.0, 4.0), (300.0, 10.0))
HEARTBEAT_MAX = 30.0
# 连续第 n 次失败后隔 FAIL_BASE * 2^(n-1) 秒再推，封顶 HOLD_MAX
FAIL_BASE = 1.0
HOLD_MAX = 30.0
# 收尾时在途的那一帧最多等多久；再不回来就掐掉（终态卡有确认写兜底）
DRAIN_TIMEOUT = 5.0

Frame = tuple[str, dict | None]


def heartbeat_interval(idle: float) -> float:
    """静默了 idle 秒时，只走计时的帧隔多久推一次。"""
    for limit, every in HEARTBEAT_STEPS:
        if idle < limit:
            return every
    return HEARTBEAT_MAX


class CardPusher:
    """一轮任务一个。render() 同步拼出当前这一帧；write(text, card, retry) 真正发请求。

    运行中的帧 retry=False：失败不原样重发，过一会儿带着最新内容再推；push_now 的那句话只发一次，
    retry=True。

    lock 是 ActiveRun.card_update_lock：和 /stop、/restart 的中断卡、终态卡共用。渲染和发送都在
    锁里、并且拿到锁后再看一次 should_stop，中断卡写完之后就不会再有运行中的帧。
    """

    def __init__(
        self,
        *,
        name: str,
        render: Callable[[], Frame],
        write: Callable[[str, dict | None, bool], Awaitable[None]],
        lock: asyncio.Lock,
        should_stop: Callable[[], bool],
        timeout: float,
    ):
        self._name = name
        self._render = render
        self._write = write
        self._lock = lock
        self._should_stop = should_stop
        self._timeout = timeout
        # 卡片被撤回 / 话题被删：之后什么都不再往这张卡上推
        self.gone = False
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._closed = True
        self._dirty = False
        self._changed_at = 0.0  # 上一次有新内容
        self._sent_at: float | None = None  # 上一帧发完（成功或失败）的时刻
        self._started_at = 0.0
        self._hold_until = 0.0  # 失败退避 / 被限频，到这个时刻前不推
        self._failures = 0

    # ── 给任务主流程用 ─────────────────────────────────────

    def mark(self) -> None:
        """有新内容。只记一笔，立刻返回。"""
        self._dirty = True
        self._changed_at = time.monotonic()
        self._wake.set()

    def start(self) -> None:
        """开始（或重试前重新开始）推。已经在推就什么都不做。"""
        if self._task is not None and not self._task.done():
            return
        self._closed = False
        self._dirty = False
        self._sent_at = None
        self._started_at = self._changed_at = time.monotonic()
        self._wake.clear()
        self._task = bg_tasks.spawn(self._loop(), name=f"card-push:{self._name}")

    async def stop(self) -> None:
        """停推，并等在途的那一帧结束。返回后不会再有运行中的帧发出去。"""
        # 先置标志：就算下面的 cancel 没起作用，推送协程自己也会退出（2026-08-27 一次任务
        # 已经跑完，卡片却被心跳刷了 12 分钟）。
        self._closed = True
        self._wake.set()
        task, self._task = self._task, None
        if task is None or task.done():
            return
        _, pending = await asyncio.wait({task}, timeout=DRAIN_TIMEOUT)
        if pending:
            log(self._name, "stream", "warn", f"收尾时上一帧 {DRAIN_TIMEOUT:.0f}s 还没回来，不等了")
            task.cancel()
            await asyncio.wait({task}, timeout=1.0)

    async def push_now(self, text: str, card: dict | None = None) -> None:
        """当场推一句话（「🔄 重试中」之类）。只在 stop() 之后用。"""
        if not self.gone and not self._should_stop():
            await self._send(lambda: (text, card), retry=True)

    # ── 推送协程 ───────────────────────────────────────────

    async def _loop(self) -> None:
        while not (self._closed or self.gone or self._should_stop()):
            delay = self._due_at() - time.monotonic()
            if delay > 0:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
                except TimeoutError:
                    pass
                continue
            self._dirty = False
            if not await self._send(self._render, retry=False):
                self._dirty = True  # 这一帧没上去，内容还欠着
            self._sent_at = time.monotonic()

    def _due_at(self) -> float:
        """下一帧最早什么时候推（monotonic）。"""
        if self._sent_at is None:
            due = self._started_at + (0.0 if self._dirty else FIRST_FRAME_DELAY)
        elif self._dirty:
            due = self._sent_at + MIN_INTERVAL
        else:
            due = self._sent_at + heartbeat_interval(time.monotonic() - self._changed_at)
        return max(due, self._hold_until)

    async def _send(self, frame: Callable[[], Frame], *, retry: bool) -> bool:
        """拿锁、渲染、发一帧，成功返回 True。两步都有上限：一次永远回不来的请求既不能把锁
        占死，也不能让推送停住（2026-08-17 死连接事故）。"""
        try:
            await asyncio.wait_for(self._lock.acquire(), timeout=self._timeout)
        except TimeoutError:
            log(self._name, "stream", "warn", f"push 跳过：上一帧仍未返回（等锁 >{self._timeout:.0f}s）")
            return False
        began = time.monotonic()
        try:
            if self._should_stop():
                return True
            text, card = frame()
            await asyncio.wait_for(self._write(text, card, retry), timeout=self._timeout)
        except Exception as e:
            self._on_failure(e, time.monotonic() - began)
            return False
        finally:
            self._lock.release()
        self._failures = 0
        self._hold_until = 0.0
        return True

    def _on_failure(self, err: Exception, took: float) -> None:
        if is_message_gone(err):
            self.gone = True
            log(
                self._name,
                "stream",
                "info",
                "卡片已被撤回 / 话题已删除，本轮不再刷新这张卡（任务照常跑完，结果落 outbox）",
            )
            return
        self._failures += 1
        if is_message_rate_limited(err):
            hold = HOLD_MAX  # 要停一阵才放行，接着试只会一直被拒
        else:
            hold = min(HOLD_MAX, FAIL_BASE * 2 ** min(self._failures - 1, 10))
        self._hold_until = time.monotonic() + hold
        log(
            self._name,
            "stream",
            "warn",
            f"push 失败 ({self._failures}，{took:.1f}s): {_err_desc(err)}，{hold:.0f}s 后带最新内容再推",
        )
