"""pi 的 RPC 模式（`pi --mode rpc`）输入端：运行中插话、打断改道、干净停止。

为什么从一次性的 JSON 模式换过来：JSON 模式的 stdin 只用来塞首条 prompt，写完就关，
任务一跑起来就插不进话、停只能杀进程，热重启也接不回来。RPC 模式收发的事件和 JSON
模式一模一样（只是没有开头那行会话头），stdin 一直开着收命令。思路借自 agegr/pi-web
（它用 SDK 驱动同一个 AgentSession）。

2026-12-25 用假模型服务实测（pi 1.5.2 和 1.11.0 表现一致），下面几条决定了这里的写法：

- **命令是并发处理的**：`steer`、`clear_queue`、`abort` 连着写进去，clear_queue 会先生效，
  那条插话反而留在队列里。所以凡是有先后关系的命令，一律等上一条的 response 再发下一条。
- **关 stdin = 中止正在跑的任务**（和 claude 相反，claude 会跑完再退）。所以只有
  `agent_settled` 之后、手上没有没处理完的插话时才能关。
- **收尾之后才到的 `steer` 只会一直排着**，没人处理。插话因此统一用
  `prompt` + `streamingBehavior`：在跑就排队，已经收尾就直接开新的一轮。在收尾前后几毫秒
  里塞过一百多条，没丢过。
- 排着队的插话遇到 `abort`，会先被当成用户消息收进去、再立刻中止，等于白说。所以打断 / 停止
  之前先 `clear_queue` 拿回来。
- 插话送达的信号是一条正文相同的 user `message_start`。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from typing import Any, Callable, Optional

FIRST_PROMPT_ID = "cc-lark-first"
STATE_ID = "cc-lark-state"
_SETUP_ID = "cc-lark-setup"

# 等用户拍板的扩展对话框（bot 里没人点）：一律回「取消」，不然 pi 会一直等
_DIALOG_METHODS = frozenset({"select", "confirm", "input", "editor"})


class PiRpcError(RuntimeError):
    """命令没有得到应答（进程在收尾 / 超时）。"""


async def _fire(cb, *args) -> None:
    if cb is None:
        return
    res = cb(*args)
    if asyncio.iscoroutine(res):
        await res


class PiRunInput:
    """一个正在跑的 `pi --mode rpc` 进程的输入端，接口对齐 claude_runner.RunInput。

    dispatcher 用到：open / send(text, priority) / steer(text) / stop() / cancel_queued(uid) /
    undelivered() / on_started / on_turn_result。读流循环（pi_runner）把事件喂进来：
    on_response / on_user_message / on_run_start / on_settled。
    """

    def __init__(self, proc):
        self._proc = proc
        self._closed = False
        self.stopped = False      # /stop：收尾时别当成出错
        self.preempting = False   # `!` 打断：随后那个 aborted 是自己造成的
        self.settled = False      # pi 说「不会再自动往下跑了」，且还没开始新的一轮
        self.failed = ""          # 插话塞不回去之类的硬伤，读流循环据此报错
        # 写进去、模型还没收到的插话：uid → (正文, streamingBehavior)
        self._outstanding: dict[str, tuple[str, str]] = {}
        self._waiters: dict[str, asyncio.Future] = {}
        self._ops = 0             # 正在进行的多步操作数：期间不许关 stdin
        self._lock = asyncio.Lock()
        self._recover_task: Optional[asyncio.Task] = None
        self.on_started: Optional[Callable[[str], Any]] = None
        self.on_turn_result: Optional[Callable[[str], Any]] = None

    # ── 热重启交接 ──────────────────────────────────────────────────────
    @property
    def busy(self) -> bool:
        """有命令在等应答：等应答的协程带不过热重启，这时不能打交接包。"""
        return bool(self._ops or self._waiters)

    def to_state(self) -> dict:
        return {
            "closed": self._closed, "stopped": self.stopped, "settled": self.settled,
            "outstanding": [[u, t, b] for u, (t, b) in self._outstanding.items()],
        }

    @classmethod
    def from_state(cls, proc, state: Optional[dict]) -> "PiRunInput":
        ri = cls(proc)
        st = state or {}
        ri._closed = bool(st.get("closed"))
        ri.stopped = bool(st.get("stopped"))
        ri.settled = bool(st.get("settled"))
        ri._outstanding = {str(u): (str(t), str(b)) for u, t, b in (st.get("outstanding") or [])}
        if ri._closed:
            mark = getattr(getattr(proc, "stdin", None), "mark_closed", None)
            if callable(mark):
                mark()
        return ri

    # ── 底层读写 ────────────────────────────────────────────────────────
    @property
    def open(self) -> bool:
        if self._closed or getattr(self._proc, "returncode", None) is not None:
            return False
        is_closing = getattr(self._proc.stdin, "is_closing", None)
        return not (callable(is_closing) and is_closing())

    def _write(self, obj: dict) -> bool:
        if not self.open:
            return False
        try:
            self._proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            return True
        except Exception:  # noqa: BLE001 — 管道已断
            self._closed = True
            return False

    async def _drain(self) -> None:
        try:
            await asyncio.wait_for(self._proc.stdin.drain(), timeout=10)
        except Exception:  # noqa: BLE001 — 对端没了由读流循环发现
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        self.fail_waiters()

    def fail_waiters(self) -> None:
        for fut in self._waiters.values():
            if not fut.done():
                fut.set_exception(PiRpcError("pi 进程已收尾"))
        self._waiters.clear()

    async def request(self, cmd: dict, timeout: float = 30.0) -> dict:
        """发一条命令，等同 id 的 response（原样返回，success 由调用方看）。"""
        rid = f"cc-lark-{uuid.uuid4().hex[:12]}"
        fut = asyncio.get_running_loop().create_future()
        self._waiters[rid] = fut
        try:
            if not self._write({**cmd, "id": rid}):
                raise PiRpcError("pi 进程已收尾，写不进命令")
            await self._drain()
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            raise PiRpcError(f"{cmd.get('type')} {timeout:.0f} 秒没有应答") from None
        finally:
            self._waiters.pop(rid, None)

    @contextlib.asynccontextmanager
    async def _op(self):
        """多步操作：互相排队，期间不关 stdin；做完补一次「能不能关」的判断。"""
        self._ops += 1
        try:
            async with self._lock:
                yield
        finally:
            self._ops -= 1
            self.maybe_close()

    # ── runner 侧 ───────────────────────────────────────────────────────
    async def start(self, message: str) -> None:
        """开跑：问会话 id（RPC 模式没有会话头）、插话一次全送达、发首条 prompt。"""
        self._write({"id": STATE_ID, "type": "get_state"})
        self._write({"id": _SETUP_ID, "type": "set_steering_mode", "mode": "all"})
        self._write({"id": FIRST_PROMPT_ID, "type": "prompt", "message": message})
        await self._drain()

    def on_response(self, data: dict) -> None:
        fut = self._waiters.get(str(data.get("id") or ""))
        if fut is not None and not fut.done():
            fut.set_result(data)

    def answer_dialog(self, data: dict) -> bool:
        """扩展弹了对话框：回「取消」。返回是不是真回了。"""
        if data.get("method") not in _DIALOG_METHODS or not data.get("id"):
            return False
        return self._write({"type": "extension_ui_response", "id": data["id"], "cancelled": True})

    async def on_user_message(self, text: str) -> None:
        """模型收到了一条用户消息：是我们插的就销账。"""
        want = (text or "").strip()
        for uid, (body, _) in list(self._outstanding.items()):
            if body.strip() == want:
                self._outstanding.pop(uid, None)
                await _fire(self.on_started, uid)
                return

    def on_run_start(self) -> None:
        self.settled = False

    def on_settled(self) -> None:
        self.settled = True
        self.maybe_close()

    def maybe_close(self) -> None:
        """pi 收尾了、手上也没有命令在等：没有没送达的插话就关 stdin 让进程退出；有的话 pi
        通常马上会自己开新的一轮，_recover 兜「它没开」的底。

        收尾事件和插话的应答可能挨着到，读流循环一口气处理完，发插话的协程还没醒；所以每个
        操作做完（_op）都要再来判断一次。"""
        if not self.settled or self.busy or self._closed:
            return
        if not self._outstanding:
            self.close()
        elif self._recover_task is None or self._recover_task.done():
            self._recover_task = asyncio.ensure_future(self._recover())

    async def _recover(self, grace: float = 1.0) -> None:
        await asyncio.sleep(grace)
        if not self.settled or not self._outstanding or not self.open:
            return
        try:
            async with self._op():
                state = (await self.request({"type": "get_state"})).get("data") or {}
                if state.get("isStreaming") or not self.settled:
                    return
                await self._clear_queue()
                for text, behavior in list(self._outstanding.values()):
                    resp = await self._prompt(text, behavior)
                    if not resp.get("success"):
                        raise PiRpcError(str(resp.get("error") or "prompt 被拒"))
        except PiRpcError as exc:
            if self._outstanding and not self.stopped:
                self.failed = f"插话没送进去：{exc}"
                self.close()

    async def _prompt(self, text: str, behavior: str) -> dict:
        return await self.request({"type": "prompt", "message": text, "streamingBehavior": behavior})

    async def _clear_queue(self, timeout: float = 30.0) -> list[str]:
        """拿回 pi 队列里还没送达的插话正文。"""
        data = (await self.request({"type": "clear_queue"}, timeout)).get("data") or {}
        return [str(t) for t in (data.get("steering") or []) + (data.get("followUp") or [])]

    async def _enqueue(self, uid: str, text: str, behavior: str) -> Optional[str]:
        self._outstanding[uid] = (text, behavior)
        try:
            ok = bool((await self._prompt(text, behavior)).get("success"))
        except PiRpcError:
            # 只是应答慢：多半已经收下，留着账；进程没了：退回去让调用方改走排队
            ok = self.open
        if ok or uid not in self._outstanding:  # 不在账上 = 模型已经收到了
            return uid
        self._outstanding.pop(uid, None)
        return None

    # ── dispatcher 侧 ───────────────────────────────────────────────────
    async def send(self, text: str, priority: str = "next") -> Optional[str]:
        """补一条用户消息。next = 手上这一步工具跑完就送达；later = 整个任务做完再送达。
        进程已收尾返回 None（调用方改走排队）。"""
        if not self.open:
            return None
        async with self._op():
            if not self.open:
                return None
            uid = f"cc-lark-{uuid.uuid4().hex[:12]}"
            return await self._enqueue(uid, text, "followUp" if priority == "later" else "steer")

    async def steer(self, text: str) -> Optional[str]:
        """`!` 打断：中止手上的事，同一进程同一上下文立刻按新指令接着跑。"""
        if not self.open:
            return None
        async with self._op():
            if not self.open:
                return None
            uid = f"cc-lark-{uuid.uuid4().hex[:12]}"
            earlier = list(self._outstanding.values())
            self.preempting = True
            try:
                taken = await self._clear_queue()
                await self.request({"type": "abort"})
            except PiRpcError:
                taken = []  # 中止没应答：照样把新指令排进去，手上这一步做完就轮到它
            finally:
                self.preempting = False
            if await self._enqueue(uid, text, "steer") is None:
                return None
            # 之前排着队、被 clear_queue 拿下来的插话放回去，跟在新指令后面
            with contextlib.suppress(PiRpcError):
                for body, behavior in earlier:
                    if body in taken:
                        await self._prompt(body, behavior)
            return uid

    async def stop(self, settle: float = 2.0) -> None:
        """/stop：先清队列再中止，等 pi 把「被用户中止」写进会话，再关 stdin 让它自己退出。"""
        self.stopped = True
        if self.open and not self.settled:
            with contextlib.suppress(PiRpcError):
                await self._clear_queue(settle)
                await self.request({"type": "abort"}, settle)
        self.close()

    async def cancel_queued(self, uid: str) -> bool:
        """撤回一条还没送达的插话；模型已经收到的撤不回，返回 False。"""
        if uid not in self._outstanding or not self.open:
            return False
        async with self._op():
            if uid not in self._outstanding or not self.open:
                return False
            taken = await self._clear_queue()
            cancelled = self._outstanding[uid][0] in taken if uid in self._outstanding else False
            if cancelled:
                self._outstanding.pop(uid, None)
            for body, behavior in list(self._outstanding.values()):
                if body in taken:
                    await self._prompt(body, behavior)
            return cancelled

    def undelivered(self) -> list[str]:
        """写进去了但模型还没收到的插话（进程意外退出时由调用方补发）。"""
        return [text for text, _ in self._outstanding.values()]
