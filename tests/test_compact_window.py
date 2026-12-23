"""卡片「上下文 x / y」的 y：设了自动压缩窗口就用它，不再写模型窗口 1M。

12-23 yixin：卡片写着 359k / 1M (35.9%)，下一轮就被压成 94k —— CLI 默认 40 万就压，
分母写 1M 会让人以为还早。
"""

import asyncio
import json
import os
import sys

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import compact_window
import workspace_isolation
from claude_runner import run_claude
from dispatcher import _format_usage_footer
from tests.test_compact_status import _INIT, _Proc, _text


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv(compact_window.ENV_KEY, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    def write(settings):
        body = settings if isinstance(settings, str) else json.dumps(settings)
        (tmp_path / "settings.json").write_text(body, encoding="utf-8")
        return str(tmp_path)
    return write


@pytest.mark.parametrize("raw, want", [
    (660000, 660_000), ("660k", 660_000), ("1M", 1_000_000), ("200000", 200_000),
    ("auto", 0), ("", 0), (None, 0), (True, 0), (66000, 0), ("66k", 0), ("很多", 0),
])
def test_parse_size(raw, want):
    assert compact_window.parse_size(raw) == want


def test_unset_or_broken_settings_keep_the_model_window(home, tmp_path):
    assert compact_window.effective_window(1_000_000) == 1_000_000   # 没有 settings.json
    for bad in ({}, {"autoCompactWindow": "auto"}, "{坏 json", "[]"):
        home(bad)
        assert compact_window.effective_window(1_000_000) == 1_000_000


def test_never_larger_than_the_model_window(home):
    home({"autoCompactWindow": 660000})
    assert compact_window.effective_window(1_000_000) == 660_000
    assert compact_window.effective_window(200_000) == 200_000


def test_per_model_entry_wins_over_the_top_level(home):
    home({"autoCompactWindow": 660000, "modelSettings": {
        "claude-opus-5-6": {"autoCompactWindow": 500000},
        "claude-fable-5-2": {"autoCompactWindow": "auto"},
        "claude-sonnet-5-6": {"effortLevel": "high"}}})
    size = compact_window.configured_size
    assert size("claude-opus-5-6[1m]") == 500_000
    assert size("claude-opus-5-6-20261221") == 500_000
    assert size("claude-fable-5-2[1m]") == 0
    assert size("claude-sonnet-5-6") == 660_000
    assert size("claude-haiku-5-5") == 660_000


def test_env_var_wins_and_the_bots_own_config_dir_is_read(home, tmp_path):
    home({"autoCompactWindow": 660000})
    other = tmp_path / "research"
    other.mkdir()
    (other / "settings.json").write_text('{"autoCompactWindow": 300000}', encoding="utf-8")
    assert compact_window.configured_size("", {"CLAUDE_CONFIG_DIR": str(other)}) == 300_000
    assert compact_window.configured_size("", {compact_window.ENV_KEY: "800k"}) == 800_000


@pytest.mark.parametrize("settings, tail", [
    ({"autoCompactWindow": 660000}, "359k / 660k (54.4%)"),
    ({}, "359k / 1M (35.9%)"),
])
def test_card_footer_end_to_end(home, monkeypatch, settings, tail):
    home(settings)
    monkeypatch.setenv("CLAUDE_RUNNER", "print")
    proc = _Proc([_INIT, _text("好了"), {
        "type": "result", "session_id": "sid_1", "result": "好了",
        "usage": {"input_tokens": 2, "cache_read_input_tokens": 357998, "output_tokens": 1000},
        "modelUsage": {"claude-fable-5-2[1m]": {"contextWindow": 1_000_000}}}])

    async def fake_exec(*_a, **_k):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    got = []

    async def on_usage(usage):
        got.append(usage)

    asyncio.run(run_claude("hi", on_usage=on_usage))
    assert _format_usage_footer(got[-1], "fable[1m]") == f"— 📊 上下文 {tail}"


def test_isolated_workspace_compacts_at_the_same_point():
    assert workspace_isolation.claude_settings()["autoCompactWindow"] == 660_000
