"""wake_me_in 落盘 + 重启恢复。

以前一次性唤醒只活在内存 BackgroundScheduler 里，/restart 一次全部静默蒸发。
现在每条 pending wake 写 data/pending_wakes.json（测试里由 conftest 重定向到 tmp），
fire 后清掉；start_scheduler 末尾 restore_pending_wakes() 重装，过期的立即补跑。
"""

import asyncio
import json
import os
import sys
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import thread_delivery

import scheduler


class _Feishu:
    async def reply_text(self, message_id, text):
        return "om_reply"


class _Bot:
    def __init__(self, name="spx"):
        self.feishu = _Feishu()

        class _Profile:
            pass

        self.profile = _Profile()
        self.profile.name = name

        class _Store:
            def find_primary_user(self_inner):
                return "ou_primary"

        self.store = _Store()


class _Sched:
    """记录 add_job 的 fn + kwargs，能手动触发。"""

    def __init__(self):
        self.jobs: list[tuple] = []
        self.removed_jobs: list[str] = []

    def add_job(self, fn, **kw):
        self.jobs.append((fn, kw))

    def remove_job(self, job_id):
        self.removed_jobs.append(job_id)


def _state(monkeypatch, sched, bots, loop):
    monkeypatch.setitem(scheduler._STATE, "scheduler", sched)
    monkeypatch.setitem(scheduler._STATE, "bots", bots)
    monkeypatch.setitem(scheduler._STATE, "bot_loop", loop)
    monkeypatch.setitem(scheduler._STATE, "spawn_fn", lambda *a, **k: None)


def _store():
    return json.load(open(scheduler._wake_store_path(), encoding="utf-8"))


def test_schedule_wake_persists_record_and_fire_removes_it(monkeypatch):
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    sched = _Sched()
    bot = _Bot()
    _state(monkeypatch, sched, {"spx": bot}, loop)

    fired = threading.Event()
    seen: dict = {}

    async def fake_wake(bot_, **kw):
        seen.update(kw)
        fired.set()
        return True

    thread_delivery.install(monkeypatch, wake_thread_announced=fake_wake)
    try:
        res = scheduler.schedule_wake(
            profile="spx",
            chat_id="oc_x",
            thread_id="omt_abcd1234",
            anchor_message_id="om_anchor",
            user_id="ou_user",
            minutes=7,
            note="check CI",
        )
        assert res["ok"] is True
        data = _store()
        assert res["job_id"] in data, "排定后必须落盘"
        rec = data[res["job_id"]]
        assert rec["thread_id"] == "omt_abcd1234" and rec["anchor"] == "om_anchor"
        assert rec["note"] == "check CI" and rec["minutes"] == 7 and rec["profile"] == "spx"
        assert len(sched.jobs) == 1

        fn, _kw = sched.jobs[0]
        fn()  # 模拟 APScheduler 到点触发
        assert fired.wait(timeout=3)
        assert res["job_id"] not in _store(), "触发后要从落盘里清掉"
        # 群里那行公告是 bot 自己的人话摘要；完整 prompt 只进 session
        assert seen["announce"].startswith("⏰ 自动唤醒")
        assert "check CI" in seen["announce"]
        assert "[⏰ 自动唤醒]" in seen["prompt"] and "check CI" in seen["prompt"]
        assert seen["user_id"] == "ou_user" and seen["chat_id_raw"] == "oc_x"
        assert seen["thread_id"] == "omt_abcd1234" and seen["anchor_msg_id"] == "om_anchor"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=3)
        loop.close()


def test_restore_rearms_future_and_replays_overdue(monkeypatch):
    loop = asyncio.new_event_loop()
    sched = _Sched()
    bot = _Bot()
    _state(monkeypatch, sched, {"spx": bot}, loop)
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime.now(tz)
    past = {
        "job_id": "wake-past-1",
        "profile": "spx",
        "chat_id": "oc_x",
        "thread_id": "omt_p",
        "anchor": "om_p",
        "user_id": "ou_u",
        "minutes": 30,
        "note": "deploy check",
        "fire_at": (now - timedelta(minutes=20)).isoformat(),
    }
    future = {
        "job_id": "wake-future-1",
        "profile": "spx",
        "chat_id": "oc_x",
        "thread_id": "omt_f",
        "anchor": "om_f",
        "user_id": "ou_u",
        "minutes": 60,
        "note": "poll CI",
        "fire_at": (now + timedelta(minutes=40)).isoformat(),
    }
    orphan = {  # profile 不存在 → 丢弃
        "job_id": "wake-orphan",
        "profile": "gone",
        "chat_id": "oc_x",
        "thread_id": "omt_o",
        "anchor": "om_o",
        "user_id": "ou_u",
        "minutes": 5,
        "note": "x",
        "fire_at": (now + timedelta(minutes=5)).isoformat(),
    }
    scheduler._save_pending_wakes({r["job_id"]: r for r in (past, future, orphan)})

    restored, late = scheduler.restore_pending_wakes()
    assert (restored, late) == (2, 1)
    ids = {kw["id"] for _fn, kw in sched.jobs}
    assert ids == {"wake-past-1", "wake-future-1"}

    by_id = {kw["id"]: kw for _fn, kw in sched.jobs}
    # 过期的改到几秒后补跑；未到点的保持原 fire 时间
    assert by_id["wake-past-1"]["trigger"].run_date <= now + timedelta(seconds=30)
    assert abs((by_id["wake-future-1"]["trigger"].run_date - (now + timedelta(minutes=40))).total_seconds()) < 5

    data = _store()
    assert "wake-orphan" not in data, "无效记录应被清理"
    assert "wake-future-1" in data and "wake-past-1" in data
    assert "补跑" in scheduler._build_wake_prompt(data["wake-past-1"])
    assert "补跑" not in scheduler._build_wake_prompt(data["wake-future-1"])
    loop.close()


def test_restore_with_empty_store_is_noop(monkeypatch):
    loop = asyncio.new_event_loop()
    sched = _Sched()
    _state(monkeypatch, sched, {"spx": _Bot()}, loop)
    assert scheduler.restore_pending_wakes() == (0, 0)
    assert sched.jobs == []
    loop.close()


def test_cancel_wake_by_thread_and_job_id(monkeypatch):
    loop = asyncio.new_event_loop()
    sched = _Sched()
    bot = _Bot()
    _state(monkeypatch, sched, {"spx": bot}, loop)

    # 排 3 个 wake，其中 2 个在同一 thread
    r1 = scheduler.schedule_wake(
        profile="spx",
        chat_id="oc_x",
        thread_id="omt_thread1",
        anchor_message_id="om_1",
        user_id="ou_u",
        minutes=10,
        note="task 1",
    )
    r2 = scheduler.schedule_wake(
        profile="spx",
        chat_id="oc_x",
        thread_id="omt_thread1",
        anchor_message_id="om_2",
        user_id="ou_u",
        minutes=20,
        note="task 2",
    )
    r3 = scheduler.schedule_wake(
        profile="spx",
        chat_id="oc_x",
        thread_id="omt_thread2",
        anchor_message_id="om_3",
        user_id="ou_u",
        minutes=15,
        note="task 3",
    )
    assert len(_store()) == 3

    # 1) 查询 thread1 的 pending wakes
    pending_t1 = scheduler.get_pending_wakes_for_thread("omt_thread1")
    assert len(pending_t1) == 2
    assert {p["job_id"] for p in pending_t1} == {r1["job_id"], r2["job_id"]}

    # 2) 精确按 job_id 取消 r1
    c1 = scheduler.cancel_wake(job_id=r1["job_id"])
    assert c1["ok"] is True and c1["count"] == 1
    assert r1["job_id"] in sched.removed_jobs
    assert r1["job_id"] not in _store()
    assert len(_store()) == 2

    # 3) 按 thread_id 批量取消 omt_thread1 剩余的任务（r2）
    c2 = scheduler.cancel_wake(thread_id="omt_thread1")
    assert c2["ok"] is True and c2["count"] == 1
    assert c2["cancelled"][0]["job_id"] == r2["job_id"]
    assert r2["job_id"] in sched.removed_jobs
    assert r2["job_id"] not in _store()
    assert len(_store()) == 1

    # 4) 重复取消已不存在的任务：安全返回 0
    c_noop = scheduler.cancel_wake(thread_id="omt_thread1")
    assert c_noop["ok"] is True and c_noop["count"] == 0

    # 5) omt_thread2 的任务仍保留
    assert r3["job_id"] in _store()
    loop.close()


def test_cancel_wake_prevents_firing_if_job_executed(monkeypatch):
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    sched = _Sched()
    bot = _Bot()
    _state(monkeypatch, sched, {"spx": bot}, loop)

    fired = threading.Event()

    async def fake_wake(bot_, **kw):
        fired.set()
        return True

    thread_delivery.install(monkeypatch, wake_thread_announced=fake_wake)
    try:
        scheduler.schedule_wake(
            profile="spx",
            chat_id="oc_x",
            thread_id="omt_cancel_test",
            anchor_message_id="om_anchor",
            user_id="ou_user",
            minutes=5,
            note="will cancel",
        )
        assert len(sched.jobs) == 1
        fn, _kw = sched.jobs[0]

        # 在执行前先取消
        c = scheduler.cancel_wake(thread_id="omt_cancel_test")
        assert c["count"] == 1

        # 模拟 APScheduler 触发此前已注册的闭包
        fn()

        # 等待 1 秒，确认 fake_wake 根本没有被触发
        assert not fired.wait(timeout=1.0), "已被取消的 wake 绝不应执行唤醒"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=3)
        loop.close()


def test_dispatcher_turn_header_wake_reminder(monkeypatch):
    import dispatcher

    # 1) 没有 pending wake 时，只包含消息 ID 和提问者
    header_none = dispatcher._turn_header("om_123", "ou_456", thread_id="omt_empty")
    assert "om_123" in header_none
    assert "ou_456" in header_none
    assert "待办唤醒提醒" not in header_none

    # 2) 构造 1 条 pending wake
    loop = asyncio.new_event_loop()
    sched = _Sched()
    bot = _Bot()
    _state(monkeypatch, sched, {"spx": bot}, loop)
    scheduler.schedule_wake(
        profile="spx",
        chat_id="oc_x",
        thread_id="omt_with_wake",
        anchor_message_id="om_a",
        user_id="ou_u",
        minutes=15,
        note="等待CI跑完",
    )

    header_with = dispatcher._turn_header("om_123", "ou_456", thread_id="omt_with_wake")
    assert "【⏰ 待办唤醒提醒】" in header_with
    assert "等待CI跑完" in header_with
    assert "cancel_wake" in header_with
    loop.close()


# ── 唤醒那一轮没跑成：把同一条待办隔几分钟再排一次 ─────────────────────────


def test_parse_wake_prompt_round_trips_note_and_retry_count():
    note = "【值班巡检】跑 patrol.sh\n\n请据此继续；这句是待办自己写的\n- 第二行"
    plain = scheduler._build_wake_prompt({"minutes": 30, "note": note})
    assert scheduler.parse_wake_prompt(plain) == {"note": note, "retry_n": 0}
    late = scheduler._build_wake_prompt({"minutes": 30, "note": note, "late_from": "12/25 20:41"})
    assert scheduler.parse_wake_prompt(late) == {"note": note, "retry_n": 0}
    retried = scheduler._build_wake_prompt({"minutes": 5, "note": note, "retry_n": 2, "retry_why": "配置坏了"})
    assert scheduler.parse_wake_prompt(retried) == {"note": note, "retry_n": 2}
    assert "配置坏了" in retried and "不要重复" in retried
    # 报错原文里恰好有同样的话，次数也不能读错
    odd = scheduler._build_wake_prompt({"minutes": 5, "note": note, "retry_n": 1, "retry_why": "这是第 9 次自动补跑"})
    assert scheduler.parse_wake_prompt(odd) == {"note": note, "retry_n": 1}
    # 不是唤醒 prompt：普通消息、话题历史里夹着上一次唤醒的原文
    assert scheduler.parse_wake_prompt("继续") is None
    assert scheduler.parse_wake_prompt("") is None
    assert scheduler.parse_wake_prompt("（话题历史）" * 10 + "\n" + plain) is None
    assert scheduler.parse_wake_prompt("@_user_1 " + plain) == {"note": note, "retry_n": 0}


def test_wake_retry_backs_off_then_gives_up(monkeypatch):
    loop = asyncio.new_event_loop()
    sched = _Sched()
    _state(monkeypatch, sched, {"spx": _Bot()}, loop)
    target = {
        "profile": "spx",
        "chat_id": "oc_x",
        "thread_id": "omt_patrol01",
        "anchor_message_id": "om_a",
        "user_id": "ou_u",
    }
    try:
        prompt = scheduler._build_wake_prompt({"minutes": 30, "note": "巡检一遍"})
        for attempt, minutes in enumerate(scheduler.WAKE_RETRY_DELAYS_MIN, start=1):
            res = scheduler.schedule_wake_retry(**target, prompt=prompt, why="RuntimeError: 配置  坏了\n第二行")
            assert res["ok"] is True and res["attempt"] == attempt and res["minutes"] == minutes
            rec = _store()[res["job_id"]]
            assert rec["note"] == "巡检一遍" and rec["minutes"] == minutes
            assert rec["retry_n"] == attempt and rec["retry_why"] == "RuntimeError: 配置 坏了 第二行"
            # 这条补跑到点后又没跑成：下一次从它自己的 prompt 里读出已经补过几次
            prompt = scheduler._build_wake_prompt(rec)
            assert f"第 {attempt} 次自动补跑" in scheduler._build_wake_announce(rec)
            scheduler._unpersist_wake(res["job_id"])
        res = scheduler.schedule_wake_retry(**target, prompt=prompt, why="还是不行")
        assert res["ok"] is False and res["gave_up"] is True
        assert len(sched.jobs) == len(scheduler.WAKE_RETRY_DELAYS_MIN)
        assert _store() == {}
    finally:
        loop.close()


def test_wake_retry_skips_when_thread_already_has_a_pending_wake(monkeypatch):
    """那一轮出错前可能已经自己排好了下一次唤醒，再排一条会变成两条接力链。"""
    loop = asyncio.new_event_loop()
    sched = _Sched()
    _state(monkeypatch, sched, {"spx": _Bot()}, loop)
    target = {
        "profile": "spx",
        "chat_id": "oc_x",
        "thread_id": "omt_patrol02",
        "anchor_message_id": "om_a",
        "user_id": "ou_u",
    }
    try:
        assert scheduler.schedule_wake(**target, minutes=30, note="下一轮")["ok"] is True
        prompt = scheduler._build_wake_prompt({"minutes": 30, "note": "这一轮"})
        res = scheduler.schedule_wake_retry(**target, prompt=prompt, why="x")
        assert res["ok"] is False and not res.get("gave_up")
        assert len(sched.jobs) == 1
        assert scheduler.schedule_wake_retry(**target, prompt="继续", why="x")["ok"] is False
    finally:
        loop.close()
