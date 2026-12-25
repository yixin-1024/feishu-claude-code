"""热重启（run_host.py 托管壳 + hot_restart.py + 各 runner 的 adopt）测试。

端到端那几个是真进程：假 claude / 假 codex app-server / 假 agy 经托管壳起来，
「旧 bot」是一个驱动子进程——拿到交接包后 os._exit(0)，和 execve 一样不跑任何
清理；然后本进程当「新 bot」拿交接包接管，检查卡片文字既不丢也不重复、进程只起了一次。
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test_app_id")
os.environ.setdefault("FEISHU_APP_SECRET", "test_app_secret")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import hot_restart
import process_exit
import resume_store
import run_host

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # 僵尸也算死
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


async def _until(pred, timeout=10.0, step=0.05):
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError("等待超时")
        await asyncio.sleep(step)


# ── run_host ─────────────────────────────────────────────────────────────

ECHO = textwrap.dedent("""
    import sys
    print("ready", flush=True)
    for line in sys.stdin:
        print("echo:" + line.strip(), flush=True)
    sys.stderr.write("bye\\n")
    sys.exit(3)
""")


async def test_run_host_survives_detach_and_reattach(tmp_path):
    hp = await run_host.spawn([sys.executable, "-c", ECHO], cwd=str(tmp_path), env=None, kind="claude")
    assert os.getpgid(hp.pid) == hp.pid  # runner 自己是组长（stop_run 按组杀）
    assert await hp.stdout.readline() == b"ready\n"
    hp.stdin.write(b"one\n")
    await hp.stdin.drain()
    assert await hp.stdout.readline() == b"echo:one\n"
    off = hp.stdout.offset
    hp.detach()  # 旧 bot 走了：不关 stdin，子进程照跑

    state = run_host.inspect(hp.dir)
    assert state == "running"
    hp2 = await run_host.attach(hp.dir, "claude")
    assert await hp2.stdout.readline() == b"ready\n"  # 接管从头读
    assert await hp2.stdout.readline() == b"echo:one\n"
    assert hp2.stdout.offset == off
    hp2.stdin.write(b"two\n")
    await hp2.stdin.drain()
    assert await hp2.stdout.readline() == b"echo:two\n"
    hp2.stdin.close()
    assert await hp2.stdout.readline() == b""
    assert await asyncio.wait_for(hp2.wait(), 5) == 3
    assert b"bye" in await hp2.stderr.read()
    ops = [json.loads(x) for x in open(os.path.join(hp.dir, "in.jsonl"))]
    assert [o.get("op") for o in ops] == ["write", "write", "close"]
    assert run_host.inspect(hp.dir) == "exited"
    hp2.cleanup()
    assert not os.path.exists(hp.dir)


async def test_run_host_killed_shell_reports_sigkill(tmp_path):
    hp = await run_host.spawn(
        [sys.executable, "-c", "import time; time.sleep(60)"], cwd=str(tmp_path), env=None, kind="agy", stdin=False
    )
    try:
        assert hp.returncode is None
        os.kill(hp.host_pid, signal.SIGKILL)
        await _until(lambda: not _alive(hp.host_pid), 5)
        hp._last_host_check = 0
        assert hp.returncode == -signal.SIGKILL
        assert run_host.inspect(hp.dir) == "gone"
    finally:
        try:
            os.killpg(hp.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


async def test_sweep_kills_unclaimed_hosts_and_keeps_claimed(tmp_path):
    cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
    keep = await run_host.spawn(cmd, cwd=str(tmp_path), env=None, kind="claude", stdin=False)
    drop = await run_host.spawn(cmd, cwd=str(tmp_path), env=None, kind="codex", stdin=False)
    try:
        done = run_host.sweep(keep={keep.dir})
        assert done == [drop.dir]
        assert not os.path.exists(drop.dir)
        await _until(lambda: not _alive(drop.pid), 5)
        assert _alive(keep.pid) and os.path.exists(keep.dir)
    finally:
        for hp in (keep, drop):
            try:
                os.killpg(hp.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_run_host_enabled_switch(monkeypatch):
    monkeypatch.setenv("CC_LARK_RUN_HOST", "0")
    assert not run_host.enabled("claude")
    monkeypatch.setenv("CC_LARK_RUN_HOST", "claude,agy")
    assert run_host.enabled("claude") and run_host.enabled("agy")
    assert not run_host.enabled("codex")
    monkeypatch.delenv("CC_LARK_RUN_HOST")
    assert all(run_host.enabled(k) for k in ("claude", "codex", "agy", "pi"))
    assert not run_host.enabled("grok")


# ── hot_restart ──────────────────────────────────────────────────────────


def test_handoff_is_taken_once(tmp_path):
    path = str(tmp_path / "h.json")
    hot_restart.write_handoff([{"profile": "main", "x": 1}, "junk"], path)
    assert hot_restart.take_handoff(path) == [{"profile": "main", "x": 1}]
    assert not os.path.exists(path) and os.path.exists(path + ".taken")
    assert hot_restart.take_handoff(path) == []
    assert hot_restart.take_handoff("") == []


def test_preflight_blocks_broken_code(monkeypatch):
    monkeypatch.setenv("CC_LARK_RESTART_PREFLIGHT", "1")
    monkeypatch.setattr(hot_restart, "_PREFLIGHT_MODULES", ("json",))
    assert hot_restart.preflight() == (True, "")
    monkeypatch.setattr(hot_restart, "_PREFLIGHT_MODULES", ("json", "no_such_module_cc_lark"))
    ok, err = hot_restart.preflight()
    assert not ok and "no_such_module_cc_lark" in err
    monkeypatch.setenv("CC_LARK_RESTART_PREFLIGHT", "0")
    assert hot_restart.preflight() == (True, "")


def test_exec_self_refuses_under_pytest():
    with pytest.raises(RuntimeError):
        hot_restart.exec_self("/nonexistent")
    assert hot_restart.ENV_HANDOFF not in os.environ


def test_resume_store_adopted_keys():
    resume_store.mark_adopted({"k1"})
    assert resume_store.is_adopted("k1")
    assert not resume_store.is_adopted("k2")


# ── 输入端状态往返 ────────────────────────────────────────────────────────


class _Stdin:
    def __init__(self):
        self.closed_marked = False

    def mark_closed(self):
        self.closed_marked = True

    def is_closing(self):
        return self.closed_marked


class _Proc:
    returncode = None

    def __init__(self):
        self.stdin = _Stdin()


def test_claude_run_input_state_roundtrip():
    from claude_runner import RunInput

    async def go():
        ri = RunInput(_Proc())
        ri._first_uid = "u1"
        ri._outstanding = {"u2": "补一句"}
        ri._started = {"u1", "u2"}
        ri._idle, ri._queued, ri.preempting = True, 1, True
        st = json.loads(json.dumps(ri.to_state()))
        proc2 = _Proc()
        ri2 = RunInput.from_state(proc2, st)
        assert ri2.to_state() == ri.to_state()
        assert not proc2.stdin.closed_marked
        st["closed"] = True
        proc3 = _Proc()
        assert RunInput.from_state(proc3, st)._closed and proc3.stdin.closed_marked

    asyncio.run(go())


def test_codex_run_input_state_roundtrip():
    from codex_app_server import CodexRunInput

    async def go():
        ri = CodexRunInput(object(), "th")
        ri.turn_id = "t1"
        ri._steered = {"c1": "改成这样"}
        ri._queued = [("c2", "再加一条")]
        ri.pending_now = ("c3", "立刻")
        st = json.loads(json.dumps(ri.to_state()))
        ri2 = CodexRunInput.from_state(object(), st)
        assert ri2.to_state() == ri.to_state()
        assert not ri2._turn_ended.is_set()

    asyncio.run(go())


# ── 端到端：旧 bot 硬退出，新 bot 接管 ──────────────────────────────────────

FAKE_CLAUDE = textwrap.dedent("""
    import json, os, sys, time
    open(os.environ["FAKE_LAUNCH_LOG"], "a").write(json.dumps(sys.argv[1:]) + "\\n")
    N, D = int(os.environ.get("FAKE_N", "10")), float(os.environ.get("FAKE_DELAY", "0.1"))
    def out(o):
        sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
    out({"type": "system", "subtype": "init", "session_id": "sid_hot"})
    first = sys.stdin.readline()
    try:
        msg = json.loads(first)
    except ValueError:
        msg = None
    stream = isinstance(msg, dict) and msg.get("type") == "user"
    uid = msg.get("uuid", "") if stream else ""
    if not stream:
        sys.stdin.read()
    else:
        out({"type": "command_lifecycle", "command_uuid": uid, "state": "started"})
    text = ""
    for i in range(N):
        text += f"c{i} "
        out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": f"c{i} "}}})
        time.sleep(D)
    out({"type": "result", "subtype": "success", "is_error": False, "session_id": "sid_hot",
         "result": text, "user_message_uuids": [uid] if uid else [], "queued_turn_count": 0,
         "terminal_reason": "completed"})
    if stream:
        out({"type": "command_lifecycle", "command_uuid": uid, "state": "completed"})
        for _ in sys.stdin:
            pass
""")

FAKE_AGY = textwrap.dedent("""
    import json, os, sys, time
    open(os.environ["FAKE_LAUNCH_LOG"], "a").write(json.dumps(sys.argv[1:]) + "\\n")
    CID = "agy-conv-1"
    D = float(os.environ.get("FAKE_DELAY", "0.1"))
    def out(o):
        sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
    if "--conversation" in sys.argv:
        pieces = ["second ", "pass\\n", os.environ.get("FAKE_SENTINEL", "")]
    else:
        pieces = [f"a{i} " for i in range(10)]
    text = ""
    for i, p in enumerate(pieces):
        text += p
        out({"event": "step_update", "step_update": {"conversation_id": CID, "step_index": 2,
             "state": "ACTIVE", "step_type": "agent_response", "text_delta": p}})
        time.sleep(D)
    out({"event": "result", "result": {"conversation_id": CID, "status": "SUCCESS",
         "response": text, "duration_seconds": 1.0, "num_turns": 1,
         "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}})
""")

DRIVER = textwrap.dedent("""
    import asyncio, json, os, sys
    sys.path.insert(0, os.environ["REPO"])
    KIND, SNAP, MIN = sys.argv[1], sys.argv[2], int(sys.argv[3])
    chunks, procs = [], []

    async def watcher():
        while True:
            await asyncio.sleep(0.01)
            if len(chunks) >= MIN and procs:
                fn = getattr(procs[-1], "hot_snapshot", None)
                snap = fn() if callable(fn) else None
                if snap:
                    with open(SNAP, "w") as f:
                        json.dump({"runner": snap, "chunks": chunks}, f)
                    os._exit(0)  # 和 execve 一样：不跑任何 finally / 清理

    async def main():
        asyncio.get_running_loop().create_task(watcher())
        kw = dict(message="go", cwd=os.environ["WORK"], on_text_chunk=chunks.append,
                  on_process_start=procs.append)
        if KIND == "claude":
            import claude_runner
            claude_runner.CLAUDE_CLI = os.environ["FAKE_BIN"]
            await claude_runner._run_claude_print(**kw)
        elif KIND == "codex":
            import codex_runner
            codex_runner._on_rate_limits_pushed = lambda snap: None
            await codex_runner.run_codex(codex_bin=os.environ["FAKE_BIN"], **kw)
        elif KIND == "pi":
            import pi_runner
            await pi_runner.run_pi(pi_bin=os.environ["FAKE_BIN"], model="google/gemini-3.8-flash", **kw)
        else:
            import agy_runner
            for n in ("ensure_model_provider", "ensure_cc_lark_mcp", "ensure_bot_home"):
                setattr(agy_runner, n, lambda *a, **k: False)
            await agy_runner.run_agy(agy_bin=os.environ["FAKE_BIN"], **kw)
        os._exit(7)  # 没等到交接就跑完了

    asyncio.run(main())
""")


@pytest.fixture
def e2e(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_LARK_RUN_HOST", "claude,codex,agy,pi")
    monkeypatch.setenv("REPO", REPO)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("WORK", str(work))
    launch_log = tmp_path / "launches.jsonl"
    monkeypatch.setenv("FAKE_LAUNCH_LOG", str(launch_log))
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)

    def old_bot(kind: str, fake_bin: str, min_chunks: int = 3) -> dict:
        snap = tmp_path / f"snap-{kind}.json"
        env = dict(os.environ, FAKE_BIN=fake_bin)
        r = subprocess.run(
            [sys.executable, str(driver), kind, str(snap), str(min_chunks)],
            env=env,
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert r.returncode == 0, f"旧 bot 没交接成功 rc={r.returncode}\\n{r.stdout}\\n{r.stderr}"
        return json.loads(snap.read_text())

    def launches() -> list:
        if not launch_log.exists():
            return []
        return [json.loads(x) for x in launch_log.read_text().splitlines() if x.strip()]

    def host_dirs() -> list:
        root = run_host.root_dir()
        return os.listdir(root) if os.path.isdir(root) else []

    old_bot.launches = launches
    old_bot.host_dirs = host_dirs
    old_bot.work = str(work)
    old_bot.tmp = tmp_path
    return old_bot


def _write_exe(path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o755)
    return str(path)


@pytest.mark.parametrize("stream_input", ["1", "0"])
async def test_claude_task_survives_hot_restart(e2e, monkeypatch, stream_input):
    import claude_runner

    monkeypatch.setenv("CLAUDE_PRINT_STREAM_INPUT", stream_input)
    fake = _write_exe(e2e.tmp / "fake-claude.py", FAKE_CLAUDE)
    monkeypatch.setattr(claude_runner, "CLAUDE_CLI", fake)

    handoff = e2e("claude", fake)
    runner = handoff["runner"]
    assert runner["kind"] == "claude" and runner["stream_input"] is (stream_input == "1")
    before = "".join(handoff["chunks"])
    assert before and before != "".join(f"c{i} " for i in range(10))  # 确实是半路交接

    after, procs = [], []
    text, sid, fresh = await asyncio.wait_for(
        claude_runner.run_claude(
            message="go", cwd=e2e.work, on_text_chunk=after.append, on_process_start=procs.append, adopt=runner
        ),
        30,
    )

    full = "".join(f"c{i} " for i in range(10))
    assert before + "".join(after) == full  # 卡片文字不丢、不重复
    assert text == full.strip() and sid == "sid_hot" and fresh is False
    assert len(e2e.launches()) == 1  # claude 只起过一次：任务没被打断重跑
    assert procs and procs[0].returncode == 0
    assert e2e.host_dirs() == []  # 跑完托管目录收掉


async def test_codex_task_survives_hot_restart(e2e, monkeypatch):
    import codex_runner

    monkeypatch.setenv("CODEX_TRANSPORT", "app-server")
    monkeypatch.setenv("CODEX_AUTO_CONTINUE", "0")
    monkeypatch.delenv("CODEX_REASONING_EFFORT", raising=False)
    monkeypatch.setattr(codex_runner, "_on_rate_limits_pushed", lambda snap: None)
    fixture = os.path.join(REPO, "tests", "fixtures", "codex_app_server", "turn_resume_recall.json")
    frames = []
    for fr in json.load(open(fixture)):
        frames.append(fr)
        if fr.get("method") == "item/agentMessage/delta":
            frames.append({"__sleep__": 0.08})
    scenario = e2e.tmp / "scenario.json"
    scenario.write_text(json.dumps({"turns": [{"frames": frames}]}))
    client_log = e2e.tmp / "client.jsonl"
    monkeypatch.setenv("FAKE_CODEX_SCENARIO", str(scenario))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(client_log))
    fake_server = os.path.join(REPO, "tests", "fake_codex_app_server.py")
    wrapper = e2e.tmp / "codex"
    wrapper.write_text(
        f'#!/bin/sh\necho \'["codex"]\' >> "$FAKE_LAUNCH_LOG"\nexec "{sys.executable}" -I "{fake_server}" "$@"\n'
    )
    wrapper.chmod(0o755)

    handoff = e2e("codex", str(wrapper))
    runner = handoff["runner"]
    assert runner["kind"] == "codex" and runner["run_input"]["turn_id"]
    before = "".join(handoff["chunks"])
    answer = "The secret word was MAGENTA-42.\nPINEAPPLE"
    assert before and before != answer

    after = []
    text, thread_id, fresh = await asyncio.wait_for(
        codex_runner.run_codex(
            message="go", cwd=e2e.work, codex_bin=str(wrapper), on_text_chunk=after.append, adopt=runner
        ),
        30,
    )

    assert before + "".join(after) == answer
    assert text == answer
    assert thread_id == "019a0000-0000-7000-8000-00000000cafe" and fresh is False
    assert len(e2e.launches()) == 1
    msgs = [json.loads(x)["msg"] for x in client_log.read_text().splitlines()]
    assert sum(1 for m in msgs if m.get("method") == "turn/start") == 1  # 没重发 turn
    ids = [m["id"] for m in msgs if "id" in m and "method" in m]
    assert len(ids) == len(set(ids))  # 接管后请求 id 接着涨，不撞号
    await process_exit.wait_gone(thread_id)
    assert e2e.host_dirs() == []


FAKE_PI = textwrap.dedent("""
    import json, os, sys, threading, time
    open(os.environ["FAKE_LAUNCH_LOG"], "a").write(json.dumps(sys.argv[1:]) + "\\n")
    D = float(os.environ.get("FAKE_DELAY", "0.1"))
    lock, queue = threading.Lock(), []
    def out(o):
        with lock:
            sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
    def say(text, pieces):
        out({"type": "message_start", "message": {"role": "user", "content": [{"type": "text", "text": text}]}})
        out({"type": "message_start", "message": {"role": "assistant", "content": []}})
        for p in pieces:
            out({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": p}})
            time.sleep(D)
        out({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
             "usage": {"input": 10, "output": 1, "totalTokens": 11, "cost": {"total": 0.01}},
             "content": [{"type": "text", "text": "".join(pieces)}]}})
    def run(text):
        out({"type": "agent_start"})
        out({"type": "tool_execution_start", "toolCallId": "t1", "toolName": "bash", "args": {"command": "make"}})
        say(text, [f"p{i} " for i in range(10)])
        out({"type": "tool_execution_end", "toolCallId": "t1", "toolName": "bash", "result": {}})
        while queue:
            t = queue.pop(0); say(t, ["回复:" + t])
        out({"type": "agent_settled", "aborted": False})
    for line in sys.stdin:
        c = json.loads(line)
        if c["type"] == "get_state":
            out({"id": c["id"], "type": "response", "command": "get_state", "success": True,
                 "data": {"sessionId": "pi-sid-1"}})
        elif c["type"] == "prompt":
            busy = "streamingBehavior" in c
            if busy:
                queue.append(c["message"])
            else:
                threading.Thread(target=run, args=(c["message"],), daemon=True).start()
            out({"id": c["id"], "type": "response", "command": "prompt", "success": True,
                 "data": {"disposition": "queued" if busy else "started"}})
        else:
            out({"id": c.get("id"), "type": "response", "command": c["type"], "success": True})
""")


async def test_pi_task_survives_hot_restart(e2e):
    """重启前后正文不丢不重、工具收尾对得上、花费接着累计；接管后照样能插话。"""
    import pi_runner

    fake = _write_exe(e2e.tmp / "fake-pi.py", FAKE_PI)
    handoff = e2e("pi", fake)
    runner = handoff["runner"]
    assert runner["kind"] == "pi" and runner["progress"]["tools"] == {"t1": ["bash", {"command": "make"}]}
    assert os.path.isdir(runner["tmp_dir"])
    before, full = "".join(handoff["chunks"]), "".join(f"p{i} " for i in range(10))
    assert before and before != full

    after, tools, usage, results, sent = [], [], {}, [], []

    def on_input(ri):
        ri.on_turn_result = results.append
        sent.append(asyncio.ensure_future(ri.send("接管后的插话")))

    text, sid, fresh = await asyncio.wait_for(
        pi_runner.run_pi(
            message="go",
            cwd=e2e.work,
            pi_bin=fake,
            on_text_chunk=after.append,
            on_tool_use=lambda n, i: tools.append((n, i["_cc_call_id"], i["_cc_call_end"])),
            on_usage=usage.update,
            on_input_ready=on_input,
            adopt=runner,
        ),
        30,
    )

    assert before + "".join(after) == full + "\n\n回复:接管后的插话"
    assert sent[0].result()
    assert results == [full.strip(), "回复:接管后的插话"] and text == results[-1]
    assert (sid, fresh) == ("pi-sid-1", False)
    assert tools == [("bash", "t1", True)]
    assert usage["_turn_cost_usd"] == 0.02
    assert len(e2e.launches()) == 1
    assert e2e.host_dirs() == [] and not os.path.exists(runner["tmp_dir"])


async def test_agy_task_survives_hot_restart(e2e, monkeypatch):
    import agy_runner

    monkeypatch.setenv("AGY_AUTO_CONTINUE", "0")
    for n in ("ensure_model_provider", "ensure_cc_lark_mcp", "ensure_bot_home"):
        monkeypatch.setattr(agy_runner, n, lambda *a, **k: False)
    fake = _write_exe(e2e.tmp / "fake-agy.py", FAKE_AGY)

    handoff = e2e("agy", fake)
    runner = handoff["runner"]
    assert runner["kind"] == "agy"
    before = "".join(handoff["chunks"])
    full = "".join(f"a{i} " for i in range(10))
    assert before and before != full

    after = []
    text, sid, _ = await asyncio.wait_for(
        agy_runner.run_agy(message="go", cwd=e2e.work, agy_bin=fake, on_text_chunk=after.append, adopt=runner), 30
    )

    assert before + "".join(after) == full
    assert text == full.strip() and sid == "agy-conv-1"
    assert len(e2e.launches()) == 1
    assert e2e.host_dirs() == []


async def test_agy_auto_continue_resumes_at_the_adopted_pass(e2e, monkeypatch):
    import agy_runner
    from auto_continue import DONE_SENTINEL

    monkeypatch.setenv("AGY_AUTO_CONTINUE", "1")
    monkeypatch.setenv("FAKE_SENTINEL", DONE_SENTINEL)
    for n in ("ensure_model_provider", "ensure_cc_lark_mcp", "ensure_bot_home"):
        monkeypatch.setattr(agy_runner, n, lambda *a, **k: False)
    fake = _write_exe(e2e.tmp / "fake-agy.py", FAKE_AGY)

    handoff = e2e("agy", fake)
    runner = handoff["runner"]
    assert runner["pass_idx"] == 0

    after = []
    text, _sid, _ = await asyncio.wait_for(
        agy_runner.run_agy(message="go", cwd=e2e.work, agy_bin=fake, on_text_chunk=after.append, adopt=runner), 30
    )

    runs = e2e.launches()
    assert len(runs) == 2  # 第 1 轮是旧 bot 起的、被接管跑完；第 2 轮（续跑）新 bot 起
    assert "--conversation" not in runs[0] and "--conversation" in runs[1]
    assert "second pass" in text and DONE_SENTINEL not in text
    streamed = "".join(handoff["chunks"]) + "".join(after)
    assert streamed.startswith("".join(f"a{i} " for i in range(10)).strip())
    assert e2e.host_dirs() == []


# ── 编排：dispatcher 怎么给任务分类 ───────────────────────────────────────


class _Run:
    def __init__(self, proc=None, card="om_card", resume_key="", stop=False):
        self.proc = proc
        self.card_msg_id = card
        self.resume_key = resume_key
        self.stop_requested = stop
        self.hot_display = dict


def _hosted(snapshot):
    hp = run_host.HostedProcess.__new__(run_host.HostedProcess)
    hp._returncode = None
    hp.hot_snapshot = snapshot
    return hp


def test_hot_classify():
    import dispatcher

    b = object()
    assert dispatcher._hot_classify(b, _Run(_hosted(lambda: {"kind": "claude"}))) == "hot"
    # 不在安全点（正在处理一行 / codex 两个 turn 之间）：等一下再看
    assert dispatcher._hot_classify(b, _Run(_hosted(lambda: None))) == "wait"
    assert dispatcher._hot_classify(b, _Run(_hosted(None))) == "cold"
    assert dispatcher._hot_classify(b, _Run(_hosted(dict), stop=True)) == "cold"
    assert dispatcher._hot_classify(b, _Run(_hosted(dict), card="")) == "cold"
    # 还没起进程：已经进了执行（有续跑记录）就等，还在排队就中断
    assert dispatcher._hot_classify(b, _Run(None, resume_key="k")) == "wait"
    assert dispatcher._hot_classify(b, _Run(None)) == "cold"

    class _Plain:  # 没托管的后端（pi）
        returncode = None

    assert dispatcher._hot_classify(b, _Run(_Plain())) == "cold"
    done = _Plain()
    done.returncode = 0
    assert dispatcher._hot_classify(b, _Run(done)) == "wait"


async def test_preflight_failure_cancels_restart(monkeypatch):
    import dispatcher

    notices = []

    async def fake_notice(bot, user_id, is_group, message_id, text, **kw):
        notices.append(text)
        return True

    monkeypatch.setattr(dispatcher, "_send_restart_notice", fake_notice)
    monkeypatch.setattr(dispatcher.user_acl, "is_admin", lambda profile, uid: True)
    monkeypatch.setattr(hot_restart, "preflight", lambda: (False, "SyntaxError: boom"))
    monkeypatch.setattr(dispatcher, "_restart_in_progress", False)

    class _B:
        class profile:
            name = "main"

    assert await dispatcher._handle_restart_request(_B(), "ou_x", False, "om_1") is False
    assert dispatcher._restart_in_progress is False
    assert notices and "SyntaxError: boom" in notices[-1] and "没有重启" in notices[-1]


class _Execd(BaseException):
    """替身 execve：真 execve 不返回，这里抛出去让测试接住。"""


def _bot_ns(name="main"):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from run_control import ActiveRunRegistry

    bot = SimpleNamespace(
        profile=SimpleNamespace(name=name),
        feishu=AsyncMock(),
        active_runs=ActiveRunRegistry(),
        chat_locks={},
        store=AsyncMock(),
    )
    bot.feishu._streaming_cards = {}
    bot.feishu.bot_username = "bot"

    def _lock(chat_id):
        return bot.chat_locks.setdefault(chat_id, asyncio.Lock())

    bot._ensure_chat_lock = _lock
    return bot


async def test_hot_restart_packs_hot_runs_and_interrupts_the_rest(tmp_path, monkeypatch):
    import dispatcher

    monkeypatch.setenv("CC_LARK_HOT_RESTART", "1")
    bot = _bot_ns()
    hot = bot.active_runs.start_run("ou_a", "oc_1:omt_1", "om_card_hot")
    hot.prompt, hot.anchor_msg_id, hot.is_group, hot.thread_id = "干活", "om_a", True, "omt_1"
    hot.resume_key = "rk_hot"
    hot.proc = _hosted(lambda: {"kind": "claude", "host_dir": "/x", "offset": 42})
    hot.hot_display = lambda: {"accumulated": "已经写了一半"}
    bot.feishu._streaming_cards["om_card_hot"] = {"seq": 7}
    cold = bot.active_runs.start_run("ou_b", "oc_2", "om_card_cold")

    class _Pi:
        returncode = None
        pid = 0

    cold.proc = _Pi()
    monkeypatch.setattr(dispatcher, "_bots", {"main": bot})
    notices, interrupted, execd = [], [], []

    async def fake_notice(b, user_id, is_group, message_id, text, **kw):
        notices.append(text)
        return True

    async def fake_interrupt(b, runs=None):
        interrupted.extend(r for _, r in runs)
        return len(runs)

    def fake_exec(path):
        execd.append(path)
        raise _Execd()

    monkeypatch.setattr(dispatcher, "_send_restart_notice", fake_notice)
    monkeypatch.setattr(dispatcher, "_handle_restart_command", fake_interrupt)
    monkeypatch.setattr(hot_restart, "exec_self", fake_exec)
    monkeypatch.setattr(dispatcher, "_restart_committed", False)

    with pytest.raises(_Execd):
        await dispatcher._try_hot_restart(bot, "ou_a", True, "om_cmd", "")

    assert "1 个任务不中断" in notices[0] and "1 个任务照旧中断" in notices[0]
    assert interrupted == [cold]
    recs = hot_restart.take_handoff(execd[0])
    assert len(recs) == 1
    rec = recs[0]
    assert rec["runner"] == {"kind": "claude", "host_dir": "/x", "offset": 42}
    assert rec["display"] == {"accumulated": "已经写了一半"}
    assert rec["streaming"] == {"seq": 7}
    assert (rec["user_id"], rec["chat_id"], rec["card_msg_id"], rec["resume_key"]) == (
        "ou_a",
        "oc_1:omt_1",
        "om_card_hot",
        "rk_hot",
    )
    assert dispatcher._restart_committed is True


async def test_adopt_handoff_reattaches_running_tasks(tmp_path, monkeypatch):
    import dispatcher

    bot = _bot_ns()
    bot.store.get_current.return_value = type("S", (), {"runner": "claude"})()
    monkeypatch.setattr(dispatcher, "_bots", {"main": bot})
    monkeypatch.setattr(dispatcher, "build_lark_system_prompt", lambda *a, **k: "SYS")
    cmd = [sys.executable, "-c", "import time; time.sleep(60)"]
    live = await run_host.spawn(cmd, cwd=str(tmp_path), env=None, kind="claude", stdin=False)
    orphan = await run_host.spawn(cmd, cwd=str(tmp_path), env=None, kind="claude", stdin=False)
    seen = []
    release = asyncio.Event()

    async def fake_run_and_display(b, user_id, chat_id, is_group, prompt, card, session, anchor, **kw):
        seen.append((b, user_id, chat_id, is_group, prompt, card, anchor, kw))
        await release.wait()

    monkeypatch.setattr(dispatcher, "_run_and_display", fake_run_and_display)
    rec = {
        "profile": "main",
        "user_id": "ou_a",
        "chat_id": "oc_1:omt_1",
        "is_group": True,
        "thread_id": "omt_1",
        "anchor": "om_a",
        "card_msg_id": "om_card",
        "prompt": "干活",
        "resume_key": "rk_1",
        "runner": {"kind": "claude", "host_dir": live.dir},
        "display": {},
        "streaming": {"seq": 7},
    }
    gone = dict(
        rec, chat_id="oc_9", resume_key="rk_gone", runner={"kind": "claude", "host_dir": str(tmp_path / "nope")}
    )
    path = hot_restart.write_handoff([rec, gone], str(tmp_path / "h.json"))
    try:
        adopted = await dispatcher.adopt_handoff(path)
        assert adopted == {"rk_1"}
        assert resume_store.is_adopted("rk_1") and not resume_store.is_adopted("rk_gone")
        await _until(lambda: seen, 5)
        _b, user_id, chat_id, is_group, prompt, card, anchor, kw = seen[0]
        assert (user_id, chat_id, is_group, prompt, card, anchor) == (
            "ou_a",
            "oc_1:omt_1",
            True,
            "干活",
            "om_card",
            "om_a",
        )
        assert kw["adopt"] == rec and kw["append_system_prompt"] == "SYS"
        run = bot.active_runs.get_run("ou_a", "oc_1:omt_1")
        assert kw["active_run"] is run and run.adopted
        assert bot.feishu._streaming_cards["om_card"]["seq"] == 27  # 序号往前跳，避开在途更新
        lock = bot.chat_locks["oc_1:omt_1"]
        assert lock.locked()  # 接管的任务跑着时，这个会话的新消息照常排队
        # 没人接的托管进程在启动清扫里被结束
        assert not os.path.exists(orphan.dir) and os.path.exists(live.dir)
        await _until(lambda: not _alive(orphan.pid), 5)
        release.set()
        await _until(lambda: not lock.locked(), 5)
    finally:
        release.set()
        for hp in (live, orphan):
            try:
                os.killpg(hp.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_restart_mode_arg():
    import dispatcher

    assert dispatcher._restart_mode_arg("cold") == "cold"
    assert dispatcher._restart_mode_arg(" Force ") == "force"
    assert dispatcher._restart_mode_arg("now") == ""
    assert dispatcher._restart_mode_arg(None) == ""


async def test_adopted_run_continues_the_same_card(monkeypatch):
    """接管后：不重新落续跑记录、卡片正文接着交接时的内容往下长，第一次调 runner 带 adopt。"""
    from unittest import mock

    import dispatcher
    from bot_config import Profile
    from bot_instance import BotInstance
    from run_control import ActiveRunRegistry

    bot = BotInstance.__new__(BotInstance)
    bot.profile = Profile(
        name="test", app_id="cli_x", app_secret="s", platform="lark", domain="open.larksuite.com", default_cwd="/tmp"
    )
    bot.feishu = mock.AsyncMock()
    bot.active_runs = ActiveRunRegistry()
    bot.chat_locks = {}
    bot.store = mock.AsyncMock()
    run = bot.active_runs.start_run("u1", "c1", "card_1")
    recorded = []
    monkeypatch.setattr(dispatcher, "_record_resume", lambda *a, **k: recorded.append(a))
    runner_pack = {"kind": "claude", "host_dir": "/x", "offset": 1}
    rec = {
        "runner": runner_pack,
        "resume_key": "rk_hot",
        "display": {
            "accumulated": "第一段",
            "tool_history": ["🔧 Bash ls"],
            "tool_full": ["Bash ls -la"],
            "tool_idents": [["Bash", "ls"]],
            "run_t0": time.monotonic() - 30,
            "start_ts": time.time() - 30,
        },
    }
    calls = []

    async def fake_run_agent(**kwargs):
        calls.append(kwargs.get("adopt"))
        assert run.hot_display()["accumulated"] == "第一段"
        assert run.hot_display()["tool_history"] == ["🔧 Bash ls"]
        await kwargs["on_text_chunk"]("第二段")
        assert run.hot_display()["accumulated"] == "第一段第二段"
        return "第一段第二段", "sid_1", False

    session = mock.Mock(
        session_id="sid_1", model=None, effort=None, cwd="/tmp", permission_mode="bypassPermissions", runner="claude"
    )
    with mock.patch.object(dispatcher, "run_agent", fake_run_agent):
        await dispatcher._run_and_display(
            bot,
            user_id="u1",
            chat_id="c1",
            is_group=False,
            text="干活",
            card_msg_id="card_1",
            session=session,
            notify_msg_id="m1",
            adopt=rec,
            active_run=run,
        )

    assert calls == [runner_pack]
    assert recorded == []  # 沿用旧进程那条续跑记录
    assert run.adopted and run.resume_key == "rk_hot"
    finals = [c for c in bot.feishu.mock_calls if "第一段第二段" in repr(c)]
    assert finals, bot.feishu.mock_calls


async def test_adopted_run_keeps_the_first_output_time(tmp_path, monkeypatch):
    """runs.jsonl 的首响：旧进程已经出过字的，接管后沿用那个时刻；还没出字的，照常记
    接管后的第一段。12-20 三个接管轮次因为没带过来，首响记成了 668 / 4268 / 4514 秒。"""
    import json
    from unittest import mock

    import dispatcher
    from bot_config import Profile
    from bot_instance import BotInstance
    from run_control import ActiveRunRegistry

    log_path = tmp_path / "runs-adopt.jsonl"
    monkeypatch.setenv("CC_LARK_RUNS_LOG", str(log_path))
    monkeypatch.setattr(dispatcher, "_record_resume", lambda *a, **k: None)

    async def adopt_once(display):
        bot = BotInstance.__new__(BotInstance)
        bot.profile = Profile(
            name="test",
            app_id="cli_x",
            app_secret="s",
            platform="lark",
            domain="open.larksuite.com",
            default_cwd="/tmp",
        )
        bot.feishu = mock.AsyncMock()
        bot.active_runs = ActiveRunRegistry()
        bot.chat_locks = {}
        bot.store = mock.AsyncMock()
        run = bot.active_runs.start_run("u1", "c1", "card_1")
        seen = {}

        async def fake_run_agent(**kwargs):
            seen["before"] = run.hot_display()["first_output_ts"]
            await kwargs["on_text_chunk"]("接管后的第一段")
            seen["after"] = run.hot_display()["first_output_ts"]
            return "完整回答", "sid_1", False

        session = mock.Mock(
            session_id="sid_1",
            model=None,
            effort=None,
            cwd="/tmp",
            permission_mode="bypassPermissions",
            runner="claude",
        )
        rec = {"runner": {"kind": "claude", "host_dir": "/x", "offset": 1}, "resume_key": "rk_hot", "display": display}
        with mock.patch.object(dispatcher, "run_agent", fake_run_agent):
            await dispatcher._run_and_display(
                bot,
                user_id="u1",
                chat_id="c1",
                is_group=False,
                text="干活",
                card_msg_id="card_1",
                session=session,
                notify_msg_id="m1",
                adopt=rec,
                active_run=run,
            )
        return seen, json.loads(log_path.read_text().strip().splitlines()[-1])

    t0 = time.time() - 1000
    # 旧进程 6 秒就出字了：交接包带着这个时刻，接管后原样写回下一个交接包，记账也用它
    seen, row = await adopt_once({"accumulated": "旧进程写的", "run_t0": t0, "start_ts": t0, "first_output_ts": t0 + 6})
    assert seen == {"before": t0 + 6, "after": t0 + 6}
    assert row["adopted"] is True and row["first_output_s"] == 6.0
    assert row["elapsed_s"] >= 1000

    # 旧进程一个字还没出：接管后的第一段才是首响（用户确实等了这么久）
    seen, row = await adopt_once({"run_t0": t0, "start_ts": t0, "first_output_ts": 0.0})
    assert seen["before"] == 0.0 and seen["after"] >= t0 + 1000
    assert row["first_output_s"] >= 1000


def test_mcp_waits_out_the_restart_gap(monkeypatch):
    """热重启那几秒控制端口没人听（连接被拒 = 请求根本没送到）：等它起来再发，别报错。
    其它网络错误（超时等，可能已经送到）不重试，免得重复派活。"""
    import errno
    import urllib.error

    import cc_mcp_server

    calls = []

    def flaky(req, timeout):
        calls.append(req)
        if len(calls) < 3:
            raise urllib.error.URLError(ConnectionRefusedError(errno.ECONNREFUSED, "refused"))
        return "ok"

    monkeypatch.setattr(cc_mcp_server.urllib.request, "urlopen", flaky)
    monkeypatch.setattr(cc_mcp_server, "_RESTART_RETRY_SEC", 10.0)
    monkeypatch.setattr("time.sleep", lambda s: None)
    assert cc_mcp_server._urlopen_retry_refused("req", 5) == "ok" and len(calls) == 3

    def timeout_err(req, timeout):
        calls.append(req)
        raise urllib.error.URLError(TimeoutError("timed out"))

    calls.clear()
    monkeypatch.setattr(cc_mcp_server.urllib.request, "urlopen", timeout_err)
    with pytest.raises(urllib.error.URLError):
        cc_mcp_server._urlopen_retry_refused("req", 5)
    assert len(calls) == 1
