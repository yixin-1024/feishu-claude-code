"""codex 的结果一到手就交回去，不等 app-server 那 2 秒退出；旧进程没退干净前不起同一会话的新进程。"""

import asyncio
import json
import os
import sys
import time

import pytest

import codex_runner
import process_exit
import run_host
from auto_continue import IncompleteTaskError
from relay import restarting
from run_control import ActiveRunRegistry, stop_run

FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_codex_app_server.py")
THREAD = "019a0000-0000-7000-8000-00000000cafe"
ANSWER = "The secret word was MAGENTA-42.\nPINEAPPLE"
DELAY = 1.0


@pytest.fixture(params=["hosted", "direct"])
def codex(request, tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_TRANSPORT", "app-server")
    monkeypatch.setenv("CODEX_AUTO_CONTINUE", "0")
    monkeypatch.delenv("CODEX_REASONING_EFFORT", raising=False)
    monkeypatch.setenv("CC_LARK_RUN_HOST", "codex" if request.param == "hosted" else "0")
    monkeypatch.setattr(codex_runner, "_on_rate_limits_pushed", lambda snap: None)
    log = tmp_path / "client.jsonl"
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"turns": [{"fixture": "turn_resume_recall.json"}]}))
    monkeypatch.setenv("FAKE_CODEX_SCENARIO", str(scenario))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_EXIT_DELAY", str(DELAY))
    binary = tmp_path / "codex"
    binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{FAKE}" "$@"\n')
    binary.chmod(0o755)

    async def run(message="go", **kw):
        return await codex_runner.run_codex(message=message, codex_bin=str(binary), cwd=str(tmp_path), **kw)

    def methods():
        return [json.loads(line)["msg"].get("method") for line in log.read_text().splitlines()]

    run.methods = methods
    run.scenario = lambda s: scenario.write_text(json.dumps(s))
    return run


def _host_dirs():
    root = run_host.root_dir()
    return os.listdir(root) if os.path.isdir(root) else []


async def test_result_comes_back_before_the_process_exits(codex):
    said = []
    procs = []
    text, thread_id, _ = await codex(
        on_text_chunk=lambda c: said.append(time.monotonic()), on_process_start=procs.append
    )
    assert time.monotonic() - said[-1] < DELAY / 2
    assert text == ANSWER and thread_id == THREAD
    assert "__exit__" not in codex.methods()
    real, stand_in = procs
    assert real.returncode is None and stand_in.returncode == 0
    await process_exit.wait_gone(thread_id)
    assert real.returncode == 0
    assert codex.methods()[-1] == "__exit__"
    assert _host_dirs() == []
    assert process_exit._LEAVING == {}


async def test_next_turn_of_the_same_session_waits_for_the_old_process(codex):
    _, thread_id, _ = await codex()
    await codex(session_id=thread_id)
    methods = codex.methods()
    second_start = [i for i, m in enumerate(methods) if m == "initialize"][1]
    assert methods.index("__exit__") < second_start, "旧进程没退，新的就起来了"
    await process_exit.wait_gone(thread_id)


async def test_other_sessions_do_not_wait(codex):
    await codex()
    t = time.monotonic()
    await process_exit.wait_gone("another")
    await process_exit.wait_gone(None)
    assert time.monotonic() - t < 0.05
    await process_exit.wait_gone(THREAD)


async def test_cancelling_the_waiting_turn_does_not_cancel_the_cleanup(codex):
    _, thread_id, _ = await codex()
    waiter = asyncio.create_task(process_exit.wait_gone(thread_id))
    await asyncio.sleep(0.05)
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    await process_exit.wait_gone(thread_id)
    assert codex.methods()[-1] == "__exit__"
    assert _host_dirs() == []


async def test_stop_and_restart_see_a_finished_task_while_it_exits(codex):
    """收尾发卡片的时候进程还活着：/restart 不能当成接不了的任务去打断，/stop 不用再杀它。"""
    registry = ActiveRunRegistry()
    run = registry.start_run("ou", "oc", "om_card")
    procs = []

    def attach(proc):
        procs.append(proc)
        registry.attach_process("ou", "oc", proc)

    await codex(on_process_start=attach)
    assert procs[0].returncode is None
    assert restarting._hot_classify(None, run) == "wait"
    t = time.monotonic()
    assert await stop_run(registry, "ou", "oc")
    assert time.monotonic() - t < DELAY / 2
    await process_exit.wait_gone(THREAD)
    assert procs[0].returncode == 0, "让它自己退，没被杀"


async def test_stop_mid_turn_still_waits_for_the_exit(codex):
    codex.scenario({"turns": [{"frames": [{"__wait__": "interrupt"}]}]})
    inputs, procs = [], []

    def ready(ri):
        inputs.append(ri)
        asyncio.get_running_loop().call_later(0.2, lambda: asyncio.ensure_future(ri.stop()))

    await codex(on_input_ready=ready, on_process_start=procs.append)
    assert len(procs) == 1 and procs[0].returncode is not None
    assert process_exit._LEAVING == {} and _host_dirs() == []


async def test_failed_turn_still_waits_for_the_exit(codex):
    turn = {"id": "$TURN", "items": [], "status": "interrupted", "error": None}
    codex.scenario(
        {"turns": [{"frames": [{"method": "turn/completed", "params": {"threadId": "$THREAD", "turn": turn}}]}]}
    )
    with pytest.raises(IncompleteTaskError):
        await codex()
    assert codex.methods()[-1] == "__exit__"
    assert process_exit._LEAVING == {}


async def test_process_that_never_exits_is_killed_in_the_background(codex, monkeypatch):
    monkeypatch.setenv("FAKE_CODEX_EXIT_DELAY", "60")
    import codex_app_server

    real = codex_app_server._shutdown
    monkeypatch.setattr(codex_app_server, "_shutdown", lambda proc, conn: real(proc, conn, grace=0.2))
    procs = []
    _, thread_id, _ = await codex(on_process_start=procs.append)
    await process_exit.wait_gone(thread_id)
    assert procs[0].returncode not in (None, 0)
    assert _host_dirs() == []
