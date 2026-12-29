"""全局并发闸门（RunGate）单测。

要治的症状：per-chat lock 只保证「同一话题串行」，整机层面没有刹车 —— 定时任务批量
到点 / 一波 dispatch_task 派 7 个 / 多个群同时来人，都能瞬间拉起十几个 agent 进程把
CPU / 内存 / API 额度打满（实测 14 并发全卡死）。闸门必须满足：

  · 同时真正在跑的 run 不超过上限
  · 超额的 run **排队**而不是被丢弃，且先来先跑（FIFO）
  · 排队期间能被 /stop、/restart 打断；打断绝不能漏额度
    （漏一个额度 = 并发上限跑久了自己越缩越小）
  · 上限设 0 = 回到无闸门的老行为
"""

import asyncio
import os
import sys
from unittest import mock

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import agent_runner
import run_control
from bot_config import Profile
from bot_instance import BotInstance
from relay import run_entry
from run_control import LANE_AUTO as AUTO
from run_control import LANE_HUMAN as HUMAN
from run_control import ActiveRunRegistry, RunGate, stop_run


@pytest.fixture(autouse=True)
def _fast_abort_poll(monkeypatch):
    """abort 谓词的轮询间隔压到 10ms，别让单测真等半秒一轮。"""
    monkeypatch.setattr(run_control, "_ABORT_POLL_INTERVAL_SECONDS", 0.01)


async def _until(pred, timeout=10.0):
    """等到条件成立：机器忙的时候，睡固定几十毫秒不等于任务已经起来 / 排上队了。"""
    async with asyncio.timeout(timeout):
        while not pred():
            await asyncio.sleep(0.005)


# ── 闸门本身 ─────────────────────────────────────────────────────────────


async def test_never_exceeds_limit():
    gate = RunGate(4)
    live = 0
    peak = 0

    async def one():
        nonlocal live, peak
        assert await gate.acquire() == "ok"
        live += 1
        peak = max(peak, live)
        try:
            await asyncio.sleep(0.02)
        finally:
            live -= 1
            gate.release()

    await asyncio.gather(*(one() for _ in range(12)))

    assert peak == 4, f"同时在跑 {peak} 个，上限 4 没兜住"
    assert gate.running == 0 and gate.waiting == 0
    # 12 个全跑到了（排队不丢活）
    assert live == 0


async def test_queues_fifo():
    gate = RunGate(1)
    assert await gate.acquire() == "ok"  # 占满
    order: list[int] = []

    async def waiter(i: int):
        assert await gate.acquire() == "ok"
        order.append(i)
        gate.release()

    tasks = [asyncio.create_task(waiter(i)) for i in (1, 2, 3)]
    await asyncio.sleep(0.05)
    assert gate.waiting == 3
    assert gate.full()

    gate.release()  # 放一个额度，链式跑完
    await asyncio.gather(*tasks)

    assert order == [1, 2, 3], f"排队没按先来先跑：{order}"
    assert gate.running == 0 and gate.waiting == 0


async def test_abort_cancels_wait_without_leaking_slot():
    gate = RunGate(1)
    assert await gate.acquire() == "ok"
    aborted = False

    task = asyncio.create_task(gate.acquire(abort=lambda: aborted))
    await asyncio.sleep(0.05)
    assert gate.waiting == 1

    aborted = True  # 相当于 /stop 落在排队中的 run 上
    assert await task == "aborted"
    assert gate.waiting == 0

    # 关键：额度没被排队者顺手拿走 —— 放掉手里那个后，闸门应当完整恢复到 1 个可用。
    gate.release()
    assert gate.running == 0
    assert not gate.full()
    assert await gate.acquire() == "ok"
    gate.release()
    assert await gate.acquire() == "ok"  # 还能再拿，说明额度没漏
    gate.release()


async def test_abort_losing_race_returns_slot():
    """cancel 与「额度刚好到手」的竞态：晚了一步也必须把额度还回去。"""
    gate = RunGate(1)
    assert await gate.acquire() == "ok"

    task = asyncio.create_task(gate.acquire(abort=lambda: True))
    await asyncio.sleep(0.05)
    gate.release()  # 额度在 abort 生效的同一轮里放出
    result = await task

    assert result in {"aborted", "ok"}
    if result == "ok":  # 抢赢了就正常还
        gate.release()
    assert not gate.full(), "额度漏了：闸门还是满的"
    assert await gate.acquire() == "ok"
    gate.release()


async def test_timeout_gives_up_without_leaking_slot():
    gate = RunGate(1, max_wait=0.05)
    assert await gate.acquire() == "ok"

    assert await gate.acquire() == "timeout"
    assert gate.waiting == 0

    gate.release()
    assert await gate.acquire() == "ok"
    gate.release()


async def test_zero_limit_means_unlimited():
    gate = RunGate(0)
    for _ in range(20):
        assert await gate.acquire() == "ok"
    assert not gate.full()
    assert gate.describe() == "并发不限"
    for _ in range(20):
        gate.release()
    assert gate.running == 0


async def test_describe_shows_running_and_waiting():
    gate = RunGate(2)
    await gate.acquire()
    assert gate.describe() == "1/2 在跑"
    await gate.acquire()
    task = asyncio.create_task(gate.acquire())
    await asyncio.sleep(0.05)
    assert gate.describe() == "2/2 在跑，1 排队"
    gate.release()
    await task
    for _ in range(2):
        gate.release()


# ── 人发的排在机器自己起的前面，/now 不排队 ──────────────────────────────
# 2026-12-27：15 路全被一个群跑两三小时的子任务占着，别人 @ bot 的消息排了 22 分钟，
# 连「停几个任务」这句话也排在 7 个任务后面等了 7 分钟。


async def _queue(gate, order, name, **kw):
    """排进去一个，排到了记下名字。返回的 task 等它排上队再用。"""
    before = gate.waiting

    async def one():
        assert await gate.acquire(**kw) == "ok"
        order.append(name)

    task = asyncio.create_task(one())
    await _until(lambda: gate.waiting > before or task.done())
    return task


async def test_people_go_before_automation():
    gate = RunGate(1)
    await gate.acquire()
    order: list[str] = []
    tasks = [
        await _queue(gate, order, "子任务1", lane=AUTO),
        await _queue(gate, order, "子任务2", lane=AUTO),
        await _queue(gate, order, "人", lane=HUMAN),
    ]

    for lane in (AUTO, HUMAN, AUTO):  # 每放一个名额放行一个
        gate.release(lane)
        await asyncio.sleep(0.02)
    await asyncio.gather(*tasks)

    assert order == ["人", "子任务1", "子任务2"]
    assert gate.running == 1 and gate.waiting == 0


async def test_some_slots_are_kept_for_people():
    gate = RunGate(4, reserved=1)
    for _ in range(3):
        assert await gate.acquire(lane=AUTO) == "ok"
    assert gate.full(AUTO) and not gate.full(HUMAN), "还有一路空着，但只给人用"

    order: list[str] = []
    waiting = await _queue(gate, order, "第 4 个子任务", lane=AUTO)
    assert gate.waiting == 1
    assert await gate.acquire(lane=HUMAN) == "ok"  # 人不用等
    assert gate.running == 4

    gate.release(HUMAN)  # 人那一路空出来，子任务还是不能占
    await asyncio.sleep(0.02)
    assert order == [] and gate.waiting == 1
    gate.release(AUTO)
    await waiting
    assert order == ["第 4 个子任务"]


async def test_people_can_use_every_slot():
    gate = RunGate(3, reserved=1)
    for _ in range(3):
        assert await gate.acquire(lane=HUMAN) == "ok"
    assert gate.full(HUMAN)


async def test_automation_always_keeps_one_slot():
    """留给人的路数配得比上限还大：机器至少还剩一路，否则派出去的活永远跑不了。"""
    gate = RunGate(2, reserved=9)
    assert gate.auto_limit == 1
    assert await gate.acquire(lane=AUTO) == "ok"
    assert RunGate(1, reserved=1).auto_limit == 1
    assert RunGate(0, reserved=3).reserved == 0


async def test_now_runs_past_the_limit():
    gate = RunGate(1, extra=1)
    await gate.acquire(lane=AUTO)
    assert await gate.acquire(lane=HUMAN, urgent=True) == "ok"
    assert gate.running == 2 and gate.describe() == "2/1 在跑"

    # 能借的也借完了：排在最前面，比先来的人还早
    order: list[str] = []
    person = await _queue(gate, order, "先来的人", lane=HUMAN)
    urgent = await _queue(gate, order, "/now", lane=HUMAN, urgent=True)
    gate.release(AUTO)
    await urgent
    assert order == ["/now"] and gate.running == 2
    gate.release(HUMAN)
    gate.release(HUMAN)
    await person
    assert order == ["/now", "先来的人"]
    gate.release(HUMAN)
    assert gate.running == 0 and not gate.full(HUMAN)


async def test_now_lets_a_queued_run_start():
    gate = RunGate(1, extra=1)
    await gate.acquire(lane=AUTO)
    jumped = False
    task = asyncio.create_task(gate.acquire(lane=AUTO, jump=lambda: jumped))
    await _until(lambda: gate.waiting)

    jumped = True  # 有人在它的话题里发了 /now
    assert await task == "ok"
    assert gate.running == 2 and gate.waiting == 0

    gate.release(AUTO)
    gate.release(AUTO)
    assert gate.running == 0 and not gate.full(AUTO)
    assert await gate.acquire(lane=AUTO) == "ok", "名额数错了"


async def test_now_without_spare_room_moves_to_the_front():
    gate = RunGate(1)  # 不许超过上限
    await gate.acquire()
    order: list[str] = []
    jumped = False
    first = await _queue(gate, order, "先来的人", lane=HUMAN)
    second = await _queue(gate, order, "后来的子任务", lane=AUTO, jump=lambda: jumped)

    jumped = True
    await asyncio.sleep(0.05)
    assert order == [] and gate.running == 1, "没有多余的名额，不能硬塞"
    gate.release()
    await second
    assert order == ["后来的子任务"]
    gate.release(AUTO)
    await first


async def test_cancelled_waiter_leaves_nothing_behind():
    gate = RunGate(1)
    await gate.acquire()
    task = asyncio.create_task(gate.acquire())
    await _until(lambda: gate.waiting)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert gate.waiting == 0

    # 名额和取消落在同一刻：到手的名额要还回去
    task = asyncio.create_task(gate.acquire())
    await _until(lambda: gate.waiting)
    gate.release()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert gate.running == 0 and gate.waiting == 0
    assert await gate.acquire() == "ok"


async def test_adopted_run_is_counted_without_waiting():
    """热重启接管的任务早就在跑：只记数，不能再让它排队。"""
    gate = RunGate(1)
    await gate.acquire(lane=AUTO)
    assert await gate.acquire(lane=AUTO, held=True) == "ok"
    assert gate.running == 2 and gate.full(HUMAN)
    gate.release(AUTO)
    assert gate.full(HUMAN)
    gate.release(AUTO)
    assert not gate.full(HUMAN)


def test_which_messages_count_as_automation():
    """人发的消息排在前面；机器自己投进话题的（唤醒、子任务收口、重启续跑）不算人发的。"""
    from types import SimpleNamespace

    from relay import wakeups

    person = SimpleNamespace(message_id="om_1")
    assert run_entry.gate_lane_of(person, "停几个任务") == HUMAN
    assert run_entry.gate_lane_of(person, "") == HUMAN  # 只 @ 没正文
    assert run_entry.gate_lane_of(mock.MagicMock(), "帮我看看") == HUMAN
    assert run_entry.gate_lane_of(wakeups.SyntheticMsg("om_1", "接着做", "oc_1", "omt_1"), "接着做") == AUTO
    # 借 user 身份发出来的唤醒 / 收口，长得和人发的消息一样，靠开头的标记认
    assert run_entry.gate_lane_of(person, "[⏰ 自动唤醒] 你在大约 30 分钟前给自己排了这次唤醒。") == AUTO
    assert run_entry.gate_lane_of(person, "[🔔 子任务批次完成] 你派出的 3 个子任务都跑完了") == AUTO
    # 别的 bot @ 过来的（互相送审、复核）：没有人在等，不占留给人的名额
    assert run_entry.gate_lane_of(SimpleNamespace(message_id="om_2", from_bot=True), "请复核（编号 R1）") == AUTO
    assert run_entry.gate_lane_of(SimpleNamespace(message_id="om_3", from_bot=False), "请复核") == HUMAN


async def test_a_message_from_another_bot_does_not_take_a_slot_kept_for_people():
    """12-29 晚：15 路占满时，留给人的 3 路里有一两路是 bot 之间的复核往返，人发的消息排了 72 秒。"""
    from types import SimpleNamespace

    gate = RunGate(4, reserved=1)
    for _ in range(3):  # 机器起的那一份占满了，留给人的一路空着
        assert await gate.acquire(lane=AUTO) == "ok"
    from_bot = run_entry.gate_lane_of(SimpleNamespace(message_id="om_b", from_bot=True), "请复核")
    from_person = run_entry.gate_lane_of(SimpleNamespace(message_id="om_p"), "帮我看看")
    assert gate.full(from_bot)  # bot 发来的得排队
    assert not gate.full(from_person)  # 人发的马上能跑


def test_gate_is_wired_to_env(monkeypatch):
    """闸门参数来自环境变量，缺省 4（给服务器兜底）；本机 .env 钉成 100 = 放开。

    这里不断言"当前就是 4" —— pytest 会把 .env 灌进 os.environ，本机那份写着 100。
    要盯的是"读得对、接得上"。
    """
    monkeypatch.delenv("CC_LARK_MAX_CONCURRENT_RUNS", raising=False)
    assert run_control._env_int("CC_LARK_MAX_CONCURRENT_RUNS", 4) == 4

    monkeypatch.setenv("CC_LARK_MAX_CONCURRENT_RUNS", "100")
    assert run_control._env_int("CC_LARK_MAX_CONCURRENT_RUNS", 4) == 100

    monkeypatch.setenv("CC_LARK_MAX_CONCURRENT_RUNS", "  ")  # 空白 = 用缺省
    assert run_control._env_int("CC_LARK_MAX_CONCURRENT_RUNS", 4) == 4
    monkeypatch.setenv("CC_LARK_MAX_CONCURRENT_RUNS", "abc")  # 垃圾值也不能崩
    assert run_control._env_int("CC_LARK_MAX_CONCURRENT_RUNS", 4) == 4

    # 进程里那个真闸门确实按这两个变量装起来了
    assert run_control.RUN_GATE.limit == run_control.MAX_CONCURRENT_RUNS
    assert run_control.RUN_GATE.max_wait == run_control.QUEUE_MAX_WAIT_SECONDS
    assert run_control.RUN_GATE.reserved == max(
        0, min(run_control.HUMAN_RESERVED_RUNS, run_control.MAX_CONCURRENT_RUNS - 1)
    )
    assert run_control.RUN_GATE.extra == run_control.NOW_EXTRA_RUNS


# ── dispatcher 集成：排队卡片 / 排队中被 /stop ────────────────────────────


def _bot() -> BotInstance:
    bot = BotInstance.__new__(BotInstance)
    bot.profile = Profile(
        name="test", app_id="cli_x", app_secret="s", platform="lark", domain="open.larksuite.com", default_cwd="/tmp"
    )
    bot.feishu = mock.AsyncMock()
    bot.active_runs = ActiveRunRegistry()  # 用真 registry：排队态也要能被 /stop
    bot.store = mock.MagicMock()
    bot.store.on_agent_response = mock.AsyncMock()
    return bot


def _session():
    return mock.Mock(
        session_id=None,
        model="claude-opus-5[1m]",
        effort=None,
        cwd="/tmp",
        permission_mode="bypassPermissions",
        runner="claude",
    )


async def _run(bot, chat_id: str):
    """注意：run_agent 的 patch 必须由调用方在**所有**并发 run 之外套一层 ——
    每个 run 各自 with 一次时，先结束的那个会把 agent_runner.run_agent 还原成真
    实现，排在后面的 run 就会真的去拉一个 claude 进程。"""
    return await run_entry.run_and_display(
        bot,
        user_id="u1",
        chat_id=chat_id,
        is_group=True,
        text="干活",
        card_msg_id=f"card_{chat_id}",
        session=_session(),
        notify_msg_id="msg_orig",
    )


def _cards(bot, card_msg_id: str) -> list[str]:
    out = []
    for c in bot.feishu.update_card.await_args_list + bot.feishu.update_card_final.await_args_list:
        if c.args and c.args[0] == card_msg_id:
            out.append(c.args[1] if len(c.args) > 1 else c.kwargs.get("content", ""))
    return out


async def test_second_run_waits_and_shows_queued_card(monkeypatch):
    """上限 1 时第二条消息不该被丢，而是卡片显示"排队中"、等前面跑完再执行。"""
    monkeypatch.setattr(run_control, "RUN_GATE", RunGate(1))
    bot = _bot()
    gate1 = asyncio.Event()
    started: list[str] = []

    async def fake_run_agent(**kwargs):
        # 用户消息前面会挂一行【本轮 · 消息 id…】头，这里只关心正文
        started.append(kwargs["message"].rsplit("】\n\n", 1)[-1])
        if len(started) == 1:
            await gate1.wait()
        return "干完了", "sid", False

    monkeypatch.setattr(agent_runner, "run_agent", fake_run_agent)
    first = asyncio.create_task(_run(bot, "c1"))
    await _until(lambda: started)
    second = asyncio.create_task(_run(bot, "c2"))
    await _until(lambda: any("排队中" in c for c in _cards(bot, "card_c2")))

    assert started == ["干活"], "上限 1，第二个 run 居然也起跑了"
    queued = _cards(bot, "card_c2")
    assert any("排队中" in c for c in queued), f"没给排队的任务写排队卡片：{queued}"

    gate1.set()
    assert await first == "干完了"
    assert await second == "干完了", "排队的任务必须在额度腾出来后照跑，不能丢"
    assert len(started) == 2
    assert run_control.RUN_GATE.running == 0


async def test_stop_while_queued_cancels_before_it_starts(monkeypatch):
    """排队中的任务能被 /stop 掉：不占额度、不进 agent、卡片说明未执行。"""
    monkeypatch.setattr(run_control, "RUN_GATE", RunGate(1))
    bot = _bot()
    gate1 = asyncio.Event()
    started: list[str] = []

    async def fake_run_agent(**kwargs):
        # 用户消息前面会挂一行【本轮 · 消息 id…】头，这里只关心正文
        started.append(kwargs["message"].rsplit("】\n\n", 1)[-1])
        if len(started) == 1:
            await gate1.wait()
        return "干完了", "sid", False

    monkeypatch.setattr(agent_runner, "run_agent", fake_run_agent)
    first = asyncio.create_task(_run(bot, "c1"))
    await _until(lambda: started)
    second = asyncio.create_task(_run(bot, "c2"))
    await _until(lambda: run_control.RUN_GATE.waiting)

    assert await stop_run(bot.active_runs, "u1", "c2") is True
    async with asyncio.timeout(10):
        assert await second is None
    assert started == ["干活"], "被 /stop 的排队任务不该进 agent"
    cards = _cards(bot, "card_c2")
    assert any("已取消" in c for c in cards), f"取消后没收尾卡片：{cards}"
    # 排队者退场不能带走额度
    gate1.set()
    assert await first == "干完了"
    assert run_control.RUN_GATE.running == 0
    assert not run_control.RUN_GATE.full()
