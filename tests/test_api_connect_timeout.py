"""Lark 异步请求的建连超时单独设短（bot_instance._install_connect_timeout）。

2026-12-22 晚：卡片更新 51 次 ConnectTimeout，每次干等满 15s（CC_LARK_API_TIMEOUT），
重试换一条新连接立刻成功——卡片顿 15s、收尾晚 15s。建连阶段改成 4s 就放弃。
"""

import os
import socket
import sys
import time

import httpx
import pytest

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lark_oapi as lark
from lark_oapi.core.enum import HttpMethod
from lark_oapi.core.http import Transport
from lark_oapi.core.model import BaseRequest, Config

import bot_instance


@pytest.fixture
def seen(monkeypatch):
    """把 SDK 真正发请求的那一层换成记录器，再让 bot_instance 重新包一遍。"""
    calls = []

    async def fake(conf, req, option=None):
        calls.append(conf)
        return "raw"

    monkeypatch.setattr(Transport, "aexecute", staticmethod(fake))
    bot_instance._install_connect_timeout()
    return calls


def _conf(timeout=15.0) -> Config:
    conf = Config()
    conf.domain = "https://open.example.invalid"
    conf.timeout = timeout
    return conf


def test_installed_on_import_and_only_once():
    assert getattr(Transport.aexecute, "_cc_lark_connect_timeout", False)
    before = Transport.aexecute
    bot_instance._install_connect_timeout()
    assert Transport.aexecute is before, "重复安装不该再包一层"


async def test_async_request_gets_short_connect_timeout_and_config_is_untouched(seen, monkeypatch):
    monkeypatch.delenv("CC_LARK_API_CONNECT_TIMEOUT", raising=False)
    conf = _conf(15.0)
    assert await Transport.aexecute(conf, BaseRequest()) == "raw"
    used = seen[0].timeout
    assert isinstance(used, httpx.Timeout)
    assert (used.connect, used.read, used.write, used.pool) == (4.0, 15.0, 15.0, 15.0)
    # SDK 取 token 走同步的 requests，它只认数字：Config 本身不能被改
    assert conf.timeout == 15.0 and seen[0] is not conf
    assert seen[0].domain == conf.domain


async def test_connect_timeout_env_override_and_bad_value(seen, monkeypatch):
    monkeypatch.setenv("CC_LARK_API_CONNECT_TIMEOUT", "2.5")
    await Transport.aexecute(_conf(15.0), BaseRequest())
    assert seen[-1].timeout.connect == 2.5
    monkeypatch.setenv("CC_LARK_API_CONNECT_TIMEOUT", "abc")
    await Transport.aexecute(_conf(15.0), BaseRequest())
    assert seen[-1].timeout.connect == 4.0


@pytest.mark.parametrize("timeout", [None, 3.0, 4.0, httpx.Timeout(9.0)])
async def test_left_alone_when_nothing_to_shorten(seen, monkeypatch, timeout):
    """没设超时、总超时本来就不比建连上限长、或者已经是分项超时：原样传下去。"""
    monkeypatch.delenv("CC_LARK_API_CONNECT_TIMEOUT", raising=False)
    conf = _conf(timeout)
    await Transport.aexecute(conf, BaseRequest())
    assert seen[0] is conf


def test_bot_client_keeps_a_plain_number_for_the_sync_token_path(monkeypatch):
    monkeypatch.delenv("CC_LARK_API_TIMEOUT", raising=False)
    client = (lark.Client.builder().app_id("x").app_secret("y")
              .timeout(bot_instance._api_timeout()).build())
    assert client._config.timeout == 15.0


async def test_stuck_handshake_gives_up_after_connect_timeout_not_the_full_timeout(monkeypatch):
    """真走一遍 SDK + httpx：对端收下 TCP 连接但握手不回一个字节（线上那种卡法）。"""
    monkeypatch.setenv("CC_LARK_API_CONNECT_TIMEOUT", "0.5")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)  # 只进内核的 accept 队列，没人 accept / 回 ServerHello
    try:
        conf = _conf(8.0)
        conf.domain = f"https://127.0.0.1:{srv.getsockname()[1]}"
        req = BaseRequest()
        req.http_method = HttpMethod.GET
        req.uri = "/open-apis/bot/v3/info"
        t0 = time.monotonic()
        with pytest.raises(httpx.ConnectTimeout):
            await Transport.aexecute(conf, req)
        took = time.monotonic() - t0
        assert 0.4 <= took < 3.0, f"应在建连上限（0.5s）附近放弃，实际 {took:.1f}s"
    finally:
        srv.close()
