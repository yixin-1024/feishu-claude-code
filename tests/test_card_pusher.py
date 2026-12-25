"""card_pusher.CardPusher：推送节奏、合并、失败退避、停止时的先后关系。"""

import asyncio
import time

import pytest

import card_pusher
from card_pusher import CardPusher, heartbeat_interval
from feishu_client import FeishuApiError


class Rig:
    """假的一轮任务：content 是当前内容，writes 记下每帧 (开始时刻, 发出的内容)。"""

    def __init__(self, *, took=0.0, timeout=5.0):
        self.content = "0"
        self.took = took
        self.writes: list[tuple[float, str]] = []
        self.done: list[str] = []
        self.retries: list[bool] = []
        self.errors: list[Exception] = []  # 依次抛
        self.stopping = False
        self.active = self.max_active = 0
        self.lock = asyncio.Lock()
        self.t0 = time.monotonic()
        self.pusher = CardPusher(
            name="test",
            render=lambda: (self.content, None),
            write=self._write,
            lock=self.lock,
            should_stop=lambda: self.stopping,
            timeout=timeout,
        )

    async def _write(self, text, card, retry):
        self.retries.append(retry)
        self.writes.append((time.monotonic() - self.t0, text))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.took)
            if self.errors:
                raise self.errors.pop(0)
            self.done.append(text)
        finally:
            self.active -= 1

    def change(self, content):
        self.content = content
        self.pusher.mark()

    @property
    def texts(self):
        return [t for _, t in self.writes]


async def _until(pred, timeout=30.0):
    end = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < end, "等待超时"
        await asyncio.sleep(0.005)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(card_pusher, "MIN_INTERVAL", 0.1)
    monkeypatch.setattr(card_pusher, "FIRST_FRAME_DELAY", 0.1)
    monkeypatch.setattr(card_pusher, "FAIL_BASE", 0.1)
    monkeypatch.setattr(card_pusher, "HOLD_MAX", 0.3)


def test_heartbeat_slows_down_with_silence():
    assert [heartbeat_interval(s) for s in (0, 29, 30, 299, 300, 9000)] == [4, 4, 10, 10, 30, 30]


async def test_first_change_goes_out_at_once():
    rig = Rig()
    rig.pusher.start()
    rig.change("a")
    await asyncio.sleep(0.03)
    assert rig.texts == ["a"]
    await rig.pusher.stop()


async def test_placeholder_is_replaced_even_without_output():
    rig = Rig()
    rig.pusher.start()
    await asyncio.sleep(0.05)
    assert rig.texts == []
    await asyncio.sleep(0.1)
    assert rig.texts == ["0"], "还没有任何输出也要把占位卡换成带计时 / 停止按钮的运行卡"
    await rig.pusher.stop()


async def test_changes_during_a_slow_frame_collapse_into_one():
    """最多 1 个在发、1 个待发；待发的那帧发出去时是最新内容。"""
    rig = Rig(took=0.2)
    rig.pusher.start()
    for i in range(1, 11):
        rig.change(str(i))
        await asyncio.sleep(0.015)
    await asyncio.sleep(0.5)
    await rig.pusher.stop()
    assert rig.texts == ["1", "10"]
    assert rig.max_active == 1
    assert rig.writes[1][0] - rig.writes[0][0] >= 0.29, "间隔从上一帧发完算起"


async def test_mark_never_waits_for_the_network():
    rig = Rig(took=0.3)
    rig.pusher.start()
    rig.change("a")
    await asyncio.sleep(0.05)
    t0 = time.monotonic()
    for i in range(1000):
        rig.change(str(i))
    assert time.monotonic() - t0 < 0.1
    await rig.pusher.stop()


async def test_idle_frames_follow_the_heartbeat(monkeypatch):
    """没有新内容也按心跳推帧走计时；心跳间隔变长就停下来等，来了新内容立即推。"""
    rig = Rig()
    monkeypatch.setattr(card_pusher, "heartbeat_interval", lambda _idle: 0.01 if len(rig.writes) < 4 else 3600.0)
    rig.pusher.start()
    rig.change("a")
    await _until(lambda: len(rig.writes) == 4)
    rig.change("b")
    await _until(lambda: rig.texts[-1] == "b")
    assert rig.texts == ["a"] * 4 + ["b"]
    await rig.pusher.stop()


async def test_stop_waits_for_the_frame_in_flight():
    rig = Rig(took=0.2)
    rig.pusher.start()
    rig.change("a")
    await asyncio.sleep(0.05)
    rig.change("b")  # 待发的那帧不该再发
    await rig.pusher.stop()
    assert rig.done == ["a"], "stop 返回时在途的那帧必须已经结束"
    assert rig.active == 0 and not rig.lock.locked()
    rig.change("c")
    await asyncio.sleep(0.3)
    assert rig.texts == ["a"], "停了之后不能再有帧发出去"


async def test_stop_gives_up_on_a_frame_that_never_returns(monkeypatch):
    monkeypatch.setattr(card_pusher, "DRAIN_TIMEOUT", 0.1)
    rig = Rig(took=3600, timeout=30.00)
    rig.pusher.start()
    rig.change("a")
    await asyncio.sleep(0.05)
    t0 = time.monotonic()
    await rig.pusher.stop()
    assert time.monotonic() - t0 < 0.5
    assert not rig.lock.locked(), "掐掉那一帧要把卡片锁还回来，不然终态卡写不进去"


async def test_restart_after_stop():
    rig = Rig()
    rig.pusher.start()
    rig.change("a")
    await asyncio.sleep(0.03)
    await rig.pusher.stop()
    await rig.pusher.push_now("🔄 重试中")
    rig.content = "第二次"
    rig.pusher.start()
    rig.pusher.start()  # 重复 start 不会起两个协程
    await asyncio.sleep(0.15)
    await rig.pusher.stop()
    assert rig.texts == ["a", "🔄 重试中", "第二次"]
    assert rig.retries == [False, True, False], "运行中的帧不重试，只发一次的提示照常重试"
    assert rig.max_active == 1


async def test_no_frame_after_should_stop_even_if_it_was_waiting_for_the_lock():
    """/stop：停止卡拿着锁在写，排在后面等锁的那一帧拿到锁也不能再发。"""
    rig = Rig()
    await rig.lock.acquire()
    rig.pusher.start()
    rig.change("a")
    await asyncio.sleep(0.05)
    rig.stopping = True
    rig.lock.release()
    await asyncio.sleep(0.05)
    assert rig.texts == []
    await rig.pusher.push_now("🔄")
    assert rig.texts == []
    await rig.pusher.stop()


async def test_failed_frame_is_resent_with_the_latest_content():
    rig = Rig()
    rig.errors = [RuntimeError("boom"), RuntimeError("boom")]
    rig.pusher.start()
    rig.change("a")
    await asyncio.sleep(0.05)
    rig.change("b")
    await asyncio.sleep(0.5)
    await rig.pusher.stop()
    assert rig.texts == ["a", "b", "b"]
    gaps = [b[0] - a[0] for a, b in zip(rig.writes, rig.writes[1:], strict=False)]
    assert gaps[0] >= 0.09 and gaps[1] >= 0.19, f"连续失败要越隔越久：{gaps}"


async def test_render_error_does_not_kill_the_pusher():
    rig = Rig()
    good, bad = rig.pusher._render, {"on": True}

    def render():
        if bad["on"]:
            raise ValueError("拼卡片出错")
        return good()

    rig.pusher._render = render
    rig.pusher.start()
    rig.change("a")
    await asyncio.sleep(0.03)
    bad["on"] = False
    await asyncio.sleep(0.2)
    await rig.pusher.stop()
    assert rig.texts == ["a"]


async def test_withdrawn_card_ends_the_pushing():
    rig = Rig()
    rig.errors = [FeishuApiError("patch 卡片失败", 230011, "The message was withdrawn.")]
    rig.pusher.start()
    rig.change("a")
    await asyncio.sleep(0.03)
    rig.change("b")
    await asyncio.sleep(0.3)
    await rig.pusher.push_now("🔄")
    assert rig.pusher.gone and rig.texts == ["a"]
    await rig.pusher.stop()


async def test_message_rate_limit_pauses_the_card(monkeypatch):
    """「单条消息更新太频繁」：直接停满 HOLD_MAX，不从 FAIL_BASE 开始试。"""
    monkeypatch.setattr(card_pusher, "HOLD_MAX", 0.4)
    monkeypatch.setattr(card_pusher, "FAIL_BASE", 0.01)
    rig = Rig()
    msg = "This operation triggers the frequency limit, ext=Update the single messages too frequently"
    rig.errors = [FeishuApiError("patch 卡片失败", 230020, msg)]
    rig.pusher.start()
    rig.change("a")
    await asyncio.sleep(0.05)
    rig.change("b")
    await asyncio.sleep(0.25)
    assert rig.texts == ["a"]
    await asyncio.sleep(0.25)
    await rig.pusher.stop()
    assert rig.texts == ["a", "b"]
