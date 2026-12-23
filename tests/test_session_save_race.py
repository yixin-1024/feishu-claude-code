"""sessions-*.json 的保存：后台线程和事件循环同时存，谁也不能把谁的那一次弄丢。

线上 2026-09 ~ 12 共 6 次 `FileNotFoundError: sessions-main.json.tmp -> sessions-main.json`：
后台摘要线程（runtime._summary_pass）直接调 store._save()，和事件循环里的 _save_async()
写的是同一个 <path>.tmp，先 replace 的把文件搬走，后 replace 的就抛错。抛在谁头上谁那件事
就丢了：派活 2 次（12-23 15:58 一条告警核查没起来）、唤醒 1 次、用户消息 1 次、摘要 2 次。
"""

import asyncio
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import session_store
from session_store import SessionStore


def _store(tmp_path, monkeypatch) -> SessionStore:
    monkeypatch.setattr(session_store, "SESSIONS_DIR", str(tmp_path))
    return SessionStore(profile="t")


def _leftover_tmp(tmp_path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp"))


def test_two_writers_at_once_do_not_share_a_temp_file(tmp_path, monkeypatch):
    """两个线程同时写同一个目标：都成功，落盘的是其中一份完整内容。"""
    target = str(tmp_path / "sessions-t.json")
    in_write = threading.Barrier(2, timeout=5)
    real_replace = os.replace

    def slow_replace(src, dst):
        # 两边都写完临时文件、都还没 replace：老代码在这一拍必有一方丢文件
        try:
            in_write.wait()
        except threading.BrokenBarrierError:
            pass
        return real_replace(src, dst)

    monkeypatch.setattr(session_store.os, "replace", slow_replace)
    payloads = [json.dumps({"who": "a", "pad": "x" * 50_000}),
                json.dumps({"who": "b", "pad": "y" * 80_000})]
    errors: list[BaseException] = []

    def write(p):
        try:
            session_store._write_atomic(target, p)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=write, args=(p,)) for p in payloads]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert errors == []
    with open(target, encoding="utf-8") as f:
        assert f.read() in payloads, "落盘的必须是某一方的完整内容，不能是两份混在一起"
    assert _leftover_tmp(tmp_path) == []


def test_failed_write_leaves_no_temp_file(tmp_path, monkeypatch):
    target = str(tmp_path / "sessions-t.json")
    with open(target, "w", encoding="utf-8") as f:
        f.write("{}")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(session_store.os, "replace", boom)
    try:
        session_store._write_atomic(target, '{"a":1}')
    except OSError:
        pass
    else:
        raise AssertionError("写失败要照常抛出来")
    assert _leftover_tmp(tmp_path) == []
    with open(target, encoding="utf-8") as f:
        assert f.read() == "{}", "原文件不能被碰"


def test_stale_temp_files_are_swept_at_startup(tmp_path, monkeypatch):
    """进程写到一半被杀留下的临时文件，下次启动清掉；刚写的（可能别的进程在用）不动。"""
    old = tmp_path / "sessions-t.json.123.456.tmp"
    old_archive = tmp_path / "sessions-t.archive.json.123.456.tmp"
    fresh = tmp_path / "sessions-t.json.789.1.tmp"
    other = tmp_path / "sessions-other.json.123.456.tmp"
    for p in (old, old_archive, fresh, other):
        p.write_text("{")
    two_hours_ago = time.time() - 7200
    for p in (old, old_archive, other):
        os.utime(p, (two_hours_ago, two_hours_ago))

    _store(tmp_path, monkeypatch)

    assert not old.exists() and not old_archive.exists()
    assert fresh.exists(), "一小时内的可能正有进程在写"
    assert other.exists(), "别的 profile 的文件不归这个 store 管"


def test_background_thread_save_runs_on_the_event_loop(tmp_path, monkeypatch):
    """后台线程的保存排到事件循环上：和 _save_async 走同一把锁，按先后顺序落盘。"""
    store = _store(tmp_path, monkeypatch)
    wrote_in: list[bool] = []
    real_write = session_store._write_atomic
    loop_thread: list[int] = []

    def spy(path, payload):
        wrote_in.append(threading.get_ident() == loop_thread[0])
        return real_write(path, payload)

    async def main():
        loop_thread.append(threading.get_ident())
        store._data["u"] = {"v": 1}
        await store._save_async()  # 让 store 认识这个事件循环
        monkeypatch.setattr(session_store, "_write_atomic", spy)
        dumped_in: list[int] = []
        real_dump = session_store._dump_compact

        def dump_spy(data):
            dumped_in.append(threading.get_ident())
            return real_dump(data)

        monkeypatch.setattr(session_store, "_dump_compact", dump_spy)

        def background():
            store._data["u"]["v"] = 2
            store.save_threadsafe()

        await asyncio.to_thread(background)
        return dumped_in

    dumped_in = asyncio.run(main())

    assert dumped_in == [loop_thread[0]], "序列化必须在事件循环线程里做（数据同时在被它改）"
    assert wrote_in == [False], "写盘照旧放到线程里，不卡事件循环"
    with open(store._sessions_file, encoding="utf-8") as f:
        assert json.load(f)["u"]["v"] == 2


def test_background_save_waits_its_turn_behind_a_running_save(tmp_path, monkeypatch):
    """事件循环的保存还没写完时，后台线程的保存排在它后面，最后落盘的是更新的那份。"""
    store = _store(tmp_path, monkeypatch)
    real_write = session_store._write_atomic
    order: list[int] = []
    first_started = threading.Event()
    release_first = threading.Event()

    def slow_write(path, payload):
        v = json.loads(payload)["u"]["v"]
        if v == 1:
            first_started.set()
            release_first.wait(5)
        order.append(v)
        return real_write(path, payload)

    async def main():
        store._data["u"] = {"v": 0}
        await store._save_async()
        monkeypatch.setattr(session_store, "_write_atomic", slow_write)

        store._data["u"]["v"] = 1
        first = asyncio.create_task(store._save_async())
        await asyncio.to_thread(first_started.wait, 5)

        def background():
            store._data["u"]["v"] = 2
            store.save_threadsafe()

        bg = asyncio.create_task(asyncio.to_thread(background))
        await asyncio.sleep(0.1)  # 后台那次已经排上队，卡在锁上
        assert order == [], "第一份还没写完，第二份不该先落盘"
        release_first.set()
        await asyncio.gather(first, bg)

    asyncio.run(main())

    assert order == [1, 2]
    with open(store._sessions_file, encoding="utf-8") as f:
        assert json.load(f)["u"]["v"] == 2


def test_save_threadsafe_before_any_loop_saves_directly(tmp_path, monkeypatch):
    """启动阶段事件循环还没跑过保存：直接存，不能卡住也不能报错。"""
    store = _store(tmp_path, monkeypatch)
    store._data["u"] = {"v": 7}
    store.save_threadsafe()
    with open(store._sessions_file, encoding="utf-8") as f:
        assert json.load(f)["u"]["v"] == 7


def test_save_threadsafe_called_on_the_loop_itself_does_not_deadlock(tmp_path, monkeypatch):
    """在事件循环线程里误调也不能死等自己。"""
    store = _store(tmp_path, monkeypatch)

    async def main():
        store._data["u"] = {"v": 1}
        await store._save_async()
        store._data["u"]["v"] = 3
        store.save_threadsafe(timeout=2)

    asyncio.run(main())
    with open(store._sessions_file, encoding="utf-8") as f:
        assert json.load(f)["u"]["v"] == 3


def test_save_threadsafe_after_the_loop_is_gone_saves_directly(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)

    async def main():
        store._data["u"] = {"v": 1}
        await store._save_async()

    asyncio.run(main())  # 这个循环已经关了
    store._data["u"]["v"] = 9
    store.save_threadsafe(timeout=2)
    with open(store._sessions_file, encoding="utf-8") as f:
        assert json.load(f)["u"]["v"] == 9
