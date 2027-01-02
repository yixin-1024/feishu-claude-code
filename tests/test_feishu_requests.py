"""这些请求以前各自用 urllib 现取一次 token、新开两条连接；现在都走 SDK（token 缓存、连接复用）。"""

import json
import os
import tempfile
from types import SimpleNamespace as NS
from unittest import mock

import lark_oapi as lark
import pytest

import feishu_client as fc
from feishu_client import FeishuApiError, FeishuClient
from relay import wakeups


@pytest.fixture(autouse=True)
def _no_private_connections(monkeypatch, tmp_path):
    monkeypatch.setattr("urllib.request.urlopen", mock.Mock(side_effect=AssertionError("又绕开 SDK 自己连了")))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    async def no_wait(_s):
        return None

    monkeypatch.setattr(fc.asyncio, "sleep", no_wait)


def _ok(data=None, **kw):
    return NS(code=0, msg="ok", success=lambda: True, data=data, **kw)


def _client(**api) -> FeishuClient:
    """api：im.v1 下的资源名 → 假对象；client_xxx 直接挂在 lark client 上。"""
    c = FeishuClient(lark.Client.builder().app_id("x").app_secret("y").build(), app_id="cli_x", app_secret="y")
    top = {k.removeprefix("client_"): v for k, v in api.items() if k.startswith("client_")}
    c.client = NS(im=NS(v1=NS(**{k: v for k, v in api.items() if not k.startswith("client_")})), **top)
    return c


# ── 发出去的消息在哪个话题 ─────────────────────────────────────


@pytest.mark.parametrize(
    "send",
    [
        lambda c: c.send_post_to_chat("oc_1", "标题", "正文"),
        lambda c: c.reply_post("om_0", "标题", "正文"),
        lambda c: c.reply_text("om_0", "x"),
        lambda c: c.reply_card("om_0", "x", loading=False),
    ],
)
async def test_thread_id_comes_from_the_send_response(send):
    sent = _ok(NS(message_id="om_new", thread_id="omt_new"))
    api = NS(acreate=mock.AsyncMock(return_value=sent), areply=mock.AsyncMock(return_value=sent), aget=mock.AsyncMock())
    c = _client(message=api)
    mid = await send(c)
    assert (mid, await c.get_message_thread_id(mid)) == ("om_new", "omt_new")
    api.aget.assert_not_awaited()


@pytest.mark.parametrize("sent_by_us", [True, False])
async def test_thread_id_is_looked_up_when_not_known(sent_by_us, capsys):
    api = NS(
        acreate=mock.AsyncMock(return_value=_ok(NS(message_id="om_new", thread_id=None))),
        aget=mock.AsyncMock(return_value=_ok(NS(items=[NS(thread_id="omt_found")]))),
    )
    c = _client(message=api)
    if sent_by_us:
        await c.send_post_to_chat("oc_1", "标题", "正文")
    assert await c.get_message_thread_id("om_new") == "omt_found"
    assert ("没带 thread_id" in capsys.readouterr().out) is sent_by_us


async def test_message_outside_a_thread_has_no_thread_id():
    c = _client(message=NS(aget=mock.AsyncMock(return_value=_ok(NS(items=[NS(thread_id=None)])))))
    assert await c.get_message_thread_id("om_plain") == ""


# ── 下附件 ────────────────────────────────────────────────────


def _resource(content=b"data", ctype="image/png", status=200):
    raw = NS(headers={"content-type": ctype}, content=content, status_code=status)  # httpx 给的是小写键
    ok = status == 200
    return NS(code=0 if ok else None, msg=None, success=lambda: ok, raw=raw)


@pytest.mark.parametrize(
    ("kind", "name", "ctype", "asked", "prefix", "suffix"),
    [
        ("image", "", "image/png", "image", "feishu-image-", ".png"),
        ("image", "", "image/jpeg", "image", "feishu-image-", ".jpg"),
        ("sticker", "", "image/webp", "image", "feishu-sticker-", ".webp"),
        ("audio", "", "audio/ogg", "file", "feishu-audio-", ".bin"),
        ("file", "合同 v2.pdf", "application/pdf", "file", "feishu-", "-合同 v2.pdf"),
    ],
)
async def test_download_saves_the_attachment(kind, name, ctype, asked, prefix, suffix, tmp_path):
    aget = mock.AsyncMock(return_value=_resource(b"bytes", ctype))
    path = await _client(message_resource=NS(aget=aget)).download_file("om_1", "key_1", kind, name)
    req = aget.await_args.args[0]
    assert (req.message_id, req.file_key, req.type) == ("om_1", "key_1", asked)
    base = os.path.basename(path)
    assert os.path.dirname(path) == str(tmp_path / "attachments")  # conftest 里指定的附件目录
    assert base.startswith(prefix) and base.endswith(suffix)
    assert open(path, "rb").read() == b"bytes"
    from runtime import _ATTACHMENT_NAME_RE

    assert _ATTACHMENT_NAME_RE.match(base), "名字对不上清理规则，附件就永远没人清了"


async def test_download_error_keeps_the_lark_code_and_blips_are_retried():
    """SDK 的二进制接口出错时 code 是 None，错误码在响应体里。"""
    denied = _resource(json.dumps({"code": 99991672, "msg": "scope"}).encode(), "application/json", 400)
    aget = mock.AsyncMock(return_value=denied)
    with pytest.raises(FeishuApiError, match="99991672 scope"):
        await _client(message_resource=NS(aget=aget)).download_image("om_1", "k")
    assert aget.await_count == 1

    aget = mock.AsyncMock(side_effect=[_resource(b"<html>", "text/html", 502), _resource()])
    assert await _client(message_resource=NS(aget=aget)).download_image("om_1", "k")
    assert aget.await_count == 2


# ── 其他 ─────────────────────────────────────────────────────


async def test_bot_open_id_is_asked_once_and_shared_with_the_dispatcher():
    raw = NS(content=json.dumps({"code": 0, "bot": {"open_id": "ou_bot"}}).encode())
    arequest = mock.AsyncMock(return_value=NS(raw=raw))
    c = _client(client_arequest=arequest)
    bot = NS(profile=NS(bot_open_id=""), feishu=c)
    assert await c.get_bot_open_id() == "ou_bot"
    assert await wakeups._resolve_bot_open_id(bot) == "ou_bot"
    assert arequest.await_count == 1
    assert arequest.await_args.args[0].uri == "/open-apis/bot/v3/info"
    bot.profile.bot_open_id = "ou_env"
    assert await wakeups._resolve_bot_open_id(bot) == "ou_env"


async def test_bot_open_id_failure_is_not_cached():
    bad = NS(raw=NS(content=b'{"code": 99991672, "msg": "scope"}'))
    good = NS(raw=NS(content=b'{"code": 0, "bot": {"open_id": "ou_bot"}}'))
    c = _client(client_arequest=mock.AsyncMock(side_effect=[bad, good]))
    assert await c.get_bot_open_id() is None
    assert await c.get_bot_open_id() == "ou_bot"


async def test_membership_check_fails_closed():
    def client(resp):
        return _client(chat_members=NS(ais_in_chat=mock.AsyncMock(return_value=resp)))

    assert await client(_ok(NS(is_in_chat=True))).is_bot_in_chat("oc_1") == (True, "")
    assert (await client(_ok(NS(is_in_chat=False))).is_bot_in_chat("oc_1"))[0] is False
    denied = NS(code=232011, msg="not in chat", success=lambda: False, data=None)
    assert await client(denied).is_bot_in_chat("oc_1") == (False, "lark code=232011 msg=not in chat")
    boom = _client(chat_members=NS(ais_in_chat=mock.AsyncMock(side_effect=ConnectionError("x"))))
    with pytest.raises(ConnectionError):
        await boom.is_bot_in_chat("oc_1")


async def test_chat_member_names_reads_every_page():
    pages = [
        _ok(NS(items=[NS(member_id="ou_1", name=" Ann ")], has_more=True, page_token="p2")),
        _ok(NS(items=[NS(member_id="ou_2", name=None)], has_more=False, page_token="")),
    ]
    aget = mock.AsyncMock(side_effect=pages)
    assert await _client(chat_members=NS(aget=aget)).chat_member_names("oc_1") == {"ou_1": "Ann", "ou_2": ""}
    assert [c.args[0].page_token for c in aget.await_args_list] == [None, "p2"]


async def test_speech_to_text_request(monkeypatch):
    call = mock.AsyncMock(return_value=_ok(NS(recognition_text=" 你好 ")))
    c = _client(client_speech_to_text=NS(v1=NS(speech=NS(afile_recognize=call))))
    monkeypatch.setattr(c, "_decode_pcm", lambda path: b"pcm")
    assert await c.speech_to_text("/tmp/a.opus", file_id="om_x100b7dd1ef43f8a4fe") == "你好"
    body = call.await_args.args[0].request_body
    assert body.speech.speech == "cGNt" and body.config.format == "pcm"
    assert body.config.file_id == "om_x100b7dd1ef43"  # 必须正好 16 位
    await c.speech_to_text("/tmp/a.opus")
    assert len(call.await_args.args[0].request_body.config.file_id) == 16
