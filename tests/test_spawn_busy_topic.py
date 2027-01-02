"""往一条正在跑任务的话题里 spawn：排队等它跑完，不再当场丢掉。

2026-12-30：套利群的预警核实脚本每来一批预警就调本机 /spawn，在固定的预警话题里开一个新
会话去核实。话题里正好有别的任务在跑（上一批的核实、那条话题自己排的唤醒）时，spawn 当场
拒绝，只在话题里回一句「spawn 已忽略」；而 /spawn 接口在这之前已经回了 ok，脚本以为会话
起来了，那批预警没人核实，它还要干等 15 分钟才发下一批。12-20~12-30 这样丢了 13 批。
"""

import asyncio
from types import SimpleNamespace as NS

import pytest

import scheduler
from relay import run_entry, spawning

CHAT = "oc_alerts:omt_alerts"


class _Store:
    def __init__(self):
        self.sessions: list[str] = []

    async def new_session(self, _user, chat_id):
        self.sessions.append(chat_id)

    async def get_current(self, _user, _chat_id):
        return NS(runner="claude")


class _Feishu:
    def __init__(self):
        self.texts: list[tuple[str, str]] = []

    async def reply_card(self, *_a, **_k):
        return "om_card"

    async def reply_text(self, mid, text):
        self.texts.append((mid, text))


@pytest.fixture
def world(monkeypatch):
    """一个 bot、一条话题的会话锁，和一个记下「谁在跑」的假 runner。"""
    events: list[str] = []
    running = {"n": 0, "max": 0}
    result = {"value": "done"}

    async def fake_run(_bot, _user, chat_id, _is_group, prompt, *_a, **_k):
        running["n"] += 1
        running["max"] = max(running["max"], running["n"])
        events.append(f"start:{prompt}")
        await asyncio.sleep(0.01)
        events.append(f"end:{prompt}")
        running["n"] -= 1
        return result["value"]

    monkeypatch.setattr(run_entry, "run_and_display", fake_run)
    monkeypatch.setattr(run_entry, "build_lark_system_prompt", lambda *a, **k: "")
    monkeypatch.delenv("CC_LARK_SPAWN_BUSY_WAIT_S", raising=False)

    lock = asyncio.Lock()
    bot = NS(
        profile=NS(name="main", runner="claude", default_model="", dispatch_model=""),
        store=_Store(),
        feishu=_Feishu(),
        _ensure_chat_lock=lambda _chat_id: lock,
    )
    return NS(bot=bot, lock=lock, events=events, running=running, result=result)


def _spawn(bot, prompt="核实这批预警", anchor="om_alert"):
    return spawning.handle_spawn(
        bot, user_id="u", chat_id_raw="oc_alerts", thread_id="omt_alerts", anchor_message_id=anchor, prompt=prompt
    )


async def test_idle_topic_starts_at_once_and_says_nothing(world):
    assert await _spawn(world.bot) == (True, "done")
    assert world.bot.feishu.texts == []
    assert world.lock.locked() is False


async def test_busy_topic_waits_for_the_running_task_then_runs(world):
    await world.lock.acquire()  # 话题里有别的任务在跑
    task = asyncio.create_task(_spawn(world.bot))
    await asyncio.sleep(0.05)

    assert world.events == [], "前面那个还没跑完，不能开跑"
    assert world.bot.store.sessions == [], "也不能先把话题的会话换掉"
    assert not task.done(), "以前这里当场返回「被拒」，这批预警就没人管了"
    assert world.bot.feishu.texts == [("om_alert", "⏳ 这条话题里有任务在跑，等它跑完就接着处理这一条。")]

    world.lock.release()
    assert await task == (True, "done")
    assert world.events == ["start:核实这批预警", "end:核实这批预警"]
    assert world.bot.store.sessions == [CHAT]
    assert world.lock.locked() is False


async def test_several_waiting_spawns_run_one_at_a_time_in_arrival_order(world):
    await world.lock.acquire()
    tasks = []
    for name in ("一", "二", "三"):
        tasks.append(asyncio.create_task(_spawn(world.bot, prompt=name, anchor=f"om_{name}")))
        await asyncio.sleep(0.01)
    world.lock.release()

    assert await asyncio.gather(*tasks) == [(True, "done")] * 3
    assert world.events == ["start:一", "end:一", "start:二", "end:二", "start:三", "end:三"]
    assert world.running["max"] == 1, "同一条话题里不能同时跑两个"
    assert world.lock.locked() is False


async def test_a_slow_notice_does_not_let_a_later_spawn_jump_ahead(world):
    """「⏳ 等它跑完」那句回复要等网络。先排队再说话，否则回复慢的那个会被后来的插队。"""
    slow = {"om_一": 0.05, "om_二": 0}

    async def reply_text(mid, text):
        await asyncio.sleep(slow.get(mid, 0))
        world.bot.feishu.texts.append((mid, text))

    world.bot.feishu.reply_text = reply_text
    await world.lock.acquire()
    first = asyncio.create_task(_spawn(world.bot, prompt="一", anchor="om_一"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(_spawn(world.bot, prompt="二", anchor="om_二"))
    await asyncio.sleep(0.01)
    world.lock.release()

    assert await asyncio.gather(first, second) == [(True, "done")] * 2
    assert world.events == ["start:一", "end:一", "start:二", "end:二"]
    await asyncio.sleep(0.06)
    assert sorted(mid for mid, _text in world.bot.feishu.texts) == ["om_一", "om_二"], "两句都要发出去"


async def test_the_wait_is_bounded_even_when_the_lock_was_free_for_an_instant(world, monkeypatch):
    """锁刚放开、排在前面的还没接手的那一瞬间进来：看着没人在跑，其实要排在它后面。"""
    monkeypatch.setattr(spawning, "_busy_wait_s", lambda: 0.05)
    await world.lock.acquire()
    ahead = asyncio.create_task(world.lock.acquire())  # 排在前面的，拿到以后一直不放
    await asyncio.sleep(0)
    world.lock.release()
    assert world.lock.locked() is False

    ok, _reason = await asyncio.wait_for(_spawn(world.bot), 1)

    assert ok is False and world.events == []
    assert await ahead is True and world.lock.locked() is True


async def test_gives_up_and_says_so_when_the_topic_stays_busy(world, monkeypatch):
    monkeypatch.setattr(spawning, "_busy_wait_s", lambda: 0.05)
    await world.lock.acquire()

    ok, reason = await _spawn(world.bot)

    assert ok is False and "忙" in reason
    assert scheduler._spawn_never_started((ok, reason)), "调度器要认得出这是「根本没起来」"
    assert world.events == [] and world.bot.store.sessions == []
    said = [text for _mid, text in world.bot.feishu.texts]
    assert said[0].startswith("⏳") and "没有处理" in said[-1], "没处理就要说没处理，不能悄悄没了"
    # 放弃排队的那个不能把锁带走：前面的任务跑完后，话题照常能用
    assert world.lock.locked() is True
    world.lock.release()
    assert world.lock.locked() is False
    assert await _spawn(world.bot, prompt="下一批") == (True, "done")


async def test_giving_up_hands_the_turn_to_whoever_is_waiting_behind(world, monkeypatch):
    """前面那个等到超时走了，排在它后面的不能跟着卡死。"""
    waits = iter([0.05, 5])
    monkeypatch.setattr(spawning, "_busy_wait_s", lambda: next(waits))
    await world.lock.acquire()
    first = asyncio.create_task(_spawn(world.bot, prompt="等不及的"))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(_spawn(world.bot, prompt="等得起的"))

    assert (await first)[0] is False
    world.lock.release()
    assert await asyncio.wait_for(second, 2) == (True, "done")
    assert world.events == ["start:等得起的", "end:等得起的"]


def _task_ahead(world, monkeypatch, *, queued: bool):
    """话题里拿着锁的那个任务：queued=True 表示它还在全机并发闸门前排队，一行都没跑。"""
    ahead = NS(gate_waiting=queued)
    world.bot.active_runs = NS(get_run=lambda _user, chat_id: ahead if chat_id == CHAT else None)
    monkeypatch.setattr(spawning, "_TURN_POLL_S", 0.01)
    return ahead


async def test_time_the_task_ahead_spends_queued_at_the_gate_does_not_count(world, monkeypatch):
    """2027-01-02：机器起的 12 路全满，预警话题里排在前面的唤醒拿着话题锁在闸门前排了 580 秒，
    后面那批预警的 600 秒上限就这样耗光被丢了。话题里其实一行都没在跑，这段不该算。"""
    monkeypatch.setattr(spawning, "_busy_wait_s", lambda: 0.1)
    ahead = _task_ahead(world, monkeypatch, queued=True)
    await world.lock.acquire()
    task = asyncio.create_task(_spawn(world.bot))

    await asyncio.sleep(0.3)  # 前面那个排并发排了上限的三倍
    assert not task.done(), "前面的任务还在排并发，不能算它「跑了太久」"

    ahead.gate_waiting = False  # 排到了，开跑
    await asyncio.sleep(0.03)
    world.lock.release()  # 很快跑完

    assert await asyncio.wait_for(task, 1) == (True, "done")
    assert world.events == ["start:核实这批预警", "end:核实这批预警"]
    assert not any("没有处理" in text for _mid, text in world.bot.feishu.texts)


async def test_the_limit_still_applies_once_the_task_ahead_is_really_running(world, monkeypatch):
    monkeypatch.setattr(spawning, "_busy_wait_s", lambda: 0.1)
    ahead = _task_ahead(world, monkeypatch, queued=True)
    await world.lock.acquire()
    task = asyncio.create_task(_spawn(world.bot))
    await asyncio.sleep(0.2)
    ahead.gate_waiting = False  # 开跑以后一直不完

    ok, reason = await asyncio.wait_for(task, 1)

    assert ok is False and "忙" in reason
    assert world.events == []
    assert world.lock.locked() is True, "锁还在前面那个任务手里"
    world.lock.release()
    assert await _spawn(world.bot, prompt="下一批") == (True, "done"), "放弃排队的那个没有把位置占着"


async def test_a_spawn_cancelled_while_waiting_does_not_walk_off_with_the_topic(world, monkeypatch):
    """等锁的那个 spawn 自己被取消（服务退出这类）：不能留一个还在排队的，之后拿了锁不还。"""
    _task_ahead(world, monkeypatch, queued=True)
    await world.lock.acquire()
    task = asyncio.create_task(_spawn(world.bot))
    await asyncio.sleep(0.03)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    world.lock.release()
    await asyncio.sleep(0.03)

    assert world.lock.locked() is False
    assert world.events == []


async def test_wait_of_zero_refuses_on_the_spot(world, monkeypatch):
    """CC_LARK_SPAWN_BUSY_WAIT_S=0：退回以前的做法，忙就不跑。"""
    monkeypatch.setenv("CC_LARK_SPAWN_BUSY_WAIT_S", "0")
    await world.lock.acquire()

    ok, reason = await asyncio.wait_for(_spawn(world.bot), 1)

    assert ok is False and "忙" in reason
    assert world.events == []
    assert [text for _mid, text in world.bot.feishu.texts] == ["⚠️ 这条话题里已有任务在跑，这一条没有处理。"]
    assert world.lock.locked() is True, "锁还在前面那个任务手里"


def test_default_wait_is_ten_minutes_and_bad_values_fall_back(monkeypatch):
    monkeypatch.delenv("CC_LARK_SPAWN_BUSY_WAIT_S", raising=False)
    assert spawning._busy_wait_s() == 600
    monkeypatch.setenv("CC_LARK_SPAWN_BUSY_WAIT_S", "半小时")
    assert spawning._busy_wait_s() == 600
    monkeypatch.setenv("CC_LARK_SPAWN_BUSY_WAIT_S", "90")
    assert spawning._busy_wait_s() == 90


@pytest.mark.parametrize("outcome", ["failed", "raised"])
async def test_the_topic_is_free_again_after_a_run_that_went_wrong(world, monkeypatch, outcome):
    if outcome == "failed":
        world.result["value"] = None  # run_and_display：出错 / 被停返回 None
    else:

        async def boom(*_a, **_k):
            raise RuntimeError("卡片炸了")

        monkeypatch.setattr(run_entry, "run_and_display", boom)

    ok, _reason = await _spawn(world.bot)

    assert ok is False
    assert world.lock.locked() is False, "锁没还回去的话，这条话题以后谁也进不来"
