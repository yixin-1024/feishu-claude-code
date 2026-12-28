"""派活话题长什么样：顶楼只有标题 + @，任务说明是话题里的第一条回帖。

yixin 2026-12-28 照查理那边的样子要的（Charlie 12-21：「开新话题预览内容长的要死人」）：
完整提示词贴在顶楼时，群列表里每个子任务都占一大屏。
"""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import lark_oapi as lark
import pytest

from feishu_client import FeishuClient
from relay import spawning, tasks

PROMPT = "第一行任务\n第二行要求：别碰 prod"


@pytest.fixture
def world(monkeypatch):
    """假 bot + 假子会话；steps 按发生的先后记下来。"""
    steps: list[tuple] = []

    async def post(**kwargs):
        steps.append(("顶楼", kwargs))
        return "om_root"

    async def reply(message_id, **kwargs):
        steps.append(("回帖", {"to": message_id, **kwargs}))
        return "om_brief"

    async def spawn(_bot, **kwargs):
        steps.append(("子会话", kwargs))
        return True, "done"

    bot = NS(
        profile=NS(name="spx", runner="claude", dispatch_model="", default_model=""),
        store=NS(find_primary_user=lambda: "ou_user"),
        feishu=NS(
            send_post_to_chat=post,
            reply_post=AsyncMock(side_effect=reply),
            get_message_thread_id=AsyncMock(return_value="omt_child"),
        ),
    )
    monkeypatch.setattr(spawning, "handle_spawn", spawn)
    monkeypatch.setattr(tasks, "_DISPATCH_CHILDREN", {})
    return NS(bot=bot, steps=steps)


async def _dispatch(world, **kwargs):
    result = await tasks.dispatch_task(
        world.bot, user_id="ou_user", group_chat_id="oc_group", title="短标题", prompt=PROMPT, **kwargs
    )
    for _ in range(5):
        await asyncio.sleep(0)
    return result


async def test_root_is_title_only_and_the_prompt_goes_inside(world):
    assert (await _dispatch(world))["ok"]
    assert [name for name, _ in world.steps] == ["顶楼", "回帖", "子会话"]
    root, brief, child = (kwargs for _, kwargs in world.steps)
    assert root["title"] == "🤖 短标题" and root["body_text"] == "" and root["mention_open_id"] == "ou_user"
    assert brief["to"] == "om_root" and brief["title"] == "📋 任务说明"
    assert "【完整任务提示词】" in brief["body_text"] and PROMPT in brief["body_text"]
    # 子会话照旧挂在顶楼那条消息上，拿到的提示词一字不少
    assert child["anchor_message_id"] == "om_root" and child["prompt"] == PROMPT


async def test_child_still_runs_when_the_brief_cannot_be_posted(world):
    world.bot.feishu.reply_post.side_effect = RuntimeError("lark down")
    assert (await _dispatch(world))["ok"]
    assert [name for name, _ in world.steps] == ["顶楼", "子会话"]


async def test_external_trigger_keeps_its_one_line_on_the_root(world):
    assert (await _dispatch(world, body_header="客户 A 补件复审", show_prompt=False))["ok"]
    assert [name for name, _ in world.steps] == ["顶楼", "子会话"]
    assert world.steps[0][1]["body_text"] == "客户 A 补件复审"


@pytest.mark.parametrize(
    ("mention", "line"),
    [
        ("ou_owner", [{"tag": "at", "user_id": "ou_owner"}, {"tag": "text", "text": " "}]),
        ("", [{"tag": "text", "text": " "}]),  # Lark 不收一段内容都没有的 post
    ],
)
async def test_post_with_an_empty_body(mention, line):
    client = FeishuClient(
        lark.Client.builder().app_id("x").app_secret("y").build(), app_id="cli_x", app_secret="y", label="spx"
    )
    create = AsyncMock(return_value=NS(success=lambda: True, data=NS(message_id="om_new"), code=0, msg=""))
    client.client = NS(im=NS(v1=NS(message=NS(acreate=create))))
    await client.send_post_to_chat("oc_g", title="🤖 短标题", body_text="", mention_open_id=mention)
    post = json.loads(create.await_args.args[0].request_body.content)["zh_cn"]
    assert post == {"title": "🤖 短标题", "content": [line]}
