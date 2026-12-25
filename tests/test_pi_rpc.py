"""pi 的 rpc 传输：运行中插话、`!` 打断、/stop、撤回、出错收场（pi_rpc.py + pi_runner.py）。

两组：
- 契约测试：真的起一个 pi，后面接假模型服务（fake_openai.py）。协议细节都在 pi 那边，升级 pi
  之前先拿它跑一遍新版本：`PI_BIN=/路径/到/新版/pi pytest tests/test_pi_rpc.py`。没装 pi 就跳过。
- 假 pi：真 pi 不好造的情况（中途没了、赖着不退、对话框、插话塞不回去）。
"""

import asyncio
import json
import os
import shutil
import sys
import textwrap
import time
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_openai

import pi_rpc
import pi_runner
import run_host
from auto_continue import IncompleteTaskError

PI_BIN = os.getenv("PI_BIN") or shutil.which("pi")
needs_pi = pytest.mark.skipif(not PI_BIN, reason="没装 pi")


class Run:
    """跑一轮 run_pi，把回调都记下来。"""

    def __init__(self, message, **kw):
        self.text, self.tools, self.results, self.status, self.started, self.usage = [], [], [], [], [], {}
        self.input = None
        self.ready = asyncio.Event()
        self.task = asyncio.ensure_future(
            pi_runner.run_pi(
                message=message,
                on_text_chunk=self.text.append,
                on_input_ready=self._attach,
                on_tool_use=lambda n, i: self.tools.append((n, i)),
                on_usage=self.usage.update,
                on_status=lambda *a: self.status.append(a),
                on_process_start=self._proc,
                **kw,
            )
        )

    def _proc(self, proc):
        self.proc = proc

    def _attach(self, ri):
        self.input = ri
        ri.on_turn_result = self.results.append
        ri.on_started = self.started.append
        self.ready.set()

    async def until(self, pred, timeout=15):
        end = time.monotonic() + timeout
        while not pred():
            if self.task.done():
                self.task.result()
                raise AssertionError("任务先跑完了")
            assert time.monotonic() < end, "等待超时"
            await asyncio.sleep(0.01)

    async def done(self, timeout=30):
        return await asyncio.wait_for(self.task, timeout)


@pytest.fixture(params=["direct", "hosted"])
def hosted(request, monkeypatch):
    monkeypatch.setenv("CC_LARK_RUN_HOST", "pi" if request.param == "hosted" else "0")
    return request.param == "hosted"


@pytest.fixture
def base(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith("PI_LOCAL_") or k.endswith("PI_TRANSPORT") or k == "CC_LARK_ISOLATED_ROOT":
            monkeypatch.delenv(k, raising=False)
    work = tmp_path / "work"
    work.mkdir()
    return dict(cwd=str(work), sessions_dir=str(tmp_path / "sessions"), agent_dir=str(tmp_path / "agent"))


# ── 对着真 pi ─────────────────────────────────────────────────────────────


@pytest.fixture
def real(base, monkeypatch):
    server = fake_openai.start()
    monkeypatch.setenv("PI_LOCAL_PROVIDER", "fake")
    monkeypatch.setenv("PI_LOCAL_MODELS", "m")
    monkeypatch.setenv("PI_LOCAL_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("PI_LOCAL_COST", "1,1")
    yield {**base, "pi_bin": PI_BIN, "model": "fake/m"}
    server.shutdown()


def _long_sleep():
    """一条要跑一分钟的命令，参数带唯一标记：并行跑几份测试时别认错进程。"""
    secs = f"60.{uuid.uuid4().int % 10**12:012d}"
    return f"RUN:sleep {secs}", secs


def _alive(marker):
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                if marker.encode() in fh.read().split(b"\0"):
                    return True
        except OSError:
            continue
    return False


@needs_pi
async def test_plain_run_and_resume(real, hosted):
    r = Run("你好", **real)
    text, sid, fresh = await r.done()
    assert text == "ECHO[你好]" and "".join(r.text) == text and r.results == [text]
    assert sid and fresh is False
    assert r.usage["_turn_cost_usd"] > 0
    if hosted:
        assert os.listdir(run_host.root_dir()) == []
    text, sid2, fresh = await Run("第二句", session_id=sid, **real).done()
    assert (text, sid2, fresh) == ("ECHO[第二句]", sid, False)


@needs_pi
async def test_message_sent_while_a_tool_runs_joins_the_task(real, hosted):
    r = Run("RUN:sleep 0.6; echo hi", **real)
    await r.until(lambda: r.tools)
    uid = await r.input.send("插话")
    assert uid and r.input.undelivered() == ["插话"]
    text, _, _ = await r.done()
    assert text == "ECHO[插话]" and r.results == [text]  # 工具一结束就送达，只有一段回答
    assert r.started == [uid] and r.input.undelivered() == []
    assert not await r.input.send("晚了")  # 进程收尾了：返回空，调用方改走排队


@needs_pi
async def test_message_sent_during_the_answer_keeps_both_answers(real):
    r = Run("SLOW:0.6", **real)
    await r.until(lambda: r.text)
    await r.input.send("插话")
    text, _, _ = await r.done()
    assert [x.endswith("ECHO[SLOW:0.6]") for x in r.results] == [True, False]
    assert r.results[1] == text == "ECHO[插话]"


@needs_pi
async def test_interrupt_switches_to_the_new_instruction(real, hosted):
    cmd, marker = _long_sleep()
    r = Run(cmd, **real)
    await r.until(lambda: r.tools)
    first = await r.input.send("先排着的")
    t0 = time.monotonic()
    second = await r.input.steer("改做这个")
    text, _sid, _ = await r.done()
    assert time.monotonic() - t0 < 8 and not _alive(marker)
    assert sorted(r.started) == sorted([first, second])  # 先排着的那条没丢，跟在新指令后面
    assert r.started[0] == second
    assert text.startswith("ECHO[") and r.input.undelivered() == []


@needs_pi
async def test_stop_ends_cleanly_and_the_session_can_go_on(real, hosted):
    cmd, marker = _long_sleep()
    r = Run(cmd, **real)
    await r.until(lambda: r.tools)
    await r.input.send("还没送达的插话")
    await asyncio.wait_for(r.input.stop(), 5)
    _, sid, fresh = await r.done(10)  # 不报错：用户要的就是停
    assert sid and fresh is False and not _alive(marker)
    text, sid2, _ = await Run("接着来", session_id=sid, **real).done()
    assert (text, sid2) == ("ECHO[接着来]", sid)


@needs_pi
async def test_recalled_message_is_taken_back(real):
    r = Run("RUN:sleep 0.8", **real)
    await r.until(lambda: r.tools)
    gone, kept = await r.input.send("撤回这条"), await r.input.send("留着这条")
    assert await r.input.cancel_queued(gone) is True
    text, _, _ = await r.done()
    assert text == "ECHO[留着这条]" and r.started == [kept]
    assert await r.input.cancel_queued(kept) is False


@needs_pi
async def test_messages_around_the_finish_line_are_never_lost(real):
    """收尾前后几毫秒里塞插话：要么进了任务，要么返回空让调用方排队，不能石沉大海。"""

    async def one(delay):
        r = Run("你好", **real)
        await r.until(lambda: r.text)
        await asyncio.sleep(delay)
        uid = await r.input.send("踩点")
        text, _, _ = await r.done()
        assert r.results == ["ECHO[你好]"] + (["ECHO[踩点]"] if uid else []), delay
        assert text == r.results[-1]

    await asyncio.gather(*(one(d) for d in (0, 0.002, 0.005, 0.01, 0.03, 0.2)))


@needs_pi
async def test_upstream_retry_is_reported(real):
    r = Run("ERR503", **real)
    text, _, _ = await r.done()
    assert text == "ECHO[ERR503]"
    assert [s[0] for s in r.status] == ["warn", "clear"] and "1/3" in r.status[0][1]


@needs_pi
async def test_killed_midway_is_not_success(real, hosted):
    """rpc 模式被 SIGTERM 时 pi 的退出码是 0，不能当成跑完了。"""
    cmd, marker = _long_sleep()
    r = Run(cmd, **real)
    await r.until(lambda: r.tools)
    r.proc.terminate()
    with pytest.raises(IncompleteTaskError) as e:
        await r.done()
    assert e.value.cc_session_id and not _alive(marker)


# ── 假 pi ─────────────────────────────────────────────────────────────────

FAKE = textwrap.dedent("""
    import json, os, sys, time
    MODE = os.environ["FAKE_MODE"]
    def out(**o):
        sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()
    def answer(text):
        out(type="agent_start")
        out(type="message_start", message={"role": "user", "content": text})
        out(type="message_start", message={"role": "assistant", "content": []})
        out(type="message_end", message={"role": "assistant", "stopReason": "stop",
                                         "content": [{"type": "text", "text": "答:" + text}]})
        out(type="agent_settled", aborted=False)
    prompts = 0
    for line in sys.stdin:
        c = json.loads(line)
        ok = dict(id=c.get("id"), type="response", command=c["type"], success=True)
        if c["type"] == "extension_ui_response":
            assert c["cancelled"] is True and c["id"] == "d1"
            answer("对话框已取消")
        elif c["type"] == "get_state":
            out(**ok, data={"sessionId": "sid-1", "isStreaming": False})
        elif c["type"] != "prompt":
            out(**ok, data={})
        else:
            prompts += 1
            if MODE == "nokey":
                out(**{**ok, "success": False}, error="No API key found for fake")
            elif MODE == "dialog":
                out(**ok)
                out(type="extension_ui_request", id="n1", method="notify", message="x")
                out(type="extension_ui_request", id="d1", method="confirm", title="信任吗")
            elif MODE == "swallow" and prompts == 1:
                out(**ok); out(type="agent_start"); out(type="tool_execution_start", toolCallId="t", toolName="bash", args={})
            elif MODE == "swallow" and prompts == 2:
                # 收下了插话却没处理就收尾
                out(**ok)
                out(type="message_end", message={"role": "assistant", "stopReason": "stop", "content": "原任务做完"})
                out(type="agent_settled", aborted=False)
            else:
                out(**ok); answer(c["message"])
    if MODE == "hang":
        time.sleep(60)
""")


@pytest.fixture
def fake(base, tmp_path):
    exe = tmp_path / "fake-pi"
    exe.write_text(f"#!{sys.executable}\n{FAKE}")
    exe.chmod(0o755)
    return {**base, "pi_bin": str(exe), "model": "google/gemini-3.8-flash"}


async def test_first_prompt_refused_is_an_error(fake, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "nokey")
    with pytest.raises(RuntimeError, match="No API key found"):
        await Run("hi", **fake).done(10)


async def test_extension_dialog_is_cancelled_instead_of_waiting_forever(fake, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "dialog")
    text, _, _ = await Run("hi", **fake).done(10)
    assert text == "答:对话框已取消"


async def test_process_that_will_not_exit_is_killed_after_the_answer(fake, monkeypatch, hosted):
    monkeypatch.setenv("FAKE_MODE", "hang")
    monkeypatch.setattr(pi_runner, "_EXIT_GRACE", 0.3)
    t0 = time.monotonic()
    text, sid, _ = await Run("hi", **fake).done(10)
    assert (text, sid) == ("答:hi", "sid-1") and time.monotonic() - t0 < 8


async def test_message_left_in_the_queue_is_sent_again(fake, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "swallow")
    r = Run("hi", **fake)
    await r.until(lambda: r.tools)
    assert await r.input.send("别丢我")
    text, _, _ = await r.done(10)
    assert r.results == ["原任务做完", "答:别丢我"] and text == "答:别丢我"


# ── 输入端状态 ────────────────────────────────────────────────────────────


class _Stdin:
    def __init__(self):
        self.lines, self.closed = [], False

    def write(self, data):
        self.lines.append(json.loads(data))

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed


class _Proc:
    returncode = None

    def __init__(self):
        self.stdin = _Stdin()


async def test_input_state_roundtrip_and_busy_guard():
    ri = pi_rpc.PiRunInput(_Proc())
    task = asyncio.ensure_future(ri.send("插话"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert ri.busy  # 等应答的协程带不过热重启，这时不能交接
    ri.on_response({"id": ri._proc.stdin.lines[-1]["id"], "success": True})
    uid = await task
    assert uid and not ri.busy

    ri2 = pi_rpc.PiRunInput.from_state(_Proc(), json.loads(json.dumps(ri.to_state())))
    assert ri2.undelivered() == ["插话"] and ri2.open
    ri2.on_settled()
    assert ri2.open  # 还有没送达的插话，不能关 stdin（pi 一关就中止任务）
    await ri2.on_user_message("插话")
    ri2.maybe_close()
    assert not ri2.open


async def test_append_waits_for_the_whole_task_and_refused_message_goes_back():
    ri = pi_rpc.PiRunInput(_Proc())
    for priority, behavior in (("next", "steer"), ("later", "followUp")):
        task = asyncio.ensure_future(ri.send("x", priority))
        await asyncio.sleep(0.01)
        cmd = ri._proc.stdin.lines[-1]
        assert (cmd["type"], cmd["streamingBehavior"]) == ("prompt", behavior)
        ri.on_response({"id": cmd["id"], "success": False, "error": "no"})
        assert await task is None and ri.undelivered() == []
