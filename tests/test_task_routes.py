"""派活归属表：绑一条只追加一行，不再整份重写；坏了照旧报错，不当成空表。"""

import json
import os

import pytest

import task_routes


def _bind(i, **over):
    return task_routes.bind(
        **{"chat_id": "oc", "thread_id": f"omt_{i}", "profile": "main", "user_id": "ou", "anchor": f"om_{i}", **over}
    )


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(task_routes, "_cache", None)


def _reload(monkeypatch):
    """像刚重启的进程那样只信磁盘。"""
    monkeypatch.setattr(task_routes, "_cache", None)


def test_bind_appends_and_leaves_the_main_file_alone(monkeypatch):
    with open(task_routes._path(), "w") as f:
        json.dump({}, f)
    before = os.stat(task_routes._path())
    first, second = _bind(1), _bind(2)
    after = os.stat(task_routes._path())
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    _reload(monkeypatch)
    assert task_routes.get("oc", "omt_1") == first
    assert task_routes.get("oc", "om_2") == second


def test_reads_the_table_written_by_older_versions():
    old = {"chat_id": "oc", "thread_id": "omt_9", "profile": "agy", "user_id": "ou", "anchor": "om_9"}
    with open(task_routes._path(), "w") as f:
        json.dump({"oc:omt_9": old, "oc:om_9": old}, f)
    assert task_routes.get("oc", "omt_9") == old
    with pytest.raises(ValueError, match="conflicting"):
        _bind(9)


def test_table_is_parsed_once_until_a_file_changes(monkeypatch):
    _bind(1)
    task_routes.get("oc", "omt_1")
    parsed = []
    real = json.loads
    monkeypatch.setattr(task_routes.json, "loads", lambda s: parsed.append(1) or real(s))
    for _ in range(5):
        task_routes.get("oc", "omt_1")
        _bind(1)  # 重复绑同一条：什么都不写
    assert parsed == []
    other = {"chat_id": "oc", "thread_id": "omt_5", "profile": "agy", "user_id": "ou", "anchor": "om_5"}
    with open(task_routes._log_path(), "a") as f:
        f.write(json.dumps({"keys": ["oc:omt_5"], "record": other}) + "\n")
    assert task_routes.get("oc", "omt_5") == other, "别的进程写的要看得到"


def test_returned_record_is_a_copy():
    _bind(1)["profile"] = "hacked"
    task_routes.get("oc", "omt_1")["profile"] = "hacked"
    assert task_routes.get("oc", "omt_1")["profile"] == "main"


def test_canonicalized_thread_survives_reload(monkeypatch):
    _bind(1, thread_id="om_1")
    record = _bind(1)
    _reload(monkeypatch)
    assert task_routes.get("oc", "om_1") == record == task_routes.get("oc", "omt_1")


@pytest.mark.parametrize("cut", [1, 5, 40])
def test_line_cut_short_by_a_crash_is_dropped_and_healed(monkeypatch, cut):
    first = _bind(1)
    _bind(2, profile="甲乙丙")
    with open(task_routes._log_path(), "rb") as f:
        data = f.read()
    with open(task_routes._log_path(), "wb") as f:
        f.write(data[:-cut])
    _reload(monkeypatch)
    assert task_routes.get("oc", "omt_1") == first
    assert task_routes.get("oc", "omt_2") is None
    third = _bind(3)
    _reload(monkeypatch)
    assert task_routes.get("oc", "omt_1") == first
    assert task_routes.get("oc", "omt_3") == third


@pytest.mark.parametrize("bad", ["{bad\n", "[]\n", '{"keys": "x"}\n'])
def test_corrupt_log_fails_closed(monkeypatch, bad):
    _bind(1)
    with open(task_routes._log_path(), "a") as f:
        f.write(bad)
    with pytest.raises(ValueError):
        task_routes.get("oc", "omt_1")
    with pytest.raises(ValueError):
        _bind(2)


def test_long_log_is_folded_into_the_main_file(monkeypatch):
    monkeypatch.setattr(task_routes, "_LOG_MAX_LINES", 3)
    records = [_bind(i) for i in range(5)]
    with open(task_routes._path()) as f:
        assert len(json.load(f)) == 8
    with open(task_routes._log_path()) as f:
        assert len(f.readlines()) == 1
    _reload(monkeypatch)
    assert [task_routes.get("oc", f"omt_{i}") for i in range(5)] == records


def test_failed_append_is_not_remembered(monkeypatch):
    _bind(1)
    monkeypatch.setattr(task_routes.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        _bind(2)
    assert task_routes._cache is None
