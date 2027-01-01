"""codex（ChatGPT）多账号切换：快照 / 切换 / 设备码登录 / 撞墙自动切 / Lark 命令。

全部跑在临时 CODEX_HOME + 假 auth.json 上，不碰真 ~/.codex，也不联网
（wham/usage 一律 monkeypatch）。
"""

import asyncio
import base64
import json
import os
import stat
import sys
import textwrap
import time
from types import SimpleNamespace
from unittest import mock

import pytest

os.environ.setdefault("FEISHU_APP_ID", "test-app-id")
os.environ.setdefault("FEISHU_APP_SECRET", "test-app-secret")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import codex_account_switcher as cas
import codex_quota
import commands
from command_handlers import claude_accounts, claude_usage, codex_accounts, context_usage
from relay import card_actions, command_cards


def _b64(d: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")


def make_blob(email: str, account_id: str, plan: str = "pro", tag: str = "1") -> dict:
    id_claims = {
        "email": email,
        "https://api.openai.com/auth": {"chatgpt_plan_type": plan, "chatgpt_account_id": account_id},
    }
    access_claims = {"exp": int(time.time()) + 86400}
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": f"h.{_b64(id_claims)}.sig",
            "access_token": f"h.{_b64(access_claims)}.SECRETACCESS{tag}{account_id}",
            "refresh_token": f"SECRETREFRESH{tag}{account_id}",
            "account_id": account_id,
        },
        "last_refresh": "2026-12-16T00:00:00Z",
    }


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "codexhome"
    h.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(h))
    # 真网络一律不许打
    monkeypatch.setattr(cas, "fetch_usage", lambda blob, timeout=8.0: {"ok": False, "error": "offline"})
    return h


def write_auth(home, blob):
    p = home / "auth.json"
    p.write_text(json.dumps(blob))
    os.chmod(p, 0o600)


def read_auth(home):
    return json.loads((home / "auth.json").read_text())


def _mode(p) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


# ── 快照 / 切换 ──────────────────────────────────────────────


def test_save_creates_private_snapshot_with_meta(home):
    write_auth(home, make_blob("alice@example.com", "acc-a", plan="pro"))
    ok, msg = cas.save_current_account()
    assert ok, msg
    assert "al**e@example.com" in msg and "alice@" not in msg
    snap = home / "accounts" / "alice.json"
    assert snap.exists()
    assert _mode(home / "accounts") == 0o700
    assert _mode(snap) == 0o600
    meta = json.loads(snap.read_text())["_meta"]
    assert meta["email"] == "alice@example.com" and meta["plan"] == "pro"
    assert cas.current_account_name() == "alice"


def test_use_switches_atomically_keeps_0600_and_resyncs_old(home):
    a, b = make_blob("alice@example.com", "acc-a"), make_blob("bob@example.com", "acc-b")
    write_auth(home, b)
    assert cas.save_current_account("bob")[0]
    write_auth(home, a)
    assert cas.save_current_account("alice")[0]
    # codex 自己刷了 alice 的 token（写回 auth.json）——切走前要回收进快照
    refreshed = make_blob("alice@example.com", "acc-a", tag="REFRESHED")
    write_auth(home, refreshed)

    ok, msg = cas.use_account("bob")
    assert ok, msg
    cur = read_auth(home)
    assert cur["tokens"]["account_id"] == "acc-b"
    assert "_meta" not in cur, "auth.json 里不能混进快照的 _meta"
    assert _mode(home / "auth.json") == 0o600
    alice_snap = json.loads((home / "accounts" / "alice.json").read_text())
    assert alice_snap["tokens"]["refresh_token"] == refreshed["tokens"]["refresh_token"]
    assert cas.current_account_name() == "bob"
    # 没有临时文件残留
    assert not [f for f in os.listdir(home) if f.endswith(".tmp")]


def test_use_autosaves_unsaved_current_before_switching(home):
    write_auth(home, make_blob("bob@example.com", "acc-b"))
    assert cas.save_current_account("bob")[0]
    write_auth(home, make_blob("carol@example.com", "acc-c"))  # 没存过
    ok, msg = cas.use_account("bob")
    assert ok, msg
    assert "carol" in cas.list_account_files()


def test_use_verifies_readback(home, monkeypatch):
    write_auth(home, make_blob("bob@example.com", "acc-b"))
    assert cas.save_current_account("bob")[0]
    write_auth(home, make_blob("alice@example.com", "acc-a"))
    assert cas.save_current_account("alice")[0]
    real = cas._atomic_write_json

    def racing_write(path, data):
        real(path, data)
        if path == cas.auth_path():
            # 模拟正在跑的 codex 立刻把旧号写回来
            real(path, make_blob("alice@example.com", "acc-a"))

    monkeypatch.setattr(cas, "_atomic_write_json", racing_write)
    ok, msg = cas.use_account("bob")
    assert not ok and "读回不一致" in msg


def test_save_guard_refuses_to_overwrite_other_account(home):
    write_auth(home, make_blob("alice@example.com", "acc-a"))
    assert cas.save_current_account("main")[0]
    write_auth(home, make_blob("bob@example.com", "acc-b"))
    ok, msg = cas.save_current_account("main")
    assert not ok and "拒绝覆盖" in msg
    assert json.loads((home / "accounts" / "main.json").read_text())["tokens"]["account_id"] == "acc-a"


def test_same_account_id_different_email_is_a_different_account(home):
    # ChatGPT Team：多人同 account_id，必须连 email 一起认
    write_auth(home, make_blob("alice@team.com", "acc-team"))
    assert cas.save_current_account("alice")[0]
    write_auth(home, make_blob("bob@team.com", "acc-team"))
    assert cas.current_account_name() is None


def test_remove_refuses_active_and_bad_names(home):
    write_auth(home, make_blob("alice@example.com", "acc-a"))
    assert cas.save_current_account("alice")[0]
    ok, msg = cas.remove_account("alice")
    assert not ok and "正在用" in msg
    assert not cas.remove_account("../auth")[0]
    assert not cas.use_account("../auth")[0]


def test_nothing_leaks_tokens(home, monkeypatch):
    a = make_blob("alice@example.com", "acc-a")
    write_auth(home, a)
    cas.save_current_account("alice")
    write_auth(home, make_blob("bob@example.com", "acc-b"))
    cas.save_current_account("bob")
    monkeypatch.setattr(
        cas,
        "fetch_usage",
        lambda blob, timeout=8.0: {
            "ok": True,
            "plan": "pro",
            "used": 42.0,
            "reset_at": int(time.time()) + 3600,
            "window_secs": 604800,
            "limit_reached": False,
        },
    )
    outputs = [
        cas.render_accounts_text(),
        cas.use_account("alice")[1],
        codex_accounts._get_codex_switch_picker("oc_x")["text"],
        json.dumps(codex_accounts.get_codex_accounts("oc_x"), ensure_ascii=False),
    ]
    for out in outputs:
        assert "SECRET" not in out, out
        assert "alice@example.com" not in out and "bob@example.com" not in out
    assert "7天 42%" in outputs[0] and "pro" in outputs[0]


def test_mask_email():
    assert cas.mask_email("cactrinh383@gmail.com") == "ca********3@gmail.com"
    assert cas.mask_email("ab@x.com") == "a*@x.com"
    assert cas.mask_email("bob@x.com") == "b**@x.com"
    assert cas.mask_email("") == "?"


# ── wham/usage 解析 ─────────────────────────────────────────


class _Resp:
    def __init__(self, data):
        self._data = json.dumps(data).encode()

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_fetch_usage_parses_and_sends_headers(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=0):
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        return _Resp(
            {
                "plan_type": "pro",
                "rate_limit": {
                    "allowed": True,
                    "limit_reached": False,
                    "primary_window": {"used_percent": 56, "limit_window_seconds": 604800, "reset_at": 1797895454},
                    "secondary_window": None,
                },
                "rate_limit_reset_credits": {"available_count": 1},
            }
        )

    monkeypatch.setattr(cas.urllib.request, "urlopen", fake_urlopen)
    blob = make_blob("a@x.com", "acc-a")
    u = cas.fetch_usage(blob)
    assert u["ok"] and u["plan"] == "pro" and u["used"] == 56.0 and not u["limit_reached"]
    assert u["reset_at"] == 1797895454 and u["reset_credits"] == 1
    assert seen["headers"]["chatgpt-account-id"] == "acc-a"
    assert seen["headers"]["originator"] == "codex_cli_rs"


def test_fetch_usage_401_is_expired_without_token_in_error(monkeypatch):
    def fake_urlopen(req, timeout=0):
        raise cas.urllib.error.HTTPError(req.full_url, 401, "unauthorized", {}, None)

    monkeypatch.setattr(cas.urllib.request, "urlopen", fake_urlopen)
    u = cas.fetch_usage(make_blob("a@x.com", "acc-a"))
    assert not u["ok"] and u.get("expired")
    assert "SECRET" not in json.dumps(u)


# ── 撞墙自动切换 ─────────────────────────────────────────────


def _seed(home, names_used: dict, active: str):
    blobs = {}
    for _i, n in enumerate(names_used):
        blobs[n] = make_blob(f"{n}@example.com", f"acc-{n}")
        write_auth(home, blobs[n])
        assert cas.save_current_account(n)[0]
    write_auth(home, blobs[active])
    return blobs


def _usage_by_account(usage: dict):
    def fake(blob, timeout=8.0):
        name = blob["tokens"]["account_id"].split("-", 1)[1]
        u = usage[name]
        if u is None:
            return {"ok": False, "error": "token 已过期", "expired": True}
        return {
            "ok": True,
            "plan": "pro",
            "used": float(u),
            "reset_at": int(time.time()) + 86400,
            "window_secs": 604800,
            "limit_reached": u >= 100,
        }

    return fake


def test_limit_detection():
    assert cas.is_usage_limit_error("You've hit your usage limit. Try again at 3:00 PM.")
    assert cas.is_usage_limit_error("codexErrorInfo usageLimitExceeded")
    assert not cas.is_usage_limit_error("model is not supported")


def test_emergency_switch_picks_lowest_usage(home, monkeypatch):
    _seed(home, {"a": 100, "b": 70, "c": 20}, active="a")
    monkeypatch.setattr(cas, "fetch_usage", _usage_by_account({"a": 100, "b": 70, "c": 20}))
    res = cas.emergency_switch_on_limit(run_account="a")
    assert res["switched"] == "c" and res["from"] == "a" and not res.get("kept")
    assert read_auth(home)["tokens"]["account_id"] == "acc-c"


def test_emergency_switch_single_account_does_nothing(home, monkeypatch):
    _seed(home, {"a": 100}, active="a")
    before = (home / "auth.json").read_bytes()
    res = cas.emergency_switch_on_limit(run_account="a")
    assert res["switched"] is None and "只有一个" in res["reason"]
    assert (home / "auth.json").read_bytes() == before


def test_emergency_switch_all_full_does_nothing(home, monkeypatch):
    _seed(home, {"a": 100, "b": 100}, active="a")
    monkeypatch.setattr(cas, "fetch_usage", _usage_by_account({"a": 100, "b": 100}))
    before = (home / "auth.json").read_bytes()
    res = cas.emergency_switch_on_limit(run_account="a")
    assert res["switched"] is None
    assert (home / "auth.json").read_bytes() == before


def test_emergency_switch_kept_when_already_moved(home, monkeypatch):
    _seed(home, {"a": 100, "b": 10}, active="b")
    monkeypatch.setattr(cas, "fetch_usage", lambda *a, **k: pytest.fail("不该查额度"))
    res = cas.emergency_switch_on_limit(run_account="a")
    assert res == {"switched": "b", "from": "a", "kept": True, "reason": "已经是别的号了"}


def test_emergency_switch_cooldown_skips_recently_walled(home, monkeypatch):
    _seed(home, {"a": 100, "b": 10, "c": None}, active="a")
    monkeypatch.setattr(cas, "fetch_usage", _usage_by_account({"a": 100, "b": 10, "c": None}))
    assert cas.emergency_switch_on_limit(run_account="a")["switched"] == "b"
    # b 立刻也撞墙：a 还在冷却，b 刚撞，只剩额度未知的 c 兜底
    res = cas.emergency_switch_on_limit(run_account="b")
    assert res["switched"] == "c", res
    # c 也撞：大家都在冷却，不切
    res = cas.emergency_switch_on_limit(run_account="c")
    assert res["switched"] is None and "冷却" in res["reason"]


def test_emergency_switch_disabled_by_env(home, monkeypatch):
    _seed(home, {"a": 100, "b": 10}, active="a")
    monkeypatch.setenv("CODEX_ACCOUNT_SWITCH_ON_LIMIT", "0")
    assert cas.emergency_switch_on_limit(run_account="a")["switched"] is None


def test_spare_accounts_lists_what_a_wall_could_switch_to(home, monkeypatch):
    """「快用完」提醒里那句「有没有备用号」：别的已存号、没在撞墙冷却里的才算；不查网络。"""
    monkeypatch.delenv("CODEX_ACCOUNT_SWITCH_ON_LIMIT", raising=False)
    monkeypatch.setattr(cas, "fetch_usage", lambda *a, **k: pytest.fail("不该查额度"))
    assert cas.spare_accounts() == []  # 一个号都没存
    _seed(home, {"a": 90, "b": 10, "c": None}, active="a")
    assert cas.spare_accounts() == ["b", "c"]
    # b 刚撞过墙（冷却中）不算；冷却过了又算
    state = {}
    cas._mark_walled(state, "b", None)
    cas._atomic_write_json(cas._state_path(), state)
    assert cas.spare_accounts() == ["c"]
    cas._atomic_write_json(cas._state_path(), {"walled": {"b": int(time.time()) - 5}})
    assert cas.spare_accounts() == ["b", "c"]
    # 自动切换关着：撞墙不会切，就当没有备用号
    monkeypatch.setenv("CODEX_ACCOUNT_SWITCH_ON_LIMIT", "0")
    assert cas.spare_accounts() == []


def test_spare_accounts_empty_when_only_the_current_one_is_saved(home, monkeypatch):
    monkeypatch.delenv("CODEX_ACCOUNT_SWITCH_ON_LIMIT", raising=False)
    _seed(home, {"a": 90}, active="a")
    assert cas.spare_accounts() == []


# ── 设备码登录 ──────────────────────────────────────────────


def _fake_codex(tmp_path, blob: dict) -> str:
    """假 codex：打印 device-auth 那套输出，等触发文件出现后把 auth.json 写进 CODEX_HOME。"""
    blob_file = tmp_path / "newblob.json"
    blob_file.write_text(json.dumps(blob))
    script = tmp_path / "fake-codex"
    script.write_text(
        textwrap.dedent(f"""\
        #!/bin/sh
        [ "$1 $2" = "login --device-auth" ] || exit 9
        printf 'Follow these steps\\n1. Open this link\\n   \\033[94mhttps://auth.openai.com/codex/device\\033[0m\\n'
        printf '2. Enter this one-time code \\033[90m(expires in 15 minutes)\\033[0m\\n   \\033[94mABCD-EFGH1\\033[0m\\n'
        while [ ! -f "{tmp_path}/go" ]; do sleep 0.05; done
        cp "{blob_file}" "$CODEX_HOME/auth.json"
        exit 0
        """)
    )
    os.chmod(script, 0o755)
    return str(script)


def _wait(pred, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_device_login_saves_new_snapshot_without_touching_auth(home, tmp_path, monkeypatch):
    write_auth(home, make_blob("alice@example.com", "acc-a"))
    assert cas.save_current_account("alice")[0]
    before = (home / "auth.json").read_bytes()
    monkeypatch.setattr(
        cas, "_codex_bin", lambda: _fake_codex(tmp_path, make_blob("dave@example.com", "acc-d", plan="plus"))
    )
    done = []

    ok, info = cas.start_device_login("", "ou_u", done.append)
    assert ok, info
    assert info["url"] == "https://auth.openai.com/codex/device" and info["code"] == "ABCD-EFGH1"
    login_home = os.path.join(cas._login_root(), info["id"])
    assert os.path.isdir(login_home) and _mode(login_home) == 0o700
    # 再发一次 add：复用同一组码，不重复起进程
    ok2, info2 = cas.start_device_login("", "ou_u")
    assert ok2 and info2["id"] == info["id"] and info2.get("reused")

    (tmp_path / "go").write_text("1")
    assert _wait(lambda: done), "登录完成后要回调 on_done"
    assert done[0]["state"] == "saved" and done[0]["saved_name"] == "dave"
    assert "SECRET" not in json.dumps(done[0])
    snap = json.loads((home / "accounts" / "dave.json").read_text())
    assert snap["tokens"]["account_id"] == "acc-d" and snap["_meta"]["plan"] == "plus"
    assert (home / "auth.json").read_bytes() == before, "加号绝不能动当前 auth.json"
    assert not os.path.exists(login_home), "临时 CODEX_HOME 要删掉"
    assert cas.login_status(info["id"])["state"] == "saved"


def test_device_login_cancel(home, tmp_path, monkeypatch):
    monkeypatch.setattr(cas, "_codex_bin", lambda: _fake_codex(tmp_path, make_blob("e@x.com", "acc-e")))
    ok, info = cas.start_device_login("", "ou_u")
    assert ok
    assert cas.cancel_login(info["id"])[0]
    assert _wait(lambda: not os.path.exists(os.path.join(cas._login_root(), info["id"])))
    assert cas.list_account_files() == []


# ── Lark 命令 ───────────────────────────────────────────────


class _Store:
    default_model = "gpt-5.5"

    async def get_current(self, *_a):
        return SimpleNamespace(runner="codex")

    async def get_current_raw(self, *_a):
        return {"runner": "codex", "session_id": None}


def _bot(admins=("ou_admin",)):
    return SimpleNamespace(
        profile=SimpleNamespace(name="larkgpt", runner="codex", admin_open_ids=set(admins)),
        feishu=mock.AsyncMock(),
        store=_Store(),
    )


@pytest.fixture()
def no_acl_reload(monkeypatch):
    import user_acl

    monkeypatch.setattr(user_acl, "refresh", lambda _p: None)


@pytest.mark.asyncio
async def test_switch_mutations_are_admin_only(home, monkeypatch, no_acl_reload):
    monkeypatch.setattr(codex_accounts, "switch_codex_account", lambda _n: pytest.fail("非管理员不能切"))
    monkeypatch.setattr(codex_accounts, "_save_codex_account", lambda _a: pytest.fail("非管理员不能存"))
    bot = _bot()
    for args in ("bob", "save x", "add", "remove bob"):
        reply = await commands.handle_command("switch", args, "ou_random", "oc_chat", bot.store, bot=bot)
        assert reply == codex_accounts.CODEX_ADMIN_ONLY, args
    # 看（无参选择卡 / list）不用管理员
    reply = await commands.handle_command("switch", "", "ou_random", "oc_chat", bot.store, bot=bot)
    assert "切换 codex" in reply["text"]


@pytest.mark.asyncio
async def test_switch_routes_for_admin(home, monkeypatch, no_acl_reload):
    write_auth(home, make_blob("alice@example.com", "acc-a"))
    cas.save_current_account("alice")
    write_auth(home, make_blob("bob@example.com", "acc-b"))
    cas.save_current_account("bob")
    bot = _bot()
    reply = await commands.handle_command("switch", "alice", "ou_admin", "oc_chat", bot.store, bot=bot)
    assert reply.startswith("✅ codex 账号已切换") and "共用" in reply
    assert read_auth(home)["tokens"]["account_id"] == "acc-a"

    picker = await commands.handle_command("switch", "", "ou_admin", "oc_chat", bot.store, bot=bot)
    cmds = [b["value"]["cmd"] for b in picker["buttons"]]
    assert cmds == ["/switch alice", "/switch bob", "/switch add"]
    assert picker["buttons"][0]["text"].startswith("● ")


@pytest.mark.asyncio
async def test_accounts_routes_to_codex(home, monkeypatch):
    monkeypatch.setattr(claude_accounts, "get_accounts", lambda: pytest.fail("codex runner 不该查 Claude 账户"))
    write_auth(home, make_blob("alice@example.com", "acc-a"))
    cas.save_current_account("alice")
    reply = await commands.handle_command("accounts", "", "ou", "oc_chat", _Store())
    assert "codex（ChatGPT）账号" in reply["text"] and "共用" in reply["text"]
    assert reply["buttons"][-1]["value"]["cmd"] == "/switch add"


@pytest.mark.asyncio
async def test_usage_card_has_codex_switch_buttons(home, monkeypatch):
    for n in ("alice", "bob"):
        write_auth(home, make_blob(f"{n}@example.com", f"acc-{n}"))
        cas.save_current_account(n)
    monkeypatch.setattr(codex_quota, "get_codex_rate_limits", dict)
    monkeypatch.setattr(context_usage, "format_context_line", lambda *a, **k: "上下文：1k")
    reply = await commands.handle_command("usage", "", "ou", "oc_chat", _Store())
    actions = [(b["value"]["action"], b["value"].get("name") or b["value"].get("cmd")) for b in reply["buttons"]]
    assert actions == [
        ("switch_usage", "alice"),
        ("switch_usage", "bob"),
        ("run_cmd", "/accounts"),
        ("run_cmd", "/usage"),
    ]
    assert "bob@example.com" not in reply["text"] and "`bob`" in reply["text"]


@pytest.mark.asyncio
async def test_switch_usage_button_under_codex_runner(home, monkeypatch, no_acl_reload):

    monkeypatch.setattr(claude_accounts, "switch_claude_account", lambda _n: pytest.fail("codex 不该动 Claude"))
    monkeypatch.setattr(claude_usage, "get_usage", lambda *_a, **_k: pytest.fail("codex 不该渲染 Claude /usage"))
    switched = []
    monkeypatch.setattr(
        codex_accounts, "switch_codex_account", lambda n: switched.append(n) or f"✅ codex 账号已切换：{n}"
    )

    async def fake_usage(*_a, **_k):
        return {"text": "📊 **Codex 用量**", "buttons": []}

    monkeypatch.setattr(commands, "handle_command", fake_usage)
    monkeypatch.setattr(command_cards, "command_card_layout", lambda *a, **k: {})
    bot = _bot()
    await card_actions.handle_switch_usage(bot, "ou_admin", "oc_chat", "bob", "om_card")
    assert switched == ["bob"]
    await card_actions.handle_switch_usage(bot, "ou_random", "oc_chat", "alice", "om_card")
    assert switched == ["bob"], "非管理员点 /usage 底部按钮也不能切"


@pytest.mark.asyncio
async def test_add_command_returns_link_card(home, tmp_path, monkeypatch, no_acl_reload):
    monkeypatch.setattr(cas, "_codex_bin", lambda: _fake_codex(tmp_path, make_blob("f@x.com", "acc-f")))
    bot = _bot()
    card = await commands.handle_command("switch", "add", "ou_admin", "oc_chat", bot.store, bot=bot)
    assert "https://auth.openai.com/codex/device" in card["text"] and "ABCD-EFGH1" in card["text"]
    lid = card["buttons"][0]["value"]["cmd"].split()[-1]
    waiting = await commands.handle_command("switch", f"login-check {lid}", "ou_admin", "oc_chat", bot.store, bot=bot)
    assert "还没检测到" in waiting["text"]
    (tmp_path / "go").write_text("1")
    assert _wait(lambda: cas.login_status(lid)["state"] == "saved")
    await asyncio.sleep(0.05)  # 让 on_done 投递的私聊协程跑一下
    done = await commands.handle_command("switch", f"login-check {lid}", "ou_admin", "oc_chat", bot.store, bot=bot)
    assert "已保存 `f`" in done["text"] and "SECRET" not in json.dumps(done, ensure_ascii=False)
    dm_texts = [c.args[1] for c in bot.feishu.send_text_to_user.await_args_list]
    assert dm_texts and "已保存" in dm_texts[0]


# ── 额度重置通报：换号不算重置 ───────────────────────────────


def test_quota_watcher_rebaselines_on_account_switch(home, monkeypatch):
    import codex_quota_watcher as cqw

    holder = {"state": {}}
    monkeypatch.setattr(cqw, "_load_state", lambda: dict(holder["state"]))
    monkeypatch.setattr(cqw, "_save_state", lambda s: holder.__setitem__("state", s))
    sent = []
    snap = lambda used: {"primary": {"usedPercent": used, "windowDurationMins": 10080, "resetsAt": 1797895454}}
    write_auth(home, make_blob("alice@example.com", "acc-a"))
    cqw._process_snapshot(snap(100), sent.append)
    write_auth(home, make_blob("bob@example.com", "acc-b"))
    cqw._process_snapshot(snap(5), sent.append)
    assert sent == [], "换了个额度低的号不是「额度重置」"
    # 同一个号真回落才通报
    cqw._process_snapshot(snap(90), sent.append)
    cqw._process_snapshot(snap(3), sent.append)
    assert len(sent) == 1 and "已重置" in sent[0]


@pytest.mark.asyncio
async def test_agent_runner_tags_codex_errors_with_run_account(home, monkeypatch):
    import agent_runner

    write_auth(home, make_blob("alice@example.com", "acc-a"))
    cas.save_current_account("alice")

    async def boom(**_k):
        # 跑的过程中别的任务把号切走了：异常上挂的仍应是开跑时那个号
        write_auth(home, make_blob("bob@example.com", "acc-b"))
        raise RuntimeError("You've hit your usage limit.")

    monkeypatch.setattr(agent_runner, "run_codex", boom)
    monkeypatch.setattr(agent_runner, "_with_claude_context", lambda *a, **k: "")
    profile = SimpleNamespace(
        name="larkgpt",
        runner="codex",
        codex_bin=None,
        codex_sandbox_mode=None,
        codex_approval_policy=None,
        codex_dangerous_bypass=0,
        codex_idle_timeout_sec=600,
    )
    with pytest.raises(RuntimeError) as ei:
        await agent_runner.run_agent(profile=profile, runner="codex", message="hi")
    assert ei.value.cc_account == "alice"
