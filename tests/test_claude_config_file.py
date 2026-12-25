import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import account_switcher
import claude_pty
from claude_config_file import update_config


def test_pty_and_identity_share_only_the_per_test_config(tmp_path):
    path = tmp_path / ".claude.json"
    assert Path(claude_pty.CLAUDE_CONFIG_PATH) == path == Path(account_switcher.IDENTITY_PATH)
    path.write_text('{"other": "保留"}')
    old_tmp = tmp_path / ".claude.json.tmp"
    old_tmp.write_text("unrelated")
    folders = [str(tmp_path / f"project{i}") for i in range(16)]
    with ThreadPoolExecutor(max_workers=8) as executor:
        jobs = [executor.submit(claude_pty._ensure_cwd_trusted, cwd) for cwd in folders]
        identity = executor.submit(account_switcher._patch_identity, {"userID": "test"})
        for job in jobs:
            job.result()
        assert identity.result()[0]
    cfg = json.loads(path.read_text())
    assert cfg["other"] == "保留" and cfg["userID"] == "test"
    assert set(cfg["projects"]) == set(folders)
    assert all(p["hasTrustDialogAccepted"] for p in cfg["projects"].values())
    assert old_tmp.read_text() == "unrelated"
    assert path.stat().st_mode & 0o077 == 0


def test_bad_config_is_not_replaced(tmp_path):
    path = tmp_path / ".claude.json"
    path.write_text("{}invalid")
    claude_pty._ensure_cwd_trusted(str(tmp_path))
    assert not account_switcher._patch_identity({"userID": "test"})[0]
    assert path.read_text() == "{}invalid"


def test_failed_publish_preserves_config_and_cleans_up(tmp_path, monkeypatch):
    path = tmp_path / ".claude.json"
    path.write_text("{}")

    def fail(*args):
        raise OSError("publish failed")

    monkeypatch.setattr("claude_config_file.os.replace", fail)
    with pytest.raises(OSError, match="publish failed"):
        update_config(str(path), lambda cfg: True)
    assert path.read_text() == "{}"
    assert {p.name for p in tmp_path.glob(".claude.json.*")} == {".claude.json.cc-lark.lock"}
