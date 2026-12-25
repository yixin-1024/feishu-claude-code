"""占位卡发出去之后、任务开跑之前（在拉话题历史、下附件、等重启闸门）发 /stop，也要停得住。

以前这几秒里 /stop 只会回「当前没有正在运行的任务」，然后任务照跑。测试台见 run_rig.py。
"""

import asyncio

import pytest

import pending_start
import resume_store
import run_control
from relay import restarting, shared, spawning, wakeups
from tests.run_rig import CHAT, GROUP, TOPIC, USER, Rig, until


@pytest.fixture
async def rig(monkeypatch, tmp_path):
    return Rig(monkeypatch, tmp_path)


def _block(rig, method):
    """让某个 Lark 接口卡住；返回 (已经卡在里面了, 放行)。"""
    inside, release = asyncio.Event(), asyncio.Event()

    async def hook():
        inside.set()
        await release.wait()

    rig.lark.hook[method] = hook
    return inside, release


def _said(rig, text):
    return any(text in str(x) for x in rig.trace)


def _assert_nothing_ran(rig, card="om_card1"):
    assert not _said(rig, "起 claude"), "agent 不该起来"
    assert "停止" in rig.lark.cards[card] and "⏹" in rig.lark.cards[card]
    assert rig.run_of() is None and not pending_start._ENTRIES and resume_store.load_all() == []
    assert (rig.gate.running, rig.gate.waiting) == (0, 0)


async def _answer(run):
    await run.text("好了。")
    return "好了。"


async def test_stop_while_the_history_is_loading(rig):
    inside, release = _block(rig, "list_thread_messages")
    rig.send("跑个任务")
    await until(inside.is_set, "卡在接口里")
    await until(lambda: _said(rig, "占位卡"))
    await rig.send("/stop")
    assert _said(rig, "已发送停止请求") and not _said(rig, "没有正在运行")
    await rig.settle()  # 没放行过：准备工作是被取消掉的，不是等它做完
    assert not release.is_set()
    _assert_nothing_ran(rig)

    # 之后照常能用，会话锁也放开了
    del rig.lark.hook["list_thread_messages"]
    rig.trace.clear()
    await rig.play(_answer, text="再来")
    assert _said(rig, "✅")


async def test_stop_while_the_placeholder_is_being_sent(rig):
    """卡片还在路上：等它到了，在上面写「已被停止」，不能留一张一直转的。"""
    inside, release = _block(rig, "reply_card")
    rig.send("跑个任务")
    await until(inside.is_set, "卡在接口里")
    del rig.lark.hook["reply_card"]
    await rig.send("/stop")
    release.set()
    await rig.settle()
    # /stop 的回执先发出去，拿走了第一个卡片 id
    _assert_nothing_ran(rig, card="om_card2")


async def test_second_stop_says_it_is_already_stopping(rig):
    inside, _ = _block(rig, "list_thread_messages")
    _, card_release = _block(rig, "update_card_final")
    rig.send("跑个任务")
    await until(inside.is_set, "卡在接口里")
    await until(lambda: _said(rig, "占位卡"))
    await rig.send("/stop")
    await rig.send("/stop")
    assert _said(rig, "正在停止当前任务")
    card_release.set()
    await rig.settle()
    _assert_nothing_ran(rig)


async def test_stop_button_works_before_the_run_starts(rig):
    """重启后接着用的那张卡上还留着停止按钮。"""
    inside, _ = _block(rig, "list_thread_messages")
    rig.send("跑个任务")
    await until(inside.is_set, "卡在接口里")
    await until(lambda: any(r.get("card_msg_id") for r in pending_start._ENTRIES.values()), "占位卡登记")
    rig.click({"action": "stop_run", "cid": CHAT}, "om_other")
    assert rig.trace[-1] == ["toast", ["info", "这个任务已经结束了"]], "别的卡上的按钮不能停它"
    rig.click({"action": "stop_run", "cid": CHAT}, "om_card1")
    assert rig.trace[-1] == ["toast", ["info", "正在停止…"]]
    await rig.settle()
    _assert_nothing_ran(rig)


async def test_stopped_task_does_not_come_back_after_a_restart(rig):
    """停了、停止卡还没写完时赶上重启：不能再落盘，起来后不能又跑。"""
    inside, _ = _block(rig, "list_thread_messages")
    writing, release = _block(rig, "update_card_final")
    rig.send("跑个任务")
    await until(inside.is_set, "卡在接口里")
    await until(lambda: _said(rig, "占位卡"))
    await rig.send("/stop")
    await until(writing.is_set, "卡在接口里")
    assert restarting._save_pending_starts() == []
    release.set()
    await rig.settle()
    _assert_nothing_ran(rig)


async def test_stopping_a_resumed_task_drops_its_record(rig):
    """重启后自动续跑的任务，在开跑前被停：磁盘上那条续跑记录也要删，不然下次重启又投一次。"""
    resume_store.record(
        profile="main",
        user_id=USER,
        chat_id=CHAT,
        is_group=True,
        thread_id=TOPIC,
        anchor="om_a",
        card_msg_id="om_old",
        prompt="跑个任务",
    )
    inside, _ = _block(rig, "list_thread_messages")
    task = asyncio.ensure_future(
        wakeups.resume_run_internal(
            rig.bot, user_id=USER, chat_id=CHAT, is_group=True, thread_id=TOPIC, anchor_msg_id="om_a", prompt="接着跑"
        )
    )
    rig.tasks.append(task)
    await until(inside.is_set, "卡在接口里")
    await until(lambda: _said(rig, "占位卡"))
    await rig.send("/stop")
    await rig.settle()
    _assert_nothing_ran(rig)


async def test_stop_at_the_restart_gate(rig):
    rig.mp.setattr(shared, "restart_in_progress", True)
    rig.send("赶上重启的消息")
    await until(lambda: _said(rig, "几秒后自动开始"))
    await rig.send("/stop")
    await rig.settle()  # 闸门还关着
    _assert_nothing_ran(rig)


async def test_stop_a_dispatched_task_before_it_starts(rig):
    inside, release = _block(rig, "reply_card")
    task = asyncio.ensure_future(
        spawning.handle_spawn(
            rig.bot, USER, chat_id_raw=GROUP, thread_id=TOPIC, anchor_message_id="om_post", prompt="干活"
        )
    )
    await until(inside.is_set, "卡在接口里")
    del rig.lark.hook["reply_card"]
    await rig.send("/stop")
    release.set()
    ok, why = await task
    assert not ok and "停止" in why
    _assert_nothing_ran(rig, card="om_card2")


async def test_stop_leaves_other_topics_and_queued_messages_alone(rig):
    """只停这个话题里正在准备的那条。"""
    inside, release = _block(rig, "list_thread_messages")
    rig.scripts += [_answer]
    rig.send("别的话题的任务", topic="omt_other")
    await until(inside.is_set, "卡在接口里")
    await rig.send("/stop")
    assert _said(rig, "没有正在运行的任务")
    release.set()
    await rig.settle()
    assert _said(rig, "✅")

    async def long(run):
        run.start()
        rig.ready = True
        await run.stopped()
        raise RuntimeError("exit -15")

    rig.trace.clear()
    rig.ready = False
    rig.scripts += [long, _answer]
    rig.send("第一条")
    await until(lambda: rig.ready)
    rig.send("排在后面的")
    await until(lambda: _said(rig, "排队中"))
    await rig.send("/stop")
    await rig.settle()
    assert _said(rig, "✅"), "/stop 停的是在跑的那条，排在后面的照常跑"


# ── 排队时被停，名额刚好在这时让出来 ─────────────────────────────────────


async def _queued(rig):
    """一条排在并发闸门前的任务。停止请求每隔一会儿才查一次，这里调慢，让名额先到。"""
    rig.mp.setattr(run_control, "_ABORT_POLL_INTERVAL_SECONDS", 2.9)
    rig.gate.limit = 1
    await rig.gate.acquire()
    rig.send("排个队")
    await until(lambda: rig.gate.waiting, "排队")


async def test_stopped_queued_task_does_not_take_the_freed_slot(rig):
    await _queued(rig)
    await rig.send("/stop")
    rig.gate.release()
    await rig.settle()
    _assert_nothing_ran(rig, card="om_card1")


async def test_queued_task_cut_by_a_restart_is_recorded_as_not_started(rig):
    """记录要写明「一行都没跑过」：起来后从头执行，而不是接着做。"""
    await _queued(rig)
    rig.mp.setattr(shared, "restart_committed", True)
    rig.gate.release()
    await rig.settle()
    assert not _said(rig, "起 claude")
    assert [r["reason"] for r in resume_store.load_all()] == ["queued"]
