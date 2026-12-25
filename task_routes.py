"""Persistent dispatch ownership, independent of runner session IDs and run lifetime.

Two files: `task_routes.json` holds every record, `task_routes.json.log` holds the ones bound
since it was last rewritten, one JSON line each. Records are never dropped, so the file only grows
(1.8MB / 6500 keys on 2026-12-25); rewriting it for each dispatch blocked the event loop for 60ms.
Binding now appends one line, and the parsed table stays in memory until either file changes.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading

_LOCK = threading.RLock()

# Fold the log back into the main file once it gets this long (a few weeks of dispatches).
_LOG_MAX_LINES = 1000

_cache: dict | None = None
_cache_sig: tuple = ()
_log_lines = 0
_log_torn = False  # the log ends in a half-written line (killed mid-append)


def _path() -> str:
    return os.getenv("CC_LARK_TASK_ROUTES", "").strip() or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "data", "task_routes.json"
    )


def _log_path() -> str:
    return _path() + ".log"


def _signature() -> tuple:
    sig = []
    for path in (_path(), _log_path()):
        try:
            st = os.stat(path)
            sig.append((path, st.st_ino, st.st_size, st.st_mtime_ns))
        except FileNotFoundError:
            sig.append((path, 0, 0, 0))
    return tuple(sig)


def _load() -> dict:
    """The full table, re-read only when a file changed on disk. Callers must not mutate it."""
    global _cache, _cache_sig, _log_lines, _log_torn
    sig = _signature()
    if _cache is not None and sig == _cache_sig:
        return _cache
    try:
        with open(_path(), encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("invalid task route store")
    # Corrupt ownership must fail closed, never become an empty registry.
    try:
        with open(_log_path(), "rb") as stream:  # bytes: a torn tail may end inside a character
            lines = stream.read().split(b"\n")
    except FileNotFoundError:
        lines = [b""]
    # An unterminated last line was never acknowledged by bind(); every other line must parse.
    tail = lines.pop()
    for line in lines:
        entry = json.loads(line)
        if not isinstance(entry, dict) or not isinstance(entry.get("keys"), list):
            raise ValueError("invalid task route log")
        for key in entry["keys"]:
            data[key] = entry["record"]
    _cache, _cache_sig, _log_lines, _log_torn = data, sig, len(lines), bool(tail)
    return data


def get(chat_id: str, thread_id: str) -> dict | None:
    with _LOCK:
        record = _load().get(f"{chat_id}:{thread_id}")
        if record is None:
            return None
        if (
            not isinstance(record, dict)
            or any(
                not isinstance(record.get(k), str) or not record[k]
                for k in ("chat_id", "thread_id", "profile", "user_id", "anchor")
            )
            or record["chat_id"] != chat_id
            or thread_id not in (record["thread_id"], record["anchor"])
        ):
            raise ValueError("invalid task ownership record")
        return dict(record)


def bind(*, chat_id: str, thread_id: str, profile: str, user_id: str, anchor: str) -> dict:
    record = {"chat_id": chat_id, "thread_id": thread_id, "profile": profile, "user_id": user_id, "anchor": anchor}
    if any(not isinstance(v, str) or not v for v in record.values()):
        raise ValueError("incomplete task ownership")
    with _LOCK:
        data = _load()
        # The om_ anchor is also a valid lookup key when thread resolution was delayed.
        keys = sorted({f"{chat_id}:{thread_id}", f"{chat_id}:{anchor}"})
        for key in keys:
            existing = data.get(key)
            canonicalizing = (
                isinstance(existing, dict)
                and existing.get("thread_id") == anchor
                and thread_id.startswith("omt_")
                and {**existing, "thread_id": thread_id} == record
            )
            if existing is not None and existing != record and not canonicalizing:
                raise ValueError("conflicting task ownership")
        if all(data.get(key) == record for key in keys):
            return dict(record)  # already on disk
        updated = dict.fromkeys(keys, record)
        if _log_torn or _log_lines >= _LOG_MAX_LINES:
            _rewrite({**data, **updated})
        else:
            _append(keys, record, updated)
    return dict(record)


def _append(keys: list[str], record: dict, updated: dict) -> None:
    global _cache, _cache_sig, _log_lines
    line = json.dumps({"keys": keys, "record": record}, ensure_ascii=False) + "\n"
    os.makedirs(os.path.dirname(_log_path()) or ".", exist_ok=True)
    data, before = _cache, _cache_sig
    # Anything going wrong half way leaves the cache dropped, so the next call trusts the disk only.
    _cache = None
    fd = os.open(_log_path(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        size = os.fstat(fd).st_size
        payload = line.encode("utf-8")
        if os.write(fd, payload) != len(payload):
            raise OSError("short write to task route log")
        os.fsync(fd)
    finally:
        os.close(fd)
    if size != before[1][2]:
        return  # another process appended in between: re-read next time
    data.update(updated)
    _cache, _cache_sig = data, _signature()
    _log_lines += 1


def _rewrite(data: dict) -> None:
    """Fold everything into the main file. Dying before the unlink is harmless: the log replays to
    the same table."""
    global _cache
    _cache = None
    directory = os.path.dirname(_path()) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=".task-routes-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, _path())
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    try:
        os.unlink(_log_path())
    except FileNotFoundError:
        pass
