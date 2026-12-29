"""agy 的 acp 传输：运行中插话、`!` 打断、/stop、退回 `-p`、报错、热重启（agy_acp.py + agy_runner.py）。

用假 agy 跑真进程。协议照 agy 1.6.5 的实测行为写（见 agy_acp.py 开头）：插话让上一条 prompt 立刻返回、
取消没停稳之前拒收新 prompt、上游报错是一段正文、关 stdin 就当场退出。
"""

import asyncio
import json
import os
import sys
import textwrap
import time

import pytest

import agy_acp
import agy_runner
import run_host
from auto_continue import IncompleteTaskError

FAKE = textwrap.dedent("""
    import json, os, sys, threading, time
    MODE, D = os.environ.get("FAKE_MODE", ""), float(os.environ.get("FAKE_DELAY", "0.15"))
    with open(os.environ["FAKE_LOG"], "a") as f:
        f.write(json.dumps(["argv", sys.argv[1:]]) + "\\n")
    lock = threading.RLock()
    def out(o):
        with lock:
            sys.stdout.write(json.dumps(o, ensure_ascii=False) + "\\n"); sys.stdout.flush()
    if sys.argv[1] != "acp":
        text = "PRINT[" + sys.argv[-1] + "]"
        out({"event": "result", "result": {"conversation_id": "p1", "status": "SUCCESS", "response": text}})
        sys.exit(0)
    if MODE == "noacp":
        sys.stderr.write("unknown command acp"); sys.exit(2)

    SID, st = "acp-1", {"live": [], "said": [], "gen": 0, "cancelling": False, "tokens": 0, "rejected": False}
    def upd(**u): out({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": SID, "update": u}})
    def reply(i, **r): out({"jsonrpc": "2.0", "id": i, "result": r})
    def fail(i, m): out({"jsonrpc": "2.0", "id": i, "error": {"code": -32603, "message": m}})
    def usage(first):
        st["tokens"] = 10 if first else st["tokens"] + 10
        t = {"inputTokens": st["tokens"], "outputTokens": 0, "totalTokens": st["tokens"]}
        upd(sessionUpdate="usage_update", used=10, size=100, _meta={"antigravity": {"turnUsage": t}})
    def say(step, text): upd(sessionUpdate="agent_message_chunk", messageId=step, content={"type": "text", "text": text})
    def tool(i, status):
        upd(sessionUpdate="tool_call" if status == "in_progress" else "tool_call_update", toolCallId=f"c{i}",
            name="run_command", status=status, args={"CommandLine": f"step {i}", "toolSummary": "x"})
    def finish(reason):
        for i in st["live"]:
            reply(i, stopReason=reason, usage={"inputTokens": st["tokens"], "outputTokens": 1})
        st["live"] = []

    def work(gen, steps):
        for i in range(steps):
            with lock:
                if st["gen"] != gen: return
                if i == 0: say("s0", "begin")
                usage(i == 0); tool(i, "in_progress")
            time.sleep(D)
            with lock:
                if st["gen"] != gen: return
                tool(i, "completed")
        if MODE == "die": os._exit(0)
        with lock:
            if st["gen"] != gen: return
            if MODE == "quota":
                say("e", "\\n⚠ agent executor error: Error 429, Status: RESOURCE_EXHAUSTED\\n")
            elif MODE != "maxed":
                upd(sessionUpdate="agent_thought_chunk", content={"type": "text", "text": "hmm"})
                say("end", "ECHO["); say("end", "|".join(st["said"]) + "]"); usage(steps == 0)
            finish("max_tokens" if MODE == "maxed" else "end_turn")
            st["said"] = []

    def cancel():
        time.sleep(0.1)
        with lock:
            tool(0, "failed"); finish("cancelled"); st["cancelling"] = False

    for line in sys.stdin:
        with open(os.environ["FAKE_LOG"], "a") as f:
            f.write(line)
        m = json.loads(line); meth, i, p = m.get("method"), m.get("id"), m.get("params") or {}
        with lock:
            if meth == "initialize": reply(i, protocolVersion=1)
            elif meth == "session/new":
                time.sleep(float(os.environ.get("FAKE_BOOT", "0"))); reply(i, sessionId=SID)
            elif meth == "session/resume":
                fail(i, "Failed to read session") if p["sessionId"] == "gone" else reply(i, sessionId=SID)
            elif meth == "session/set_model":
                fail(i, "Unknown model ID") if p["modelId"] == os.environ.get("FAKE_BAD_MODEL") else reply(i)
            elif meth == "session/cancel":
                st["gen"] += 1; st["cancelling"] = True; threading.Thread(target=cancel, daemon=True).start()
            elif meth == "session/prompt":
                text = p["prompt"][0]["text"]
                if st["cancelling"]: fail(i, "the running prompt is being cancelled")
                elif MODE == "reject" and st["live"] and not st["rejected"]:
                    st["rejected"] = True; fail(i, "busy")
                elif st["live"]:  # 插话：旧的立刻返回，由新的接着等
                    finish("end_turn"); st["live"] = [i]; st["said"].append(text)
                else:
                    st["live"] = [i]; st["said"] = [text]; st["gen"] += 1
                    if MODE == "ask":
                        out({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission", "params": {
                            "options": [{"optionId": "y", "kind": "allow_once"}, {"optionId": "n", "kind": "reject_once"}]}})
                    n = int(text.split("RUN")[1][0]) if "RUN" in text else 0
                    threading.Thread(target=work, args=(st["gen"], n), daemon=True).start()
    os._exit(0)
""")


@pytest.fixture(params=["direct", "hosted"])
def fake(request, tmp_path, monkeypatch):
    monkeypatch.setenv("CC_LARK_RUN_HOST", "agy" if request.param == "hosted" else "0")
    monkeypatch.setenv("AGY_TRANSPORT", "acp")
    monkeypatch.setenv("AGY_AUTO_CONTINUE", "0")
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log.jsonl"))
    for n in ("ensure_model_provider", "ensure_cc_lark_mcp", "ensure_bot_home"):
        monkeypatch.setattr(agy_runner, n, lambda *a, **k: False)
    path = tmp_path / "fake-agy"
    path.write_text(f"#!{sys.executable}\n{FAKE}")
    path.chmod(0o755)
    return str(path)


def _log():
    with open(os.environ["FAKE_LOG"]) as fh:
        return [json.loads(line) for line in fh]


def _sent(method):
    return [m["params"] for m in _log() if isinstance(m, dict) and m.get("method") == method]


class Run:
    def __init__(self, fake, message, **kw):
        self.text, self.tools, self.usage, self.input, self.proc = [], [], {}, None, None
        kw = {"model": "gemini-4-hydrogen", "effort": "low", "cwd": "/tmp", **kw}
        self.task = asyncio.ensure_future(
            agy_runner.run_agy(
                message=message,
                agy_bin=fake,
                on_text_chunk=self.text.append,
                on_tool_use=lambda n, i: self.tools.append((n, i)),
                on_usage=self.usage.update,
                on_input_ready=lambda ri: setattr(self, "input", ri),
                on_process_start=lambda p: setattr(self, "proc", p),
                **kw,
            )
        )

    async def until(self, pred, timeout=15):
        end = time.monotonic() + timeout
        while not pred():
            if self.task.done():
                self.task.result()
                raise AssertionError("任务先跑完了")
            assert time.monotonic() < end, "等待超时"
            await asyncio.sleep(0.01)

    async def done(self):
        return await asyncio.wait_for(self.task, 20)


async def test_plain_run(fake):
    r = Run(fake, "RUN2")
    text, sid, _ = await r.done()
    assert text == "begin\nECHO[RUN2]" and "".join(r.text).strip() == text and sid == "acp-1"
    assert [i.get("_agy_state") for _, i in r.tools] == [None, "DONE", None, "DONE"]
    assert r.tools[0] == ("run_command", {"CommandLine": "step 0"})  # 控制项不上卡片
    # 上下文取最后一步，本轮消耗取总数
    assert r.usage["input_tokens"] == 10 and r.usage["_turn_tokens"] == 31
    assert _sent("session/set_model") == [{"sessionId": "acp-1", "modelId": "gemini-4-hydrogen-low"}]
    if os.environ["CC_LARK_RUN_HOST"] == "agy":
        assert os.listdir(run_host.root_dir()) == []


async def test_resume_and_model_without_tiers(fake, monkeypatch):
    monkeypatch.setenv("FAKE_BAD_MODEL", "gemini-4-hydrogen-low")
    await Run(fake, "hi", session_id="acp-1").done()
    assert _sent("session/resume")[0]["sessionId"] == "acp-1" and not _sent("session/new")
    assert [m["modelId"] for m in _sent("session/set_model")] == ["gemini-4-hydrogen-low", "gemini-4-hydrogen"]


async def test_messages_sent_mid_run_join_the_same_task(fake):
    r = Run(fake, "RUN3")
    await r.until(lambda: r.tools)
    assert await r.input.send("one") and await r.input.send("two")
    assert r.input.undelivered() == ["one", "two"]
    text, _, _ = await r.done()
    assert text.endswith("ECHO[RUN3|one|two]")
    assert r.input.undelivered() == [] and not r.input.open
    assert await r.input.send("too late") is None and await r.input.steer("too late") is None


async def test_message_during_handshake_waits_for_the_first_prompt(fake, monkeypatch):
    monkeypatch.setenv("FAKE_BOOT", "0.3")
    r = Run(fake, "RUN1")
    await r.until(lambda: r.input)
    assert await r.input.steer("early")
    dropped = await r.input.send("dropped")
    assert await r.input.cancel_queued(dropped) is True
    assert (await r.done())[0].endswith("ECHO[RUN1|early]")


async def test_steer_waits_for_the_cancelled_turn(fake):
    r = Run(fake, "RUN9")
    await r.until(lambda: r.tools)
    uid = await r.input.send("earlier")
    assert await r.input.cancel_queued(uid) is False  # 已经写进去，撤不回
    assert await r.input.steer("RUN2 new order")
    text, _, _ = await r.done()
    assert text.endswith("ECHO[RUN2 new order|earlier]")
    assert next(i["_agy_state"] for _, i in r.tools if "_agy_state" in i) == "ERROR"  # 被打断的那一步


async def test_later_runs_as_its_own_turn(fake):
    r = Run(fake, "RUN1")
    await r.until(lambda: r.tools)
    assert await r.input.send("next job", "later")
    assert (await r.done())[0] == "begin\nECHO[RUN1]\nECHO[next job]"


async def test_rejected_message_is_sent_again_after_the_turn(fake, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "reject")
    r = Run(fake, "RUN2")
    await r.until(lambda: r.tools)
    await r.input.send("again")
    assert (await r.done())[0].endswith("ECHO[RUN2]\nECHO[again]")


async def test_stop_returns_quietly(fake):
    r = Run(fake, "RUN9")
    await r.until(lambda: r.tools)
    started = time.monotonic()
    await r.input.stop()
    text, sid, _ = await r.done()
    assert (text, sid) == ("begin", "acp-1") and time.monotonic() - started < 5
    assert _sent("session/cancel")


async def test_upstream_error_text_is_a_failure(fake, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "quota")
    r = Run(fake, "RUN1")
    with pytest.raises(RuntimeError, match="RESOURCE_EXHAUSTED") as err:
        await r.done()
    assert err.value.cc_session_id == "acp-1" and err.value.cc_retryable_resume is False
    assert "executor error" not in "".join(r.text)


async def test_exit_before_the_answer_is_a_failure(fake, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "die")
    r = Run(fake, "RUN1")
    await r.until(lambda: r.tools)
    await r.input.send("lost?")
    with pytest.raises(RuntimeError, match="中途退出") as err:
        await r.done()
    assert err.value.cc_retryable_resume is True
    assert r.input.undelivered() == ["lost?"]  # 续跑时由 dispatcher 补发


async def test_truncated_turn_is_incomplete(fake, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "maxed")
    with pytest.raises(IncompleteTaskError, match="max_tokens"):
        await Run(fake, "RUN1").done()


async def test_permission_requests_are_declined(fake, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "ask")
    await Run(fake, "RUN1").done()
    answer = next(m for m in _log() if isinstance(m, dict) and m.get("id") == 900)
    assert answer["result"] == {"outcome": {"outcome": "selected", "optionId": "n"}}


@pytest.mark.parametrize("why", ["old version", "session gone", "never answers"])
async def test_falls_back_to_print_when_the_handshake_fails(fake, monkeypatch, why):
    kw = {}
    if why == "old version":
        monkeypatch.setenv("FAKE_MODE", "noacp")
    elif why == "session gone":
        kw["session_id"] = "gone"
    else:
        monkeypatch.setenv("FAKE_BOOT", "20")
        monkeypatch.setattr(agy_acp, "HANDSHAKE_TIMEOUT", 0.5)
        monkeypatch.setattr(agy_runner, "_CHECK_INTERVAL", 0.2)
    r = Run(fake, "hello", **kw)
    if why == "never answers":
        await r.until(lambda: r.input)
        await r.input.send("and this")
    text, _, _ = await r.done()
    assert text.startswith("PRINT[hello") and text.count("PRINT") == 1
    assert ("and this" in text) == (why == "never answers")
    assert not _sent("session/prompt")


async def test_print_is_used_when_asked_or_when_approval_is_needed(fake, monkeypatch):
    assert (await Run(fake, "a", permission_mode="plan").done())[0] == "PRINT[a]"
    monkeypatch.setenv("AGY_TRANSPORT", "print")
    assert (await Run(fake, "b").done())[0] == "PRINT[b]"
    monkeypatch.setenv("XIMEN_AGY_TRANSPORT", "acp")
    assert (await Run(fake, "c", extra_env={"CC_LARK_PROFILE": "ximen"}).done())[0] == "ECHO[c]"


async def test_hot_restart_hands_over_a_running_task(fake, monkeypatch):
    if os.environ["CC_LARK_RUN_HOST"] == "0":
        pytest.skip("只有托管的进程能交接")
    monkeypatch.setenv("FAKE_DELAY", "0.4")
    r = Run(fake, "RUN4")
    await r.until(lambda: r.input)
    assert r.proc.hot_snapshot() is None  # 握手没完不交接
    await r.until(lambda: r.tools)
    await r.input.send("before")
    await r.input.send("queued", "later")
    snap = {}

    def handoff():
        snap.update(json.loads(json.dumps(r.proc.hot_snapshot() or {})))
        return snap

    await r.until(handoff)
    seen = "".join(r.text)
    r.proc.detach()  # 旧 bot 走了：断开连接，子进程照跑
    r.task.cancel()

    r2 = Run(fake, "ignored", adopt=snap)
    await r2.until(lambda: r2.tools)
    assert await r2.input.send("after")
    text, sid, _ = await r2.done()
    assert text == "begin\nECHO[RUN4|before|after]\nECHO[queued]" and sid == "acp-1"
    assert (seen + "".join(r2.text)).strip() == text
    assert len([1 for m in _log() if isinstance(m, list)]) == 1  # 没有另起进程


def test_child_agent_updates_are_ignored():
    tr = agy_acp.AcpTranslator()
    tr.feed({"id": 1, "result": {"sessionId": "me"}})
    update = {"sessionUpdate": "agent_message_chunk", "messageId": "s1", "content": {"text": "x"}}
    assert tr.feed({"method": "session/update", "params": {"sessionId": "child", "update": update}}) == []
    assert tr.feed({"method": "session/update", "params": {"sessionId": "me", "update": update}})


def test_recovered_error_is_not_reported():
    tr = agy_acp.AcpTranslator()

    def text(step, body):
        update = {"sessionUpdate": "agent_message_chunk", "messageId": step, "content": {"text": body}}
        return tr.feed({"method": "session/update", "params": {"update": update}})

    text("s1", "\n⚠ agent executor error: boom")
    text("s1", " more")
    assert tr.error.endswith("boom more") and tr.text == ""
    text("s2", "fine now")
    assert tr.error == "" and tr.text == "fine now"
