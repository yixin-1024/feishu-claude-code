"""QUOTA_NOTIFY_PAUSED=1：暂停「📊 Claude Max 用量通报」，其余照常。

只停那一条通报——额度照拉、阈值水位照记（恢复后不补发暂停期间跨过的旧水位）、
账户切换判定照跑；开关走 .env 热重读，不用重启。
"""

from __future__ import annotations

import json
import os

import pytest

import bot_config
import quota_watcher as qw
from command_handlers import claude_usage


class _Switcher:
    def __init__(self):
        self.calls = 0

    def maybe_switch(self):
        self.calls += 1


@pytest.fixture
def watcher(tmp_path, monkeypatch):
    """假额度 + 临时 state 文件。返回 (设置当前额度, 已发消息列表, state 路径)。"""
    state_file = tmp_path / "quota_state.json"
    monkeypatch.setattr(qw, "_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(qw, "_STATE_FILE", str(state_file))
    monkeypatch.delenv("QUOTA_NOTIFY_PAUSED", raising=False)  # 本机 .env 可能已经设了
    cur = {"ok": True, "u5h": 0.10, "r5h": None, "u7d": 0.10, "r7d": None}
    monkeypatch.setattr(claude_usage, "fetch_quota_headers", lambda: dict(cur))
    sent: list[str] = []
    qw.poll_once(sent.append)  # 首轮只落水位、不通报
    assert sent == []
    return cur, sent, state_file


def test_sends_when_not_paused(watcher):
    cur, sent, _ = watcher
    cur["u5h"] = 0.30
    qw.poll_once(sent.append)
    assert len(sent) == 1
    assert "Claude Max 用量通报" in sent[0] and "25%" in sent[0]


@pytest.mark.parametrize("val", ["1", "true", "ON", " yes "])
def test_paused_sends_nothing_but_keeps_state_and_switcher(watcher, monkeypatch, val):
    cur, sent, state_file = watcher
    monkeypatch.setenv("QUOTA_NOTIFY_PAUSED", val)
    sw = _Switcher()

    cur["u5h"] = 0.80  # 跨 25/50/75
    qw.poll_once(sent.append, switcher=sw)
    cur["u5h"] = 0.05  # 窗口重置
    qw.poll_once(sent.append, switcher=sw)

    assert sent == []
    assert sw.calls == 2  # 账户切换判定不受影响
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["5h"]["util"] == 0.05 and state["5h"]["crossed"] == []


def test_resume_does_not_backfill_thresholds_crossed_while_paused(watcher, monkeypatch):
    cur, sent, _ = watcher
    monkeypatch.setenv("QUOTA_NOTIFY_PAUSED", "1")
    cur["u7d"] = 0.60  # 暂停期间跨 25/50
    qw.poll_once(sent.append)

    monkeypatch.setenv("QUOTA_NOTIFY_PAUSED", "0")
    qw.poll_once(sent.append)  # 恢复后水位没变：不补发
    assert sent == []

    cur["u7d"] = 0.76  # 恢复后新跨 75：照常发
    qw.poll_once(sent.append)
    assert len(sent) == 1 and "75%" in sent[0]


@pytest.mark.parametrize("val", ["", "0", "false", "off"])
def test_falsy_values_do_not_pause(monkeypatch, val):
    monkeypatch.setenv("QUOTA_NOTIFY_PAUSED", val)
    assert qw.notify_paused() is False


def test_env_hot_reload_syncs_the_switch(monkeypatch):
    """.env 加 / 删这一行，热重读把它同步进 / 删出 os.environ（watcher 每次 poll 现读）。"""
    monkeypatch.delenv("QUOTA_NOTIFY_PAUSED", raising=False)
    bot_config._sync_live_env_models("main", {"QUOTA_NOTIFY_PAUSED": "1"})
    assert os.environ.get("QUOTA_NOTIFY_PAUSED") == "1" and qw.notify_paused()
    bot_config._sync_live_env_models("main", {})
    assert "QUOTA_NOTIFY_PAUSED" not in os.environ and not qw.notify_paused()
