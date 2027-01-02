"""跨 bot 派活时顶楼 @ 谁：派活的人本人；对不上号就谁都不 @。

2027-01-01：Charlie 让温泉派活给雨薇，话题顶楼每次 @ 的都是 yixin——当时取的是「第一个私聊过
雨薇的人」。open_id 每个应用各一套，要按群成员的名字换成目标 bot 那边的 id。
"""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from relay import spawning, tasks

HERE = {"ou_a_yixin": "Lu Yixin", "ou_a_charlie": "Charlie Gan"}
THERE = {"ou_b_yixin": "Lu Yixin", "ou_b_charlie": "Charlie Gan"}


def _bot(name, primary, members, platform="lark"):
    return NS(
        profile=NS(name=name, runner="claude", dispatch_model="", default_model="", platform=platform),
        store=NS(find_primary_user=lambda: primary),
        feishu=NS(
            send_post_to_chat=AsyncMock(return_value="om_root"),
            reply_post=AsyncMock(return_value="om_brief"),
            get_message_thread_id=AsyncMock(return_value="omt_child"),
            chat_member_names=AsyncMock(return_value=members),
        ),
    )


@pytest.fixture
def world(monkeypatch):
    spawn = AsyncMock(return_value=(True, "done"))
    monkeypatch.setattr(spawning, "handle_spawn", spawn)
    monkeypatch.setattr(tasks, "_DISPATCH_CHILDREN", {})
    monkeypatch.setattr(tasks, "_SAME_PERSON", {})
    return NS(caller=_bot("a", "ou_a_yixin", dict(HERE)), target=_bot("b", "ou_b_yixin", dict(THERE)), spawn=spawn)


async def _dispatch(world, user, target=None):
    result = await tasks.dispatch_task(
        world.caller, user_id=user, group_chat_id="oc_g", title="t", prompt="p", target_bot=target
    )
    assert result["ok"], result
    await asyncio.gather(*tasks._DISPATCH_CHILDREN.get("oc_g", ()))
    poster = target or world.caller
    return poster.feishu.send_post_to_chat.await_args.kwargs["mention_open_id"], world.spawn.await_args.kwargs[
        "user_id"
    ]


@pytest.mark.parametrize("who", ["charlie", "yixin"])
async def test_mentions_whoever_dispatched(world, who):
    assert await _dispatch(world, f"ou_a_{who}", world.target) == (f"ou_b_{who}", f"ou_b_{who}")


async def test_same_bot_needs_no_lookup(world):
    assert await _dispatch(world, "ou_a_charlie") == ("ou_a_charlie", "ou_a_charlie")
    world.caller.feishu.chat_member_names.assert_not_awaited()


@pytest.mark.parametrize(
    ("side", "members"),
    [
        ("caller", {"ou_a_yixin": "Lu Yixin"}),  # 派活的人不在目标群
        ("caller", {**HERE, "ou_a_other": "Charlie Gan"}),  # 重名
        ("target", {**THERE, "ou_b_other": "Charlie Gan"}),
        ("target", {"ou_b_yixin": "Lu Yixin"}),
        ("caller", {"ou_a_charlie": ""}),  # 没有名字
    ],
)
async def test_mentions_nobody_when_unsure(world, side, members):
    getattr(world, side).feishu.chat_member_names.return_value = members
    # 会话仍要有归属人，只是不 @
    assert await _dispatch(world, "ou_a_charlie", world.target) == ("", "ou_b_yixin")
    assert tasks._SAME_PERSON == {}  # 没对上不记，下次再查


async def test_lookup_failure_never_blocks_the_dispatch(world):
    world.target.feishu.chat_member_names.side_effect = RuntimeError("lark down")
    assert await _dispatch(world, "ou_a_charlie", world.target) == ("", "ou_b_yixin")


async def test_looked_up_once_per_person(world):
    for _ in range(3):
        await _dispatch(world, "ou_a_charlie", world.target)
    assert world.target.feishu.chat_member_names.await_count == 1


async def test_telegram_ids_are_shared_between_bots(world):
    target = _bot("tg", "111", {}, platform="telegram")
    assert await _dispatch(world, "222", target) == ("222", "222")


async def test_telegram_id_means_nothing_on_lark(world):
    assert await _dispatch(world, "222", world.target) == ("", "ou_b_yixin")
