"""会话改动先追加日志、隔几分钟才整份写盘：进程随时没了都不能丢数据。"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading

import pytest

import hot_restart
import session_store
from session_journal import SNAPSHOT_KEY
from session_store import SHARED_THREAD_UID, SessionStore

CHAT = "oc_a:omt_1"
OTHER = "oc_a:omt_2"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _store() -> SessionStore:
    return SessionStore(profile="t", shared_thread_sessions=True)


def _main(store) -> dict:
    try:
        with open(store._sessions_file, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _journal_rows(store) -> list:
    try:
        with open(store._journal.path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


@pytest.fixture
def writes(monkeypatch):
    """记下主文件被整份写了几次。"""
    seen = []
    real = session_store._write_atomic

    def spy(path, payload):
        if path.endswith(".json"):
            seen.append(path)
        real(path, payload)

    monkeypatch.setattr(session_store, "_write_atomic", spy)
    return seen


async def test_a_turn_does_not_rewrite_the_whole_file(writes):
    store = _store()
    await store.set_last_seen("ou", CHAT, "om_1")
    await store.set_peer_seen("ou", CHAT, {"p": 1.0})
    await store.on_claude_response("ou", CHAT, "sid-1", "你好")
    await store.set_effort("ou", OTHER, "high")
    assert writes == []
    # 每一步返回时，刚起的进程就能看到
    again = _store()
    cur = await again.get_current_raw("ou", CHAT)
    assert (cur["session_id"], cur["last_seen_message_id"], cur["peer_seen"]) == ("sid-1", "om_1", {"p": 1.0})
    assert (await again.get_current_raw("ou", OTHER))["effort_override"] == "high"


async def test_every_chat_setter_is_durable_on_return():
    """逐个会话级改动：返回那一刻从磁盘重开，看到的要和内存里一样。"""
    store = _store()
    steps = [
        lambda: store.get_current_raw("ou", CHAT),
        lambda: store.on_claude_response("ou", CHAT, "s1", "a", {"input_tokens": 3}),
        lambda: store.on_claude_response("ou", CHAT, "s2", "b"),
        lambda: store.set_model_override("ou", CHAT, "opus"),
        lambda: store.set_effort("ou", CHAT, "max"),
        lambda: store.set_permission_mode("ou", CHAT, "plan"),
        lambda: store.set_cwd("ou", CHAT, "/tmp", "w"),
        lambda: store.resume_session("ou", CHAT, "s1"),
        lambda: store.set_model("ou", CHAT, "sonnet"),
        lambda: store.handover_session("ou", CHAT, "s9", cwd="/var"),
        lambda: store.set_runner("ou", CHAT, "pi"),
        lambda: store.new_session("ou", CHAT),
        lambda: store.reset_current_to_defaults("ou", CHAT),
        lambda: store.on_claude_response("ou", "ou", "private-sid", "私聊"),
    ]
    for i, step in enumerate(steps):
        await step()
        assert _store()._data == store._data, f"第 {i} 步没落盘"


async def test_checkpoint_folds_the_journal_into_the_main_file(monkeypatch, writes):
    monkeypatch.setattr(session_store, "CHECKPOINT_SEC", 0.05)
    store = _store()
    for i in range(20):
        await store.set_last_seen("ou", CHAT, f"om_{i}")
    async with asyncio.timeout(5):
        while not writes or os.path.exists(store._journal.path):
            await asyncio.sleep(0.01)
    assert len(writes) == 1, "20 次改动合成一次整份写"
    assert _main(store)[SHARED_THREAD_UID][CHAT]["current"]["last_seen_message_id"] == "om_19"
    # 写完之后再改，照样有下一次
    await store.set_last_seen("ou", CHAT, "om_x")
    async with asyncio.timeout(5):
        while len(writes) < 2:
            await asyncio.sleep(0.01)


async def test_changes_made_while_the_checkpoint_is_writing_survive(monkeypatch):
    store = _store()
    await store.set_last_seen("ou", CHAT, "om_old")
    real, started, release = session_store._write_atomic, threading.Event(), threading.Event()

    def slow(path, payload):
        if path == store._sessions_file:
            started.set()
            release.wait(5)
        real(path, payload)

    monkeypatch.setattr(session_store, "_write_atomic", slow)
    task = asyncio.create_task(store._save_async())
    await asyncio.to_thread(started.wait, 5)
    await store.set_last_seen("ou", CHAT, "om_new")  # 不等那次整份写
    release.set()
    await task
    assert _main(store)[SHARED_THREAD_UID][CHAT]["current"]["last_seen_message_id"] == "om_old"
    assert len(_journal_rows(store)) == 1
    assert (await _store().get_current_raw("ou", CHAT))["last_seen_message_id"] == "om_new"


async def test_killed_between_main_file_and_journal_cleanup_keeps_the_newer_data(monkeypatch):
    """主文件写好、日志还没清就被杀：旧日志不能把更新的数据盖回去。"""
    store = _store()
    await store.set_last_seen("ou", CHAT, "om_journaled")
    store._data[SHARED_THREAD_UID][CHAT]["current"]["last_seen_message_id"] = "om_newer"
    monkeypatch.setattr(store._journal, "trim", lambda *a: None)
    await store._save_async()
    assert _journal_rows(store), "日志还在"
    assert (await _store().get_current_raw("ou", CHAT))["last_seen_message_id"] == "om_newer"


async def test_failed_checkpoint_keeps_the_journal_and_retries(monkeypatch):
    monkeypatch.setattr(session_store, "CHECKPOINT_SEC", 0.02)
    store = _store()
    real, fails = session_store._write_atomic, [2]

    def flaky(path, payload):
        if path == store._sessions_file and fails[0]:
            fails[0] -= 1
            raise OSError("disk full")
        real(path, payload)

    monkeypatch.setattr(session_store, "_write_atomic", flaky)
    await store.set_last_seen("ou", CHAT, "om_1")
    async with asyncio.timeout(5):
        while os.path.exists(store._journal.path):
            assert (await _store().get_current_raw("ou", CHAT))["last_seen_message_id"] == "om_1"
            await asyncio.sleep(0.01)
    assert fails == [0]
    assert _main(store)[SHARED_THREAD_UID][CHAT]["current"]["last_seen_message_id"] == "om_1"


async def test_journal_not_writable_falls_back_to_a_full_save(monkeypatch, writes):
    store = _store()
    monkeypatch.setattr(store._journal, "append", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    await store.set_last_seen("ou", CHAT, "om_1")
    assert _main(store)[SHARED_THREAD_UID][CHAT]["current"]["last_seen_message_id"] == "om_1"
    assert len(writes) >= 1


async def test_line_cut_short_by_a_crash_does_not_hurt_its_neighbours():
    store = _store()
    await store.set_last_seen("ou", CHAT, "om_1")
    with open(store._journal.path, "ab") as f:
        f.write('[99,"__thread__","oc_a:omt_1",{"cur半'.encode()[:-1])
    second = _store()
    assert (await second.get_current_raw("ou", CHAT))["last_seen_message_id"] == "om_1"
    await second.set_last_seen("ou", CHAT, "om_2")
    assert (await _store().get_current_raw("ou", CHAT))["last_seen_message_id"] == "om_2"


async def test_opening_a_store_does_not_touch_the_files():
    """排障脚本开一个同名 store 看数据，不能动线上进程正在写的日志。"""
    store = _store()
    await store.set_last_seen("ou", CHAT, "om_1")
    before = os.stat(store._journal.path)
    _store()
    after = os.stat(store._journal.path)
    assert (before.st_ino, before.st_size, before.st_mtime_ns) == (after.st_ino, after.st_size, after.st_mtime_ns)
    await store.set_last_seen("ou", CHAT, "om_2")
    assert (await _store().get_current_raw("ou", CHAT))["last_seen_message_id"] == "om_2"


async def test_journal_is_ignored_after_an_older_version_wrote_the_main_file():
    """退回不认识日志的老版本跑过一阵再升上来：以它写的主文件为准。"""
    store = _store()
    await store._save_async()
    await store.set_last_seen("ou", CHAT, "om_stale")
    old = _main(store)  # 老版本把序号那一项原样带着写回
    old.setdefault(SHARED_THREAD_UID, {})[CHAT] = {"current": {"last_seen_message_id": "om_by_old"}, "history": []}
    session_store._write_atomic(store._sessions_file, json.dumps(old))
    past = os.path.getmtime(store._sessions_file) - 3600
    os.utime(store._journal.path, (past, past))
    again = _store()
    assert (await again.get_current_raw("ou", CHAT))["last_seen_message_id"] == "om_by_old"
    await again.set_last_seen("ou", CHAT, "om_after")
    assert (await _store().get_current_raw("ou", CHAT))["last_seen_message_id"] == "om_after"


async def test_changes_beyond_one_chat_still_save_everything(writes):
    store = _store()
    await store.save_workspace("ou", "w", "/tmp")
    assert len(writes) == 1
    await store.set_cwd("ou", CHAT, "/tmp", "w")
    assert len(writes) == 1
    await store.delete_workspace("ou", "w")
    assert len(writes) == 2
    assert _store()._data == store._data
    assert SNAPSHOT_KEY in _main(store) and SNAPSHOT_KEY not in store._data


async def test_adopting_a_thread_saves_the_moved_summaries_too():
    legacy = SessionStore(profile="t", shared_thread_sessions=False)
    await legacy.on_claude_response("ou", CHAT, "s1", "hi")
    legacy._user("ou").setdefault("summaries", {})["s1"] = "标题"
    await legacy._save_async()
    store = _store()
    await store.get_current_raw("ou", CHAT)
    assert _store().get_summary(SHARED_THREAD_UID, "s1") == "标题"


async def test_restored_archive_thread_is_journaled(monkeypatch):
    monkeypatch.setattr(session_store, "THREAD_ARCHIVE_DAYS", 30)
    entry = {"current": {"session_id": "s-old", "runner": "claude", "started_at": "2020-01-01T00:00:00"}, "history": []}
    base = _store()
    with open(base._sessions_file, "w") as f:
        json.dump({SHARED_THREAD_UID: {CHAT: entry}}, f)
    store = _store()
    assert CHAT not in dict(store._data[SHARED_THREAD_UID])
    await store.set_last_seen("ou", CHAT, "om_1")
    cur = await _store().get_current_raw("ou", CHAT)
    assert (cur["session_id"], cur["last_seen_message_id"]) == ("s-old", "om_1")


async def test_interval_zero_restores_full_saves(monkeypatch, writes):
    monkeypatch.setattr(session_store, "CHECKPOINT_SEC", 0)
    store = _store()
    await store.set_last_seen("ou", CHAT, "om_1")
    await store.set_last_seen("ou", CHAT, "om_2")
    assert len(writes) >= 2 and not os.path.exists(store._journal.path)


# ── 换代码 / 被杀 ────────────────────────────────────────────


async def test_hot_restart_flushes_before_exec(monkeypatch):
    store = _store()
    await store.set_last_seen("ou", CHAT, "om_1")
    at_exec = []
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    monkeypatch.setattr(
        hot_restart.os, "execv", lambda *a: at_exec.append((_main(store), os.path.exists(store._journal.path)))
    )
    monkeypatch.setenv(hot_restart.ENV_HANDOFF, "")
    hot_restart.exec_self("x", session_store.flush_all)
    [(main, journal_left)] = at_exec
    assert main[SHARED_THREAD_UID][CHAT]["current"]["last_seen_message_id"] == "om_1"
    assert not journal_left


async def test_flush_is_not_overwritten_by_a_checkpoint_already_on_its_way(monkeypatch):
    """线程里那份旧快照还没写完就要换代码：最后留在磁盘上的必须是新的。"""
    store = _store()
    await store.set_last_seen("ou", CHAT, "om_old")
    real, started, release = session_store._write_atomic, threading.Event(), threading.Event()

    def slow(path, payload):
        if path == store._sessions_file and not started.is_set():
            started.set()
            release.wait(5)
        real(path, payload)

    monkeypatch.setattr(session_store, "_write_atomic", slow)
    task = asyncio.create_task(store._save_async())
    await asyncio.to_thread(started.wait, 5)
    await store.set_last_seen("ou", CHAT, "om_new")
    threading.Timer(0.05, release.set).start()
    store.flush()
    await task
    assert _main(store)[SHARED_THREAD_UID][CHAT]["current"]["last_seen_message_id"] == "om_new"


async def test_flush_all_goes_on_after_one_store_fails(monkeypatch):
    bad, good = _store(), SessionStore(profile="u", shared_thread_sessions=True)
    await good.set_last_seen("ou", CHAT, "om_1")
    monkeypatch.setattr(bad, "flush", lambda: (_ for _ in ()).throw(OSError("x")))
    session_store.flush_all()
    assert CHAT in _main(good)[SHARED_THREAD_UID]


@pytest.mark.parametrize("how", ["SIGKILL", "SIGTERM", "os._exit"])
def test_process_death_loses_nothing(tmp_path, how):
    """真进程一直在改，整份写盘也在不停地跑，中途直接弄死：报告过「存好了」的一条不少。"""
    script = tmp_path / "w.py"
    script.write_text(
        textwrap.dedent(f"""
        import asyncio, os, sys
        sys.path.insert(0, {ROOT!r})
        import session_store
        session_store.SESSIONS_DIR = {str(tmp_path)!r}
        session_store.THREAD_ARCHIVE_DAYS = 0
        session_store.CHECKPOINT_SEC = 0.01
        async def main():
            s = session_store.SessionStore(profile="k", shared_thread_sessions=True)
            s._user("pad")["summaries"] = {{str(i): "x" * 200 for i in range(3000)}}
            i = 0
            while True:
                i += 1
                await s.on_claude_response("ou", f"oc:omt_{{i % 7}}", f"sid-{{i}}", "hi")
                print(i, flush=True)
                if {how!r} == "os._exit" and i == 400:
                    os._exit(0)
        asyncio.run(main())
        """)
    )
    p = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    saved = 0
    for line in p.stdout:
        saved = int(line)
        if saved == 400 and how != "os._exit":
            p.send_signal(getattr(signal, how))
    p.wait(10)
    assert saved >= 400
    store = SessionStore(profile="k", shared_thread_sessions=True)
    bucket = dict(store._data[SHARED_THREAD_UID])
    got = {k: int(v["current"]["session_id"].split("-")[1]) for k, v in bucket.items()}
    for i in range(saved - 6, saved + 1):
        assert got[f"oc:omt_{i % 7}"] >= i
