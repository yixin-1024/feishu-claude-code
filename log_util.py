"""结构化日志辅助。

目的：把散落在各模块里的 `print(f"[{profile}][warn] ...")` 收口成一个函数，
统一前缀和时间戳格式，多 profile 后日志可 grep。

不引入 logging 框架（成本大、配置散）；保持 print 兼容，
只在前缀格式上做约束。

格式：
    [2026-05-13T10:23:45] [profile][module][level] message

用法：
    from log_util import log
    log("yushitai", "dispatcher", "info", "收到 Boss 消息")
    log("yushitai", "spawn", "error", f"失败: {e}")

约定 level：debug / info / warn / error
约定 module：dispatcher / spawn / scheduler / runtime / prompt / ...
"""

from __future__ import annotations

import logging
import re
import sys
from datetime import datetime


def log(profile: str, module: str, level: str, msg: str) -> None:
    """统一日志输出。同步 + flush，保证 launchd / docker 抓得到。"""
    ts = datetime.now().isoformat(timespec="seconds")
    print(f"[{ts}] [{profile}][{module}][{level}] {msg}", flush=True)


def warn(profile: str, module: str, msg: str) -> None:
    log(profile, module, "warn", msg)


def error(profile: str, module: str, msg: str) -> None:
    log(profile, module, "error", msg)


def info(profile: str, module: str, msg: str) -> None:
    log(profile, module, "info", msg)


def debug(profile: str, module: str, msg: str) -> None:
    log(profile, module, "debug", msg)


def exception(profile: str, module: str, msg: str) -> None:
    """带 traceback 的 error。"""
    log(profile, module, "error", msg)
    import traceback

    traceback.print_exc(file=sys.stdout)
    sys.stdout.flush()


# ── 给没走 log() 的 print 行补时间戳 ─────────────────────────────
# scheduler / thread_context / feishu_client 等 ~150 处还是 `print("[scheduler/wake] …")`，
# 这些行没有时间，排查时只能靠上下文猜。不逐个改调用点，在入口给 stdout 套一层：
# 行首是 "[" 但不是 "[20xx-"（log() 自带）也不是 "[Lark]"（SDK 自带）的，补一个 "[时间] "。
# 多行消息的续行（行首不是 "["）原样输出，不打乱 grep -A 的阅读习惯。


class _TimestampStdout:
    def __init__(self, raw):
        self._raw = raw
        self._at_line_start = True

    @staticmethod
    def _needs_ts(line: str) -> bool:
        return line.startswith("[") and not line.startswith("[20") and not line.startswith("[Lark]")

    def write(self, s):
        if not s:
            return 0
        out = []
        for piece in s.splitlines(keepends=True):
            if self._at_line_start and self._needs_ts(piece):
                out.append(f"[{datetime.now().isoformat(timespec='seconds')}] ")
            out.append(piece)
            self._at_line_start = piece.endswith("\n")
        self._raw.write("".join(out))
        return len(s)

    def __getattr__(self, name):
        return getattr(self._raw, name)


def install_stdout_timestamps() -> None:
    """只在 main 入口调一次。测试 / 子工具不装，capsys 照常工作。"""
    if not isinstance(sys.stdout, _TimestampStdout):
        sys.stdout = _TimestampStdout(sys.stdout)


# ── Lark SDK 的日志里不留长连接凭证 ─────────────────────────────
# SDK 每次连上 / 断开都把整条 wss 地址写进日志（connected to … / disconnected to …），地址里的
# access_key 和 ticket 是这条长连接的凭证。日志常被 grep 出来贴进话题和文档，所以落盘前把这两个值
# 抹掉；device_id、conn_id 留着，排查断线靠它们对。

_WS_SECRET_RE = re.compile(r"\b(access_key|ticket)=[^&\s\]]+")


def redact_ws_secrets(text: str) -> str:
    return _WS_SECRET_RE.sub(r"\1=***", text)


class _RedactWsSecrets(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        clean = redact_ws_secrets(msg)
        if clean != msg:
            record.msg, record.args = clean, None
        return True


def install_lark_log_redaction() -> None:
    """只在 main 入口调一次。挂在 SDK 的 "Lark" logger 上，它下面所有 handler 都吃得到。"""
    sdk_logger = logging.getLogger("Lark")
    if not any(isinstance(f, _RedactWsSecrets) for f in sdk_logger.filters):
        sdk_logger.addFilter(_RedactWsSecrets())
