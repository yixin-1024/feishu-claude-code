"""bot 自己的密钥不进 agent 子进程的环境（child_env.py）。"""

import re
from pathlib import Path

import pytest

from child_env import child_env
from workspace_isolation import codex_process_env

REPO = Path(__file__).parent.parent


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("MAIN_APP_SECRET", "FEISHU_APP_SECRET", "APP_SECRET", "CC_LARK_API_SECRET_PARTNER"):
        monkeypatch.setenv(k, "s3cret")
    monkeypatch.setenv("GEMINI_API_KEY", "model-key")
    monkeypatch.setenv("CC_LARK_CONTROL_TOKEN", "control")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "login")


def test_bot_secrets_are_dropped_and_the_rest_is_kept():
    env = child_env()
    assert "s3cret" not in env.values()
    assert (env["GEMINI_API_KEY"], env["CC_LARK_CONTROL_TOKEN"], env["CLAUDE_CODE_OAUTH_TOKEN"]) == (
        "model-key",
        "control",
        "login",
    )


def test_it_is_a_copy(monkeypatch):
    env = child_env()
    env["GEMINI_API_KEY"] = "changed"
    assert child_env()["GEMINI_API_KEY"] == "model-key"


@pytest.mark.parametrize("extra", [None, {"CC_LARK_ISOLATED_ROOT": "/ws", "CC_LARK_CHAT_ID": "oc_x"}])
def test_codex_goes_through_it_too(extra):
    env = codex_process_env(extra)
    assert "s3cret" not in env.values() and env["PATH"]


# dots_runner 等着删；它不起本机 agent，只连远程桌面
@pytest.mark.parametrize(
    "path",
    sorted({*REPO.glob("*_runner.py"), REPO / "claude_pty.py"} - {REPO / "dots_runner.py"}),
    ids=lambda p: p.stem,
)
def test_no_runner_copies_the_whole_environment(path):
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"os\.environ\.copy\(\)|dict\(os\.environ|\*\*os\.environ", text), "用 child_env.child_env()"
