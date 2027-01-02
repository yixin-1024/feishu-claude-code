"""一批子任务在父话题里只有一张进度卡：派出去就贴，每完成一个就在原卡上更新。

yixin 2026-12-28：「子任务也改成卡片形式，每完成一个直接更新卡片就行，不要这么发消息了」。
"""

import asyncio
import json
import os
import time
from types import SimpleNamespace as NS

import pytest

from relay import batches, shared, spawning, tasks, wakeups

PARENT, ANCHOR, CHAT = "omt_parent", "om_anchor", "oc_group"


class _Feishu:
    """记下发了哪些消息、每张卡先后写成了什么样。"""

    def __init__(self):
        self.said: list[str] = []
        self.sent: list[tuple[str, str]] = []  # (锚点, 新卡 id)
        self.patches: list[tuple[str, str, str]] = []  # (卡, 标题栏颜色, 标题栏文字)
        self.text = ""  # 最后一次写进卡里的纯文字版
        self.broken: set[str] = set()  # 改不动的卡
        self.slow = 0.0
        self._topics = 0

    async def reply_text(self, _anchor, text):
        self.said.append(text)
        return "om_said"

    async def reply_post(self, *_a, **_kw):
        return "om_brief"

    async def send_post_to_chat(self, **_kw):
        self._topics += 1
        return f"om_child{self._topics}"

    async def get_message_thread_id(self, message_id):
        return message_id.replace("om_", "omt_")

    async def reply_card(self, anchor, content="", loading=True):
        assert content and not loading
        self.sent.append((anchor, f"om_batch{len(self.sent) + 1}"))
        return self.sent[-1][1]

    async def patch_card(self, message_id, card, text):
        await asyncio.sleep(self.slow)
        if message_id in self.broken:
            raise RuntimeError("消息已撤回")
        head = card["header"]
        self.patches.append((message_id, head["template"], head["title"]["content"]))
        self.text = text


@pytest.fixture
def world(monkeypatch):
    bot = NS(
        profile=NS(name="spx", runner="claude", dispatch_model="", default_model=""),
        store=NS(find_primary_user=lambda: "ou_user"),
        feishu=_Feishu(),
    )
    ends: dict[str, asyncio.Future] = {}
    woke: list[dict] = []

    async def spawn(_bot, **kwargs):
        ends[kwargs["prompt"]] = asyncio.get_running_loop().create_future()
        return await ends[kwargs["prompt"]]

    async def wake(_bot, **kwargs):
        woke.append(kwargs)
        return True

    monkeypatch.setattr(spawning, "handle_spawn", spawn)
    monkeypatch.setattr(wakeups, "wake_thread_announced", wake)
    monkeypatch.setattr(shared, "bots", {"spx": bot})
    monkeypatch.setattr(batches, "WAVE_DEBOUNCE_SEC", 0)
    monkeypatch.setattr(batches, "DISPATCH_PARENTS", {})
    monkeypatch.setattr(batches, "_RESTORED_CHILDREN", {})
    monkeypatch.setattr(tasks, "_DISPATCH_CHILDREN", {})
    return NS(bot=bot, feishu=bot.feishu, ends=ends, woke=woke)


async def _settle(until=None):
    for _ in range(10):
        await asyncio.sleep(0)
    await asyncio.sleep(0.02)
    for _ in range(250):  # 机器忙的时候 20 毫秒不够：等到 until() 成立为止，最多 5 秒
        if until is None or until():
            break
        await asyncio.sleep(0.02)


async def _dispatch(world, name, **kwargs):
    kwargs = {"parent_thread": PARENT, "parent_anchor": ANCHOR, **kwargs}
    got = await tasks.dispatch_task(world.bot, user_id="ou_user", group_chat_id=CHAT, title=name, prompt=name, **kwargs)
    assert got["ok"], got
    return got["thread_id"]


async def test_one_card_per_wave_updated_in_place(world):
    feishu = world.feishu
    await _dispatch(world, "查日志")
    await _dispatch(world, "跑压测")
    await _settle()
    assert feishu.sent == [(ANCHOR, "om_batch1")]
    assert feishu.patches[-1] == ("om_batch1", "blue", "⏳ 子任务进行中 · 跑完 0/2")

    # 后派的先完成：卡里的先后不变，没跑完的那行还写着进行中
    world.ends["跑压测"].set_result((True, "**扛住了** 1000 QPS\n细节……"))
    await _settle()
    assert feishu.patches[-1][2] == "⏳ 子任务进行中 · 跑完 1/2"
    assert feishu.text.splitlines()[1:] == ["- ⏳ 查日志：进行中", "- ✅ 跑压测（0s）：扛住了 1000 QPS"]
    assert not world.woke

    world.ends["查日志"].set_result((False, "机器连不上"))
    await _settle()
    assert feishu.patches[-1] == ("om_batch1", "orange", "🔔 子任务全部跑完 · 1/2 完成")
    assert "机器连不上" in feishu.text
    assert len(world.woke) == 1 and "扛住了" in world.woke[0]["prompt"]
    # 从头到尾一张卡，没有一条 🔔 消息
    assert len(feishu.sent) == 1 and feishu.said == []


async def test_next_wave_gets_its_own_card(world):
    for n, name in enumerate(("第一波", "第二波"), 1):
        await _dispatch(world, name)
        await _settle()
        world.ends[name].set_result((True, "好了"))
        await _settle()
        assert world.feishu.patches[-1] == (f"om_batch{n}", "green", "🔔 子任务全部跑完 · 1/1 完成")
    assert len(world.feishu.sent) == 2


async def test_changes_during_a_slow_write_are_merged_into_the_next_one(world):
    names = [f"任务{i}" for i in range(6)]
    for name in names:
        await _dispatch(world, name)
    await _settle()
    before = len(world.feishu.patches)
    world.feishu.slow = 0.03
    for name in names:
        world.ends[name].set_result((True, "好了"))
    for _ in range(100):  # 机器忙的时候 0.2 秒写不完，等到终态为止，最多 5 秒
        await asyncio.sleep(0.05)
        if world.feishu.patches[-1][2].startswith("🔔"):
            break
    await asyncio.sleep(0.1)  # 终态之后不该再有多余的写
    assert len(world.feishu.patches) - before <= 2  # 同一刻完成六个，不会写六次
    assert world.feishu.patches[-1][2] == "🔔 子任务全部跑完 · 6/6 完成"


async def test_a_card_that_cannot_be_updated_is_replaced_at_the_end(world):
    world.feishu.broken = {"om_batch1"}
    await _dispatch(world, "查日志")
    await _settle()
    world.ends["查日志"].set_result((True, "好了"))
    await _settle(lambda: world.woke)  # 唤醒父话题是最后一步
    assert [mid for _, mid in world.feishu.sent] == ["om_batch1", "om_batch2"]
    assert world.feishu.patches == [("om_batch2", "green", "🔔 子任务全部跑完 · 1/1 完成")]
    assert len(world.woke) == 1


async def test_parent_is_woken_even_when_no_card_can_be_sent(world, monkeypatch):
    async def down(*_a, **_kw):
        raise RuntimeError("lark down")

    monkeypatch.setattr(world.feishu, "reply_card", down)
    await _dispatch(world, "查日志")
    await _settle()
    world.ends["查日志"].set_result((True, "好了"))
    await _settle()
    assert len(world.woke) == 1


async def test_after_a_restart_the_same_card_goes_on(world):
    first = await _dispatch(world, "查日志")
    second = await _dispatch(world, "跑压测")
    await _settle()
    saved = json.load(open(os.environ["CC_LARK_DISPATCH_PARENTS"]))
    assert saved[PARENT]["card"] == "om_batch1"

    batches.DISPATCH_PARENTS.clear()  # 新进程：内存是空的，只有落盘的那份
    world.feishu.patches.clear()
    assert batches.restore_dispatch_parents() == 1
    await _settle()
    assert world.feishu.patches == [("om_batch1", "blue", "⏳ 子任务进行中 · 跑完 0/2")]
    for thread in (first, second):
        batches._finish_restored_child(f"{CHAT}:{thread}", "好了")
    await _settle()
    assert world.feishu.patches[-1] == ("om_batch1", "green", "🔔 子任务全部跑完 · 2/2 完成")
    assert len(world.feishu.sent) == 1 and len(world.woke) == 1


async def test_restart_between_the_last_finish_and_the_wake_up_keeps_the_card(world):
    record = {
        "profile": "spx",
        "thread": PARENT,
        "anchor": ANCHOR,
        "chat": CHAT,
        "user": "ou_user",
        "pending": 0,
        "children": {},
        "results": [["查日志", "omt_a", "好了", True]],
        "created_at": time.time(),
        "card": "om_old",
    }
    with open(os.environ["CC_LARK_DISPATCH_PARENTS"], "w") as f:
        json.dump({PARENT: record}, f)
    assert batches.restore_dispatch_parents() == 1
    await _settle()
    assert world.feishu.sent == []
    assert world.feishu.patches == [("om_old", "green", "🔔 子任务全部跑完 · 1/1 完成")]
    assert len(world.woke) == 1


async def test_without_a_parent_topic_it_still_says_so_once(world):
    """派发方不在话题里：没有批次、也没人会被唤醒，只剩一条消息能告诉它。"""
    await _dispatch(world, "查日志", parent_thread="")
    await _settle()
    world.ends["查日志"].set_result((True, "**没问题**\n细节……"))
    await _settle()
    assert world.feishu.sent == [] and world.feishu.said == ["🔔 子任务「查日志」✅ 完成\n没问题"]
