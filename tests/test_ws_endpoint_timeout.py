"""长连接（重）连时取 wss 地址的请求必须有超时，否则一次卡住的握手会让这个 bot 再也收不到消息。"""

import importlib.metadata
import re
import socket
import time
from pathlib import Path

import lark_oapi as lark
import lark_oapi.ws.client as ws_mod
import pytest

import runtime


@pytest.fixture
def _patched(monkeypatch):
    monkeypatch.setattr(ws_mod, "requests", ws_mod.requests)  # 用例结束后还原
    runtime.install_ws_timeout()


def test_hung_endpoint_gives_up(_patched, monkeypatch):
    """对端接了连接但一个字不回（和握手卡住一样的表现）：要在超时后抛错，交给 SDK 重试。"""
    monkeypatch.setattr(runtime, "_WS_ENDPOINT_TIMEOUT", (0.3, 0.3))
    with socket.create_server(("127.0.0.1", 0)) as srv:
        client = lark.ws.Client("cli_x", "s", domain=f"http://127.0.0.1:{srv.getsockname()[1]}")
        t0 = time.monotonic()
        with pytest.raises(ws_mod.requests.exceptions.Timeout) as e:
            client._get_conn_url()
        assert time.monotonic() - t0 < 5
    assert not isinstance(e.value, ws_mod.ClientException), "ClientException 会让 SDK 放弃重连"


def test_install_is_idempotent_and_keeps_an_explicit_timeout(_patched, monkeypatch):
    shim = ws_mod.requests
    runtime.install_ws_timeout()
    assert ws_mod.requests is shim
    seen = []
    monkeypatch.setattr(shim._real, "post", lambda *a, **kw: seen.append(kw["timeout"]))
    shim.post("http://x")
    shim.post("http://x", timeout=1)
    assert seen == [runtime._WS_ENDPOINT_TIMEOUT, 1]


def test_sdk_is_pinned_to_the_version_we_patch():
    """我们换掉了 SDK 的几处内部实现，升级要先对照新版源码再改这里。"""
    root = Path(__file__).parent.parent
    want = importlib.metadata.version("lark-oapi")
    for name in ("requirements.txt", "pyproject.toml"):
        assert re.search(r"lark-oapi==([\d.]+)", (root / name).read_text())[1] == want, name
