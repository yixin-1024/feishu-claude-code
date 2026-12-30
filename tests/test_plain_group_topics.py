"""普通群（不是话题群）里开新话题：定时任务、派活、/fork 都要先让顶楼长出话题。

2026-12-30 09:15：Marketing 群（普通群）里一条一次性定时任务没跑起来。顶楼发出去了，
但普通群的顶楼没有 thread_id，会话被拒；条目在「话题开出来」那一刻已经删掉，调度器又
不看 spawn 的返回值，日志里照样是一行 done。那条任务是 10:00 自动发帖前的核对。

当天在只有 bot 的普通群里实测的 Lark 行为：带 reply_in_thread=true 的回复会让顶楼长出话题，
响应里带 thread_id；之后往顶楼的普通回复都落在话题里。
"""

import asyncio
import inspect
import json
from types import SimpleNamespace as NS
from unittest import mock

import lark_oapi as lark
import pytest

import scheduler
from feishu_client import FeishuClient, ensure_thread
from relay import run_entry, spawning, tasks

# ── FeishuClient.open_thread / ensure_thread ──────────────────


def _ok(data):
    return NS(code=0, msg="ok", success=lambda: True, data=data)


def _client(**message_api) -> FeishuClient:
    c = FeishuClient(lark.Client.builder().app_id("x").app_secret("y").build(), app_id="cli_x", app_secret="y")
    c.client = NS(im=NS(v1=NS(message=NS(**message_api))))
    return c


async def test_open_thread_replies_in_thread_and_remembers_the_root():
    areply = mock.AsyncMock(return_value=_ok(NS(message_id="om_marker", thread_id="omt_new")))
    aget = mock.AsyncMock()
    c = _client(areply=areply, aget=aget)

    assert await c.open_thread("om_top") == "omt_new"

    req = areply.await_args.args[0]
    assert req.message_id == "om_top"
    assert req.request_body.reply_in_thread is True, "普通回复不会让顶楼长出话题"
    assert req.request_body.msg_type == "text" and "话题" in json.loads(req.request_body.content)["text"]
    # 顶楼和那条回复现在都在这个话题里，不用再去查
    assert await c.get_message_thread_id("om_top") == "omt_new"
    assert await c.get_message_thread_id("om_marker") == "omt_new"
    aget.assert_not_awaited()


async def test_open_thread_reports_when_lark_gives_no_thread():
    c = _client(areply=mock.AsyncMock(return_value=_ok(NS(message_id="om_marker", thread_id=None))))
    assert await c.open_thread("om_top") == ""


async def test_ensure_thread_leaves_a_message_that_already_has_one():
    client = NS(get_message_thread_id=mock.AsyncMock(return_value="omt_have"), open_thread=mock.AsyncMock())
    assert await ensure_thread(client, "om_top") == "omt_have"
    client.open_thread.assert_not_awaited()


async def test_ensure_thread_opens_one_under_a_plain_group_root():
    client = NS(
        get_message_thread_id=mock.AsyncMock(return_value=""), open_thread=mock.AsyncMock(return_value="omt_opened")
    )
    assert await ensure_thread(client, "om_top") == "omt_opened"
    client.open_thread.assert_awaited_once_with("om_top")


async def test_ensure_thread_only_looks_when_the_client_cannot_open():
    """Telegram 的 client 没有 open_thread。"""
    assert await ensure_thread(NS(get_message_thread_id=mock.AsyncMock(return_value="")), "om_top") == ""


# ── handle_spawn：定时任务 / 外部触发拿着顶楼的 om_ 进来 ──────


class _Store:
    def __init__(self):
        self.sessions: list[str] = []

    async def new_session(self, _user, chat_id):
        self.sessions.append(chat_id)

    async def get_current(self, _user, _chat_id):
        return NS(runner="claude")


class _PlainGroupFeishu:
    """普通群：顶楼查不到话题，开了才有。"""

    def __init__(self, can_open: bool = True):
        self.can_open = can_open
        self.opened: list[str] = []
        self.texts: list[str] = []

    async def get_message_thread_id(self, _mid):
        return "omt_opened" if self.opened else ""

    async def open_thread(self, mid):
        if not self.can_open:
            return ""
        self.opened.append(mid)
        return "omt_opened"

    async def reply_card(self, *_a, **_k):
        return "om_card"

    async def reply_text(self, _mid, text):
        self.texts.append(text)


@pytest.fixture
def spawn_world(monkeypatch):
    ran: list[str] = []

    async def fake_run(_bot, _user, chat_id, *_a, **_k):
        ran.append(chat_id)
        return "done"

    async def no_wait(_s):
        return None

    monkeypatch.setattr(run_entry, "run_and_display", fake_run)
    monkeypatch.setattr(run_entry, "build_lark_system_prompt", lambda *a, **k: "")
    monkeypatch.setattr(spawning.asyncio, "sleep", no_wait)

    def make(can_open=True):
        lock = asyncio.Lock()
        return NS(
            profile=NS(name="main", runner="claude", default_model="", dispatch_model=""),
            store=_Store(),
            feishu=_PlainGroupFeishu(can_open),
            _ensure_chat_lock=lambda _chat_id: lock,
        )

    return NS(make=make, ran=ran)


async def _spawn(bot):
    return await spawning.handle_spawn(
        bot, user_id="u", chat_id_raw="oc_plain", thread_id="om_top", anchor_message_id="om_top", prompt="核对一下"
    )


async def test_spawn_in_a_plain_group_opens_the_topic_and_runs_in_it(spawn_world):
    bot = spawn_world.make()
    assert await _spawn(bot) == (True, "done")
    assert bot.feishu.opened == ["om_top"]
    assert spawn_world.ran == ["oc_plain:omt_opened"], "会话要挂在新开的话题上，后面有人在话题里 @ 才接得上"
    assert bot.store.sessions == ["oc_plain:omt_opened"]
    assert bot.feishu.texts == []


async def test_spawn_says_so_plainly_when_no_topic_can_be_opened(spawn_world):
    bot = spawn_world.make(can_open=False)
    ok, reason = await _spawn(bot)
    assert ok is False and "thread_id 转换失败" in reason
    assert spawn_world.ran == []
    (text,) = bot.feishu.texts
    assert "没跑起来" in text
    assert "重试" not in text, "一次性任务和派出去的子任务没有下一次，别说会重试"


# ── dispatch_task：派活到普通群 ───────────────────────────────


async def test_dispatch_into_a_plain_group_opens_the_topic_before_the_brief(monkeypatch):
    steps: list[tuple] = []

    async def post(**kwargs):
        steps.append(("顶楼", kwargs))
        return "om_root"

    async def open_thread(mid):
        steps.append(("开话题", mid))
        return "omt_opened"

    async def reply(message_id, **kwargs):
        steps.append(("回帖", message_id))
        return "om_brief"

    async def spawn(_bot, **kwargs):
        steps.append(("子会话", kwargs))
        return True, "done"

    bot = NS(
        profile=NS(name="spx", runner="claude", dispatch_model="", default_model=""),
        store=NS(find_primary_user=lambda: "ou_user"),
        feishu=NS(
            send_post_to_chat=post,
            reply_post=reply,
            get_message_thread_id=mock.AsyncMock(return_value=""),
            open_thread=open_thread,
        ),
    )
    monkeypatch.setattr(spawning, "handle_spawn", spawn)
    monkeypatch.setattr(tasks, "_DISPATCH_CHILDREN", {})

    result = await tasks.dispatch_task(bot, user_id="ou_user", group_chat_id="oc_plain", title="短标题", prompt="干活")
    for _ in range(5):
        await asyncio.sleep(0)

    assert result["ok"] and result["thread_id"] == "omt_opened"
    # 话题先长出来，任务说明才落在话题里（普通群里先回帖的话，那条会留在群主线）
    assert [name for name, _ in steps] == ["顶楼", "开话题", "回帖", "子会话"]
    assert steps[-1][1]["thread_id"] == "omt_opened"


# ── 调度器：会话没起来要认，不能照样打 done ─────────────────


def test_never_started_reasons_are_told_from_runs_that_started():
    never = scheduler._spawn_never_started
    assert never((False, "thread_id 转换失败：mget 返回空 thread_id")) == "thread_id 转换失败：mget 返回空 thread_id"
    assert never((False, "占位卡片发送失败：boom")).startswith("占位卡片")
    assert never((False, "")) == "没有给出原因"
    # 跑起来过的：成功、跑到一半失败 / 被人停了（卡片上已经写明）、老式返回 None
    assert never((True, "done")) == ""
    assert never((False, "agent 运行失败或被停止（详见子话题卡片）")) == ""
    assert never(None) == ""


def test_the_started_marker_matches_what_handle_spawn_returns():
    """两个文件里各写了一遍这几个字，改了一边另一边要跟上。"""
    assert f'(False, "{scheduler._SPAWN_RAN_PREFIX}' in inspect.getsource(spawning)
