"""走消息 PATCH 的终态卡：隔一小会儿在后台把同样的内容再写一遍。

Lark 不保证紧挨着的两次 PATCH 谁先生效，偶尔会把终态排到最后一帧「运行中」前面，任务跑完了卡片
还停在计时画面。补的这一次要是这张卡的最后一次写才有用。以前是写完终态原地等 0.6 秒再写，✅ 和
会话锁都跟着等（12-25 实测任务结束到 ✅ 中位 3.0 秒，其中一半在等它）；现在放后台。

「最后一次写」靠 settle() 保证：这张卡只要又有新的写（用户点了按钮、又被改成别的），先把还没发的
确认写撤掉，已经发出去的等它回来，再写新的。

走 CardKit 的卡有序号（card_kit.py），用不着这个。

retry_later() 管另一种情况：终态压根没写上。Lark 的「单条消息更新太频繁」一锁就是半分钟以上，收尾
时当场重试的那半分钟全被拒（12-31 一张卡停在「运行中」再没人管）。结果由调用方另发，这里隔一阵把
原卡补写成终态，免得它一直挂着计时和停止按钮。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import bg_tasks
import pending_start

# 新的写最多等在途的确认写多久
SETTLE_TIMEOUT = 5.0


class ConfirmWrites:
    def __init__(self):
        self._tasks: dict[str, asyncio.Task] = {}
        self._sending: set[str] = set()

    def schedule(self, message_id: str, write: Callable[[], Awaitable[None]], delay: float) -> None:
        """delay 秒后再写一次；delay <= 0 = 关掉。write 失败只记日志：第一次多半已经成功了。"""
        if delay <= 0:
            return
        task = bg_tasks.spawn(self._run(message_id, write, delay), name=f"card-confirm:{message_id}")
        self._tasks[message_id] = task

    def retry_later(
        self,
        message_id: str,
        write: Callable[[], Awaitable[None]],
        delays: tuple[float, ...],
        hopeless: Callable[[BaseException], bool],
    ) -> None:
        """终态没写上：隔 delays 里的秒数各再写一次，写上就停；hopeless(err) 为真 = 再试也没用，不试了。
        期间这张卡有别的写（settle）就作罢。等的时候不算 busy：重启不用等它，丢了也只是卡片没翻。"""
        if not delays:
            return
        task = bg_tasks.spawn(self._retry(message_id, write, delays, hopeless), name=f"card-late-final:{message_id}")
        self._tasks[message_id] = task

    async def _retry(self, message_id, write, delays, hopeless) -> None:
        me = asyncio.current_task()
        waited = 0.0
        try:
            for n, delay in enumerate(delays, 1):
                await asyncio.sleep(delay)
                waited += delay
                self._sending.add(message_id)
                try:
                    with pending_start.busy():
                        await write()
                except Exception as e:
                    last = n == len(delays) or hopeless(e)
                    print(
                        f"[card] 终态卡补写第 {n} 次没成{'，不再试' if last else ''} msg={message_id[:16]}: "
                        f"{type(e).__name__}: {e}",
                        flush=True,
                    )
                    if last:
                        return
                    continue
                finally:
                    self._sending.discard(message_id)
                print(f"[card] 终态卡补写上了（第 {n} 次，隔了 {waited:.0f}s）msg={message_id[:16]}", flush=True)
                return
        finally:
            if self._tasks.get(message_id) is me:
                del self._tasks[message_id]

    async def settle(self, message_id: str) -> None:
        """要写这张卡了：返回后不会再有旧的确认写落在后面。"""
        task = self._tasks.pop(message_id, None)
        if task is None or task.done():
            return
        if message_id in self._sending:
            await asyncio.wait({task}, timeout=SETTLE_TIMEOUT)
        task.cancel()

    async def _run(self, message_id: str, write: Callable[[], Awaitable[None]], delay: float) -> None:
        me = asyncio.current_task()
        try:
            with pending_start.busy():  # 重启等它写完再走，不然这张卡就少了这一次
                await asyncio.sleep(delay)
                self._sending.add(message_id)
                try:
                    await write()
                finally:
                    self._sending.discard(message_id)
        except Exception as e:
            print(f"[card] 收尾确认写失败（忽略）msg={message_id[:16]}: {type(e).__name__}: {e}", flush=True)
        finally:
            if self._tasks.get(message_id) is me:
                del self._tasks[message_id]
