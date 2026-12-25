"""Lark 各类错误该不该重试（2026-12-25 审计：两份日志 5 个多月的 [retry] 行逐类对文档核过）。"""

from types import SimpleNamespace as NS

import lark_oapi as lark
import pytest

import feishu_client as fc
from feishu_client import FeishuApiError, FeishuClient

_SINGLE_MSG = "This operation triggers the frequency limit, ext=Update the single messages too frequently"
_SINGLE_CHAT = "This operation triggers the frequency limit, ext=Triggers the single chat limit"


class FakeMessages:
    """假的 client.im.v1.message：replies 是依次返回的 (code, msg)，用完都算成功。"""

    def __init__(self, *replies, items=()):
        self.replies, self.items, self.calls = list(replies), list(items), []

    def __getattr__(self, name):
        if name not in ("apatch", "alist", "aget"):
            raise AttributeError(name)

        async def call(req):
            self.calls.append(name)
            code, msg = self.replies.pop(0) if self.replies else (0, "ok")
            data = NS(items=self.items, has_more=False, page_token="")
            return NS(code=code, msg=msg, data=data, success=lambda: code == 0)

        return call


@pytest.fixture
def sleeps(monkeypatch):
    waited = []

    async def fake_sleep(sec):
        waited.append(sec)

    monkeypatch.setattr(fc.asyncio, "sleep", fake_sleep)
    return waited


def _client(*replies, items=()):
    c = FeishuClient(lark.Client.builder().app_id("x").app_secret("y").build(), app_id="cli_x", app_secret="y")
    api = FakeMessages(*replies, items=items)
    c.client = NS(im=NS(v1=NS(message=api)))
    return c, api


_CARD = {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "x"}]}}


@pytest.mark.parametrize("card", [None, _CARD])
async def test_running_frame_is_tried_once(card, sleeps, capsys):
    c, api = _client((2200, "Internal Error"))
    with pytest.raises(FeishuApiError):
        await c.update_card("om_1", "x", card=card, retry=False)
    assert len(api.calls) == 1 and sleeps == []
    assert "[retry]" not in capsys.readouterr().out, "调用方会记 push 失败，别记两行"


@pytest.mark.parametrize("card", [None, _CARD])
async def test_other_card_updates_still_retry(card, sleeps):
    c, api = _client((2200, "Internal Error"), (230020, _SINGLE_CHAT))
    await c.update_card("om_1", "x", card=card)
    assert len(api.calls) == 3 and sleeps == [0.5, 1.0]


async def test_running_frame_with_a_bad_at_is_fixed_and_resent(sleeps):
    """@ 了无效的 id：改过内容再发，不算重试，运行中的帧也要救（12-22 整张卡定格过）。"""
    bad = "Failed to create card content, ext=ErrCode: 100290; ErrMsg: invalid user resource; ErrorValue: ou_bad; "
    c, api = _client((230099, bad))
    await c.update_card("om_1", "x", card=_CARD, retry=False)
    assert len(api.calls) == 2 and sleeps == []


async def test_message_rate_limit_backs_off_much_longer(sleeps):
    c, api = _client(*[(230020, _SINGLE_MSG)] * 3)
    await c.update_card("om_1", "x")
    assert len(api.calls) == 4 and sleeps == [3.0, 8.0, 20.0]


@pytest.mark.parametrize("code", sorted(fc.PERMANENT_CODES | fc.MESSAGE_GONE_CODES))
async def test_permanent_errors_are_not_retried(code, sleeps):
    c, api = _client((code, "nope"))
    with pytest.raises(FeishuApiError):
        await c.update_card("om_1", "x")
    assert len(api.calls) == 1 and sleeps == []


def test_deleted_message_and_dissolved_chat_count_as_gone():
    assert all(fc.is_message_gone(FeishuApiError("x", code, "")) for code in (230011, 230110, 232009))
    assert not fc.is_message_gone(FeishuApiError("x", 230031, "expired"))


def test_only_the_per_message_limit_is_recognised():
    assert fc.is_message_rate_limited(FeishuApiError("x", 230020, _SINGLE_MSG))
    assert not fc.is_message_rate_limited(FeishuApiError("x", 230020, _SINGLE_CHAT))
    assert not fc.is_message_rate_limited(TimeoutError())


@pytest.mark.parametrize(
    "read",
    [
        lambda c: c.list_thread_messages("omt_1", limit=5),
        lambda c: c.list_chat_messages("oc_1", 0),
        lambda c: c.get_message("om_1"),
    ],
)
async def test_reads_retry_transient_errors_only(read, sleeps):
    msg = NS(message_id="om_1")
    c, api = _client((2200, "Internal Error"), (99991400, "request trigger frequency limit"), items=[msg])
    got = await read(c)
    assert got in ([msg], msg) and len(api.calls) == 3

    c, api = _client((99991672, "Access denied. One of the following scopes is required"))
    with pytest.raises(FeishuApiError, match=r"99991672.*scope"):  # 上层靠这段文字提示补权限
        await read(c)
    assert len(api.calls) == 1
