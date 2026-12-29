"""收到了但还没开跑的任务，赶上重启不能丢（pending_start.py）。

线上 2026-12-23 23:22 热重启，两条自动唤醒没了：
- 23:22:11 那条撞上重启闸门：「服务正在重启，本条任务未执行；服务恢复后请重新发送。」
- 23:22:15 那条卡片刚建好、正在拉话题历史，1 秒后进程换掉，卡片永远停在「⏳ 思考中...」。
"""

import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import thread_delivery

import commands
import dispatcher
import hot_restart
import pending_start
import resume_store
import scheduler
from relay import messages, restarting, resume_records, run_core, run_entry, shared, spawning, takeover, wakeups
from tests.test_hot_restart import _bot_ns, _Execd, _hosted

CHAT = "oc_1:omt_1"
WAKE = dict(
    user_id="ou_a",
    chat_id_raw="oc_1",
    thread_id="omt_1",
    anchor_msg_id="om_a",
    prompt="[⏰ 自动唤醒] 看看构建好了没",
    announce="⏰ 我接着干",
)


@pytest.fixture
def env(monkeypatch):
    """真的 dispatcher 入口，只把「真正起进程」和拼系统提示换掉。"""
    monkeypatch.setattr(shared, "restart_in_progress", False)
    monkeypatch.setattr(shared, "restart_committed", False)
    monkeypatch.setattr(run_entry, "build_lark_system_prompt", lambda *a, **k: "")
    pending_start._ENTRIES.clear()
    runs = []

    async def fake_execute(bot, user_id, chat_id, is_group, text, card, session, notify, **kw):
        runs.append(SimpleNamespace(bot=bot, chat=chat_id, text=text, card=card, anchor=notify))
        bot.active_runs.clear_run(user_id, chat_id, kw["active_run"])
        return "好了"

    async def fake_ctx(bot, user_id, chat_id, thread_id, msg, text, card=None, said=None):
        gate = getattr(bot, "ctx_gate", None)
        if gate is not None:
            await gate.wait()
        return text

    monkeypatch.setattr(run_core, "execute_run", fake_execute)
    monkeypatch.setattr(messages, "attach_thread_context", fake_ctx)
    yield SimpleNamespace(runs=runs, mp=monkeypatch)
    pending_start._ENTRIES.clear()


def _bot(card="om_card"):
    bot = _bot_ns()
    bot.profile.runner = "claude"
    bot.profile.lark_cli_profile = "main"
    bot.store.get_current.return_value = SimpleNamespace(
        runner="claude", session_id="sid", model="opus[1m]", effort=None
    )
    bot.feishu.reply_card.return_value = card
    bot.feishu.reply_text.return_value = "om_announce"
    return bot


async def _spin(n=8):
    for _ in range(n):
        await asyncio.sleep(0.01)


async def _die(*tasks):
    """进程没了：在途的协程到此为止。"""
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_wake_at_the_restart_gate_runs_after_restart_on_the_same_card(env):
    old = _bot()
    env.mp.setattr(shared, "restart_in_progress", True)
    task = asyncio.create_task(wakeups.wake_thread_announced(old, **WAKE))
    await _spin()
    assert env.runs == [] and not task.done()
    shown = old.feishu.update_card.await_args.args
    assert shown[0] == "om_card" and "自动开始" in shown[1] and "重新发送" not in shown[1]

    restarting._save_pending_starts()
    await _die(task)
    recs = resume_store.load_all()
    assert [(r["reason"], r["card_msg_id"], r["anchor"]) for r in recs] == [("pending", "om_card", "om_announce")]

    env.mp.setattr(shared, "restart_in_progress", False)
    new = _bot(card="om_should_not_be_used")
    await takeover.replay_pending_start(new, recs[0])
    assert len(env.runs) == 1
    run = env.runs[0]
    assert (run.chat, run.card, run.anchor) == (CHAT, "om_card", "om_announce")
    assert "看看构建好了没" in run.text and "从头执行" in run.text
    new.feishu.reply_card.assert_not_awaited()
    assert resume_store.load_all() == []


async def test_wake_still_reading_history_is_not_lost(env):
    old = _bot()
    old.ctx_gate = asyncio.Event()
    task = asyncio.create_task(wakeups.wake_thread_announced(old, **WAKE))
    await _spin()
    old.feishu.reply_card.assert_awaited_once()  # 占位卡和拉历史同时进行，这时已经发出去了

    restarting._save_pending_starts()
    await _die(task)
    (rec,) = resume_store.load_all()
    assert rec["card_msg_id"] == "om_card"
    new = _bot(card="om_should_not_be_used")
    await takeover.replay_pending_start(new, rec)
    assert [r.card for r in env.runs] == ["om_card"]
    new.feishu.reply_card.assert_not_awaited()


async def test_cancelled_restart_lets_the_waiting_task_run_once(env):
    bot = _bot()
    env.mp.setattr(shared, "restart_in_progress", True)
    task = asyncio.create_task(wakeups.wake_thread_announced(bot, **WAKE))
    await _spin()
    keys = restarting._save_pending_starts()
    assert len(keys) == 1
    restarting._forget_pending_starts(keys)  # execve 没成
    env.mp.setattr(shared, "restart_in_progress", False)
    assert await asyncio.wait_for(task, 2) is True
    assert [r.card for r in env.runs] == ["om_card"]
    assert resume_store.load_all() == [] and pending_start.snapshot() == []


async def test_restart_waits_for_a_card_being_sent(env):
    bot = _bot()
    sent = asyncio.Event()

    async def slow_card(*a, **k):
        await sent.wait()
        return "om_slow"

    bot.feishu.reply_card.side_effect = slow_card
    env.mp.setattr(shared, "restart_in_progress", True)
    task = asyncio.create_task(wakeups.wake_thread_announced(bot, **WAKE))
    await _spin()
    settle = asyncio.create_task(restarting._wait_starts_settled())
    await _spin()
    assert not settle.done()
    sent.set()
    await asyncio.wait_for(settle, 2)
    restarting._save_pending_starts()
    await _die(task)
    assert [r["card_msg_id"] for r in resume_store.load_all()] == ["om_slow"]


async def test_hot_restart_saves_it_without_touching_the_running_task_of_that_topic(env):
    """同一个话题：一个任务正在跑（热重启接管），后面还排着一条唤醒。两条各记各的。"""
    env.mp.setenv("CC_LARK_HOT_RESTART", "1")
    bot = _bot()
    hot = bot.active_runs.start_run("ou_a", CHAT, "om_hot")
    hot.prompt, hot.anchor_msg_id, hot.is_group, hot.thread_id = "正在干的活", "om_x", True, "omt_1"
    resume_records.record_resume(bot, hot)
    hot.proc = _hosted(lambda: {"kind": "claude", "host_dir": "/x", "offset": 1})
    hot.hot_display = dict
    await bot._ensure_chat_lock(CHAT).acquire()
    env.mp.setattr(shared, "bots", {"main": bot})
    task = asyncio.create_task(wakeups.wake_thread_announced(bot, **WAKE))
    await _spin()

    def fake_exec(path, _flush_state):
        raise _Execd()

    env.mp.setattr(hot_restart, "exec_self", fake_exec)
    env.mp.setattr(shared, "restart_in_progress", True)
    with pytest.raises(_Execd):
        await restarting._try_hot_restart(bot, "ou_a", True, "om_cmd", "")
    await _die(task)
    by_reason = {r["reason"]: r for r in resume_store.load_all()}
    assert by_reason[""]["prompt"] == "正在干的活" and by_reason[""]["key"] == hot.resume_key
    assert "看看构建好了没" in by_reason["pending"]["prompt"]
    resume_store.mark_adopted([hot.resume_key])
    assert not resume_store.is_adopted(by_reason["pending"]["key"])
    resume_store._ADOPTED.clear()


def _user_msg(text, mid="om_user"):
    import json

    return SimpleNamespace(
        message_id=mid,
        message_type="text",
        content=json.dumps({"text": text}),
        chat_id="oc_1",
        chat_type="group",
        thread_id="omt_1",
        root_id="om_root",
        parent_id=None,
        create_time="1",
        mentions=[SimpleNamespace(key="@_user_1", name="bot", id=SimpleNamespace(open_id="ou_bot"))],
    )


async def test_user_message_waiting_for_the_topic_is_replayed_from_the_original(env):
    bot = _bot()
    await bot._ensure_chat_lock(CHAT).acquire()
    msg = _user_msg("@_user_1 帮我查一下报表")

    async def enter():
        with pending_start.track(
            bot,
            user_id="ou_a",
            chat_id=CHAT,
            is_group=True,
            thread_id="omt_1",
            anchor=msg.message_id,
            raw=pending_start.pack_message(msg),
        ):
            await dispatcher._enter_chat(bot, "ou_a", CHAT, True, "omt_1", msg)

    task = asyncio.create_task(enter())
    await _spin()
    restarting._save_pending_starts()
    await _die(task)
    (rec,) = resume_store.load_all()
    assert not rec["prompt"] and rec["raw"]["message_id"] == "om_user"
    await takeover.replay_pending_start(_bot(), rec)
    assert [(r.text, r.anchor) for r in env.runs] == [("帮我查一下报表", "om_user")]


async def test_commands_are_not_replayed(env):
    bot = _bot()
    started, go = asyncio.Event(), asyncio.Event()

    async def slow_command(*a, **k):
        started.set()
        await go.wait()

    env.mp.setattr(commands, "handle_command", slow_command)
    msg = _user_msg("@_user_1 /new")

    async def enter():
        with pending_start.track(
            bot,
            user_id="ou_a",
            chat_id=CHAT,
            is_group=True,
            thread_id="omt_1",
            anchor="om_user",
            raw=pending_start.pack_message(msg),
        ):
            await messages.process_message(bot, "ou_a", CHAT, True, "omt_1", msg)

    task = asyncio.create_task(enter())
    await asyncio.wait_for(started.wait(), 2)
    assert restarting._save_pending_starts() == []
    await _die(task)


@pytest.mark.parametrize("written, saved", [("uid-1", 0), ("", 1)])
async def test_message_injected_into_a_running_task_is_not_replayed(env, written, saved):
    """写进正在跑的进程就跟着进程走了；没写进去（进程在收尾）才要保。"""
    bot = _bot()
    lock = bot._ensure_chat_lock(CHAT)
    await lock.acquire()
    run = bot.active_runs.start_run("ou_a", CHAT, "om_hot")
    during = []

    async def send(body, prio):
        during.append(len(pending_start.snapshot()))
        return written

    run.input = SimpleNamespace(open=True, send=send)
    block = asyncio.Event()
    bot.feishu.reply_text.side_effect = lambda *a, **k: block.wait()
    msg = _user_msg("@_user_1 顺便把日期也改了")

    async def enter():
        with pending_start.track(
            bot,
            user_id="ou_a",
            chat_id=CHAT,
            is_group=True,
            thread_id="omt_1",
            anchor="om_user",
            raw=pending_start.pack_message(msg),
        ):
            await dispatcher._enter_chat(bot, "ou_a", CHAT, True, "omt_1", msg)

    task = asyncio.create_task(enter())
    await _spin()
    assert during == [0]
    assert len(pending_start.snapshot()) == saved
    await _die(task)


async def test_subtask_keeps_its_model_and_full_prompt(env):
    bot = _bot()
    env.mp.setattr(shared, "restart_in_progress", True)
    prompt = "长任务说明。" * 2000
    task = asyncio.create_task(
        spawning.handle_spawn(
            bot,
            user_id="ou_a",
            chat_id_raw="oc_1",
            thread_id="omt_9",
            anchor_message_id="om_t",
            prompt=prompt,
            model="opus",
            effort="xhigh",
        )
    )
    await _spin()
    restarting._save_pending_starts()
    await _die(task)
    (rec,) = resume_store.load_all()
    env.mp.setattr(shared, "restart_in_progress", False)
    new = _bot()
    await takeover.replay_pending_start(new, rec)
    assert [(r.chat, r.text, r.card) for r in env.runs] == [("oc_1:omt_9", prompt, "om_card")]
    new.store.set_model.assert_awaited_once_with("ou_a", "oc_1:omt_9", "opus")
    new.store.set_effort.assert_awaited_once_with("ou_a", "oc_1:omt_9", "xhigh")


async def test_second_restart_during_replay_keeps_the_original_text(env):
    rec = dict(
        profile="main",
        user_id="ou_a",
        chat_id=CHAT,
        is_group=True,
        thread_id="omt_1",
        anchor="om_a",
        card_msg_id="om_card",
        prompt="原话",
    )
    resume_store.record_pending([rec])
    (saved,) = resume_store.load_all()
    bot = _bot()
    env.mp.setattr(shared, "restart_in_progress", True)
    task = asyncio.create_task(takeover.replay_pending_start(bot, saved))
    await _spin()
    restarting._save_pending_starts()
    await _die(task)
    (again,) = resume_store.load_all()
    assert (again["prompt"], again["card_msg_id"]) == ("原话", "om_card")


async def test_interrupted_resume_is_not_saved_twice(env):
    """中断续跑的那条本来就有磁盘记录，准备阶段又赶上重启时别再落一条。"""
    bot = _bot()
    bot.ctx_gate = asyncio.Event()
    task = asyncio.create_task(
        wakeups.resume_run_internal(
            bot,
            user_id="ou_a",
            chat_id=CHAT,
            is_group=True,
            thread_id="omt_1",
            anchor_msg_id="om_a",
            prompt="[♻️ 重启续跑] 接着做",
        )
    )
    await _spin()
    assert restarting._save_pending_starts() == []
    await _die(task)


def test_scheduler_replays_pending_records_quickly(env, monkeypatch):
    resume_store.record_pending(
        [
            dict(
                profile="main",
                user_id="ou_a",
                chat_id=CHAT,
                is_group=True,
                thread_id="omt_1",
                anchor="om_u",
                raw={"message_id": "om_u", "message_type": "text", "content": "{}"},
            )
        ]
    )
    jobs, replayed = [], []
    bot = _bot()
    monkeypatch.setitem(
        scheduler._STATE,
        "scheduler",
        SimpleNamespace(add_job=lambda fn, trigger, **k: jobs.append((fn, trigger.run_date))),
    )
    monkeypatch.setitem(scheduler._STATE, "bots", {"main": bot})
    monkeypatch.setitem(scheduler._STATE, "bot_loop", object())
    thread_delivery.install(
        monkeypatch, replay_pending_start=AsyncMock(side_effect=lambda b, r: replayed.append(r["anchor"]))
    )
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", lambda coro, loop: asyncio.run(coro))
    from datetime import datetime

    assert scheduler.restore_pending_resumes() == (1, 0)
    assert (jobs[0][1] - datetime.now(jobs[0][1].tzinfo)).total_seconds() <= 3
    jobs[0][0]()
    assert replayed == ["om_u"]
    # Lark 重连后把同一条再推一次：当重复的忽略
    assert dispatcher._is_duplicate_event("om_u", "main") is True
    dispatcher._seen_messages.clear()


def test_a_message_from_another_bot_is_still_one_after_a_restart():
    """别的 bot 发来、还没开跑就赶上重启的消息：接着处理时在并发闸门里仍算机器起的。"""
    import json

    msg = _user_msg("@_user_1 请复核")
    assert "from_bot" not in pending_start.pack_message(msg)  # 人发的不多带这个键
    assert run_entry.gate_lane_of(pending_start.unpack_message(pending_start.pack_message(msg)), "请复核") == "human"
    msg.from_bot = True
    back = pending_start.unpack_message(json.loads(json.dumps(pending_start.pack_message(msg))))
    assert back.from_bot is True and run_entry.gate_lane_of(back, "请复核") == "auto"
