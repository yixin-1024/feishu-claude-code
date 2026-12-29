"""收到了、但还没登记成「在跑」的任务：重启前落盘，起来后接着跑。

线上 2026-12-23 23:22 那次热重启丢了两条自动唤醒：
- 一条撞上重启闸门，卡片写「服务正在重启，本条任务未执行；请重新发送」——没人会重发；
- 一条卡片刚建好（「⏳ 思考中...」）、正在拉话题历史，进程就 execve 了，卡片永远停在那。
续跑记录（resume_store）只管已经开跑的任务，从收到消息到开跑这几秒没人管。

这里给这几秒补上登记：
- `track()`：入口处登记一条，`done()`：已经开跑（ActiveRun + 续跑记录接手）/ 已经插进运行中的
  进程 / 是条命令，就销掉。重启提交前 dispatcher 把还在册的一次写进 resume_store。
- `begin()`…`stop()`：占位卡开始发了、还没开跑的这段，/stop 靠它停（那时还没有 ActiveRun）。
- `busy()`：建话题、发占位卡片这种断在中间就不知道有没有发出去的短动作，重启等它做完再走。

全部只在 bot 的 event loop 上读写，不加锁。
"""

from __future__ import annotations

import asyncio
import functools
import uuid
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any

_ENTRIES: dict[str, dict] = {}
_CURRENT: ContextVar[str] = ContextVar("cc_lark_pending_start", default="")
_busy = 0

# 会写进磁盘的字段（bot 对象之类的只留在内存里）
FIELDS = ("user_id", "chat_id", "is_group", "thread_id", "anchor", "card_msg_id", "prompt", "raw", "spawn")


@contextmanager
def track(bot: Any, *, chat_id: str, **fields):
    """登记一条准备中的任务。已经在同一个话题的登记里（唤醒 → 直投这种套着调）就沿用外层那条。"""
    outer = current()
    if outer is not None and outer["bot"] is bot and outer["chat_id"] == chat_id:
        yield outer
        return
    key = uuid.uuid4().hex[:12]
    rec = {"bot": bot, "chat_id": chat_id, **fields}
    _ENTRIES[key] = rec
    token = _CURRENT.set(key)
    try:
        yield rec
    finally:
        _ENTRIES.pop(key, None)
        _CURRENT.reset(token)


def current() -> dict | None:
    return _ENTRIES.get(_CURRENT.get())


def update(**fields) -> None:
    rec = current()
    if rec is not None:
        rec.update(fields)


def set_prompt(text: str) -> None:
    """正文拼好了（带上了话题历史、下载好的附件）：重启后用它，不用再从原消息拼一遍。
    重启后重放的那条不改：它手里已经是第一次拼好的正文，再套一层就成了套娃。"""
    rec = current()
    if rec is not None and not rec.get("replay"):
        rec["prompt"] = text


def done() -> dict | None:
    """这条有人接手了，不用再保。返回登记内容，接手失败时可以 restore() 放回去。"""
    return _ENTRIES.pop(_CURRENT.get(), None)


def restore(rec: dict | None) -> None:
    if rec is not None and _CURRENT.get():
        _ENTRIES[_CURRENT.get()] = rec


def snapshot() -> list[dict]:
    """还在册、该落盘的。persisted = 磁盘上本来就有续跑记录，再写一条就跑两遍了；被 /stop 的不留。"""
    return [
        r
        for r in _ENTRIES.values()
        if not (r.get("persisted") or r.get("stopped")) and r.get("user_id") and (r.get("prompt") or r.get("raw"))
    ]


# ── 开跑之前的 /stop ───────────────────────────────────────


class Stopped(Exception):
    """准备到一半被 /stop 了。"""


def begin() -> None:
    """轮到这条了、确定要跑（开始发占位卡）：从这里到 done() 之间可以被 /stop。
    还在排队等会话锁的不算——那时 /stop 停的是前面在跑的那条。"""
    update(begun=True)


def find_begun(match: Callable[[dict], bool]) -> dict | None:
    return next((r for r in list(_ENTRIES.values()) if r.get("begun") and match(r)), None)


def stop(rec: dict) -> None:
    """停掉它：正在做的准备工作取消，并保证不会再开跑、不会落盘。"""
    rec["stopped"] = True
    if (work := rec.get("work")) is not None:
        work.cancel()


def stopped() -> bool:
    rec = current()
    return rec is not None and bool(rec.get("stopped"))


async def stoppable(work: Awaitable[Any]) -> Any:
    """开跑前要等网络的准备工作放这里等：/stop 能当场取消它，这时抛 Stopped。"""
    rec = current()
    task = asyncio.ensure_future(work)
    if rec is None:
        return await task
    rec["work"] = task
    try:
        return await task
    except asyncio.CancelledError:
        if task.cancelled() and rec.get("stopped"):
            raise Stopped from None
        raise
    finally:
        rec.pop("work", None)


@contextmanager
def busy():
    global _busy
    _busy += 1
    try:
        yield
    finally:
        _busy -= 1


def busy_call(fn):
    """整个协程都算 busy（只给很快就返回的用）。"""

    @functools.wraps(fn)
    async def _wrapped(*args, **kwargs):
        with busy():
            return await fn(*args, **kwargs)

    return _wrapped


def is_busy() -> bool:
    return _busy > 0


# ── 原始消息 ⇄ 可落盘的 dict（还没来得及取正文时，重启后照原消息重走一遍）──────

_MSG_FIELDS = (
    "message_id",
    "message_type",
    "content",
    "chat_id",
    "chat_type",
    "thread_id",
    "root_id",
    "parent_id",
    "create_time",
)


def pack_message(msg: Any) -> dict:
    def _s(v) -> str:
        return v if isinstance(v, str) else ""

    out: dict = {f: _s(getattr(msg, f, "")) for f in _MSG_FIELDS}
    mentions = getattr(msg, "mentions", None)
    out["mentions"] = [
        {
            "key": _s(getattr(m, "key", "")),
            "name": _s(getattr(m, "name", "")),
            "open_id": _s(getattr(getattr(m, "id", None), "open_id", "")),
        }
        for m in (mentions if isinstance(mentions, (list, tuple)) else ())
    ]
    if getattr(msg, "from_bot", False) is True:  # 别的 bot 发来的：重启后接着处理时仍算机器起的
        out["from_bot"] = True
    return out


def unpack_message(raw: dict) -> SimpleNamespace:
    msg = SimpleNamespace(**{f: raw.get(f) or None for f in _MSG_FIELDS})
    msg.mentions = [
        SimpleNamespace(
            key=m.get("key") or "", name=m.get("name") or "", id=SimpleNamespace(open_id=m.get("open_id") or "")
        )
        for m in raw.get("mentions") or []
    ] or None
    if raw.get("from_bot") is True:
        msg.from_bot = True
    return msg
