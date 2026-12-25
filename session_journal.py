"""会话文件的追加日志：两次整份写盘之间，每个会话的改动先追加在这里。

sessions-main.json 有 3.6MB，以前改一个会话的一个字段也整份重写：在事件循环里序列化 43ms，
一天写 5GB 多。现在改一个会话 = 往 sessions-main.journal 追加一行（这个会话的完整内容），
主文件隔几分钟才整份写一次。写进日志就算存好了：进程随时被杀，下次启动从「主文件 + 日志」
拼回来，和以前一样一条不丢。

怎么知道日志里哪些行主文件已经有了：每次追加、每次整份写都领一个递增的序号，主文件里记着
自己写到哪个序号（SNAPSHOT_KEY），启动时只重放序号更大的行。所以在「主文件写好了、日志还没
清」中间被杀也没关系。
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable

# 主文件里记序号的那一项。和用户桶平级；老版本的代码会把它当成一个空用户，不受影响。
SNAPSHOT_KEY = "__snapshot__"

# 主文件比日志新出这么多秒 = 期间换回过不认识日志的老版本，它写的主文件更新，日志作废。
_FOREIGN_WRITE_SECONDS = 60.0


class SessionJournal:
    def __init__(self, main_path: str):
        self.path = os.path.splitext(main_path)[0] + ".journal"
        self._main_path = main_path
        self._lock = threading.Lock()
        self._seq = 0
        self._last_appended = 0
        self._new_line = True  # 上个进程可能死在写一半的行上：本进程第一行先换行隔开

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def pending(self, snapshot_seq: int) -> bool:
        """有没有 snapshot_seq 那次整份写没带上的改动。"""
        return self._last_appended > snapshot_seq

    def append(self, uid: str, chat_key: str, entry: dict) -> None:
        """追加一个会话的当前内容。返回时已经交给系统，进程被杀不会丢；写不进抛 OSError。"""
        with self._lock:
            seq = self._seq + 1
            line = json.dumps([seq, uid, chat_key, entry], ensure_ascii=False, separators=(",", ":")) + "\n"
            data = (("\n" if self._new_line else "") + line).encode("utf-8")
            self._new_line = True  # 写到一半失败的话，下一行重新隔开
            # 每次重新打开：别的进程（或下面的 trim）换过文件时，不会写进已经删掉的那份
            with open(self.path, "ab", buffering=0) as f:
                if f.write(data) != len(data):
                    raise OSError(f"{self.path} 没写完整")
            self._new_line = False
            self._seq = self._last_appended = seq

    def replay(self, data: dict, bucket: Callable[[str], dict]) -> int:
        """把主文件没带上的改动补进 data，返回补了几条。只读，不动磁盘上的文件。"""
        mark = data.pop(SNAPSHOT_KEY, None)
        base = mark.get("seq") if isinstance(mark, dict) else None
        self._seq = base if isinstance(base, int) else 0
        base = self._seq
        try:
            with open(self.path, "rb") as f:
                lines = f.read().split(b"\n")
                written = os.fstat(f.fileno()).st_mtime
        except OSError:
            return 0
        rows = [r for r in map(_parse, lines) if r is not None]
        if not rows:
            return 0
        self._seq = self._last_appended = max(base, *(r[0] for r in rows))
        try:
            stale = os.path.getmtime(self._main_path) - written > _FOREIGN_WRITE_SECONDS
        except OSError:
            stale = False  # 主文件没了，更要靠日志
        if stale:
            return 0
        fresh = [r for r in rows if r[0] > base]
        for _seq, uid, chat_key, entry in fresh:
            bucket(uid)[chat_key] = entry
        return len(fresh)

    def trim(self, snapshot_seq: int, write: Callable[[str, str], None]) -> None:
        """主文件写到 snapshot_seq 了：丢掉它已经带上的行，之后追加的留着。"""
        with self._lock:
            try:
                if self._last_appended <= snapshot_seq:
                    os.unlink(self.path)
                    return
                with open(self.path, "rb") as f:
                    lines = f.read().split(b"\n")
            except FileNotFoundError:
                return
            keep = [line for line in lines if (row := _parse(line)) is not None and row[0] > snapshot_seq]
            write(self.path, b"".join(line + b"\n" for line in keep).decode("utf-8"))


def _parse(line: bytes) -> tuple[int, str, str, dict] | None:
    """一行 → (序号, 用户桶, 会话 key, 内容)。空行、写到一半被杀的残行返回 None。"""
    try:
        seq, uid, chat_key, entry = json.loads(line)
    except ValueError:
        return None
    if isinstance(seq, int) and isinstance(uid, str) and isinstance(chat_key, str) and isinstance(entry, dict):
        return seq, uid, chat_key, entry
    return None
