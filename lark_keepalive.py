"""Lark / 飞书 OpenAPI 的异步请求复用连接（keep-alive）。

lark_oapi 的 `Transport.aexecute` 每个请求都 `async with httpx.AsyncClient()`：新建一条连接、
做一次 TLS 握手、发完就关。一轮任务刷几百次卡片就握几百次手，而 Lark 那边握手偶尔会卡住
不回（TCP 已经连上，握手等不到回包）：

    2026-12-22 晚 59 次、12-23 172 次 ConnectTimeout，每次干等 4 秒再重试；12-23 18:39 起
    有 50 秒所有新建连接全部超时，3 张卡连试 4 回都没推上。同一时间一直连着的连接（收
    消息的长连接、机外探针的一条 keep-alive 连接约 320 个请求）一次没慢。

做法：把 SDK 那个模块里的 `httpx` 换成一个垫片，bot 事件循环上的 `httpx.AsyncClient()` 拿到
的是同一个常驻客户端（退出 `async with` 时不关它），连接池里的连接留着给下一个请求用。握手
只在连接池里没有空闲连接时才做，每次请求还省掉一次握手的时间。

要点：
- 只在 `bind()` 登记过的那个事件循环上复用（生产上是 runtime.create_bot_loop 起的 bot_loop）。
  别的循环、测试里的循环照旧每次新建，不会留下没人关的客户端。
- 13 个 bot 共用这一个客户端，所以它**不存 cookie**：以前每个请求一个新客户端，响应里的
  Set-Cookie 从来不会带到下一个请求；共用后要保持这一点，不然 A bot 收到的 cookie 会跟着
  B bot 的请求发出去。
- 连接池不设总数上限（以前也没有），只限制留多少条空闲连接、空闲多久就关。
- 复用的连接坏了（对端关了、读写出错、等响应超时）：这个客户端立刻退役，后面的请求用新的，
  退役的等手上的请求走完再关。对端已经把连接关了这一类（请求肯定没被处理）当场换新连接
  重发一次，调用方无感。
- 开关 `CC_LARK_HTTP_KEEPALIVE=0`：每次请求现读，写进 .env 不用重启就退回「每次新建连接」。
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import os
import time
from typing import Optional

import httpx

# 留多少条空闲连接：15 个并发任务各自在刷卡片，再加发消息、读消息，取 40 够用；
# 超出的用完就关（和以前一样），不会让请求排队。
_MAX_IDLE = 40

_loop: Optional[asyncio.AbstractEventLoop] = None
_client: Optional[httpx.AsyncClient] = None
_installed = False

# 给日志 / 排障看的计数：requests 走共用客户端的请求数；clients 建过几个客户端；
# retired 因为连接出错退役过几次；resent 当场换新连接重发过几次
stats = {"requests": 0, "clients": 0, "retired": 0, "resent": 0}


def enabled() -> bool:
    v = str(os.environ.get("CC_LARK_HTTP_KEEPALIVE", "1")).strip().lower()
    return v not in ("0", "false", "off", "no")


def idle_seconds() -> float:
    """空闲连接留多久（秒），`CC_LARK_HTTP_KEEPALIVE_IDLE` 可调。

    要比对端关空闲连接的时间短，不然会拿到对端已经关掉的连接。2026-12-23 实测（两个域名
    各 8 条连接，空闲 5~150 秒后再发一个请求）：open.feishu.cn 空闲 65 秒关连接，
    open.larksuite.com 150 秒还没关。取 30 秒：任务在跑时卡片几秒刷一次，连接一直是热的；
    没任务时半分钟就放掉，不占着对端。
    """
    try:
        return max(1.0, float(str(os.environ.get("CC_LARK_HTTP_KEEPALIVE_IDLE", "")).strip()))
    except (TypeError, ValueError):
        return 30.0


def bind(loop: asyncio.AbstractEventLoop) -> None:
    """登记复用连接的事件循环（进程里那个一直跑着的 bot_loop）。"""
    global _loop
    _loop = loop


def _new_client() -> httpx.AsyncClient:
    # allowed_domains=[]：任何域名的 cookie 都不收
    jar = http.cookiejar.CookieJar(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    stats["clients"] += 1
    client = httpx.AsyncClient(
        cookies=jar,
        limits=httpx.Limits(
            max_connections=None,
            max_keepalive_connections=_MAX_IDLE,
            keepalive_expiry=idle_seconds(),
        ),
    )
    client._cc_lark_inflight = 0
    client._cc_lark_retired = False
    return client


def active() -> bool:
    """现在这次请求会不会走共用客户端：开关开着，而且正跑在登记过的事件循环上。"""
    if _loop is None or not enabled():
        return False
    try:
        return asyncio.get_running_loop() is _loop
    except RuntimeError:
        return False


def _shared_client() -> Optional[httpx.AsyncClient]:
    """当前该用的共用客户端；不该复用时返回 None。"""
    global _client
    if not active():
        return None
    if _client is None or _client.is_closed:
        _client = _new_client()
    return _client


def _close_later(client: httpx.AsyncClient) -> None:
    async def _close():
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001 — 关不干净也只是多留一会儿连接
            pass

    try:
        asyncio.get_running_loop().create_task(_close())
    except RuntimeError:
        pass


def retire(client: Optional[httpx.AsyncClient] = None, *, broken: bool = True) -> bool:
    """让共用客户端退役：之后的请求用新的，它等手上的请求走完再关。

    传了 client 就只在它还是当前那个时才退役（并发的几个请求同时报错，只退一次）。
    broken=False 是正常收掉（开关被关了），不计入出错次数。"""
    global _client
    cur = _client
    if cur is None or (client is not None and client is not cur):
        return False
    _client = None
    cur._cc_lark_retired = True
    if broken:
        stats["retired"] += 1
    if not cur._cc_lark_inflight:
        _close_later(cur)
    return True


class _Shared:
    """`async with httpx.AsyncClient() as client` 的替身：进出都不关共用的客户端。"""

    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def __aenter__(self) -> httpx.AsyncClient:
        self._client._cc_lark_inflight += 1
        stats["requests"] += 1
        return self._client

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        c = self._client
        c._cc_lark_inflight -= 1
        if exc is not None and _is_broken_connection(exc):
            retire(c)
        if c._cc_lark_retired and not c._cc_lark_inflight:
            _close_later(c)
        return False


class _HttpxShim:
    """顶替 lark_oapi.core.http.transport 模块里的 `httpx`。只接管不带参数的
    `AsyncClient()`（SDK 就是这么写的），别的原样转给真的 httpx。"""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def AsyncClient(self, *args, **kwargs):  # noqa: N802 — 和 httpx 同名
        if not args and not kwargs:
            client = _shared_client()
            if client is not None:
                return _Shared(client)
            if _client is not None and not enabled():
                retire(broken=False)  # 开关刚被关掉：把留着的连接放掉
        return self._real.AsyncClient(*args, **kwargs)


# 连接本身坏了：这条连接（多半连同池里别的空闲连接）不能再用
_BROKEN = (httpx.ReadError, httpx.WriteError, httpx.CloseError, httpx.RemoteProtocolError,
           httpx.ReadTimeout, httpx.WriteTimeout)
# 其中这几种是对端把连接关了 / 重置了：请求没被处理，换一条新连接重发是安全的。
# 超时不算：请求可能已经在处理，重发交给上层（它知道这个操作能不能重发）。
_PEER_CLOSED = (httpx.ReadError, httpx.WriteError, httpx.CloseError, httpx.RemoteProtocolError)


def _is_broken_connection(exc: BaseException) -> bool:
    return isinstance(exc, _BROKEN)


def should_resend(exc: BaseException) -> bool:
    """这次失败是不是「复用的连接被对端关了」：是的话调用方当场换新连接重发一次。"""
    return isinstance(exc, _PEER_CLOSED)


def install() -> bool:
    """把垫片装进 Lark SDK 的传输模块（幂等）。SDK 改了写法装不上时返回 False，
    那就还是每次新建连接，不影响收发。"""
    global _installed
    if _installed:
        return True
    try:
        from lark_oapi.core.http import transport as _transport
    except Exception:  # noqa: BLE001
        return False
    real = getattr(_transport, "httpx", None)
    if real is None or isinstance(real, _HttpxShim):
        _installed = real is not None
        return _installed
    _transport.httpx = _HttpxShim(real)
    _installed = True
    return True


def describe() -> str:
    """一行现状，给日志用。"""
    if _loop is None:
        return "未启用（没有登记事件循环）"
    if not enabled():
        return "已关闭（CC_LARK_HTTP_KEEPALIVE=0）"
    return (f"复用中：请求 {stats['requests']}、建过 {stats['clients']} 个客户端、"
            f"退役 {stats['retired']} 次、换连接重发 {stats['resent']} 次")


_last_log = 0.0


def note_resend(exc: BaseException) -> None:
    """记一次「换新连接重发」，日志最多每 10 秒一行。"""
    global _last_log
    stats["resent"] += 1
    now = time.monotonic()
    if now - _last_log >= 10:
        _last_log = now
        print(f"[lark-http] 复用的连接被对端关了（{type(exc).__name__}），换新连接重发；"
              f"{describe()}", flush=True)
