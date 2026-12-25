"""斜杠命令的快照：输入命令 → 返回的文本 / 卡片结构 + 会话 / 配置被改了什么。

commands.py 拆成 command_handlers/ 时用来保证「一个字都不变」的。外部数据（账号池、额度、
子进程、定时任务、服务器状态）全在 commands **之外**的模块上打桩，命令内部怎么组织不影响结果。

有意改了文案 / 按钮时重新生成（别带 -n，要单进程写文件），再看 diff 是不是只有想改的那处：

    UPDATE_SNAPSHOTS=1 python -m pytest tests/test_command_snapshots.py
"""

import asyncio
import json
import os
import re
import subprocess
import time
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest

import account_switcher
import agy_account_switcher
import bot_instance
import codex_account_switcher
import commands
import cron_store
import dots_runner
import group_allowlist
import kiro_runner
import pi_runner
import qoder_runner
import scheduler
import server_stats
import session_store
import user_acl
from bot_config import Profile
from command_handlers import quick_switch, registry, system
from run_control import RUN_GATE

SNAPSHOT_FILE = Path(__file__).parent / "snapshots" / "commands.json"
UPDATE = os.environ.get("UPDATE_SNAPSHOTS") == "1"

ADMIN, USER = "ou_admin", "ou_user"
GROUP = "oc_group:omt_topic"
RESET = 4102444800  # 2100-01-01，永远在未来
RUNNERS = ("claude", "codex", "opencode", "mimo", "grok", "maka", "agy", "qoder", "kiro", "pi", "dots")
MODELS = {
    "claude": "opus[1m]",
    "codex": "gpt-6.3-astra",
    "opencode": "google/gemini-3.8-flash",
    "mimo": "quotio/claude-opus-4-8",
    "grok": "wow-gpt",
    "maka": "deepseek-v4-flash",
    "agy": "gemini-3.8-flash",
    "qoder": "Qwen3.8-Flash",
    "kiro": "auto",
    "pi": "google/gemini-3.8-flash",
    "dots": "dots",
}

# ── 用例表 ────────────────────────────────────────────────────────────────
# (编号, 命令行, 选项)。选项：runner / user / chat / bot=False（不传 bot）/ admins / env /
# pool（登记 env token 池）/ accounts=False（没存账户）/ raw（预置会话字段）/ quota（"429" 等）


def _cases():
    out = [
        ("help", "/help", {}),
        ("h", "/h", {}),
        ("unknown", "/commit -m x", {}),
        ("stop", "/stop", {}),
        ("restart", "/restart cold", {}),
        # 会话
        ("new", "/new", {}),
        ("clear", "/clear", {}),
        ("new-mode", "/new plan", {}),
        ("new-mode-alias", "/new accept", {}),
        ("new-mode-bad", "/new nope", {}),
        ("new-codex", "/new", {"runner": "codex"}),
        ("new-group-effort", "/new", {"chat_effort": "max"}),
        ("new-opencode", "/new", {"runner": "opencode"}),
        ("defaults", "/defaults", {"raw": {"effort_override": "low", "permission_mode": "plan"}}),
        ("defaults-agy", "/defaults", {"runner": "agy"}),
        ("resume-list", "/resume", {}),
        ("resume-index", "/resume 1", {}),
        ("resume-index-out", "/resume 99", {}),
        ("resume-id", "/resume old-session-b", {}),
        ("resume-id-from-terminal", "/resume cli-session-1", {}),
        ("resume-missing", "/resume nope", {}),
        ("resume-missing-codex", "/resume nope", {"runner": "codex"}),
        ("resume-id-codex", "/resume cur-other", {"runner": "codex"}),
        ("resume-missing-pi", "/resume nope", {"runner": "pi"}),
        ("resume-missing-qoder", "/resume nope", {"runner": "qoder"}),
        ("resume-unverifiable", "/resume whatever", {"runner": "agy"}),
        ("resume-empty", "/resume", {"history": False}),
        ("mode", "/mode", {}),
        ("mode-set", "/mode plan", {}),
        ("mode-alias", "/mode bypass", {}),
        ("mode-bad", "/mode nope", {}),
        # 目录 / 工作空间
        ("cd", "/cd {tmp}/work", {}),
        ("cd-noargs", "/cd", {}),
        ("cd-missing", "/cd {tmp}/nope", {}),
        ("cd-unbind", "/cd {tmp}/work", {"raw": {"workspace": "proj"}}),
        ("ls", "/ls", {}),
        ("ls-rel", "/ls sub", {}),
        ("ls-abs", "/ls {tmp}/work/sub", {}),
        ("ls-many", "/ls {tmp}/many", {}),
        ("ls-empty", "/ls {tmp}/empty", {}),
        ("ls-missing", "/ls nope", {}),
        ("ls-file", "/ls a.txt", {}),
        ("exec", "/exec echo hi; exit 3", {}),
        ("exec-noargs", "/exec", {}),
        ("exec-silent", "/exec true", {}),
        ("exec-long", "/exec head -c 4000 /dev/zero | tr '\\0' x", {}),
        ("exec-nocwd", "/exec pwd", {"raw": {"cwd": "/nonexistent-dir"}}),
        ("ws", "/ws", {}),
        ("workspace-list", "/workspace list", {}),
        ("ws-list-saved", "/ws", {"workspaces": True, "raw": {"workspace": "proj"}}),
        ("ws-save", "/ws save proj", {}),
        ("ws-save-path", "/ws save proj {tmp}/work/sub", {}),
        ("ws-save-bad", "/ws save proj {tmp}/nope", {}),
        ("ws-save-usage", "/ws save", {}),
        ("ws-use", "/ws use proj", {"workspaces": True}),
        ("ws-use-missing", "/ws use nope", {}),
        ("ws-use-usage", "/ws use", {}),
        ("ws-set", "/ws set {tmp}/work/sub", {"raw": {"workspace": "proj"}}),
        ("ws-set-bad", "/ws set {tmp}/nope", {}),
        ("ws-set-usage", "/ws set", {}),
        ("ws-remove", "/ws rm proj", {"workspaces": True}),
        ("ws-remove-missing", "/ws remove proj", {}),
        ("ws-remove-usage", "/ws remove", {}),
        ("ws-unknown", "/ws frob x", {}),
        ("ws-quote", '/ws save "x', {}),
        # 模型 / 强度 / runner
        ("model-bad", "/model gpt-6.3-astra", {}),
        ("model-set", "/model sonnet", {}),
        ("model-full-id", "/model claude-opus-5[1m]", {}),
        ("model-default", "/model default", {"raw": {"model_override": "haiku"}}),
        ("model-default-group", "/model reset", {"chat_model": "sonnet[1m]"}),
        ("model-overridden", "/model", {"raw": {"model_override": "haiku"}}),
        ("model-group-default", "/model", {"chat_model": "sonnet[1m]"}),
        ("model-nobot", "/model", {"bot": False}),
        ("model-agy-oauth", "/model", {"runner": "agy", "agy_provider": ""}),
        ("model-agy-live", "/model", {"runner": "agy", "agy_provider": "", "agy_live": True}),
        ("model-agy-carbon", "/model carbon", {"runner": "agy"}),
        ("model-qoder-live", "/model", {"runner": "qoder", "qoder_live": True}),
        ("model-qoder-gone", "/model gone", {"runner": "qoder", "qoder_live": True}),
        ("model-qoder-case", "/model glm-5.3", {"runner": "qoder", "qoder_live": True}),
        ("model-pi-balance", "/model", {"runner": "pi", "balance": True}),
        ("effort-set", "/effort HIGH", {}),
        ("effort-bad", "/effort nope", {}),
        ("effort-default", "/effort default", {"raw": {"effort_override": "low"}}),
        ("effort-overridden", "/effort", {"raw": {"effort_override": "low"}}),
        ("effort-group-default", "/effort", {"chat_effort": "max"}),
        ("effort-env", "/effort", {"env": {"CLAUDE_EFFORT": "medium"}}),
        ("effort-agy-claude", "/effort", {"runner": "agy", "raw": {"model_override": "claude-sonnet-4-6"}}),
        ("runner-unknown", "/runner nope", {}),
        ("opus", "/opus", {}),
        ("flash-on-claude", "/flash", {}),
        ("flash", "/flash", {"runner": "agy"}),
        ("opus-on-agy", "/opus", {"runner": "agy"}),
        ("max", "/max", {}),
        ("max-on-agy", "/max", {"runner": "agy"}),
        ("low-on-dots", "/low", {"runner": "dots"}),
        # 状态 / 用量 / 账号
        ("status-nochat", "/status", {"chat": ""}),
        ("status-override", "/status", {"raw": {"effort_override": "low", "model_override": "haiku"}}),
        ("status-group-effort", "/status", {"chat_effort": "max"}),
        ("status-usage", "/status", {"raw": {"last_usage": {"input_tokens": 70000, "output_tokens": 900}}}),
        ("status-quota-fail", "/status", {"quota": "429"}),
        ("usage-accounts", "/usage", {}),
        ("usage-nochat", "/usage", {"chat": ""}),
        ("usage-one-account", "/usage", {"accounts": "one"}),
        ("usage-no-accounts", "/usage", {"accounts": False}),
        ("usage-no-accounts-fail", "/usage", {"accounts": False, "quota": "401"}),
        ("usage-no-accounts-529", "/usage", {"accounts": False, "quota": "529"}),
        ("usage-pinned", "/usage", {"pinned": True}),
        ("usage-pool", "/usage", {"pool": True}),
        ("usage-pool-split", "/usage", {"pool": "split"}),
        ("usage-auto-switch", "/usage", {"env": {"ACCOUNT_AUTO_SWITCH": "1"}}),
        ("usage-agy-oauth", "/usage", {"runner": "agy", "agy_provider": ""}),
        ("usage-agy-own-home", "/usage", {"runner": "agy", "agy_provider": "", "agy_home": True}),
        ("usage-qoder-turn", "/usage", {"runner": "qoder", "raw": {"last_usage": {"_context_ratio": 0.42}}}),
        ("usage-kiro-turn", "/usage", {"runner": "kiro", "raw": {"last_usage": {"_turn_credits": 1.5}}}),
        ("usage-pi-turn", "/usage", {"runner": "pi", "raw": {"last_usage": {"_turn_cost_usd": 0.25}}}),
        ("accounts-pool", "/accounts", {"pool": True}),
        ("switch-pool", "/switch", {"pool": "split"}),
        ("switch-pool-name", "/switch b", {"pool": True}),
        ("switch-pool-same", "/switch a", {"pool": True}),
        ("switch-pool-fable", "/switch fable b", {"pool": True}),
        ("switch-pool-bad", "/switch zzz", {"pool": True}),
        ("switch-name", "/switch home", {}),
        ("switch-same", "/switch work", {}),
        ("switch-bad", "/switch nope", {}),
        ("switch-fable-nopool", "/switch fable:home", {}),
        ("switch-no-accounts", "/switch", {"accounts": False}),
        ("switch-agy-save", "/switch save me --force", {"runner": "agy"}),
        ("switch-agy-save-reserved", "/switch save List --force", {"runner": "agy"}),
        ("switch-agy-remove", "/switch remove", {"runner": "agy"}),
        ("switch-agy-remove-name", "/switch rm g2", {"runner": "agy"}),
        ("switch-agy-logout", "/switch logout", {"runner": "agy"}),
        ("switch-agy-list", "/switch list", {"runner": "agy"}),
        ("switch-agy-name", "/switch g2", {"runner": "agy"}),
        ("switch-agy-bad", "/switch nope", {"runner": "agy"}),
        ("switch-agy-notadmin", "/switch g2", {"runner": "agy", "user": USER}),
        ("switch-agy-save-notadmin", "/switch save me --force", {"runner": "agy", "user": USER}),
        ("switch-agy-logout-notadmin", "/switch logout", {"runner": "agy", "user": USER}),
        ("switch-agy-remove-notadmin", "/switch rm g2", {"runner": "agy", "user": USER}),
        ("switch-agy-list-notadmin", "/switch list", {"runner": "agy", "user": USER}),
        ("switch-notadmin", "/switch home", {"user": USER}),
        ("switch-pick-notadmin", "/switch", {"user": USER}),
        ("switch-noadmins", "/switch home", {"user": USER, "admins": ()}),
        ("switch-agy-noadmins", "/switch g2", {"runner": "agy", "user": USER, "admins": ()}),
        ("switch-codex-save", "/switch save me", {"runner": "codex"}),
        ("switch-codex-save-reserved", "/switch save add", {"runner": "codex"}),
        ("switch-codex-remove", "/switch remove", {"runner": "codex"}),
        ("switch-codex-remove-name", "/switch rm c2", {"runner": "codex"}),
        ("switch-codex-list", "/switch list", {"runner": "codex"}),
        ("switch-codex-name", "/switch c2", {"runner": "codex"}),
        ("switch-codex-bad", "/switch nope", {"runner": "codex"}),
        ("switch-codex-notadmin", "/switch c2", {"runner": "codex", "user": USER}),
        ("switch-codex-add", "/switch add newone", {"runner": "codex"}),
        ("switch-codex-add-reserved", "/switch add save", {"runner": "codex"}),
        ("switch-codex-check", "/switch login-check L1", {"runner": "codex"}),
        ("switch-codex-check-saved", "/switch login-check SAVED", {"runner": "codex"}),
        ("switch-codex-check-lost", "/switch login-check", {"runner": "codex"}),
        ("switch-codex-cancel", "/switch login-cancel L1", {"runner": "codex"}),
        # 系统
        ("server", "/server", {}),
        ("sys-nochat", "/sys", {"chat": ""}),
        ("cron", "/cron", {}),
        ("crons-dm", "/crons", {"chat": ADMIN}),
        ("cron-none", "/cron", {"chat": "oc_other"}),
        ("skills", "/skills", {}),
        ("mcp", "/mcp", {}),
        ("mcp-empty", "/mcp", {"mcp": ""}),
        # 权限
        ("group-add", "/group add oc_new {tmp}/work", {}),
        ("group-add-nocwd", "/group add oc_new", {}),
        ("group-add-badcwd", "/group add oc_new {tmp}/nope", {}),
        ("group-add-badid", "/group add xx", {}),
        ("group-add-badchars", "/group add oc_a=1", {}),
        ("group-usage", "/group", {}),
        ("group-usage-add", "/group add", {}),
        ("group-notadmin", "/group add oc_new", {"user": USER}),
        ("group-nobot", "/group add oc_new", {"bot": False}),
        ("acl", "/acl", {}),
        ("acl-dm", "/acl dm off", {}),
        ("acl-add", "/acl add ou_someone", {}),
        ("acl-notadmin", "/acl", {"user": USER}),
        ("acl-nobot", "/acl", {"bot": False}),
        # /all
        ("all-group", "/all", {}),
        ("all-dm", "/all", {"chat": ADMIN}),
        ("all-notadmin", "/all", {"user": USER}),
        ("all-nochat", "/all", {"chat": ""}),
        ("all-pool", "/all", {"pool": "split"}),
        ("all-switch", "/all switch home", {}),
        ("all-switch-bad", "/all switch nope", {}),
        ("all-switch-notadmin", "/all switch home", {"user": USER}),
        ("all-switch-noadmins", "/all switch home", {"user": USER, "admins": ()}),
        ("all-switch-agy-notadmin", "/all switch g2", {"runner": "agy", "user": USER}),
        ("all-switch-codex", "/all switch c2", {"runner": "codex"}),
        ("all-switch-codex-notadmin", "/all switch c2", {"runner": "codex", "user": USER}),
        ("all-codex-nochat", "/all", {"runner": "codex", "chat": ""}),
        ("all-model-group", "/all model opus", {}),
        ("all-model-group-follow", "/all model global", {"chat_model": "sonnet[1m]"}),
        ("all-model-dm", "/all model haiku", {"chat": ADMIN}),
        ("all-model-bad", "/all model nope", {}),
        ("all-model-dm-bad", "/all model nope", {"chat": ADMIN}),
        ("all-model-usage", "/all model", {"chat": ADMIN}),
        ("all-model-notadmin", "/all model opus", {"user": USER}),
        ("all-model-nobot", "/all model opus", {"bot": False}),
        ("all-effort-group", "/all effort max", {}),
        ("all-effort-group-usage", "/all effort", {}),
        ("all-effort-dm", "/all effort low", {"chat": ADMIN}),
        ("all-effort-dm-bad", "/all effort nope", {"chat": ADMIN}),
    ]
    for r in RUNNERS:
        for name in ("model", "effort", "status", "usage", "accounts", "switch", "all"):
            out.append((f"{name}@{r}", f"/{name}", {"runner": r}))
        out.append((f"runner@{r}", "/runner", {"runner": r}))
        out.append((f"runner-to-{r}", f"/runner {r}", {}))
    for alias in (
        "claude_code",
        "mimo-code",
        "xai",
        "maka-agent",
        "antigravity",
        "dot",
        "qodercli",
        "kirocli",
        "pi-mono",
    ):
        out.append((f"runner-alias-{alias}", f"/runner {alias}", {}))
    return out


CASES = _cases()


# ── 环境：commands 以外的一切都换成假的 ───────────────────────────────────


def _account(name, u5h, u7d, *, error=None):
    a = account_switcher.Account(name=name, access_token=f"tok-{name}", subscription="max")
    a.u5h, a.u7d, a.r5h, a.r7d = u5h, u7d, (RESET if u5h is not None else None), RESET
    a.s5h, a.s7d = "allowed", "allowed" if u7d < 1 else "rejected"
    a.scoped7d = [{"name": "Fable", "u": 0.3, "r": RESET, "sev": "normal"}]
    a.probe_error = error
    return a


def _quota_response(mode):
    def urlopen(req, *, context=None, timeout=10, retries=2, backoff=0.6):
        import urllib.error

        headers = Message()
        if mode != "ok":
            raise urllib.error.HTTPError("https://x", int(mode), "err", headers, None)
        for w, used in (("5h", "0.31"), ("7d", "0.62")):
            headers[f"anthropic-ratelimit-unified-{w}-utilization"] = used
            headers[f"anthropic-ratelimit-unified-{w}-reset"] = str(RESET)
            headers[f"anthropic-ratelimit-unified-{w}-status"] = "allowed"

        class _Resp:
            def __enter__(self):
                return SimpleNamespace(headers=headers)

            def __exit__(self, *a):
                return False

        return _Resp()

    return urlopen


def _claude_accounts(mp, opt):
    mode = opt.get("accounts", True)
    accts = {
        "work": _account("work", 0.4, 0.55),
        "home": _account("home", None, 0.1),
        "dead": _account("dead", 0.1, 0.2, error="token 失效"),
        "full": _account("full", 0.2, 1.0),
    }
    if mode == "one":
        accts = {"work": accts["work"]}
    elif not mode:
        accts = {}
    mp.setattr(account_switcher, "probe_all", lambda *a, **k: dict(accts))
    mp.setattr(account_switcher, "current_account_name", lambda: "work" if accts else None)
    mp.setattr(account_switcher, "list_account_files", lambda: list(accts))
    mp.setattr(account_switcher, "list_accounts_summary", lambda: [{"name": n, "active": n == "work"} for n in accts])

    def switch(name):
        if name not in accts:
            return False, f"no such account: {name}"
        return True, "already using work" if name == "work" else "switched (identity missing)"

    mp.setattr(account_switcher, "switch_account_manually", switch)
    mp.setattr(account_switcher, "manual_switch_hold_seconds", lambda: 1800)
    mp.setattr(account_switcher, "ensure_keychain_intact", lambda: ("ok", None))
    mp.setattr(account_switcher, "_read_keychain_blob", lambda: json.dumps({"claudeAiOauth": {"accessToken": "t"}}))
    mp.setattr(account_switcher, "credentials_store_label", lambda: "credentials.json")
    mp.setattr(account_switcher, "urlopen_with_retry", _quota_response(opt.get("quota", "ok")))
    mp.setattr(account_switcher, "fetch_scoped_weekly_limits", lambda t: [{"name": "Fable", "u": 0.5, "r": RESET}])
    if opt.get("pinned"):
        mp.setattr(account_switcher, "pinned_env_credential", lambda: ("CLAUDE_CODE_OAUTH_TOKEN", "t"))
        mp.setattr(account_switcher, "probe_pinned_env_credential", lambda: _account("env", 0.05, 0.15))
    if opt.get("pool"):
        for n in ("a", "b", "c"):
            assert account_switcher.add_env_token(n, f"sk-ant-oat01-{n}")[0]
        if opt["pool"] == "split":
            assert account_switcher.switch_env_token("b", "fable")[0]
        pool = {"a": _account("a", None, 0.25), "b": _account("b", 0.9, 0.995), "c": _account("c", None, 1.0)}
        mp.setattr(account_switcher, "probe_env_tokens", lambda *a, **k: pool)


def _codex_accounts(mp):
    usage = {"ok": True, "used": 12.0, "reset_at": RESET, "secondary_used": 40.0, "secondary_reset_at": RESET}
    rows = [
        {"name": "c1", "active": True, "email": "c1@example.com", "plan": "pro", "usage": usage},
        {
            "name": "c2",
            "active": False,
            "email": "c2@example.com",
            "plan": "plus",
            "usage": {"ok": False, "error": "401"},
        },
    ]
    cas = codex_account_switcher
    mp.setattr(cas, "list_accounts_summary", lambda with_usage=False: rows)
    mp.setattr(cas, "render_accounts_text", lambda with_usage=True: "👤 codex 账号全景")
    mp.setattr(cas, "current_email", lambda: "c1@example.com")
    mp.setattr(cas, "list_account_files", lambda: ["c1", "c2"])
    mp.setattr(cas, "use_account", lambda n: (n in ("c1", "c2"), f"{n} ok" if n in ("c1", "c2") else "no such account"))
    mp.setattr(cas, "save_current_account", lambda n, guard_email=True: (True, f"saved {n} guard={guard_email}"))
    mp.setattr(cas, "remove_account", lambda n: (True, f"removed {n}"))
    login = {"id": "L1", "url": "https://auth.example/device", "code": "ABCD-1234", "expires_at": RESET}
    mp.setattr(cas, "start_device_login", lambda name, uid, cb: (True, {**login, "state": "waiting", "name": name}))
    states = {
        "L1": {**login, "state": "waiting", "reused": True},
        "SAVED": {**login, "state": "saved", "result": "已存成 `c3`", "saved_name": "c3"},
    }
    mp.setattr(cas, "login_status", states.get)
    mp.setattr(cas, "cancel_login", lambda lid: (True, f"已取消 {lid}"))


def _agy_accounts(mp):
    aas = agy_account_switcher
    rows = [
        {"name": "g1", "active": True, "email": "g1@example.com"},
        {"name": "g2", "active": False, "email": "g2@x.com"},
    ]
    mp.setattr(aas, "list_accounts_summary", lambda: rows)
    mp.setattr(aas, "render_accounts_text", lambda: "👤 agy 账号全景")
    mp.setattr(aas, "current_email", lambda: "g1@example.com")
    mp.setattr(aas, "current_account_name", lambda: "g1")
    mp.setattr(aas, "list_account_files", lambda: ["g1", "g2"])
    mp.setattr(aas, "use_account", lambda n: (n in ("g1", "g2"), f"→ {n}" if n in ("g1", "g2") else "no such account"))
    mp.setattr(aas, "save_current_account", lambda n, guard_email=True: (True, f"saved {n} guard={guard_email}"))
    mp.setattr(aas, "remove_account", lambda n: (True, f"removed {n}"))
    mp.setattr(aas, "logout", lambda require_saved=True: (True, f"logged out require_saved={require_saved}"))


def _backends(mp, opt):
    """各后端自己的查询（会起进程 / 连网的那些）。"""
    mp.setattr(
        qoder_runner,
        "fetch_qoder_plan_usage",
        lambda *a: {"plan": "Pro", "expires": "2027-01-01", "plan_credits": (12.5, 100.0), "org_package": "N/A"},
    )
    if opt.get("qoder_live"):
        mp.setattr(qoder_runner, "qoder_models", lambda *a: ("Auto", "GLM-5.3", "Qwen3.8-Flash"))
    else:
        mp.setattr(qoder_runner, "qoder_models", lambda *a: ())
    mp.setattr(
        kiro_runner,
        "fetch_kiro_plan_usage",
        lambda *a, **k: {"plan": "KIRO PRO", "resets": "2027-01-01", "plan_credits": (1.0, 1000.0), "overage": "off"},
    )
    mp.setattr(pi_runner, "session_cost", lambda sid: 1.25)
    mp.setattr(pi_runner, "local_balance_lines", lambda: ["💰 Venice 余额 $3"] if opt.get("balance") else [])
    mp.setattr(pi_runner, "_gemini_key_available", lambda: True)

    async def dot(profile_name, action, **kw):
        return {"name": "豆包", "room": "room-0123456789abcdef", "busy": True, "label": "想"}

    mp.setattr(dots_runner, "run_driver_oneshot", dot)
    mp.setattr(dots_runner, "relay_running", lambda name: True)
    if opt.get("agy_live"):
        import agy_runner

        mp.setenv("CC_LARK_AGY_LIVE_MODELS", "1")
        live = (("gemini-4-neon", "Gemini 4 Neon"), ("claude-opus-4-6-thinking", "Opus 4.6"), ("new-one", "New"))
        mp.setattr(agy_runner, "agy_model_choices", lambda *a: live)


def _subprocesses(mp, opt):
    """commands 自己起的同步子进程：claude mcp list / agy /usage。codex app-server 一律起不来。"""
    reset = "2100-01-01T00:00:00Z"
    agy = f"Gemini Models\tWeekly Limit Remaining\t80%\t{reset}\nClaude\tWeekly Limit Remaining\t7.5%\t\njunk\n"
    mcp = opt.get("mcp", "lark: ok\nchrome: ok\n")

    def run(argv, *a, **k):
        if argv[1:3] == ["mcp", "list"]:
            return SimpleNamespace(stdout=mcp, stderr="", returncode=0)
        if argv[-1] == "/usage":
            return SimpleNamespace(stdout=agy, stderr="", returncode=0)
        raise AssertionError(f"没打桩的子进程：{argv}")

    def popen(argv, *a, **k):
        raise FileNotFoundError(argv[0])

    mp.setattr(subprocess, "run", run)
    # asyncio 起子进程也用 Popen（/exec 要真跑），所以只挡 codex
    real_popen = subprocess.Popen

    class _Popen(real_popen):
        def __init__(self, argv, *a, **k):
            if isinstance(argv, (list, tuple)) and argv[-1] == "app-server":
                popen(argv)
            super().__init__(argv, *a, **k)

    mp.setattr(subprocess, "Popen", _Popen)


def _files(mp, tmp, opt):
    (tmp / "work" / "sub").mkdir(parents=True)
    (tmp / "work" / "a.txt").write_text("a")
    (tmp / "work" / "B.txt").write_text("b")
    (tmp / "empty").mkdir()
    (tmp / "many").mkdir()
    for i in range(53):
        (tmp / "many" / f"f{i:02d}").write_text("")
    (tmp / ".env").write_text("PROFILES=snap\n")
    home = tmp / "home"
    # 终端里开过的会话
    proj = home / ".claude" / "projects" / "p"
    proj.mkdir(parents=True)
    if opt.get("history", True):
        for i, sid in enumerate(("cli-session-1", "cli-session-2")):
            f = proj / f"{sid}.jsonl"
            f.write_text(
                json.dumps({"type": "user", "message": {"role": "user", "content": f"# 终端里的 **第{i}** 个问题"}})
            )
            os.utime(f, (1_700_000_000 + i, 1_700_000_000 + i))
    # codex 最近一次任务上报的额度
    day = home / ".codex" / "sessions" / "2026" / "12" / "25"
    day.mkdir(parents=True)
    limits = {"primary": {"used_percent": 12, "window_minutes": 10080, "resets_at": RESET}}
    usage = {"last_token_usage": {"input_tokens": 1000, "output_tokens": 50}, "model_context_window": 100000}
    event = {"type": "event_msg", "payload": {"type": "token_count", "info": usage, "rate_limits": limits}}
    (day / "rollout-cur-session.jsonl").write_text(json.dumps(event) + "\n")
    (day / "rollout-2026-12-25T10-00-00-cur-other.jsonl").write_text("{}\n")
    os.utime(day / "rollout-2026-12-25T10-00-00-cur-other.jsonl", (1, 1))
    catalog = [
        {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3-Astra", "priority": 1},
        {"slug": "gpt-6-astra", "priority": 2},
        {"slug": "gpt-6.2-sol", "priority": 3, "supported_reasoning_levels": [{"effort": "low"}]},
    ]
    (home / ".codex" / "models_cache.json").write_text(json.dumps({"models": catalog}))
    # skills / plugins
    for name, desc in (("zeta", "Z"), ("alpha", "A")):
        d = home / ".claude" / "skills" / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n")
    plug = home / ".claude" / "plugins" / "x" / "commands"
    plug.mkdir(parents=True)
    (plug / "beta.md").write_text("---\ndescription: B\n---\n")
    # 定时任务
    (tmp / "tasks.yaml").write_text(
        '- name: daily\n  cron: "0 9 * * mon-fri"\n  chat_id: oc_group\n  topic_title: 早报\n  model: opus\n  prompt: x\n'
        '- name: oneoff\n  cron: "5 8 27 * *"\n  chat_id: oc_group\n  once: true\n  prompt: x\n'
    )
    paused = tmp / "paused"
    paused.mkdir()
    (paused / "old.yaml").write_text('- name: old\n  cron: "*/5 * * * *"\n  chat_id: oc_group\n  prompt: x\n')
    if opt.get("agy_home"):
        cred = tmp / "agyhome" / ".gemini" / "antigravity-cli"
        cred.mkdir(parents=True)
        (cred / "antigravity-oauth-token").write_text(json.dumps({"id_token_email": "bot@example.com"}))

    mp.setenv("HOME", str(home))
    mp.delenv("CODEX_HOME", raising=False)
    mp.setattr(session_store, "CLAUDE_PROJECTS_DIR", str(home / ".claude" / "projects"))
    mp.setattr(session_store, "PERMISSION_MODE", "bypassPermissions")
    mp.setattr(session_store, "QODER_PROJECTS_DIR", str(home / ".qoder" / "projects"))
    mp.setattr(group_allowlist, "REPO_ROOT", str(tmp))
    mp.setenv("CC_LARK_TASKS_YAML", str(tmp / "tasks.yaml"))
    mp.setattr(cron_store, "_paused_dir", lambda: str(paused))
    # import 时就按真 HOME 算好的路径
    mp.setattr(system, "PLUGINS_DIR", str(home / ".claude" / "plugins"))


def _environment(mp, tmp, opt):
    for k in list(os.environ):
        if k.endswith(("_EFFORT", "_PI_MODEL")) or k.startswith(("SNAP_", "ACCOUNT_")) or k in ("PI_MODEL", "PROFILES"):
            mp.delenv(k)
    # 命令会直接写这几个 os.environ：先让 monkeypatch 记住原值，用例结束自动还原
    for k in (
        "DEFAULT_MODEL",
        "SNAP_DEFAULT_MODEL",
        "CLAUDE_EFFORT",
        "SNAP_CHAT_MODEL_oc_group",
        "SNAP_CHAT_EFFORT_oc_group",
    ):
        mp.setenv(k, "x")
        mp.delenv(k)
    mp.setenv("PROFILES", "snap")
    mp.setenv("TZ", "Asia/Shanghai")
    time.tzset()
    for k, v in (opt.get("env") or {}).items():
        mp.setenv(k, v)
    _files(mp, tmp, opt)
    _claude_accounts(mp, opt)
    _codex_accounts(mp)
    _agy_accounts(mp)
    _backends(mp, opt)
    _subprocesses(mp, opt)
    mp.setattr(server_stats, "get_report", lambda compact=False: f"🖥 server compact={compact}")
    mp.setattr(server_stats, "get_report_rich", lambda: ("🖥 rich", [{"tag": "markdown", "content": "kpi"}]))
    mp.setattr(
        scheduler,
        "list_crons",
        lambda chat="": {"jobs": [{"name": n, "next_run": "2100-01-01 09:00:00+08:00"} for n in ("daily", "oneoff")]},
    )
    mp.setattr(RUN_GATE, "describe", lambda: "0/4 在跑")

    async def no_summary(self, user_id, session_id):
        return None

    mp.setattr(session_store.SessionStore, "_bg_generate_summary", no_summary)
    mp.setattr(user_acl, "_ENV_RELOADER", None)


def _bot(tmp, opt):
    runner = opt.get("runner", "claude")
    profile = Profile(
        name="snap",
        app_id="cli_x",
        app_secret="s",
        platform="lark",
        domain="open.larksuite.com",
        default_cwd=str(tmp / "work"),
        runner=runner,
        default_model=MODELS[runner],
        admin_open_ids=set(opt.get("admins", {ADMIN})),
        agy_home=str(tmp / "agyhome") if opt.get("agy_home") else "",
        agy_model_provider=opt.get("agy_provider", "gemini"),
    )
    if opt.get("chat_model"):
        profile.chat_default_model["oc_group"] = opt["chat_model"]
    if opt.get("chat_effort"):
        profile.chat_default_effort["oc_group"] = opt["chat_effort"]
    store = session_store.SessionStore(
        profile="snap",
        default_cwd=profile.default_cwd,
        default_runner=runner,
        default_model=profile.default_model,
        chat_default_model=profile.chat_default_model,
        chat_default_effort=profile.chat_default_effort,
    )

    async def names(ids):
        return {i: f"名字-{i}" for i in ids}

    return SimpleNamespace(profile=profile, store=store, feishu=SimpleNamespace(batch_resolve_names=names))


async def _seed(bot, user, chat, tmp, opt):
    raw = await bot.store.get_current_raw(user, chat)
    raw.update(
        session_id="cur-session", started_at="2026-12-25T10:20:30", preview="当前这个会话", permission_mode="default"
    )
    raw.update(opt.get("raw") or {})
    if opt.get("history", True):
        chat_data = await bot.store._ensure_chat_data(user, chat)
        chat_data["history"] = [
            {
                "session_id": f"old-session-{x}",
                "started_at": f"2026-12-2{i}T08:00:00",
                "preview": f"旧会话 {x}",
                "runner": raw["runner"],
            }
            for i, x in enumerate("ab")
        ]
    else:
        raw["session_id"] = None
    if opt.get("workspaces"):
        await bot.store.save_workspace(user, "proj", str(tmp / "work" / "sub"))


_SESSION_KEYS = ("session_id", "runner", "model_override", "effort_override", "cwd", "permission_mode", "workspace")
_PROFILE_KEYS = (
    "default_model",
    "chat_default_model",
    "chat_default_effort",
    "chat_default_cwd",
    "chat_allowed_open_ids",
    "allowed_group_chat_ids",
    "allow_p2p",
)
_ENV_KEYS = ("DEFAULT_MODEL", "SNAP_DEFAULT_MODEL", "CLAUDE_EFFORT")


async def _state(bot, user, chat, tmp):
    """命令可能改到的一切：会话字段、profile 内存配置、.env 文件、进程环境变量。"""
    raw = await bot.store.get_current_raw(user, chat)
    out = {f"session.{k}": raw.get(k) for k in _SESSION_KEYS}
    out |= {f"profile.{k}": repr(getattr(bot.profile, k)) for k in _PROFILE_KEYS}
    out |= {f"environ.{k}": os.environ.get(k) for k in _ENV_KEYS}
    return out | {
        "store.default_model": bot.store.default_model,
        "workspaces": dict(bot.store.list_workspaces(user)),
        ".env": (tmp / ".env").read_text(),
    }


async def _run(line, opt, tmp):
    bot = _bot(tmp, opt)
    user, chat = opt.get("user", ADMIN), opt.get("chat", GROUP)
    await _seed(bot, user, chat, tmp, opt)
    cmd, args = commands.parse_command(line.replace("{tmp}", str(tmp)))
    before = await _state(bot, user, chat, tmp)
    reply = await commands.handle_command(cmd, args, user, chat, bot.store, bot=bot if opt.get("bot", True) else None)
    await asyncio.sleep(0)
    after = await _state(bot, user, chat, tmp)
    changed = {k: v for k, v in after.items() if v != before[k]}
    return {"reply": reply, "changed": changed} if changed else {"reply": reply}


def _normalize(value, tmp):
    text = json.dumps(value, ensure_ascii=False)
    text = text.replace(str(tmp), "<TMP>")
    text = re.sub(r"\d+天\d+小时后", "<倒计时>", text)
    text = re.sub(r"\d+天\d+h 后", "<倒计时>", text)
    text = re.sub(r"\d{4,}h\d+m", "<倒计时>", text)
    text = re.sub(r"\d\d-\d\d \d\d:\d\d:\d\d 刷新", "<时刻> 刷新", text)
    text = re.sub(r"(cli-session-\d[^}]*?)\d\d/\d\d \d\d:\d\d", r"\1<时刻>", text)
    return json.loads(text)


@pytest.fixture(scope="module")
def golden():
    data = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8")) if SNAPSHOT_FILE.exists() else {}
    if UPDATE:
        data = {}
    yield data
    if UPDATE:
        SNAPSHOT_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
        )


@pytest.fixture
def _tz():
    yield
    time.tzset()  # 用例里的 TZ 已由 monkeypatch 还原，让 C 库跟着回去


@pytest.mark.parametrize("name,line,opt", CASES, ids=[c[0] for c in CASES])
def test_command_reply_matches_snapshot(name, line, opt, golden, monkeypatch, tmp_path, _tz):
    with monkeypatch.context() as mp:
        _environment(mp, tmp_path, opt)
        monkeypatch.setattr(bot_instance, "_registry", {})
        got = _normalize(asyncio.run(_run(line, opt, tmp_path)), tmp_path)
    if UPDATE:
        golden[name] = got
        return
    assert got == golden[name]


def test_case_names_are_unique_and_snapshots_have_no_leftovers(golden):
    names = [c[0] for c in CASES]
    assert len(names) == len(set(names))
    if not UPDATE:
        assert set(golden) == set(names)


def test_every_command_has_a_snapshot():
    covered = {line.split()[0][1:] for _, line, _ in CASES}
    shortcuts = {*quick_switch.MODEL_SHORTCUTS, *quick_switch.EFFORT_SHORTCUTS}
    assert covered >= registry.all_names() - shortcuts


# ── 命令的归类：谁算 bot 命令、谁免排队 ───────────────────────────────────

ALWAYS_LOCK_FREE = {"help", "h", "status", "usage", "accounts", "skills", "mcp", "ls"}
LOCK_FREE_WHEN_BARE = {"resume", "workspace", "ws", "model", "runner", "effort", "mode", "all", "cron", "crons"}
QUEUED = {"new", "clear", "defaults", "cd", "exec", "switch", "stop", "restart", "group", "acl", "server", "sys"}
SHORTCUTS = {
    *("fable", "opus", "sonnet", "haiku", "flash", "neon", "hydrogen", "carbon", "argon"),
    *("low", "medium", "high", "xhigh", "max"),
}


def test_command_classification_is_pinned():
    assert registry.all_names() == ALWAYS_LOCK_FREE | LOCK_FREE_WHEN_BARE | QUEUED | SHORTCUTS
    assert {c for c in registry.all_names() if commands.is_lock_free_command(c, "")} == (
        ALWAYS_LOCK_FREE | LOCK_FREE_WHEN_BARE
    )
    assert {c for c in registry.all_names() if commands.is_lock_free_command(c, "x")} == ALWAYS_LOCK_FREE
    assert not commands.is_lock_free_command("commit", "")
