"""run_host 的输出泵写盘：磁盘写满（ENOSPC）时别崩、原地重试、不丢字节。

2026-12-30 事故：一个 agent 的死循环把 /tmp 写满，run_host._pump 在 os.write 抛 ENOSPC 时
整条线程崩掉，stdout 从此不再排空，那条 pi 会话即便磁盘腾出来也永久卡死。这里锁住修好后的行为。
"""

import errno
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import run_host


class FakeWriter:
    """假的 os.write：可按需先抛几次指定 errno，再正常写；也能模拟部分写。"""

    def __init__(self, *, fail_times: int = 0, err: int = errno.ENOSPC, partial: int | None = None):
        self.buf = bytearray()
        self.fail_times = fail_times
        self.err = err
        self.partial = partial

    def write(self, fd: int, data) -> int:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise OSError(self.err, os.strerror(self.err))
        b = bytes(data)
        if self.partial is not None:
            b = b[: self.partial]
        self.buf += b
        return len(b)


def test_enospc_retries_then_writes_everything(monkeypatch):
    fake = FakeWriter(fail_times=3, err=errno.ENOSPC)
    monkeypatch.setattr(run_host.os, "write", fake.write)
    stalls, resumes = [], []
    ok = run_host._write_all(
        7,
        b"hello world",
        on_stall=stalls.append,
        on_resume=lambda: resumes.append(1),
        _sleep=lambda *_: None,
    )
    assert ok is True
    assert bytes(fake.buf) == b"hello world"  # 一个字节都没丢
    assert stalls == [errno.ENOSPC]  # 一次卡顿只报一次，别刷屏
    assert resumes == [1]  # 磁盘恢复报一次


def test_edquot_also_retried(monkeypatch):
    fake = FakeWriter(fail_times=2, err=errno.EDQUOT)
    monkeypatch.setattr(run_host.os, "write", fake.write)
    ok = run_host._write_all(7, b"abc", _sleep=lambda *_: None)
    assert ok is True and bytes(fake.buf) == b"abc"


def test_partial_writes_advance_until_done(monkeypatch):
    fake = FakeWriter(partial=3)
    monkeypatch.setattr(run_host.os, "write", fake.write)
    ok = run_host._write_all(7, b"abcdefghij", _sleep=lambda *_: None)
    assert ok is True and bytes(fake.buf) == b"abcdefghij"


def test_interrupted_syscall_retries(monkeypatch):
    # OSError(EINTR, ...) 会被 Python 造成 InterruptedError 子类
    fake = FakeWriter(fail_times=2, err=errno.EINTR)
    monkeypatch.setattr(run_host.os, "write", fake.write)
    ok = run_host._write_all(7, b"xy", _sleep=lambda *_: None)
    assert ok is True and bytes(fake.buf) == b"xy"


def test_fatal_error_returns_false_without_crashing(monkeypatch):
    # 管道对端没了（EPIPE → BrokenPipeError）：不是磁盘问题，照旧收尾，返回 False
    fake = FakeWriter(fail_times=1, err=errno.EPIPE)
    monkeypatch.setattr(run_host.os, "write", fake.write)
    ok = run_host._write_all(7, b"data", _sleep=lambda *_: None)
    assert ok is False
    assert bytes(fake.buf) == b""
