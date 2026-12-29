"""agy 的 acp 传输（`agy acp`，stdio 上的 JSON-RPC）：运行中插话、打断改道、干净停止。

`agy -p` 一次一条、跑起来就插不进话；`--input-format stream-json` 也只是一条一轮地排队。官方的
插话入口只有 acp：任务在跑时再发一条 `session/prompt`，手上这一步做完就并进同一轮。

这里不另写一套读流循环，而是把 acp 的消息翻译成 `-p --output-format stream-json` 的事件
（AcpReader.readline 就当成 proc.stdout.readline 用），agy_runner 里解析、超时、报错的代码照旧。

2026-12-30 实测（agy 1.6.5），下面几条决定了这里的写法：

- **插话会让上一条 prompt 立刻返回 end_turn**，由新的那条接着等，几条可能乱序返回。所以「跑完了」
  = 发出去的 prompt 全都有了应答，不能看单独哪一条。
- **`session/cancel` 之后要等旧 prompt 返回才能发新的**，抢着发会被拒。取消时正在跑的命令当场停掉。
- **上游报错不走 JSON-RPC 错误**：是一段「⚠ agent executor error: …」正文，stopReason 照样是 end_turn。
  不认出来的话，额度用光会显示成一次成功的回答。
- **关 stdin = 立刻中止**，退出码是 0。所以没等到应答就退出的，要自己报错。
- 会话和 `-p` 通用，两边能互相 resume；历史里的旧报错不会像 `-p` 那样被带进后面的轮次。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import uuid
from collections import deque
from collections.abc import Callable
from typing import Any

TRANSPORTS = ("acp", "print")
DEFAULT_TRANSPORT = "acp"

HANDSHAKE_TIMEOUT = 90.0  # 开会话要等 MCP server 起来，正常 3~4 秒
EXIT_GRACE = 15.0  # 关了 stdin 还不退出，等这么久就杀
CANCEL_TIMEOUT = 15.0  # 打断时等旧 prompt 返回

_ERROR_MARK = "⚠ agent executor error:"
_HANDSHAKE_ID = "cc-lark-hs-"
_FIRST_UID = "cc-lark-first"
# 插话写进去之后模型又走完这么多步，就当它已经看到了。第一步可能是写之前就发出去的请求，不算数
_STEPS_TO_DELIVER = 2
_TOOL_STATES = {"pending": "ACTIVE", "in_progress": "ACTIVE", "completed": "DONE", "failed": "ERROR"}
# acp 给的入参里多出来的控制项，`-p` 的事件里没有，卡片上也没用
_HIDDEN_ARGS = frozenset({"toolSummary", "toolAction", "WaitMsBeforeAsync"})
_USAGE_KEYS = {
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "cachedReadTokens": "cache_read_tokens",
    "thoughtTokens": "thinking_tokens",
}


class AcpUnavailable(RuntimeError):
    """握手没成（老版本没有 acp、会话打不开、没登录…）。任务还没发出去，可以放心改用 `-p` 重来。"""


def agy_transport(profile_name: str | None = None) -> str:
    """<PROFILE>_AGY_TRANSPORT 优先，其次 AGY_TRANSPORT，默认 acp。非法值退回默认。"""
    prof = (profile_name or "").strip().upper()
    raw = (os.getenv(f"{prof}_AGY_TRANSPORT") if prof else None) or os.getenv("AGY_TRANSPORT") or ""
    val = raw.strip().lower()
    return val if val in TRANSPORTS else DEFAULT_TRANSPORT


def _usage(raw: Any) -> dict[str, int]:
    raw = raw if isinstance(raw, dict) else {}
    return {ours: int(raw.get(theirs) or 0) for theirs, ours in _USAGE_KEYS.items()}


class AcpTranslator:
    """acp 消息 → `-p` 的事件。只看输出、不发东西，热重启接管时从头重放一遍就能恢复。"""

    def __init__(self) -> None:
        self.session_id = ""
        self.text = ""  # 全部正文，对应 `-p` 的 result.response
        self.error = ""  # 最后一段输出是上游报错
        self._step: object = None  # 正在输出的那段正文（messageId）
        self._total: dict[str, int] = {}  # 各条 prompt 的用量之和
        self._turn: dict[str, int] = {}  # 当前这条 prompt 到目前为止的累计

    def feed(self, msg: dict) -> list[dict]:
        result = msg.get("result")
        if isinstance(result, dict):
            if result.get("sessionId"):
                self.session_id = str(result["sessionId"])
                return [{"event": "init", "conversation_id": self.session_id}]
            if "stopReason" in result:
                for key, n in _usage(result.get("usage")).items():
                    self._total[key] = self._total.get(key, 0) + n
            return []
        params = msg.get("params")
        if msg.get("method") != "session/update" or not isinstance(params, dict):
            return []
        if self.session_id and params.get("sessionId") not in (None, self.session_id):
            return []  # 子 agent 自己的会话
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            return self._on_text(update)
        if kind in ("tool_call", "tool_call_update"):
            return self._on_tool(update)
        if kind == "usage_update":
            return self._on_usage(update)
        return []

    def _event(self, **step) -> dict:
        return {"event": "step_update", "step_update": {"conversation_id": self.session_id, **step}}

    def _close_text(self, usage: dict | None = None) -> list[dict]:
        """一段正文说完：和 `-p` 一样补个换行，别和下一段粘在一起。"""
        step = {"step_index": self._step, "state": "DONE", "step_type": "agent_response"}
        if self._step is not None and self.text and not self.text.endswith("\n"):
            step["text_delta"] = "\n"
            self.text += "\n"
        self._step = None
        if usage:
            step["usage"] = usage
        return [self._event(**step)] if usage or "text_delta" in step else []

    def _on_text(self, update: dict) -> list[dict]:
        chunk = str((update.get("content") or {}).get("text") or "")
        step = str(update.get("messageId") or "message")
        if not chunk:
            return []
        if self.error and step == self._step:
            self.error += chunk
            return []
        out = [] if step == self._step else self._close_text()
        self._step = step
        if chunk.lstrip().startswith(_ERROR_MARK):
            self.error = chunk
            return [*out, self._event(step_index=step, state="ERROR", step_type="agent_response")]
        self.error = ""  # 报错之后又接着说话了：它自己重试成功了
        self.text += chunk
        return [*out, self._event(step_index=step, state="ACTIVE", step_type="agent_response", text_delta=chunk)]

    def _on_tool(self, update: dict) -> list[dict]:
        state = _TOOL_STATES.get(str(update.get("status") or ""))
        name = str(update.get("name") or "")
        if not state or not name:
            return []
        self.error = ""
        args = update.get("args") if isinstance(update.get("args"), dict) else update.get("rawInput")
        args = args if isinstance(args, dict) else {}
        info = {"name": name, "parameters": {k: v for k, v in args.items() if k not in _HIDDEN_ARGS}}
        step = {"step_index": update.get("toolCallId"), "state": state, "step_type": "tool"}
        return [*self._close_text(), self._event(**step, tool_name=name, tool_info=info)]

    def _on_usage(self, update: dict) -> list[dict]:
        """turnUsage 是这条 prompt 的累计，减去上一次的就是这一步的；`-p` 每一步都报自己那份。"""
        meta = ((update.get("_meta") or {}).get("antigravity") or {}).get("turnUsage")
        if not meta:
            return []
        now = _usage(meta)
        fresh = meta.get("totalTokens") == update.get("used")  # 这条 prompt 的第一步
        before = {} if fresh else self._turn
        self._turn = now
        return self._close_text({k: max(0, n - before.get(k, 0)) for k, n in now.items()})

    def result(self, status: str, error: str = "") -> dict:
        body = {"conversation_id": self.session_id, "status": status, "response": self.text, "error": error}
        return {"event": "result", "result": {**body, "usage": dict(self._total)}}


class AcpRunInput:
    """一个正在跑的 `agy acp` 进程的输入端，接口对齐 claude_runner.RunInput。

    dispatcher 用到：open / send(text, priority) / steer(text) / stop() / cancel_queued(uid) /
    undelivered() / on_started / on_turn_result。读流那边（AcpReader）把收到的消息喂给 on_message。
    """

    def __init__(self, proc, *, prompt: str = "", cwd: str = "", session_id: str | None = None, models=()):
        self._proc = proc
        self._prompt_text = prompt
        self._cwd = cwd
        self._resume = session_id or ""
        self._models = [m for m in models if m]  # 按顺序试，第一个认得的为准
        self.session_id = ""
        self.started = False  # 首条 prompt 已经发出去
        self.finished = False  # 发出去的都有了应答，也没有要接着做的
        self.stopped = False  # /stop
        self.unavailable = ""  # 握手失败的原因
        self.failed = ""  # 首条 prompt 被拒 / 插话塞不进去
        self.stop_reason = ""
        self._closed = False
        self._closed_at = 0.0
        self._cancelling = False
        self._ops = 0
        self._lock = asyncio.Lock()
        self._idle = asyncio.Event()
        self._pending: dict[str, str] = {}  # 等应答的 prompt：uid → 正文
        self._injected: dict[str, list] = {}  # 模型可能还没看到的插话：uid → [正文, 之后走了几步]
        self._later: list[tuple[str, str]] = []  # 等这一轮做完再发
        self._early: list[tuple[str, str]] = []  # 握手还没完就来的插话
        self._retried: set[str] = set()
        self.on_started: Callable[[str], Any] | None = None
        self.on_turn_result: Callable[[str], Any] | None = None

    # ── 热重启交接 ──────────────────────────────────────────────────────
    @property
    def busy(self) -> bool:
        """握手中 / 正在打断：这些状态带不过热重启，先别交接。"""
        return bool(self._ops) or not self.started or self._closed

    def to_state(self) -> dict:
        return {
            "session_id": self.session_id,
            "pending": dict(self._pending),
            "injected": {u: list(v) for u, v in self._injected.items()},
            "later": [list(x) for x in self._later],
            "retried": sorted(self._retried),
        }

    @classmethod
    def from_state(cls, proc, state: dict) -> AcpRunInput:
        ri = cls(proc)
        ri.started = True
        ri.session_id = str(state.get("session_id") or "")
        ri._pending = {str(u): str(t) for u, t in (state.get("pending") or {}).items()}
        ri._injected = {str(u): [str(v[0]), int(v[1])] for u, v in (state.get("injected") or {}).items()}
        ri._later = [(str(u), str(t)) for u, t in (state.get("later") or [])]
        ri._retried = set(state.get("retried") or [])
        return ri

    # ── 底层读写 ────────────────────────────────────────────────────────
    @property
    def open(self) -> bool:
        if self._closed or getattr(self._proc, "returncode", None) is not None:
            return False
        is_closing = getattr(self._proc.stdin, "is_closing", None)
        return not (callable(is_closing) and is_closing())

    @property
    def exit_wait(self) -> float | None:
        """关了 stdin 之后还肯等它多久；还没关是 None。"""
        return max(0.0, self._closed_at + EXIT_GRACE - time.monotonic()) if self._closed else None

    def _write(self, msg: dict) -> bool:
        if not self.open:
            return False
        try:
            self._proc.stdin.write((json.dumps({"jsonrpc": "2.0", **msg}, ensure_ascii=False) + "\n").encode("utf-8"))
            return True
        except Exception:
            self.close()
            return False

    async def _drain(self) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._proc.stdin.drain(), timeout=10)

    def close(self) -> None:
        if self._closed:
            return
        self._closed, self._closed_at = True, time.monotonic()
        with contextlib.suppress(Exception):
            self._proc.stdin.close()
        self._idle.set()

    def _prompt(self, uid: str, text: str) -> bool:
        body = {"sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]}
        self._pending[uid] = text  # 先记账再写：旧的那条这时返回也不会被当成跑完了
        self._idle.clear()
        if self._write({"id": uid, "method": "session/prompt", "params": body}):
            return True
        self._pending.pop(uid, None)
        return False

    @contextlib.asynccontextmanager
    async def _op(self):
        """多步操作互相排队，期间不收尾；做完补一次「是不是都跑完了」的判断。"""
        self._ops += 1
        try:
            async with self._lock:
                yield
        finally:
            self._ops -= 1
            self._settle()

    # ── 握手 ────────────────────────────────────────────────────────────
    def begin(self) -> None:
        info = {"name": "cc-lark", "version": "1"}
        self._handshake("initialize", {"protocolVersion": 1, "clientCapabilities": {}, "clientInfo": info})

    def _handshake(self, method: str, params: dict) -> None:
        self._write({"id": _HANDSHAKE_ID + method, "method": method, "params": params})

    def _on_handshake(self, method: str, msg: dict) -> None:
        error = msg.get("error")
        result = msg.get("result") or {}
        if method == "session/set_model" and error and len(self._models) > 1:
            self._models.pop(0)  # 这个写法它不认，换下一个
            return self._set_model()
        if error:
            self.unavailable = f"{method}: {_error_text(error)}"
            return self.close()
        if method == "initialize":
            params = {"cwd": self._cwd, "mcpServers": []}
            if self._resume:
                return self._handshake("session/resume", {"sessionId": self._resume, **params})
            return self._handshake("session/new", params)
        if method in ("session/new", "session/resume"):
            self.session_id = str(result.get("sessionId") or self._resume)
            if self._models:
                return self._set_model()
        self.started = True
        self._prompt(_FIRST_UID, self._prompt_text)
        early, self._early = self._early, []
        for uid, text in early:
            self._inject(uid, text)
        return None

    def _set_model(self) -> None:
        self._handshake("session/set_model", {"sessionId": self.session_id, "modelId": self._models[0]})

    # ── 读流那边 ────────────────────────────────────────────────────────
    def on_message(self, msg: dict) -> None:
        mid = msg.get("id")
        if msg.get("method"):
            if mid is not None:
                self._answer(mid, msg)
            elif ((msg.get("params") or {}).get("update") or {}).get("sessionUpdate") == "usage_update":
                self._on_step()
            return
        if isinstance(mid, str) and mid.startswith(_HANDSHAKE_ID):
            self._on_handshake(mid[len(_HANDSHAKE_ID) :], msg)
        elif mid in self._pending:
            self._on_prompt_done(str(mid), msg)

    def _answer(self, mid, msg: dict) -> None:
        """它反过来问我们：没人值守，能拒的拒掉，别让它一直等。"""
        if msg.get("method") == "session/request_permission":
            options = (msg.get("params") or {}).get("options") or []
            no = next((o.get("optionId") for o in options if str(o.get("kind") or "").startswith("reject")), None)
            outcome = {"outcome": "selected", "optionId": no} if no else {"outcome": "cancelled"}
            self._write({"id": mid, "result": {"outcome": outcome}})
        else:
            self._write({"id": mid, "error": {"code": -32601, "message": "not supported"}})

    def _on_step(self) -> None:
        for uid, item in list(self._injected.items()):
            item[1] += 1
            if item[1] >= _STEPS_TO_DELIVER:
                self._injected.pop(uid, None)

    def _on_prompt_done(self, uid: str, msg: dict) -> None:
        text = self._pending.pop(uid)
        if error := msg.get("error"):
            if uid == _FIRST_UID:
                self.failed = _error_text(error)
            elif uid in self._retried:
                self.failed = f"插话没送进去：{_error_text(error)}"
            else:
                self._retried.add(uid)  # 多半是撞上它正在收尾：等这一轮做完再发一次
                self._later.append((uid, text))
        else:
            self.stop_reason = str((msg.get("result") or {}).get("stopReason") or "")
        if not self._pending:
            self._idle.set()
        self._settle()

    def _settle(self) -> None:
        """没有在等的 prompt 了：有留到后面的就接着发，没有就关 stdin 让它退出。"""
        if self._pending or self._ops or not self.started or self._closed:
            return
        if self._later and not self.failed and not self.stopped:
            uid, text = self._later[0]
            if self._inject(uid, text):
                self._later.pop(0)
                return
        if not self.failed:
            self._injected.clear()  # 都应答过了，模型肯定看到了
        self.finished = True
        self.close()

    # ── dispatcher 侧 ───────────────────────────────────────────────────
    def _inject(self, uid: str, text: str) -> bool:
        self._injected[uid] = [text, 0]
        if self._prompt(uid, text):
            return True
        self._injected.pop(uid, None)
        return False

    async def send(self, text: str, priority: str = "next") -> str | None:
        """补一条用户消息。next = 手上这一步做完就送达；later = 这一轮做完再送达。
        进程已收尾返回 None（调用方改走排队）。"""
        if not self.open:
            return None
        async with self._op():
            if not self.open:
                return None
            uid = f"cc-lark-{uuid.uuid4().hex[:12]}"
            if priority == "later":
                self._later.append((uid, text))
                return uid
            if not self.started:
                self._early.append((uid, text))
                return uid
            if not self._inject(uid, text):
                return None
            await self._drain()
            return uid

    async def steer(self, text: str) -> str | None:
        """`!` 打断：中止手上的事，同一进程同一上下文立刻按新指令接着跑。"""
        if not self.open:
            return None
        if not self.started:
            return await self.send(text)  # 还没开始干活，没什么可打断的
        async with self._op():
            if not await self._cancel(CANCEL_TIMEOUT) or not self.open:
                return None  # 停不下来：调用方会停掉整个进程再续跑
            uid = f"cc-lark-{uuid.uuid4().hex[:12]}"
            earlier, self._injected = self._injected, {}
            if not self._inject(uid, text):
                self._injected = earlier
                return None
            # 刚插进去、模型多半还没看到的那几句，跟在新指令后面再说一遍
            for old, (body, _) in earlier.items():
                self._inject(f"{old}-again", body)
            await self._drain()
            return uid

    async def _cancel(self, timeout: float) -> bool:
        """中止正在跑的这一轮，等它停稳。返回是不是停下来了。"""
        if not self._pending:
            return True
        self._idle.clear()
        self._write({"method": "session/cancel", "params": {"sessionId": self.session_id}})
        try:
            await asyncio.wait_for(self._idle.wait(), timeout)
        except TimeoutError:
            return False
        return not self._pending

    async def stop(self, settle: float = 2.0) -> None:
        """/stop：先取消，等它把「被取消」写进会话，再关 stdin 让它自己退出。"""
        self.stopped = True
        if self.open and self.started:
            await self._cancel(settle)
        self.close()

    async def cancel_queued(self, uid: str) -> bool:
        """撤回一条插话。还没写进去的能撤；写进去的 acp 没有撤回的办法，返回 False。"""
        for queue in (self._early, self._later):
            for item in queue:
                if item[0] == uid:
                    queue.remove(item)
                    return True
        return False

    def undelivered(self) -> list[str]:
        """写进去了但模型多半还没看到的插话（进程意外退出时由调用方补发）。"""
        return [*(text for text, _ in self._injected.values()), *(t for _, t in [*self._early, *self._later])]


def _error_text(error: Any) -> str:
    if not isinstance(error, dict):
        return str(error)
    return " ".join(str(x) for x in (error.get("message"), error.get("data")) if x) or json.dumps(error)


class AcpReader:
    """当 proc.stdout 用：readline 返回翻译好的 `-p` 事件，一行一个。

    mute_until：热重启接管时，旧进程处理过的那一段（按 stdout 偏移）只喂给翻译器恢复状态，
    不喂给 AcpRunInput——它的状态已经按交接包恢复好了。"""

    def __init__(self, proc, run_input: AcpRunInput, mute_until: int = 0):
        self._proc = proc
        self._input = run_input
        self._mute_until = mute_until
        self._translate = AcpTranslator()
        self._queue: deque[dict] = deque()
        self._result_sent = False
        self._deadline = time.monotonic() + HANDSHAKE_TIMEOUT

    @property
    def pending(self) -> bool:
        return bool(self._queue)

    async def readline(self) -> bytes:
        """b"" = 进程退出了；空行 = 收到了东西但没什么要展示的（给调用方清零空闲计时）。"""
        if not self._queue:
            raw = await self._read_raw()
            if raw:
                self._feed(raw)
            else:
                self._at_eof()
                if not self._queue:
                    return b""
        if not self._queue:
            return b"\n"
        return (json.dumps(self._queue.popleft(), ensure_ascii=False) + "\n").encode("utf-8")

    async def _read_raw(self) -> bytes:
        ri = self._input
        if not ri.started and not ri.open and ri.unavailable:
            raise AcpUnavailable(ri.unavailable)
        wait = ri.exit_wait
        if wait is None:
            if not ri.started and time.monotonic() > self._deadline:
                raise AcpUnavailable(f"握手 {HANDSHAKE_TIMEOUT:.0f} 秒没走完")
            return await self._proc.stdout.readline()
        try:
            return await asyncio.wait_for(self._proc.stdout.readline(), wait)
        except TimeoutError:
            print(f"[run_agy] acp 收尾 {EXIT_GRACE:.0f} 秒还没退出，直接结束进程", flush=True)
            with contextlib.suppress(ProcessLookupError):
                self._proc.kill()
            return b""

    def _feed(self, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        self._queue.extend(self._translate.feed(msg))
        if self._mute_until and getattr(self._proc.stdout, "offset", 0) <= self._mute_until:
            return
        self._input.on_message(msg)
        if self._input.finished:
            self._send_result()

    def _at_eof(self) -> None:
        ri = self._input
        if not ri.started and not ri.stopped:
            raise AcpUnavailable(ri.unavailable or "agy acp 没握完手就退出了")
        self._send_result()

    def _send_result(self) -> None:
        if not self._result_sent:
            self._result_sent = True
            self._queue.append(self._translate.result(*self._outcome()))

    def _outcome(self) -> tuple[str, str]:
        ri, tr = self._input, self._translate
        if ri.stopped:
            return "SUCCESS", ""  # /stop：用户要的就是停，不算出错
        if ri.failed:
            return "ERROR", ri.failed
        if not ri.finished:
            return "ERROR", "agy 进程中途退出了，任务没有做完"
        if tr.error:
            return "ERROR", tr.error.strip().removeprefix(_ERROR_MARK).strip()
        if ri.stop_reason == "cancelled":
            return "INCOMPLETE", "agy 中止了本轮回复。"
        if ri.stop_reason in ("max_tokens", "max_turn_requests"):
            return "INCOMPLETE", f"agy 达到单轮上限（{ri.stop_reason}），任务可能没有做完。"
        if ri.stop_reason == "refusal" and not tr.text.strip():
            return "ERROR", "模型拒绝回答这个请求（refusal）"
        return "SUCCESS", ""
