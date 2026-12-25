"""Lark 请求复用连接（lark_keepalive.py）。

以前 SDK 每个异步请求新建一条连接、做一次 TLS 握手。Lark 那边握手偶尔卡住不回：
2026-12-23 一天 172 次 ConnectTimeout，18:39 起有 50 秒所有新建连接全部超时，而一直连着
的连接没事。改成 bot 事件循环上共用一个常驻客户端。

这里起一个本机 HTTP 服务，真走一遍 SDK 的 Transport.aexecute + httpx，数服务端看到了
几条连接、每个请求带了什么头。
"""

import asyncio
import io
import os
import sys
import time

import httpx
import pytest
import pytest_asyncio

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lark_oapi.core.enum import HttpMethod
from lark_oapi.core.http import Transport
from lark_oapi.core.http import transport as sdk_transport
from lark_oapi.core.model import BaseRequest, Config

import bot_instance  # noqa: F401 — 导入时装好超时包装和连接复用的垫片
import lark_keepalive


class _Server:
    """记下每条连接上收到的请求；个别路径按剧本捣乱。"""

    def __init__(self):
        self.conns = 0
        self.requests: list[tuple[int, str, str, dict]] = []  # (第几条连接, 方法, 路径, 头)
        self.drop_once: set[str] = set()  # 这些路径第一次来时：收下请求，不回就关连接
        self.drop_second_on_conn = False  # 每条连接的第 2 个请求：不回就关连接
        self.close_idle_after: float = 0.0  # 回完后空闲这么久就由服务端关连接
        self.drop_all = False  # 所有请求：收下，不回就关连接
        self.release = asyncio.Event()  # 置位前 /held 一直不回
        self._server = None
        self._tasks: set = set()

    async def start(self):
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def stop(self):
        self._server.close()
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def paths(self):
        return [r[2] for r in self.requests]

    async def _handle(self, reader, writer):
        self.conns += 1
        conn_id = self.conns
        task = asyncio.current_task()
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        served = 0
        try:
            while True:
                try:
                    if self.close_idle_after and served:
                        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self.close_idle_after)
                    else:
                        head = await reader.readuntil(b"\r\n\r\n")
                except (TimeoutError, asyncio.IncompleteReadError, ConnectionError):
                    return
                lines = head.decode("latin-1").split("\r\n")
                method, path, _ = lines[0].split(" ", 2)
                headers = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                n = int(headers.get("content-length") or 0)
                if n:
                    await reader.readexactly(n)
                self.requests.append((conn_id, method, path, headers))
                served += 1
                if self.drop_all:
                    return
                if path in self.drop_once:
                    self.drop_once.discard(path)
                    return
                if self.drop_second_on_conn and served == 2:
                    return
                if path == "/hang":
                    await asyncio.sleep(30)
                    return
                if path.startswith("/slow"):
                    await asyncio.sleep(0.4)
                if path == "/held":
                    await self.release.wait()
                extra = b"Set-Cookie: sid=abc123; Path=/\r\n" if path == "/set-cookie" else b""
                body = b'{"code":0}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + extra
                    + b"Content-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )
                await writer.drain()
        finally:
            writer.close()


async def _until(pred, timeout=30.0):
    end = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < end, "等待超时"
        await asyncio.sleep(0.005)


@pytest_asyncio.fixture
async def server():
    srv = await _Server().start()
    yield srv
    await srv.stop()


@pytest_asyncio.fixture
async def ka(monkeypatch):
    """在当前测试的事件循环上打开连接复用，用完恢复原样。"""
    monkeypatch.delenv("CC_LARK_HTTP_KEEPALIVE", raising=False)
    monkeypatch.delenv("CC_LARK_HTTP_KEEPALIVE_IDLE", raising=False)
    monkeypatch.setattr(lark_keepalive, "_client", None)
    monkeypatch.setattr(lark_keepalive, "_loop", asyncio.get_running_loop())
    monkeypatch.setattr(lark_keepalive, "_last_log", 0.0)
    monkeypatch.setattr(lark_keepalive, "stats", dict.fromkeys(lark_keepalive.stats, 0))
    yield lark_keepalive
    client = lark_keepalive._client
    if client is not None:
        await client.aclose()


def _conf(server, timeout=5.0) -> Config:
    conf = Config()
    conf.domain = server.url
    conf.timeout = timeout
    return conf


def _req(path="/open-apis/im/v1/messages/om_1", method=HttpMethod.PATCH, body=None) -> BaseRequest:
    req = BaseRequest()
    req.http_method = method
    req.uri = path
    if body is not None:
        req.body = body
    return req


async def _call(server, path="/open-apis/im/v1/messages/om_1", **kw):
    raw = await Transport.aexecute(_conf(server, kw.pop("timeout", 5.0)), _req(path, **kw))
    assert raw.status_code == 200 and raw.content == b'{"code":0}'
    return raw


def test_shim_is_installed_in_the_sdk_transport_module():
    assert isinstance(sdk_transport.httpx, lark_keepalive._HttpxShim)
    assert lark_keepalive.install() is True, "重复安装是幂等的"
    assert isinstance(sdk_transport.httpx._real, type(httpx)), "不能垫片套垫片"
    # SDK 模块里用到的别的 httpx 名字原样可用
    assert sdk_transport.httpx.Timeout is httpx.Timeout
    assert sdk_transport.httpx.ConnectTimeout is httpx.ConnectTimeout


async def test_requests_on_the_bot_loop_share_one_connection(server, ka):
    for _ in range(5):
        await _call(server)
    assert server.conns == 1, "5 个请求应该走同一条连接"
    assert ka.stats["requests"] == 5 and ka.stats["clients"] == 1


async def test_without_a_bound_loop_every_request_opens_its_own_connection(server, monkeypatch):
    """没登记事件循环（测试、别的线程里的循环）：和以前一样每次新建，不留常驻客户端。"""
    monkeypatch.setattr(lark_keepalive, "_loop", None)
    monkeypatch.setattr(lark_keepalive, "_client", None)
    for _ in range(3):
        await _call(server)
    assert server.conns == 3
    assert lark_keepalive._client is None


async def test_another_loop_than_the_bound_one_is_left_alone(server, ka, monkeypatch):
    other = asyncio.new_event_loop()
    try:
        monkeypatch.setattr(lark_keepalive, "_loop", other)
        for _ in range(2):
            await _call(server)
        assert server.conns == 2 and lark_keepalive._client is None
    finally:
        other.close()


async def test_switch_off_goes_back_to_a_connection_per_request(server, ka, monkeypatch):
    await _call(server)
    await _call(server)
    assert server.conns == 1
    shared = lark_keepalive._client

    monkeypatch.setenv("CC_LARK_HTTP_KEEPALIVE", "0")  # .env 里加这一行，热重读后就是这个效果
    await _call(server)
    await _call(server)
    assert server.conns == 3
    await asyncio.sleep(0.05)
    assert shared.is_closed, "关掉开关后留着的连接要放掉"
    assert lark_keepalive._client is None
    assert ka.stats["retired"] == 0, "正常关掉不算出错"

    monkeypatch.setenv("CC_LARK_HTTP_KEEPALIVE", "1")
    await _call(server)
    await _call(server)
    assert server.conns == 4


async def test_cookies_from_one_response_are_not_sent_with_the_next_request(server, ka):
    """13 个 bot 共用一个客户端：A 收到的 Set-Cookie 不能跟着 B 的请求发出去。"""
    await _call(server, "/set-cookie")
    await _call(server)
    await _call(server)
    assert server.conns == 1
    for _conn, _method, path, headers in server.requests:
        assert "cookie" not in headers, f"{path} 带了 cookie: {headers.get('cookie')}"


async def test_concurrent_requests_open_more_connections_then_reuse_them(server, ka):
    await asyncio.gather(*[_call(server, f"/slow/{i}") for i in range(5)])
    assert server.conns == 5, "同时发 5 个请求要 5 条连接，不能排队等一条"
    for _ in range(5):
        await _call(server)
    assert server.conns == 5, "之后的请求复用这 5 条里的"


async def test_peer_closing_the_reused_connection_is_resent_on_a_new_one(server, ka, capsys):
    """拿到的连接对端已经不要了（收下请求不回就关）：当场换新连接重发，调用方无感。"""
    server.drop_second_on_conn = True
    await _call(server)
    first = lark_keepalive._client
    await _call(server, body={"content": "x"}, method=HttpMethod.POST)  # 第 2 个请求被丢，重发成功
    assert server.conns == 2
    assert [r[0] for r in server.requests] == [1, 1, 2]
    assert ka.stats == {"requests": 3, "clients": 2, "retired": 1, "resent": 1}
    assert lark_keepalive._client is not first
    await _until(lambda: first.is_closed)
    assert "换新连接重发" in capsys.readouterr().out


async def test_resend_happens_only_once(server, ka):
    """重发的那一次又被关：不再自己重发，报给上层（上层有自己的退避重试）。"""
    await _call(server)
    server.drop_all = True
    with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError)):
        await Transport.aexecute(_conf(server), _req("/open-apis/x"))
    assert server.paths().count("/open-apis/x") == 2, "原请求 1 次 + 重发 1 次，不能没完没了"
    assert ka.stats["resent"] == 1


async def test_upload_is_not_resent(server, ka):
    """带文件的请求不自己重发：文件流第一次已经读过，重发会发出一个空文件。"""
    server.drop_second_on_conn = True
    await _call(server)
    req = _req("/open-apis/im/v1/files", method=HttpMethod.POST)
    req.files = {"file": ("a.txt", io.BytesIO(b"hello"))}
    with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError)):
        await Transport.aexecute(_conf(server), req)
    assert server.paths().count("/open-apis/im/v1/files") == 1
    assert ka.stats["resent"] == 0 and ka.stats["retired"] == 1
    server.drop_second_on_conn = False
    await _call(server)  # 坏掉的客户端已经换掉，后面的请求正常


async def test_read_timeout_retires_the_client_but_is_not_resent(server, ka):
    """等响应超时：请求可能已经在处理，重不重发由上层定；这个客户端的连接不再用。"""
    await _call(server)
    first = lark_keepalive._client
    with pytest.raises(httpx.ReadTimeout):
        await Transport.aexecute(_conf(server, timeout=0.3), _req("/hang"))
    assert server.paths().count("/hang") == 1
    assert ka.stats["retired"] == 1 and ka.stats["resent"] == 0
    await _call(server)
    assert lark_keepalive._client is not first and ka.stats["clients"] == 2


async def test_connect_failure_does_not_retire_the_pool(server, ka):
    """新连接建不起来（握手卡住那一类）不关池子的事：留着的连接照常用。"""
    await _call(server)
    first = lark_keepalive._client
    dead = Config()
    dead.domain = "http://127.0.0.1:9"  # discard 端口，没人听
    dead.timeout = 2.0
    with pytest.raises(httpx.ConnectError):
        await Transport.aexecute(dead, _req())
    assert lark_keepalive._client is first and ka.stats["retired"] == 0
    await _call(server)
    assert server.conns == 1


async def test_retired_client_is_closed_only_after_its_requests_finish(server, ka):
    """一个请求把客户端搞退役时，同一个客户端上别的请求还在路上：不能被连带掐断。"""
    server.drop_once = {"/open-apis/reset"}
    held = asyncio.create_task(_call(server, "/held"))
    await _until(lambda: "/held" in server.paths())  # 已经到服务端，占着第 1 条连接
    first = lark_keepalive._client
    await _call(server, "/open-apis/reset")  # 被丢 → 退役 → 换新客户端重发成功
    assert lark_keepalive._client is not first
    assert not first.is_closed, "还有请求在这个客户端上跑"
    server.release.set()
    await held  # 没被掐断
    await _until(lambda: first.is_closed)
    assert ka.stats["retired"] == 1 and ka.stats["resent"] == 1


async def test_connection_the_server_already_closed_is_skipped_silently(server, ka):
    """对端先关了空闲连接（飞书空闲 65 秒就关）：连接池自己发现、换一条，不报错也不用重发。"""
    server.close_idle_after = 0.1
    await _call(server)
    await asyncio.sleep(0.3)
    await _call(server)
    assert server.conns == 2
    assert ka.stats["resent"] == 0 and ka.stats["retired"] == 0


def test_idle_seconds_default_and_override(monkeypatch):
    monkeypatch.delenv("CC_LARK_HTTP_KEEPALIVE_IDLE", raising=False)
    assert lark_keepalive.idle_seconds() == 30.0
    monkeypatch.setenv("CC_LARK_HTTP_KEEPALIVE_IDLE", "12")
    assert lark_keepalive.idle_seconds() == 12.0
    monkeypatch.setenv("CC_LARK_HTTP_KEEPALIVE_IDLE", "abc")
    assert lark_keepalive.idle_seconds() == 30.0


@pytest.mark.parametrize(
    "value,on", [("", True), ("1", True), ("0", False), ("off", False), ("false", False), ("no", False)]
)
def test_enabled_switch(monkeypatch, value, on):
    monkeypatch.setenv("CC_LARK_HTTP_KEEPALIVE", value)
    assert lark_keepalive.enabled() is on


def test_bot_loop_is_bound_when_created(monkeypatch):
    import runtime

    monkeypatch.setattr(lark_keepalive, "_loop", None)
    loop = runtime.create_bot_loop()
    try:
        assert lark_keepalive._loop is loop
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_switch_is_hot_reloaded_from_env_file():
    """开关在热重读名单里：.env 加一行 CC_LARK_HTTP_KEEPALIVE=0 不用重启就生效。"""
    import bot_config

    assert "CC_LARK_HTTP_KEEPALIVE" in bot_config._LIVE_ENV_MODEL_KEYS
    assert "CC_LARK_HTTP_KEEPALIVE_IDLE" in bot_config._LIVE_ENV_MODEL_KEYS
