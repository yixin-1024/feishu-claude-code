"""查子进程：Linux 读 /proc，不在事件循环里起 pgrep；没有 /proc 的机器退回 pgrep。"""

import subprocess
import sys

import pytest

import proc_children

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="读 /proc")


@pytest.fixture
def parent():
    """一个能按要求起 / 收子进程的 shell。"""
    p = subprocess.Popen(["sh"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def run(cmd):
        p.stdin.write(cmd + "; echo ok\n")
        p.stdin.flush()
        assert p.stdout.readline() == "ok\n"

    p.run = run
    yield p
    p.stdin.close()
    p.wait(5)
    p.stdout.close()


@linux_only
def test_reads_proc_without_spawning(parent, monkeypatch):
    def no_spawn(*a, **k):
        raise AssertionError("不该再起 pgrep")

    monkeypatch.setattr(proc_children.subprocess, "run", no_spawn)
    assert proc_children.has_children(parent.pid) is False
    parent.run("sleep 30 >/dev/null & child=$!")
    assert proc_children.has_children(parent.pid) is True
    parent.run("kill $child; wait $child 2>/dev/null")
    assert proc_children.has_children(parent.pid) is False


@linux_only
def test_child_started_from_another_thread_counts():
    """/proc 按线程记子进程：claude（多线程）从工作线程起的命令也要算。"""
    code = (
        "import subprocess, sys, threading\n"
        "t = threading.Thread(target=lambda: (subprocess.Popen(['sleep', '30'], stdout=subprocess.DEVNULL),"
        " print('ok', flush=True), sys.stdin.read()))\n"
        "t.start(); t.join()\n"
        "import os; os.system('pkill -P %d sleep' % os.getpid())\n"
    )
    p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline() == "ok\n"
        assert proc_children.has_children(p.pid) is True
    finally:
        p.communicate("", timeout=10)


@linux_only
def test_dead_process_has_none(monkeypatch):
    p = subprocess.Popen(["true"])
    p.wait()
    monkeypatch.setattr(proc_children.subprocess, "run", lambda *a, **k: pytest.fail("进程没了不用问 pgrep"))
    assert proc_children.has_children(p.pid) is False


@pytest.mark.parametrize(("code", "expected"), [(0, True), (1, False)])
def test_falls_back_to_pgrep_without_proc(monkeypatch, code, expected):
    monkeypatch.setattr(proc_children, "_from_proc", lambda pid: None)
    seen = []

    def fake_run(cmd, **k):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, code)

    monkeypatch.setattr(proc_children.subprocess, "run", fake_run)
    assert proc_children.has_children(4242) is expected
    assert seen == [["pgrep", "-P", "4242"]]


def test_runners_share_it():
    import claude_pty
    import claude_runner

    assert claude_runner._has_children is proc_children.has_children
    assert claude_pty._has_children is proc_children.has_children
