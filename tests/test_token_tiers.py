"""token 池分两档：Fable 一个号、Opus 等一个号（yixin 2026-12-19）。

背景（12-19 截图）：P1 总额度还剩 22%、Fable 已经 0%——只能跑 Opus；温泉 Fable 还剩 78%。
用户要「所有用 Opus 的都走 P1，走 Fable 的走温泉」，在 /all 卡上两档各选一个号。
Fable 有单独的周额度（7d_oi），所以撞墙也只切撞墙的那一档、按那一档的额度挑号。
"""

import json
import os
import sys
import time

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import account_switcher as accs
import claude_runner
from command_handlers import claude_accounts, claude_usage, overview
from relay import recovery

KEY = "CLAUDE_CODE_OAUTH_TOKEN"
TOK = {n: f"sk-ant-oat01-{n}" for n in ("a", "b", "c")}


@pytest.fixture(autouse=True)
def _restore_pinned_env(monkeypatch):
    monkeypatch.setenv(KEY, "sk-ant-oat01-placeholder")
    monkeypatch.delenv(KEY)


def _pool(*names):
    for n in names or ("a", "b"):
        assert accs.add_env_token(n, TOK[n])[0]


def _fake_probe(usage: dict):
    """usage = {token: (u7d, fable_u)}；fable_u=None = 探不到 Fable 额度。没有 5h 窗口。"""

    def probe(acc, is_current=False, *, refreshable=True):
        now = int(time.time())
        u7d, fu = usage[acc.access_token]
        acc.u7d, acc.r7d, acc.s7d = u7d, now + 86400, "allowed"
        acc.u5h = acc.r5h = None
        acc.scoped7d = [] if fu is None else [{"name": "Fable", "u": fu, "r": now + 86400, "sev": "allowed"}]
        return acc

    return probe


# ── 模型 → 档位 ──────────────────────────────────────────────────


@pytest.mark.parametrize("model", ["fable", "fable[1m]", "claude-fable-5-2", "Claude-Fable-5-1[1m]", "best"])
def test_fable_models_go_to_fable_tier(model):
    assert accs.model_tier(model) == accs.TIER_FABLE


@pytest.mark.parametrize("model", ["opus[1m]", "claude-opus-5[1m]", "sonnet", "haiku", "opusplan", "", None])
def test_other_models_go_to_main_tier(model):
    assert accs.model_tier(model) == accs.TIER_MAIN


# ── 池文件：两个选中项 ───────────────────────────────────────────


def test_old_pool_file_fable_follows_main():
    """老文件没有 fable_active：Fable 跟 Opus 等用同一个号（行为和以前一样）。"""
    _pool("a", "b")
    with open(accs.ENV_TOKENS_FILE, encoding="utf-8") as f:
        raw = json.load(f)
    raw.pop("fable_active", None)
    raw["active"] = "b"
    with open(accs.ENV_TOKENS_FILE, "w", encoding="utf-8") as f:
        json.dump(raw, f)
    assert accs.active_env_token_name() == "b"
    assert accs.active_env_token_name(accs.TIER_FABLE) == "b"


def test_switching_one_tier_leaves_the_other_alone(monkeypatch):
    _pool("a", "b", "c")
    assert accs.switch_env_token("b", accs.TIER_FABLE) == (True, "switched")
    assert accs.active_env_token_name(accs.TIER_FABLE) == "b"
    assert accs.active_env_token_name() == "a", "Opus 等那档没动"
    assert os.environ[KEY] == TOK["a"], "进程 env 只跟 Opus 等那档"

    assert accs.switch_env_token("c") == (True, "switched")
    assert accs.active_env_token_name() == "c"
    assert accs.active_env_token_name(accs.TIER_FABLE) == "b", "Fable 档没动"
    assert accs.switch_env_token("b", accs.TIER_FABLE) == (True, "already")
    rows = {r["name"]: r for r in accs.list_env_tokens()}
    assert rows["c"]["active"] and not rows["c"]["fable_active"]
    assert rows["b"]["fable_active"] and not rows["b"]["active"]


def test_first_main_switch_keeps_fable_on_previous_token():
    """没分过档时切 Opus 等那档：Fable 留在原来那个号上，不跟着走。"""
    _pool("a", "b")
    assert accs.switch_env_token("b") == (True, "switched")
    assert accs.active_env_token_name(accs.TIER_FABLE) == "a"


def test_remove_and_rename_respect_fable_tier():
    _pool("a", "b", "c")
    accs.switch_env_token("b", accs.TIER_FABLE)
    ok, msg = accs.remove_env_token("b")
    assert not ok and "Fable" in msg
    assert accs.rename_env_token("b", "温泉")[0]
    assert accs.active_env_token_name(accs.TIER_FABLE) == "温泉"
    assert accs.remove_env_token("c")[0]


# ── spawn：按模型挑 token ────────────────────────────────────────


def test_route_spawn_credential_by_model():
    _pool("a", "b")
    accs.switch_env_token("b", accs.TIER_FABLE)
    name, env, tier = accs.route_spawn_credential("fable[1m]", {"CC_LARK_THREAD_ID": "t"})
    assert (name, tier) == ("b", accs.TIER_FABLE)
    assert env == {"CC_LARK_THREAD_ID": "t", KEY: TOK["b"]}
    name, env, tier = accs.route_spawn_credential("opus[1m]", None)
    assert (name, env, tier) == ("a", {KEY: TOK["a"]}, accs.TIER_MAIN)
    # 供应商路由的 ANTHROPIC_MODEL 压过 --model，档位也按它算
    name, _, tier = accs.route_spawn_credential("opus[1m]", {"ANTHROPIC_MODEL": "claude-fable-5-2"})
    assert (name, tier) == ("b", accs.TIER_FABLE)


def test_route_spawn_credential_leaves_profile_creds_alone():
    _pool("a", "b")
    own = {KEY: "sk-ant-oat01-profile"}
    assert accs.route_spawn_credential("fable", own) == ("", own, accs.TIER_FABLE)


def test_route_spawn_credential_without_pool(monkeypatch):
    monkeypatch.setattr(accs, "spawn_credential_name", lambda extra=None: "mar")
    assert accs.route_spawn_credential("fable", None) == ("mar", None, accs.TIER_FABLE)


def test_route_spawn_credential_reads_cli_default_model(tmp_path):
    _pool("a", "b")
    accs.switch_env_token("b", accs.TIER_FABLE)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "settings.json").write_text(json.dumps({"model": "fable[1m]"}))
    name, _, tier = accs.route_spawn_credential(None, {"CLAUDE_CONFIG_DIR": str(cfg)})
    assert (name, tier) == ("b", accs.TIER_FABLE)


async def test_run_claude_injects_routed_token_and_tags_tier(monkeypatch):
    _pool("a", "b")
    accs.switch_env_token("b", accs.TIER_FABLE)
    monkeypatch.setattr(accs, "maybe_switch_before_spawn", lambda **k: None)
    monkeypatch.setattr(accs, "resync_current_from_keychain", lambda: ("noop", None))
    monkeypatch.setattr(claude_runner, "_runner_backend_from_env", lambda extra: "print")
    seen = []

    async def boom(**kw):
        seen.append(kw["extra_env"])
        raise RuntimeError("Claude Max 用量已达上限：You've hit your Fable limit · resets 7am")

    monkeypatch.setattr(claude_runner, "_run_claude_print", boom)

    with pytest.raises(RuntimeError) as ei:
        await claude_runner.run_claude("hi", model="fable[1m]", extra_env={"CC_LARK_PROFILE": "main"})
    assert seen[-1] == {"CC_LARK_PROFILE": "main", KEY: TOK["b"]}
    assert ei.value.cc_account == "b" and ei.value.cc_tier == accs.TIER_FABLE

    async def ok(**kw):
        seen.append(kw["extra_env"])
        return "done", "sid", False

    monkeypatch.setattr(claude_runner, "_run_claude_print", ok)
    await claude_runner.run_claude("hi", model="opus[1m]")
    assert seen[-1] == {KEY: TOK["a"]}


# ── 打分 / 撞墙切换 ──────────────────────────────────────────────


def test_evaluate_fable_tier_rejects_token_without_fable_quota():
    now = int(time.time())
    acc = accs.Account(
        name="P1",
        u7d=0.78,
        r7d=now + 86400,
        s7d="allowed",
        scoped7d=[{"name": "Fable", "u": 1.0, "r": now + 3600, "sev": "rejected"}],
    )
    accs.evaluate(acc, None)
    assert acc.usable, "跑 Opus 没问题"
    accs.evaluate(acc, None, tier=accs.TIER_FABLE)
    assert not acc.usable and any("Fable" in r for r in acc.reasons)


def test_evaluate_fable_tier_scores_by_tighter_quota():
    now = int(time.time())
    roomy = accs.Account(
        name="x", u7d=0.1, r7d=now + 86400, scoped7d=[{"name": "Fable", "u": 0.9, "r": None, "sev": "allowed"}]
    )
    tight = accs.Account(
        name="y", u7d=0.4, r7d=now + 86400, scoped7d=[{"name": "Fable", "u": 0.2, "r": None, "sev": "allowed"}]
    )
    for a in (roomy, tight):
        accs.evaluate(a, None, tier=accs.TIER_FABLE)
    assert tight.score > roomy.score


def test_fable_wall_switches_only_fable_tier_to_token_with_fable_quota(monkeypatch):
    """a 撞 Fable 墙；b 总额度最多但 Fable 见底（P1 那种），c Fable 还剩 → 切 c，Opus 等那档不动。"""
    _pool("a", "b", "c")
    monkeypatch.setattr(
        accs, "_probe_one", _fake_probe({TOK["a"]: (0.5, 1.0), TOK["b"]: (0.1, 1.0), TOK["c"]: (0.6, 0.2)})
    )

    out = accs.emergency_switch_on_limit(notify=False, run_account="a", tier=accs.TIER_FABLE)

    assert out["switched"] == "c" and out["tier"] == accs.TIER_FABLE
    assert "Fable 已用 20%" in out["reason"]
    assert accs.active_env_token_name(accs.TIER_FABLE) == "c"
    assert accs.active_env_token_name() == "a", "Opus 等那档不动"
    assert os.environ[KEY] == TOK["a"]


def test_main_wall_ignores_fable_quota_and_keeps_fable_tier(monkeypatch):
    _pool("a", "b", "c")
    accs.switch_env_token("c", accs.TIER_FABLE)
    monkeypatch.setattr(
        accs, "_probe_one", _fake_probe({TOK["a"]: (1.0, 0.1), TOK["b"]: (0.1, 1.0), TOK["c"]: (0.6, 0.2)})
    )

    out = accs.emergency_switch_on_limit(notify=False, run_account="a", tier=accs.TIER_MAIN)

    assert out["switched"] == "b", "Fable 见底不影响跑 Opus"
    assert accs.active_env_token_name() == "b" and os.environ[KEY] == TOK["b"]
    assert accs.active_env_token_name(accs.TIER_FABLE) == "c"


def test_fable_wall_keeps_fable_tier_already_moved_on(monkeypatch):
    """撞墙的是 a，但 Fable 档早被切到 c（别的任务切的）→ 不切，直接用 c 续跑。"""
    _pool("a", "b", "c")
    accs.switch_env_token("c", accs.TIER_FABLE)
    monkeypatch.setattr(
        accs, "_probe_one", _fake_probe({TOK["a"]: (0.5, 1.0), TOK["b"]: (0.1, 0.0), TOK["c"]: (0.6, 0.2)})
    )

    out = accs.emergency_switch_on_limit(notify=False, run_account="a", tier=accs.TIER_FABLE)

    assert out["switched"] == "c" and out["kept"]
    assert accs.active_env_token_name(accs.TIER_FABLE) == "c"


# ── dispatcher：把档位传下去 ─────────────────────────────────────

from tests.test_dispatcher_limit_and_codex_fallback import (
    _bot,
    _final_body,
    _limit_exc,
    _owner_dms,
    _owner_env,  # noqa: F401 — autouse fixture，删了收件人就变成本机 .env 里的
    _run,
    _session,
)


async def test_dispatcher_passes_tier_and_labels_fable_switch(monkeypatch):
    bot, session = _bot(), _session()
    seen, calls = [], []

    def fake_switch(run_account="", exclude=(), tier=""):
        seen.append((run_account, tier))
        return {
            "switched": "温泉",
            "from": run_account,
            "tier": tier,
            "reason": "5h 已用 无 / 7d 已用 39% / Fable 已用 22%",
        }

    monkeypatch.setattr(recovery, "emergency_account_switch", fake_switch)

    async def fake_run_agent(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            exc = _limit_exc("sid_rl")
            exc.cc_account, exc.cc_tier = "P1", "fable"
            raise exc
        return "完成", "sid_rl", False

    await _run(bot, session, fake_run_agent)

    assert seen == [("P1", "fable")]
    notice = next(t for oid, t in _owner_dms(bot) if "用量墙" in t)
    assert "Fable 档已自动切到 `温泉`" in notice
    assert "完成" in _final_body(bot)


# ── 卡片 / 命令 ──────────────────────────────────────────────────


def test_usage_card_splits_tiers_when_they_differ(monkeypatch):
    _pool("a", "b", "c")
    accs.switch_env_token("b", accs.TIER_FABLE)
    monkeypatch.setattr(
        accs, "_probe_one", _fake_probe({TOK["a"]: (0.78, 1.0), TOK["b"]: (0.39, 0.22), TOK["c"]: (0.44, 0.5)})
    )

    out = claude_usage._get_env_token_usage("oc_chat", compact=True)
    text = out["text"]
    lines = text.splitlines()
    assert lines[0] == "📊 **Claude 用量**"
    assert "**Opus 等用 `a`**" in lines and "**Fable 用 `b`**" in lines
    assert lines.index("**Opus 等用 `a`**") < lines.index("**Fable 用 `b`**")
    assert any(l.startswith("`c` ✅ 剩 56%") for l in lines), text
    assert not any(l.startswith(("`a` ", "`b` ")) for l in lines), "顶部列过的不再重复"
    assert "👇" not in text, "按钮自己带小标题"

    switch = [b for b in out["buttons"] if b["value"]["action"] == "switch_usage"]
    main = [b["text"] for b in switch if b["group"] == "**Opus 等用哪个号**"]
    fable = [b["text"] for b in switch if b["group"] == "**Fable 用哪个号**"]
    assert main == ["● a", "b", "c"] and fable == ["a", "● b", "c"]


def test_usage_card_same_token_keeps_old_layout(monkeypatch):
    _pool("a", "b")
    monkeypatch.setattr(accs, "_probe_one", _fake_probe({TOK["a"]: (0.5, 0.2), TOK["b"]: (0.1, 0.1)}))
    text = claude_usage._get_env_token_usage("oc_chat", compact=True)["text"]
    assert "用 `a`**" not in text
    assert text.splitlines()[2].startswith("剩余 **50%**")


def test_switch_command_accepts_fable_target():
    _pool("a", "b")
    msg = claude_accounts.switch_claude_account("fable:b")
    assert msg.startswith("✅ 已切换到 token `b`（Fable 用它）")
    assert accs.active_env_token_name(accs.TIER_FABLE) == "b"
    assert accs.active_env_token_name() == "a"
    assert claude_accounts.switch_claude_account("fable b").startswith("✅ 当前已经是 token `b`")
    assert claude_accounts.switch_claude_account("b").startswith("✅ 已切换到 token `b`（Opus 等用它）")
    assert claude_accounts.switch_claude_account("fable:nope").startswith("❌")


def test_fable_target_without_pool_is_refused(monkeypatch):
    monkeypatch.setattr(
        accs, "switch_account_manually", lambda name: (_ for _ in ()).throw(AssertionError("不该切账户池"))
    )
    assert claude_accounts.switch_claude_account("fable:x").startswith("❌")


def test_all_card_buttons_and_toast_for_fable_tier():
    btns = overview._all_buttons(
        [
            {
                "text": "温泉",
                "group": "**Fable 用哪个号**",
                "value": {"action": "switch_usage", "name": "fable:温泉", "cid": "oc"},
            }
        ],
        "oc",
    )
    assert btns[0]["value"]["cmd"] == "/all switch fable:温泉"
    assert btns[0]["group"] == "**Fable 用哪个号**"
    assert overview.run_cmd_toast("/all switch fable:温泉") == "正在切换到 温泉（Fable 用）…"
    assert overview.run_cmd_toast("/all switch P1") == "正在切换到 P1…"


def test_picker_shows_both_tiers():
    _pool("a", "b")
    accs.switch_env_token("b", accs.TIER_FABLE)
    picker = claude_accounts.get_account_switch_picker("oc_chat")
    assert "Opus 等用 `a`，Fable 用 `b`" in picker["text"]
    assert [b["value"]["cmd"] for b in picker["buttons"]] == [
        "/switch a",
        "/switch b",
        "/switch fable:a",
        "/switch fable:b",
    ]


def test_cli_token_use_fable(capsys):
    _pool("a", "b")
    assert accs._cli_main(["token-use", "--fable", "b"]) == 0
    assert accs.active_env_token_name(accs.TIER_FABLE) == "b"
    assert accs._cli_main(["token-list"]) == 0
    out = capsys.readouterr().out
    assert "* a" in out and "[Fable]" in out and TOK["b"] not in out


def test_fable_wall_without_candidate_wakes_at_fable_reset(monkeypatch):
    """没有号还有 Fable 额度：排唤醒要按 Fable 的重置时刻，不按 5 小时窗口。"""
    _pool("a", "b")
    now = int(time.time())

    def probe(acc, is_current=False, *, refreshable=True):
        acc.u7d, acc.r7d, acc.s7d = 0.3, now + 5 * 86400, "allowed"
        acc.u5h, acc.r5h, acc.s5h = 0.1, now + 600, "allowed"
        acc.scoped7d = [{"name": "Fable", "u": 1.0, "r": now + 2 * 86400, "sev": "rejected"}]
        return acc

    monkeypatch.setattr(accs, "_probe_one", probe)

    out = accs.emergency_switch_on_limit(notify=False, run_account="a", tier=accs.TIER_FABLE)

    assert out["switched"] is None
    assert out["current_reset_epoch"] == float(now + 2 * 86400)
