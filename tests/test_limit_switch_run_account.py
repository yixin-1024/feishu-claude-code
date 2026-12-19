"""撞用量墙时按「撞墙那次 spawn 实际用的号」判断，而不是撞墙那一刻池里选中的号。

12-04 事故（yixin 截图）：任务 15:12 在 token4 上起跑；15:49 别的任务在 token4 上撞墙，
池子切到 token6；15:56 这个任务也撞墙，旧逻辑拿池里选中的 token6 当「撞墙的号」排除掉，
又切回了刚撞墙的 token4。正确做法：撞墙的是 token4，池里已经是 token6 → 不切，直接续跑。
12-01 20:03 token1↔token2 连切 6 次也是同一个原因。
"""

import asyncio
import os
import sys
import time
from unittest import mock

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import account_switcher as accs  # noqa: E402
import claude_runner  # noqa: E402
import dispatcher  # noqa: E402
from account_switcher import Account  # noqa: E402

KEY = "CLAUDE_CODE_OAUTH_TOKEN"
TOK = {n: f"sk-ant-oat01-{n}" for n in ("token4", "token5", "token6")}


@pytest.fixture(autouse=True)
def _restore_pinned_env(monkeypatch):
    monkeypatch.setenv(KEY, "sk-ant-oat01-placeholder")
    monkeypatch.delenv(KEY)
    for k in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)


def _pool(*names, active):
    for n in names:
        assert accs.add_env_token(n, TOK[n])[0]
    assert accs.switch_env_token(active)[0]


def _fake_probe(usage: dict):
    """usage = {名字: (u5h, u7d)}；按 token 反查名字。"""
    by_tok = {TOK[n]: v for n, v in usage.items()}

    def probe(acc, is_current=False, *, refreshable=True):
        now = int(time.time())
        acc.u5h, acc.u7d = by_tok[acc.access_token]
        acc.r5h, acc.r7d = now + 3600, now + 86400
        acc.s5h = acc.s7d = "allowed"
        return acc
    return probe


# ── account_switcher：token 池 ─────────────────────────────────────

def test_pool_already_moved_on_keeps_current_token(monkeypatch):
    """12-04 原样复现：撞墙的是 token4，池里已经是 token6 → 不切、不回切 token4。
    token4 的探测还显示 3%（探测头不可信，撞墙后照样报低），也不能被选回去。"""
    _pool("token4", "token6", active="token6")
    monkeypatch.setattr(accs, "_probe_one",
                        _fake_probe({"token4": (0.03, 0.03), "token6": (0.0, 0.0)}))

    out = accs.emergency_switch_on_limit(notify=False, run_account="token4")

    assert out["switched"] == "token6" and out["kept"] is True
    assert out["from"] == "token4"
    assert out["reason"] == "5h 已用 0% / 7d 已用 0%"
    assert accs.active_env_token_name() == "token6"
    assert os.environ[KEY] == TOK["token6"]


def test_pool_moved_on_but_new_token_also_exhausted_switches_elsewhere(monkeypatch):
    _pool("token4", "token5", "token6", active="token6")
    monkeypatch.setattr(accs, "_probe_one", _fake_probe(
        {"token4": (0.1, 0.1), "token5": (0.2, 0.3), "token6": (1.0, 0.5)}))

    out = accs.emergency_switch_on_limit(notify=False, run_account="token4")

    assert out["switched"] == "token5" and not out["kept"], "token4 撞墙、token6 探出来也满了"
    assert accs.active_env_token_name() == "token5"


def test_pool_moved_on_probe_without_data_still_keeps_current(monkeypatch):
    """新号探测失败 / 没数据：撞墙的毕竟不是它，按有额度算，照样留在它上面。"""
    _pool("token4", "token6", active="token6")

    def probe(acc, is_current=False, *, refreshable=True):
        if acc.access_token == TOK["token6"]:
            acc.probe_error = "timeout"
        else:
            acc.u5h, acc.u7d = 0.1, 0.1
        return acc
    monkeypatch.setattr(accs, "_probe_one", probe)

    out = accs.emergency_switch_on_limit(notify=False, run_account="token4")
    assert out["switched"] == "token6" and out["kept"] is True
    assert out["reason"] == "额度未探到"


def test_pool_exclude_prevents_ping_pong(monkeypatch):
    """同一任务先在 token4 撞墙、换到 token6 又撞墙：不许切回 token4（哪怕探测说它还有）。"""
    _pool("token4", "token6", active="token6")
    monkeypatch.setattr(accs, "_probe_one",
                        _fake_probe({"token4": (0.03, 0.03), "token6": (1.0, 0.2)}))

    out = accs.emergency_switch_on_limit(notify=False, run_account="token6",
                                         exclude=("token4",))

    assert out["switched"] is None
    assert accs.active_env_token_name() == "token6"
    assert out["current_reset_epoch"], "没切成要给恢复时刻好排唤醒"


def test_pool_without_run_account_keeps_old_behavior(monkeypatch):
    """认不出 spawn 用的号（老 runner / 异常没挂 cc_account）：按池里选中的就是撞墙的处理。"""
    _pool("token4", "token6", active="token6")
    monkeypatch.setattr(accs, "_probe_one",
                        _fake_probe({"token4": (0.1, 0.1), "token6": (1.0, 0.2)}))

    out = accs.emergency_switch_on_limit(notify=False)

    assert out["from"] == "token6" and out["switched"] == "token4" and not out["kept"]


# ── account_switcher：saved 账户池（Mac 那套） ──────────────────────

def _file_pool(monkeypatch, current, pool):
    monkeypatch.setattr(accs, "probe_all", lambda *a, **k: pool)
    monkeypatch.setattr(accs, "current_account_name", lambda: current)
    monkeypatch.setattr(accs, "auto_stash_identity_for_current", lambda: ("noop", ""))
    used = []
    monkeypatch.setattr(accs, "use_account", lambda name: used.append(name) or (True, "ok"))
    monkeypatch.setattr(accs, "_save_state", lambda state: None)
    return used


def test_file_pool_already_moved_on_does_not_switch(monkeypatch):
    now = time.time()
    pool = {
        "a": Account(name="a", u5h=0.05, u7d=0.3, r5h=int(now + 3600), r7d=int(now + 8 * 3600)),
        "b": Account(name="b", u5h=0.4, u7d=0.4, r5h=int(now + 3600), r7d=int(now + 8 * 3600)),
    }
    used = _file_pool(monkeypatch, "b", pool)

    out = accs.emergency_switch_on_limit(notify=False, run_account="a")

    assert out["switched"] == "b" and out["kept"] is True and out["from"] == "a"
    assert used == [], "池里已经不是撞墙的号，不许再动账户池"


def test_file_pool_same_account_still_switches(monkeypatch):
    now = time.time()
    pool = {
        "a": Account(name="a", u5h=1.0, u7d=0.3, r5h=int(now + 3600), r7d=int(now + 8 * 3600)),
        "b": Account(name="b", u5h=0.1, u7d=0.1, r5h=int(now + 3600), r7d=int(now + 8 * 3600)),
    }
    used = _file_pool(monkeypatch, "a", pool)

    out = accs.emergency_switch_on_limit(notify=False, run_account="a")

    assert out["switched"] == "b" and not out["kept"] and used == ["b"]


# ── spawn_credential_name ─────────────────────────────────────────

def test_spawn_credential_name_matches_token_not_active(monkeypatch):
    _pool("token4", "token6", active="token6")
    monkeypatch.setenv(KEY, TOK["token4"])  # 进程 env 还是 token4（比如 spawn 后池子才被切）
    assert accs.spawn_credential_name() == "token4"


def test_spawn_credential_name_other_sources(monkeypatch):
    monkeypatch.setenv(KEY, "sk-ant-oat01-unregistered")
    assert accs.spawn_credential_name() == f"env:{KEY}"
    assert accs.spawn_credential_name({KEY: "sk-ant-oat01-profile"}) == "", \
        "profile 自带凭证不归池管"
    monkeypatch.delenv(KEY)
    monkeypatch.setattr(accs, "current_account_name", lambda: "mar")
    assert accs.spawn_credential_name() == "mar"


async def test_run_claude_tags_exception_with_spawn_account(monkeypatch):
    monkeypatch.setattr(accs, "maybe_switch_before_spawn", lambda **k: None)
    monkeypatch.setattr(accs, "spawn_credential_name", lambda extra=None: "token4")
    monkeypatch.setattr(accs, "resync_current_from_keychain", lambda: ("noop", None))
    monkeypatch.setattr(claude_runner, "_runner_backend_from_env", lambda extra: "print")

    async def boom(**kw):
        raise RuntimeError("Claude Max 用量已达上限：You've hit your 5-hour limit")
    monkeypatch.setattr(claude_runner, "_run_claude_print", boom)

    with pytest.raises(RuntimeError) as ei:
        await claude_runner.run_claude("hi")
    assert ei.value.cc_account == "token4"


# ── dispatcher：把 cc_account 传下去、kept 时的提示、来回切的闸 ──────────

from tests.test_dispatcher_limit_and_codex_fallback import (  # noqa: E402
    _bot, _final_body, _limit_exc, _notices, _owner_dms, _owner_env, _run, _session,
)


def _limit_on(account, sid="sid_rl"):
    exc = _limit_exc(sid)
    exc.cc_account = account
    return exc


async def test_dispatcher_passes_run_account_and_says_no_switch_needed(monkeypatch):
    bot, session = _bot(), _session()
    seen, calls = [], []

    def fake_switch(run_account="", exclude=(), tier=""):
        seen.append((run_account, exclude))
        return {"switched": "token6", "kept": True, "from": run_account,
                "reason": "5h 已用 0% / 7d 已用 0%", "current_reset_epoch": None}
    monkeypatch.setattr(dispatcher, "_emergency_account_switch", fake_switch)

    async def fake_run_agent(**kwargs):
        calls.append(kwargs["session_id"])
        if len(calls) == 1:
            raise _limit_on("token4")
        return "完成", "sid_rl", False

    await _run(bot, session, fake_run_agent)

    assert seen == [("token4", ())]
    assert calls == [None, "sid_rl"], "应在同一 session 上续跑"
    assert not any("用量墙" in t for t in _notices(bot)), "话题里不再另发切号消息"
    notice = next(t for oid, t in _owner_dms(bot) if "用量墙" in t)
    assert "`token4`" in notice and "`token6`" in notice and "不用再切号" in notice
    assert "已自动切到" not in notice
    assert "完成" in _final_body(bot)


async def test_dispatcher_second_wall_switches_again_excluding_first(monkeypatch):
    """token4 撞墙 → 池里已是 token6 续跑 → token6 也撞墙 → 再切一次，且不许回 token4。"""
    bot, session = _bot(), _session()
    seen, calls = [], []

    def fake_switch(run_account="", exclude=(), tier=""):
        seen.append((run_account, exclude))
        if run_account == "token4":
            return {"switched": "token6", "kept": True, "from": "token4", "reason": "x"}
        return {"switched": "token5", "from": "token6", "reason": "y"}
    monkeypatch.setattr(dispatcher, "_emergency_account_switch", fake_switch)

    async def fake_run_agent(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise _limit_on("token4")
        if len(calls) == 2:
            raise _limit_on("token6")
        return "完成", "sid_rl", False

    await _run(bot, session, fake_run_agent)

    assert seen == [("token4", ()), ("token6", ("token4",))]
    assert len(calls) == 3 and "完成" in _final_body(bot)


async def test_dispatcher_stops_when_walled_account_comes_back(monkeypatch):
    """又在本轮撞过墙的号上撞墙（池子被人切回去了）：不再切，交给配额唤醒 / 报错。"""
    bot, session = _bot(), _session()
    seen, calls = [], []

    def fake_switch(run_account="", exclude=(), tier=""):
        seen.append(run_account)
        return {"switched": "token6", "kept": True, "from": run_account, "reason": "x"}
    monkeypatch.setattr(dispatcher, "_emergency_account_switch", fake_switch)

    async def fake_run_agent(**kwargs):
        calls.append(1)
        raise _limit_on("token4")

    await _run(bot, session, fake_run_agent)

    assert seen == ["token4"] and len(calls) == 2
    assert "❌" in _final_body(bot)


async def test_dispatcher_unknown_account_switches_only_once(monkeypatch):
    bot, session = _bot(), _session()
    seen, calls = [], []
    monkeypatch.setattr(dispatcher, "_emergency_account_switch",
                        lambda run_account="", exclude=(), tier="": seen.append(run_account)
                        or {"switched": "b", "from": "a", "reason": "x"})

    async def fake_run_agent(**kwargs):
        calls.append(1)
        raise _limit_exc()  # 没有 cc_account

    await _run(bot, session, fake_run_agent)
    assert seen == [""] and len(calls) == 2


async def test_same_switch_dms_owner_once_across_concurrent_tasks(monkeypatch):
    """一次切号同时卡住好几个任务：第一个真切号，后面的看到池里已是新号（kept）。
    owner 只收到一条私聊，各话题里都不另发消息（12-09 M2→温泉 5 个话题各刷一条）。"""
    def fake_switch(run_account="", exclude=(), tier=""):
        first = not seen
        seen.append(run_account)
        return {"switched": "温泉", "kept": not first, "from": "M2",
                "reason": "5h 已用 无 / 7d 已用 0%", "current_reset_epoch": None}
    seen = []
    monkeypatch.setattr(dispatcher, "_emergency_account_switch", fake_switch)

    bots = []
    for _ in range(3):
        bot = _bot_keep_dedup() if bots else _bot()
        session = _session()
        bots.append(bot)
        calls = []

        async def fake_run_agent(calls=calls, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise _limit_on("M2")
            return "完成", "sid_rl", False

        await _run(bot, session, fake_run_agent)
        assert "完成" in _final_body(bot)
        assert not any("用量墙" in t for t in _notices(bot))

    dms = [d for b in bots for d in _owner_dms(b)]
    assert len(seen) == 3 and len(dms) == 1, dms
    assert dms[0][0] == "ou_owner" and "已自动切到 `温泉`" in dms[0][1]
    assert "受影响的任务" in dms[0][1]


def _bot_keep_dedup():
    """同 _bot()，但不清切号去重记录（模拟同一进程里并发的另一个任务）。"""
    saved = dict(dispatcher._SWITCH_NOTIFY_SENT)
    bot = _bot()
    dispatcher._SWITCH_NOTIFY_SENT.update(saved)
    return bot


async def test_switch_dm_uses_configured_notify_profile(monkeypatch):
    """QUOTA_NOTIFY_PROFILE 指定的 bot 来发（open_id 按 app 隔离，不能拿本轮的 bot 发）。"""
    bot, session = _bot(), _session()
    owner_bot = _bot()
    owner_bot.profile.name = "main"
    monkeypatch.setenv("QUOTA_NOTIFY_PROFILE", "main")
    monkeypatch.setattr(dispatcher, "_bots", {"main": owner_bot})
    monkeypatch.setattr(dispatcher, "_emergency_account_switch",
                        lambda run_account="", exclude=(), tier="": {"switched": "b", "from": "a", "reason": "x"})
    calls = []

    async def fake_run_agent(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise _limit_on("a")
        return "完成", "sid_rl", False

    await _run(bot, session, fake_run_agent)
    assert _owner_dms(bot) == []
    assert [oid for oid, _ in _owner_dms(owner_bot)] == ["ou_owner"]
