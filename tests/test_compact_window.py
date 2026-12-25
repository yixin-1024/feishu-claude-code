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
from relay.run_text import format_usage_footer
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


@pytest.mark.parametrize(
    "raw, want",
    [
        (660000, 660_000),
        ("660k", 660_000),
        ("1M", 1_000_000),
        ("200000", 200_000),
        ("auto", 0),
        ("", 0),
        (None, 0),
        (True, 0),
        (66000, 0),
        ("66k", 0),
        ("很多", 0),
    ],
)
def test_parse_size(raw, want):
    assert compact_window.parse_size(raw) == want


def test_unset_or_broken_settings_keep_the_model_window(home, tmp_path):
    assert compact_window.effective_window(1_000_000) == 1_000_000  # 没有 settings.json
    for bad in ({}, {"autoCompactWindow": "auto"}, "{坏 json", "[]"):
        home(bad)
        assert compact_window.effective_window(1_000_000) == 1_000_000


def test_never_larger_than_the_model_window(home):
    home({"autoCompactWindow": 660000})
    # 窗口里要留 33k 给摘要，显示的是真正会压的那条线
    assert compact_window.effective_window(1_000_000) == 627_000
    assert compact_window.effective_window(200_000) == 167_000


def test_per_model_entry_wins_over_the_top_level(home):
    home(
        {
            "autoCompactWindow": 660000,
            "modelSettings": {
                "claude-opus-5-6": {"autoCompactWindow": 500000},
                "claude-fable-5-2": {"autoCompactWindow": "auto"},
                "claude-sonnet-5-6": {"effortLevel": "high"},
            },
        }
    )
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


@pytest.mark.parametrize(
    "settings, tail", [({"autoCompactWindow": 693000}, "359k / 660k (54.4%)"), ({}, "359k / 1M (35.9%)")]
)
def test_card_footer_end_to_end(home, monkeypatch, settings, tail):
    home(settings)
    monkeypatch.setenv("CLAUDE_RUNNER", "print")
    proc = _Proc(
        [
            _INIT,
            _text("好了"),
            {
                "type": "result",
                "session_id": "sid_1",
                "result": "好了",
                "usage": {"input_tokens": 2, "cache_read_input_tokens": 357998, "output_tokens": 1000},
                "modelUsage": {"claude-fable-5-2[1m]": {"contextWindow": 1_000_000}},
            },
        ]
    )

    async def fake_exec(*_a, **_k):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    got = []

    async def on_usage(usage):
        got.append(usage)

    asyncio.run(run_claude("hi", on_usage=on_usage))
    assert format_usage_footer(got[-1], "fable[1m]") == f"— 📊 上下文 {tail}"


def test_isolated_workspace_compacts_at_the_same_point():
    assert workspace_isolation.claude_settings()["autoCompactWindow"] - compact_window.RESERVE == 660_000


# ── 每个 bot 单独设压缩线 ──────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, window",
    [
        ("100k", "133000"),
        ("100000", "133000"),
        ("660k", "693000"),
        ("67k", "100000"),
        ("66k", None),
        ("auto", None),
        ("", None),
    ],
)
def test_bot_env_turns_the_line_into_a_cli_window(monkeypatch, raw, window):
    monkeypatch.setenv("RESEARCH_COMPACT_AT", raw)
    assert compact_window.bot_env("research") == ({compact_window.ENV_KEY: window} if window else {})
    assert compact_window.bot_env("main") == {}


def test_bot_line_reaches_the_cli_and_the_card(home, monkeypatch):
    """research 设 10 万、main 不设：CLI 收到的窗口和卡片分母各是各的。"""
    import agent_runner
    from bot_config import Profile

    home({"autoCompactWindow": 693000})
    monkeypatch.setenv("RESEARCH_COMPACT_AT", "100k")
    seen = {}

    async def fake_run_claude(**kw):
        seen[kw["extra_env"].get("CC_LARK_PROFILE_NAME")] = kw["extra_env"]
        return "好了", "sid", False

    monkeypatch.setattr(agent_runner, "run_claude", fake_run_claude)
    for name in ("research", "main"):
        asyncio.run(
            agent_runner.run_agent(
                profile=Profile(
                    name=name,
                    app_id="a",
                    app_secret="b",
                    platform="feishu",
                    domain="x",
                    default_cwd=home({"autoCompactWindow": 693000}),
                ),
                runner="claude",
                message="hi",
                wake_context={"CC_LARK_PROFILE_NAME": name},
            )
        )
    assert seen["research"][compact_window.ENV_KEY] == "133000"
    assert compact_window.ENV_KEY not in seen["main"]
    size = compact_window.effective_window
    assert size(1_000_000, "claude-opus-5-6[1m]", seen["research"]) == 100_000
    assert size(1_000_000, "claude-opus-5-6[1m]", seen["main"]) == 660_000


def test_bot_line_is_reloaded_without_a_restart(monkeypatch):
    import bot_config

    monkeypatch.delenv("RESEARCH_COMPACT_AT", raising=False)
    bot_config._sync_live_env_models("research", {"RESEARCH_COMPACT_AT": "100k"})
    assert compact_window.bot_env("research") == {compact_window.ENV_KEY: "133000"}
    bot_config._sync_live_env_models("research", {})
    assert compact_window.bot_env("research") == {}
