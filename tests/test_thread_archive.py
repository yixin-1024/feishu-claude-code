"""话题归档：久不活跃的话题移出 sessions-*.json，回到老话题时透明取回。

12-20 线上 sessions-main.json 11MB、9771 个话题里 6661 个 30 天没动，每次保存
indent=2 整份重写 350ms 且卡在共用事件循环里。
"""

import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import session_store
from session_store import SHARED_THREAD_UID, SessionStore

OLD = "oc_old:omt_old"
NEW = "oc_new:omt_new"


def _seed(tmp_path):
    data = {
        SHARED_THREAD_UID: {
            OLD: {
                "current": {
                    "session_id": "sid-old",
                    "runner": "claude",
                    "started_at": "2026-06-01T10:00:00",
                    "cwd": "/tmp",
                },
                "history": [],
            },
            NEW: {
                "current": {
                    "session_id": "sid-new",
                    "runner": "claude",
                    "started_at": "2026-06-01T10:00:00",
                    "cwd": "/tmp",
                },
                "history": [],
                "last_active_at": "2026-12-19T10:00:00",
            },
            "summaries": {"sid-old": "老话题"},
        }
    }
    (tmp_path / "sessions-t.json").write_text(json.dumps(data))


def _store(tmp_path, monkeypatch) -> SessionStore:
    monkeypatch.setattr(session_store, "SESSIONS_DIR", str(tmp_path))
    monkeypatch.setattr(session_store, "THREAD_ARCHIVE_DAYS", 30)
    return SessionStore(profile="t", shared_thread_sessions=True)


def _live(store) -> dict:
    return dict(store._data[SHARED_THREAD_UID])


async def test_stale_threads_archived_on_load_and_restored_on_access(tmp_path, monkeypatch):
    _seed(tmp_path)
    store = _store(tmp_path, monkeypatch)

    # last_active_at 新的留下；只有 started_at 的老话题进了归档；summaries 不动
    assert NEW in _live(store) and OLD not in _live(store)
    assert "summaries" in _live(store)
    main = json.loads((tmp_path / "sessions-t.json").read_text())
    archive = json.loads((tmp_path / "sessions-t.archive.json").read_text())
    assert OLD not in main[SHARED_THREAD_UID] and OLD in archive

    # 有人回到老话题：会话原样接上
    assert store.has_chat_record("ou_a", OLD)
    cur = await store.get_current_raw("ou_a", OLD)
    assert cur["session_id"] == "sid-old"
    await store.set_last_seen("ou_a", OLD, "om_1")
    store._save()

    # 取回后随主文件保存，带上活跃时间，下次启动不会再被归档
    main = json.loads((tmp_path / "sessions-t.json").read_text())
    assert main[SHARED_THREAD_UID][OLD]["last_active_at"].startswith(datetime.now().strftime("%Y-%m-%d"))
    store2 = _store(tmp_path, monkeypatch)
    assert OLD in _live(store2)


async def test_unknown_thread_still_creates_fresh_session(tmp_path, monkeypatch):
    _seed(tmp_path)
    store = _store(tmp_path, monkeypatch)
    assert not store.has_chat_record("ou_a", "oc_x:omt_never")
    cur = await store.get_current_raw("ou_a", "oc_x:omt_never")
    assert cur["session_id"] is None


def test_archive_disabled_with_zero_days(tmp_path, monkeypatch):
    _seed(tmp_path)
    monkeypatch.setattr(session_store, "SESSIONS_DIR", str(tmp_path))
    monkeypatch.setattr(session_store, "THREAD_ARCHIVE_DAYS", 0)
    store = SessionStore(profile="t", shared_thread_sessions=True)
    assert OLD in _live(store)
    assert not (tmp_path / "sessions-t.archive.json").exists()


def test_saved_file_is_compact(tmp_path, monkeypatch):
    _seed(tmp_path)
    store = _store(tmp_path, monkeypatch)
    store._save()
    text = (tmp_path / "sessions-t.json").read_text()
    assert "\n" not in text and ": " not in text
