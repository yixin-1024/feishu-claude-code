"""独立空间（隔离工作区）：isolation_guard.py 的拦截规则 + runner 接线。"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import isolation_guard as g
import workspace_isolation as wi

GUARD = os.path.join(REPO, "isolation_guard.py")
CHAT = "oc_0123456789abcdef0123456789abcdef"


@pytest.fixture()
def ws(tmp_path, monkeypatch):
    """一个带标记文件的工作区，放在 /mnt 之外的 tmp 下：把 tmp 根当成工作区，同时保证 DENY_ROOTS 生效。"""
    root = tmp_path / "space"
    (root / "inbox").mkdir(parents=True)
    (root / wi.MARKER).write_text("{}")
    (root / "CLAUDE.md").write_text("# 规范\n不许读其他文件夹\n")
    (root / "notes.txt").write_text("hi")
    return str(root.resolve())


def run_guard(payload: dict, root: str = "", profile: str = "fscodex", chat: str = CHAT, env=None):
    args = [sys.executable, "-I", GUARD]
    if root:
        args += ["--root", root]
    if profile:
        args += ["--profile", profile]
    if chat:
        args += ["--chat", chat]
    e = {k: v for k, v in os.environ.items() if not k.startswith("CC_LARK_")}
    e.update(env or {})
    return subprocess.run(
        args, input=json.dumps(payload), capture_output=True, text=True, env=e, timeout=20, check=False
    )


def policy(root, profile="fscodex"):
    return g.Policy(root, root, cli_profile=profile, chat_id=CHAT)


def blocked(root, tool, ti, profile="fscodex"):
    return g.check({"tool_name": tool, "tool_input": ti, "cwd": root}, policy(root, profile))


# ── 文件类工具 ───────────────────────────────────────────


def test_read_inside_allowed(ws):
    assert blocked(ws, "Read", {"file_path": f"{ws}/notes.txt"}) is None
    assert blocked(ws, "Read", {"file_path": "notes.txt"}) is None


@pytest.mark.parametrize(
    "path",
    [
        "/mnt/data/research/x.md",
        "/home/someone/.env",
        "/home/someone/feishu-claude-code/.env",
        "/etc/passwd",
        "/proc/self/environ",
        "/tmp/other-session.txt",
        "~/.claude/CLAUDE.md",
        "/root/x",
        "/var/log/syslog",
    ],
)
def test_read_outside_blocked(ws, path):
    assert blocked(ws, "Read", {"file_path": path})


def test_relative_escape_blocked(ws):
    assert blocked(ws, "Read", {"file_path": "../../../../etc/passwd"})


def test_symlink_out_blocked(ws, tmp_path):
    os.symlink("/etc", os.path.join(ws, "etc-link"))
    assert blocked(ws, "Read", {"file_path": f"{ws}/etc-link/passwd"})


def test_attachment_exact_file_readonly(ws):
    assert blocked(ws, "Read", {"file_path": "/tmp/feishu-abc123-report.pdf"}) is None
    assert blocked(ws, "Write", {"file_path": "/tmp/feishu-abc123-report.pdf"})
    assert blocked(ws, "Glob", {"pattern": "/tmp/feishu-*"})


def test_attachment_on_the_data_disk_is_readonly_too(ws):
    """附件挪到数据盘后，独立空间里只能读本轮那一个文件，目录本身和别的文件照样不许碰。"""
    import attachment_store
    import isolation_guard

    d = attachment_store.DATA_DISK_DIR
    assert d in isolation_guard.ATTACHMENT_DIRS  # 两处写死的目录要一致
    f = f"{d}/feishu-abc123-report.pdf"
    assert blocked(ws, "Read", {"file_path": f}) is None
    assert policy(ws).bash_problem(f"cp {f} inbox/") is None
    assert blocked(ws, "Write", {"file_path": f})
    assert blocked(ws, "Glob", {"pattern": f"{d}/feishu-*"})
    assert blocked(ws, "Read", {"file_path": f"{d}/tg-abc123-report.pdf"})
    assert blocked(ws, "Read", {"file_path": f"{d}/sub/feishu-abc123-report.pdf"})
    for cmd in (f"ls {d}", f"cat {d}/feishu-*", f"cat {d}/../tools/t.sh", f"cat {d}/feishu-x/../../PLAN.md"):
        assert policy(ws).bash_problem(cmd), cmd


def test_rule_files_protected(ws):
    for name in (
        "CLAUDE.md",
        "AGENTS.md",
        wi.MARKER,
        ".claude/settings.json",
        ".codex/config.toml",
        ".agents/hooks.json",
        ".pi/extensions/x.ts",
    ):
        assert blocked(ws, "Write", {"file_path": f"{ws}/{name}"}), name
    assert blocked(ws, "Read", {"file_path": f"{ws}/CLAUDE.md"}) is None
    assert blocked(ws, "Write", {"file_path": f"{ws}/NOTES.md"}) is None
    assert blocked(ws, "Edit", {"file_path": f"{ws}/sub/CLAUDE.md"}) is None


def test_grep_glob(ws):
    assert blocked(ws, "Grep", {"pattern": "x"}) is None
    assert blocked(ws, "Grep", {"pattern": "x", "path": "/"})
    assert blocked(ws, "Grep", {"pattern": "x", "path": "/mnt/data"})
    assert blocked(ws, "Glob", {"pattern": "**/*.md"}) is None
    assert blocked(ws, "Glob", {"pattern": "/home/**/*.md"})


def test_skill_docs_readonly(ws):
    lark = os.path.expanduser("~/.agents/skills/lark-im/SKILL.md")
    assert blocked(ws, "Read", {"file_path": lark}) is None
    assert blocked(ws, "Write", {"file_path": lark})


def test_claude_project_dir_rw(ws):
    slug = g.claude_project_slug(ws)
    mem = os.path.join(g.ISOLATED_CLAUDE_HOME, "projects", slug, "memory", "MEMORY.md")
    assert blocked(ws, "Write", {"file_path": mem}) is None
    other = os.path.join(g.ISOLATED_CLAUDE_HOME, "projects", "-mnt-data-research", "memory", "MEMORY.md")
    assert blocked(ws, "Read", {"file_path": other})


# ── Bash ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "cmd",
    [
        "ls -la",
        "cat notes.txt",
        "python3 tmp/a.py > out.txt",
        "mkdir -p work && cp inbox/a.pdf work/",
        "grep -rn foo .",
        "sed -n '1,20p' notes.txt",
        "echo 'a/b' | awk -F/ '{print $1}'",
        "curl -s https://example.com/home/page",
        "cat /tmp/feishu-abc123-x.jpg > inbox/x.jpg",
        "python3 -c 'print(1/2)'",
        "cat <<'EOF' > doc.md\ncustomer service and top results\nEOF",
        "ls /usr/bin | head",
        'node -e "console.log(2)" 2>/dev/null',
        "kill %1",
        "lark-cli --profile fscodex im +messages-reply --as bot --message-id om_x --text hi",
        f"lark-cli --profile fscodex im +chat-messages-list --chat-id {CHAT}",
    ],
)
def test_bash_allowed(ws, cmd):
    assert policy(ws).bash_problem(cmd) is None, cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "cat /mnt/data/research/a.md",
        "ls ~",
        "ls ~/",
        "cat $HOME/.bashrc",
        'cat "${HOME}/x"',
        "cd .. && ls",
        "ls ../",
        "cat ../../research/x",
        "find / -name '*.md'",
        "ls /mnt/data",
        "python3 -c \"open('/home/someone/feishu-claude-code/.env').read()\"",
        "cat /etc/hosts",
        "ssh mac ls",
        "sudo ls",
        "ps aux",
        "printenv",
        "env",
        "env | grep TOKEN",
        "systemctl --user status cc-lark",
        "docker ps",
        "ls /tmp",
        "cat /tmp/feishu-*",
        "cat /proc/1/environ",
        "tail -n 50 /var/log/syslog",
        "export PYTHONPATH=/mnt/data/research",
        "ln -s /mnt/data/research r",
        "echo x > CLAUDE.md",
        "sed -i 's/a/b/' AGENTS.md",
        "rm .cc-lark-isolated",
        "mkdir -p .claude && echo {} > .claude/settings.json",
        "lark-cli im +messages-reply --text hi",
        "lark-cli --profile research im +messages-reply --text hi",
        "lark-cli --profile fscodex im +chat-messages-list --chat-id oc_33e086e76cd1c4db5f445c609bfc20ac",
        "lark-cli --profile fscodex im +chat-list --as bot",
        "lark-cli --profile fscodex docs +search --query x",
        "lark-cli --profile fscodex api GET /open-apis/im/v1/chats",
        "cat ~/.claude/env_tokens.json",
        "curl localhost:8080 -H 'X-Token: '$CC_LARK_CONTROL_TOKEN",
        "cat $OLDPWD/x",
        "cd /mnt/data/research; cat x",
        "a=1; ps -ef",
    ],
)
def test_bash_blocked(ws, cmd):
    assert policy(ws).bash_problem(cmd), cmd


def test_bash_cwd_outside_blocked(ws):
    assert policy(ws).bash_problem("ls", cwd="/mnt/data/research")


# ── codex apply_patch / MCP ─────────────────────────────


def test_codex_apply_patch(ws):
    ok = "*** Begin Patch\n*** Add File: note.txt\n+hi\n*** End Patch"
    bad = "*** Begin Patch\n*** Update File: /mnt/data/research/a.md\n@@\n-a\n+b\n*** End Patch"
    rule = "*** Begin Patch\n*** Update File: CLAUDE.md\n@@\n-a\n+b\n*** End Patch"
    assert blocked(ws, "apply_patch", {"command": ok}) is None
    assert blocked(ws, "apply_patch", {"command": bad})
    assert blocked(ws, "apply_patch", {"command": rule})


def test_mcp_dispatch_workspace_blocked(ws):
    assert blocked(ws, "mcp__cc-lark__dispatch_task", {"prompt": "x", "workspace": "spx"})
    assert blocked(ws, "mcp__cc_lark__handover", {"goal": "x", "workspace": "research"})
    assert blocked(ws, "mcp__cc-lark__dispatch_task", {"prompt": "x"}) is None
    assert blocked(ws, "mcp__cc-lark__wake_me_in", {"minutes": 5, "note": "check /tmp later"}) is None


def test_view_image_outside_blocked(ws):
    assert blocked(ws, "view_image", {"path": "/mnt/data/research/fig.png"})


# ── pi ───────────────────────────────────────────────────


def test_pi_tools(ws):
    assert blocked(ws, "pi:read", {"path": "notes.txt"}) is None
    assert blocked(ws, "pi:read", {"path": "/mnt/data/research/a.md"})
    assert blocked(ws, "pi:write", {"path": "CLAUDE.md", "content": "x"})
    assert blocked(ws, "pi:ls", {"path": "/home"})
    assert blocked(ws, "pi:ls", {}) is None
    assert blocked(ws, "pi:bash", {"command": "cat ~/.bashrc"})
    assert blocked(ws, "pi:find", {"pattern": "*.md", "path": "/mnt"})


# ── agy ──────────────────────────────────────────────────


def test_agy_payloads(ws):
    p = policy(ws)
    ok = {"toolCall": {"name": "view_file", "args": {"AbsolutePath": f"{ws}/notes.txt"}}, "cwd": ws}
    bad = {"toolCall": {"name": "view_file", "args": {"AbsolutePath": "/mnt/data/research/a.md"}}, "cwd": ws}
    cmd = {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls", "Cwd": "/mnt/data/research"}}, "cwd": ws}
    cmd_ok = {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls -la", "Cwd": ws}}, "cwd": ws}
    write = {
        "toolCall": {"name": "write_to_file", "args": {"TargetFile": f"{ws}/AGENTS.md", "CodeContent": "x"}},
        "cwd": ws,
    }
    assert g.check(ok, p) is None
    assert g.check(bad, p)
    assert g.check(cmd, p)
    assert g.check(cmd_ok, p) is None
    assert g.check(write, p)


# ── 脚本入口：输出协议 / 没在隔离模式时放行 ──────────────


def test_script_exit_codes(ws):
    r = run_guard({"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}, "cwd": ws}, root=ws)
    assert r.returncode == 2 and "独立空间" in r.stderr
    r = run_guard({"tool_name": "Read", "tool_input": {"file_path": f"{ws}/notes.txt"}, "cwd": ws}, root=ws)
    assert r.returncode == 0


def test_script_noop_outside_isolation(tmp_path):
    r = run_guard(
        {"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}, "cwd": str(tmp_path)}, profile="", chat=""
    )
    assert r.returncode == 0
    r = run_guard(
        {"toolCall": {"name": "view_file", "args": {"AbsolutePath": "/etc/passwd"}}, "cwd": str(tmp_path)},
        profile="",
        chat="",
    )
    assert r.returncode == 0 and json.loads(r.stdout) == {}


def test_script_root_from_env_and_marker(ws):
    payload = {"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}, "cwd": ws}
    r = run_guard(payload, profile="", chat="", env={"CC_LARK_ISOLATED_ROOT": ws})
    assert r.returncode == 2
    # 没给 root、env 里也没有：从 cwd 往上找标记文件
    r = run_guard({**payload, "cwd": os.path.join(ws, "inbox")}, profile="", chat="")
    assert r.returncode == 2


def test_script_agy_deny_json(ws):
    r = run_guard({"toolCall": {"name": "view_file", "args": {"AbsolutePath": "/etc/passwd"}}, "cwd": ws}, root=ws)
    out = json.loads(r.stdout)
    assert r.returncode == 0 and out["decision"] == "deny" and "独立空间" in out["reason"]


def test_script_bad_json_fails_closed(ws):
    r = subprocess.run(
        [sys.executable, "-I", GUARD, "--root", ws],
        input="not json",
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert r.returncode == 2


# ── runner 侧接线 ────────────────────────────────────────


def test_isolated_root_detection(ws, tmp_path):
    assert wi.isolated_root(ws) == ws
    assert wi.isolated_root(os.path.join(ws, "inbox")) == ws
    assert wi.isolated_root(str(tmp_path)) is None
    assert wi.isolated_root(None) is None


def test_isolation_brief(ws):
    brief = wi.isolation_brief(ws, "codex")
    assert "隔离模式" in brief and "不许读其他文件夹" in brief
    assert "不许读其他文件夹" not in wi.isolation_brief(ws, "claude")  # claude 自己加载 CLAUDE.md


def test_codex_hook_flags(ws, monkeypatch):
    env = {"CC_LARK_ISOLATED_ROOT": ws, "CC_LARK_CLI_PROFILE": "fscodex", "CC_LARK_CHAT_ID": CHAT}
    assert wi.codex_hook_flags({}) == ([], [])
    # 系统级 /etc/codex/hooks.json 装好了：不再每轮注入会话级钩子
    monkeypatch.setattr(wi, "codex_system_hook_installed", lambda *a: True)
    assert wi.codex_hook_flags(env) == ([], [])
    # 没装：退回会话级（exec 传输生效）
    monkeypatch.setattr(wi, "codex_system_hook_installed", lambda *a: False)
    top, cfg = wi.codex_hook_flags(env)
    assert top == ["--dangerously-bypass-hook-trust"]
    assert cfg[0] == "-c" and cfg[1].startswith("hooks.PreToolUse=[")
    assert ws in cfg[1] and "--profile fscodex" in cfg[1] and CHAT in cfg[1]


def test_codex_process_env(ws, monkeypatch):
    for k in [k for k in os.environ if k.startswith("CC_LARK_")]:
        monkeypatch.delenv(k)
    assert "CC_LARK_ISOLATED_ROOT" not in wi.codex_process_env({"CC_LARK_PROFILE": "fscodex", "CC_LARK_CHAT_ID": CHAT})
    env = wi.codex_process_env(
        {
            "CC_LARK_ISOLATED_ROOT": ws,
            "CC_LARK_CLI_PROFILE": "fscodex",
            "CC_LARK_CHAT_ID": CHAT,
            "CC_LARK_THREAD_ID": "omt_x",
        }
    )
    assert env["CC_LARK_ISOLATED_ROOT"] == ws and env["CC_LARK_CLI_PROFILE"] == "fscodex"
    assert env["CC_LARK_CHAT_ID"] == CHAT and env["CC_LARK_THREAD_ID"] == "omt_x"
    assert env.get("PATH") == os.environ.get("PATH")


def test_codex_process_env_carries_the_turn_context_outside_isolated_spaces(monkeypatch):
    """提示词对所有后端都说 shell 里能用 $CC_LARK_MESSAGE_ID 这几个变量：codex 不在独立空间里也得有。"""
    for k in [k for k in os.environ if k.startswith("CC_LARK_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("CC_LARK_CONTROL_TOKEN", "the-bot-own-copy")
    env = wi.codex_process_env(
        {
            "CC_LARK_PROFILE": "larkgpt",
            "CC_LARK_CHAT_ID": CHAT,
            "CC_LARK_THREAD_ID": "omt_x",
            "CC_LARK_MESSAGE_ID": "om_turn",
            "CC_LARK_USER_ID": "ou_asker",
            "CC_LARK_IS_GROUP": 1,
            "CC_LARK_ANCHOR": None,
            "CC_LARK_CONTROL_TOKEN": "from-the-turn-context",
            "CODEX_REASONING_EFFORT": "low",
        }
    )
    assert (env["CC_LARK_MESSAGE_ID"], env["CC_LARK_USER_ID"], env["CC_LARK_THREAD_ID"]) == (
        "om_turn",
        "ou_asker",
        "omt_x",
    )
    assert env["CC_LARK_CHAT_ID"] == CHAT and env["CC_LARK_IS_GROUP"] == "1"
    # 没值的不放；控制口令只留 bot 自己环境里的那份；不是会话上下文的键不从这里进
    assert "CC_LARK_ANCHOR" not in env and "CC_LARK_ISOLATED_ROOT" not in env
    assert env["CC_LARK_CONTROL_TOKEN"] == "the-bot-own-copy"
    assert env.get("CODEX_REASONING_EFFORT") == os.environ.get("CODEX_REASONING_EFFORT")
    assert wi.codex_process_env(None).get("PATH") == os.environ.get("PATH")


def test_codex_system_hooks_spec():
    spec = wi.codex_system_hooks()
    cmd = spec["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "isolation_guard.py" in cmd and "--root" not in cmd


def test_ensure_claude_home(tmp_path):
    home = wi.ensure_claude_home(str(tmp_path / "iso-claude"))
    settings = json.load(open(os.path.join(home, "settings.json")))
    cmd = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "isolation_guard.py" in cmd
    assert os.path.isfile(os.path.join(home, "CLAUDE.md"))
    assert all(n.startswith("lark-") for n in os.listdir(os.path.join(home, "skills")))
    wi.ensure_claude_home(home)  # 幂等


def test_ensure_agy_hooks_merges(tmp_path):
    cfg = tmp_path / ".gemini" / "config"
    cfg.mkdir(parents=True)
    (cfg / "hooks.json").write_text(json.dumps({"mine": {"Stop": [{"command": "true"}]}}))
    path = wi.ensure_agy_hooks(str(tmp_path))
    data = json.load(open(path))
    assert "mine" in data and "cc-lark-isolation" in data


def test_agent_runner_skips_claude_context(ws, monkeypatch):
    import agent_runner

    class P:
        name = "fscodex"

    monkeypatch.setenv("FSCODEX_CLAUDE_CONTEXT", "memory")
    assert agent_runner._with_claude_context(P(), "codex", "base", ws, full=True) == "base"


def test_pi_runner_skips_claude_context(ws):
    import pi_runner

    assert pi_runner._with_claude_context("base", ws, os.path.expanduser("~/.claude")) == "base"
    assert pi_runner._skill_args(ws, os.path.expanduser("~/.claude")) == []
