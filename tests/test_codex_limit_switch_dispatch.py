"""codex 撞 ChatGPT 额度墙 → 自动换已存的另一个 codex 号并续跑本会话（_run_and_display 分支）。"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import dispatcher
from auto_continue import IncompleteTaskError
from tests.test_dispatcher_limit_and_codex_fallback import (  # noqa: F401  (autouse fixture)
    _bot,
    _final_body,
    _notices,
    _owner_dms,
    _owner_env,
    _run,
    _session,
)

pytestmark = pytest.mark.asyncio

_LIMIT_TEXT = ("You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage "
               "to purchase more credits or try again at Dec 20th, 2026 11:01 PM.")


def _limit_exc(account="alice"):
    exc = RuntimeError(_LIMIT_TEXT)
    exc.cc_account = account
    return exc


async def test_codex_limit_switches_account_and_resends(monkeypatch):
    bot = _bot()
    session = _session(session_id="thr_1", model="gpt-5.5", runner="codex")
    calls, switch_calls = [], []

    def fake_switch(run_account="", exclude=()):
        switch_calls.append((run_account, exclude))
        return {"switched": "bob", "from": "alice", "kept": False, "reason": "bob 已用 10%"}

    monkeypatch.setattr(dispatcher, "_codex_emergency_switch", fake_switch)
    monkeypatch.setattr(dispatcher, "_emergency_account_switch",
                        lambda *a, **k: pytest.fail("codex 撞墙不能动 Claude 账户池"))

    async def fake_run_agent(**kwargs):
        calls.append((kwargs["message"], kwargs["session_id"]))
        if len(calls) == 1:
            raise _limit_exc("alice")
        return "做完了", "thr_1", False

    await _run(bot, session, fake_run_agent, text="审一下这个 PR")

    assert switch_calls == [("alice", ())]
    assert len(calls) == 2
    assert calls[1][1] == "thr_1" and calls[1][0].endswith("审一下这个 PR"), "一开口就被拒：原样重发"
    dms = _owner_dms(bot)
    assert len(dms) == 1 and "`alice`" in dms[0][1] and "`bob`" in dms[0][1] and "共用" in dms[0][1]
    assert not any("额度用完" in t for t in _notices(bot)), "话题里不另发切号消息"
    body = _final_body(bot)
    assert "做完了" in body and "❌" not in body


async def test_codex_limit_midway_resumes_with_nudge(monkeypatch):
    bot = _bot()
    session = _session(session_id=None, model="gpt-5.5", runner="codex")
    calls = []
    monkeypatch.setattr(dispatcher, "_codex_emergency_switch",
                        lambda *a, **k: {"switched": "bob", "from": "alice", "reason": "x"})

    async def fake_run_agent(**kwargs):
        calls.append((kwargs["message"], kwargs["session_id"]))
        if len(calls) == 1:
            exc = IncompleteTaskError(f"Codex 中途报错：{_LIMIT_TEXT}", "thr_new")
            exc.cc_account = "alice"
            raise exc
        return "续上了", "thr_new", False

    await _run(bot, session, fake_run_agent, text="帮我查一下余额")

    assert len(calls) == 2
    assert calls[1] == (dispatcher._CODEX_LIMIT_RESUME_NUDGE, "thr_new")


async def test_codex_limit_without_spare_account_reports_error(monkeypatch):
    bot = _bot()
    session = _session(session_id="thr_1", model="gpt-5.5", runner="codex")
    calls = []
    monkeypatch.setattr(dispatcher, "_codex_emergency_switch",
                        lambda *a, **k: {"switched": None, "from": "alice", "reason": "只有一个已存账号"})

    async def fake_run_agent(**kwargs):
        calls.append(1)
        raise _limit_exc("alice")

    await _run(bot, session, fake_run_agent)

    assert len(calls) == 1
    assert "❌" in _final_body(bot)
    assert _owner_dms(bot) == []


async def test_codex_limit_does_not_ping_pong(monkeypatch):
    """切过去的号也撞墙：再切一次可以，但不会切回已撞墙的号，最多 _LIMIT_SWITCH_MAX 次。"""
    bot = _bot()
    session = _session(session_id="thr_1", model="gpt-5.5", runner="codex")
    seen_exclude = []
    targets = iter(["bob", "carol", "dave", "erin"])

    def fake_switch(run_account="", exclude=()):
        seen_exclude.append(set(exclude))
        return {"switched": next(targets), "from": run_account, "reason": "x"}

    monkeypatch.setattr(dispatcher, "_codex_emergency_switch", fake_switch)
    accounts = iter(["alice", "bob", "carol", "dave", "erin"])

    async def fake_run_agent(**kwargs):
        raise _limit_exc(next(accounts))

    await _run(bot, session, fake_run_agent)

    assert len(seen_exclude) == dispatcher._LIMIT_SWITCH_MAX
    assert seen_exclude[1] >= {"alice"} and seen_exclude[2] >= {"alice", "bob"}
    assert "❌" in _final_body(bot)


async def test_claude_runner_ignores_codex_switch(monkeypatch):
    bot = _bot()
    session = _session(runner="claude")
    monkeypatch.setattr(dispatcher, "_codex_emergency_switch",
                        lambda *a, **k: pytest.fail("Claude runner 不该动 codex 账号"))
    monkeypatch.setenv("ACCOUNT_SWITCH_ON_LIMIT", "0")

    async def fake_run_agent(**kwargs):
        raise RuntimeError(_LIMIT_TEXT)

    await _run(bot, session, fake_run_agent)
    assert "❌" in _final_body(bot)
