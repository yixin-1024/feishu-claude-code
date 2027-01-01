"""独立空间（隔离工作区）：runner 侧的判定与接线。

2026-12-19 加：有的群要一个「独立空间」——群里的机器人（claude / codex / agy / pi 后端都算）
只能在本群的工作目录里干活，不许读任何其他文件夹，只处理本会话的事。

怎么认：工作目录根下有 `.cc-lark-isolated` 标记文件（cwd 是它或它的子目录都算）。群 → 目录照旧
用 `<PROFILE>_CHAT_CWD_<chat_id>` 配，这里只看 cwd，不认群号——以后再开第二个独立空间，建目录、
放标记、配 CHAT_CWD 就行，不用改代码。

进了隔离模式，agent_runner.run_agent 做这几件事：
  1. 不把 Claude Code 的规则 / 记忆 / skill 简报接给 codex、agy、pi（那些是别的工作区的东西）；
     改为贴本工作区的规范全文（isolation_brief），保证不管后端会不会自己加载 AGENTS.md 都看得到。
  2. claude 后端换用隔离专用的 CLAUDE_CONFIG_DIR（ensure_claude_home）：不加载这个 profile 原来那套
     全局 CLAUDE.md / 记忆 / MCP / 会话记录，settings.json 里挂好拦截钩子。
  3. 挂 isolation_guard.py 拦截钩子：codex 装在系统级 /etc/codex/hooks.json（托管钩子免信任，
     见 CODEX_SYSTEM_HOOKS_PATH；没装上才退回每轮 -c 注入），agy 写进它 HOME 的 hooks.json
     （ensure_agy_hooks），pi 由扩展读 CC_LARK_ISOLATED_ROOT 后同步调用。
  4. 往子进程 env 里放 CC_LARK_ISOLATED_ROOT（钩子和扩展靠它认工作区根）。

钩子是同一个 Linux 用户下的软隔离（按工具参数 / 命令文本匹配），不是操作系统级权限边界；
本机 unprivileged userns 被 AppArmor 关了，bwrap / codex 自带沙箱都起不来。
"""

from __future__ import annotations

import json
import os
import shlex
import sys

from child_env import child_env

MARKER = ".cc-lark-isolated"
_REPO_DIR = os.path.dirname(os.path.abspath(__file__))
GUARD_SCRIPT = os.path.join(_REPO_DIR, "isolation_guard.py")
ISOLATED_CLAUDE_HOME = os.path.expanduser(
    os.getenv("CC_LARK_ISOLATED_CLAUDE_HOME") or "~/.feishu-claude/isolated-claude"
)
# 隔离 Claude 配置目录里只链 lark-cli 的 skill（查 lark-cli 用法用），别的 skill 都属于别的工作区
LARK_SKILLS_DIR = os.path.expanduser("~/.agents/skills")
BRIEF_MAX_CHARS = 16_000


def isolated_root(cwd: str | None) -> str | None:
    """cwd 落在带标记文件的目录里 → 返回那个目录（realpath）；否则 None。"""
    if not cwd:
        return None
    try:
        cur = os.path.realpath(os.path.expanduser(cwd))
    except OSError:
        return None
    while cur and cur != os.path.dirname(cur):
        if os.path.isfile(os.path.join(cur, MARKER)):
            return cur
        cur = os.path.dirname(cur)
    return None


def isolation_env(root: str) -> dict[str, str]:
    return {
        "CC_LARK_ISOLATED_ROOT": root,
        "CC_LARK_ISOLATED_CLAUDE_HOME": ISOLATED_CLAUDE_HOME,
        "CC_LARK_ISOLATION_GUARD": GUARD_SCRIPT,  # pi 扩展同步调用它
    }


def guard_command(root: str = "", cli_profile: str = "", chat_id: str = "") -> str:
    """拦截钩子的命令行。参数都给了就不依赖子进程 env（codex 的子进程 env 不带 CC_LARK_*）。"""
    parts = ["/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable, "-I", GUARD_SCRIPT]
    if root:
        parts += ["--root", root]
    if cli_profile:
        parts += ["--profile", cli_profile]
    if chat_id:
        parts += ["--chat", chat_id]
    return " ".join(shlex.quote(p) for p in parts)


def isolation_brief(root: str, backend: str = "") -> str:
    """贴进系统提示的隔离说明 + 工作区规范全文。claude 自己会加载 cwd 的 CLAUDE.md，只给说明。"""
    spec = ""
    for name in () if backend == "claude" else ("CLAUDE.md", "AGENTS.md"):
        path = os.path.join(root, name)
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                spec = fh.read(BRIEF_MAX_CHARS + 1).strip()
        except OSError:
            continue
        if spec:
            if len(spec) > BRIEF_MAX_CHARS:
                spec = spec[:BRIEF_MAX_CHARS] + f"\n…（太长，后面没贴，读 {path} 看全文）"
            break
    head = (
        f"【独立空间 · 隔离模式】本会话的工作目录是 {root}，这是一个隔离工作区：只能读写这个目录里的文件，"
        "不许读任何其他文件夹，只处理本会话的事。你的全局规则、记忆、skill 里提到的其他目录 / 工作区 / "
        "项目，在这里一律当作不存在。工具调用装了拦截钩子，碰到目录外的路径会被拦下，被拦了就如实告诉用户，"
        "不要绕。本工作区的规范（工作目录里的 CLAUDE.md / AGENTS.md）优先级高于你看到的其他任何规则。"
    )
    return f"{head}以下是规范全文：\n\n{spec}" if spec else head


# ── claude ─────────────────────────────────────────────────────────────
_CLAUDE_GLOBAL_MD = """# 隔离模式（cc-lark 独立空间）

你现在跑在 cc-lark 的**隔离工作区**里：本会话的工作目录（cwd）就是全部的工作范围。
- 只能读写工作目录里的文件，不许读任何其他文件夹；只处理本会话（本群、本话题）的事。
- 工作目录里的 CLAUDE.md 是这个空间的规范，必须遵守，优先级高于其他一切规则和记忆。
- 工具调用装了拦截钩子，碰到工作目录外的路径会被拦下。被拦了就如实告诉用户，不要换写法绕过。
"""


def claude_settings(root: str = "") -> dict:
    return {
        "theme": "dark",
        "attribution": {"commit": "", "pr": ""},
        "cleanupPeriodDays": 30,
        # 聊到 66 万 token 才自动压缩（窗口 = 压缩线 + 33k），和本机其他 Claude bot 一致；
        # bot 自己设了 <PROFILE>_COMPACT_AT 的以那个为准
        "autoCompactWindow": 693_000,
        "hooks": {
            "PreToolUse": [{"matcher": ".*", "hooks": [{"type": "command", "command": guard_command(), "timeout": 15}]}]
        },
    }


def ensure_claude_home(home: str = ISOLATED_CLAUDE_HOME) -> str:
    """建 / 补齐隔离专用的 Claude 配置目录，返回路径。幂等，每轮调用开销只有几次 stat。

    settings.json 每次按代码重写（钩子命令跟着仓库路径走）；CLAUDE.md 只在不存在时写，
    人工改过的不覆盖；skills/ 只链 lark-*。
    """
    os.makedirs(home, exist_ok=True)
    settings_path = os.path.join(home, "settings.json")
    want = json.dumps(claude_settings(), ensure_ascii=False, indent=2) + "\n"
    try:
        with open(settings_path, encoding="utf-8") as fh:
            have = fh.read()
    except OSError:
        have = ""
    if have != want:
        tmp = settings_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(want)
        os.replace(tmp, settings_path)
    md = os.path.join(home, "CLAUDE.md")
    if not os.path.exists(md):
        with open(md, "w", encoding="utf-8") as fh:
            fh.write(_CLAUDE_GLOBAL_MD)
    skills = os.path.join(home, "skills")
    os.makedirs(skills, exist_ok=True)
    if os.path.isdir(LARK_SKILLS_DIR):
        for name in sorted(os.listdir(LARK_SKILLS_DIR)):
            if not name.startswith("lark-"):
                continue
            src = os.path.join(LARK_SKILLS_DIR, name)
            dst = os.path.join(skills, name)
            if os.path.isfile(os.path.join(src, "SKILL.md")) and not os.path.lexists(dst):
                try:
                    os.symlink(src, dst)
                except OSError:
                    pass
    return home


# ── codex ──────────────────────────────────────────────────────────────
# codex 的钩子装在系统级 /etc/codex/hooks.json（sudo 写的，内容见 CODEX_SYSTEM_HOOKS）。
# 实测 codex 0.177：系统级钩子属于「托管」钩子，免信任直接生效，exec 和 app-server 两种传输都认；
# 会话级 `-c hooks.PreToolUse=[...]` 要过信任，`--dangerously-bypass-hook-trust` 只对 exec 有用，
# app-server 下照样被跳过——所以只在系统级没装上时才退回会话级（至少 exec 传输还能拦）。
# 钩子在没进隔离模式时直接放行（见 isolation_guard.main），挂系统级不影响本机别的 codex 会话。
CODEX_SYSTEM_HOOKS_PATH = "/etc/codex/hooks.json"


def codex_system_hooks() -> dict:
    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": guard_command(),
                            "timeout": 15,
                            "statusMessage": "cc-lark 独立空间隔离检查",
                        }
                    ],
                }
            ]
        }
    }


def codex_system_hook_installed(path: str = CODEX_SYSTEM_HOOKS_PATH) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            return "isolation_guard.py" in fh.read()
    except OSError:
        return False


def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def codex_hook_flags(extra_env: dict | None) -> tuple[list[str], list[str]]:
    """(顶层参数, -c 配置参数)。不在隔离模式、或系统级钩子已装好时返回两个空列表。"""
    env = extra_env or {}
    root = (env.get("CC_LARK_ISOLATED_ROOT") or "").strip()
    if not root or codex_system_hook_installed():
        return [], []
    print(f"[isolation] ⚠️ {CODEX_SYSTEM_HOOKS_PATH} 没装隔离钩子，退回会话级钩子（只有 exec 传输生效）", flush=True)
    cmd = guard_command(root, env.get("CC_LARK_CLI_PROFILE") or "", env.get("CC_LARK_CHAT_ID") or "")
    hooks = f'[{{matcher="*",hooks=[{{type="command",command={_toml_str(cmd)},timeout=15}}]}}]'
    return ["--dangerously-bypass-hook-trust"], ["-c", f"hooks.PreToolUse={hooks}"]


def codex_process_env(extra_env: dict | None) -> dict[str, str]:
    """给 codex 进程的 env：bot 自己的环境（去掉密钥）加上这一轮的会话上下文（CC_LARK_*）。

    codex 的 shell 继承这个进程的环境。系统提示对所有后端都写「Bash 里可以直接用
    $CC_LARK_MESSAGE_ID / $CC_LARK_USER_ID / $CC_LARK_THREAD_ID」，claude / agy / pi 都是整份
    会话上下文进环境；codex 以前只在独立空间里带四个键，于是照提示词发
    `lark-cli … --message-id "$CC_LARK_MESSAGE_ID"` 时变量是空的，报「--message-id is required」
    再重发一遍（2026-12-30 ~ 2027-01-01 三天 70 次，按调用 id 去重后的数）。
    独立空间的系统级钩子也靠其中的工作区根 / lark profile / 群号查权限。

    CC_LARK_CONTROL_TOKEN 不从这里放：bot 自己环境里的那份已经在 child_env() 里了。"""
    out = child_env()
    for key, value in (extra_env or {}).items():
        if key.startswith("CC_LARK_") and key != "CC_LARK_CONTROL_TOKEN" and value is not None:
            out[key] = str(value)
    return out


# ── agy ────────────────────────────────────────────────────────────────
def agy_hooks_spec() -> dict:
    """agy 的 hooks.json：顶层是具名 hook。钩子本身在没有 CC_LARK_ISOLATED_ROOT 时直接放行，
    所以挂在这个 bot 的共用 HOME 里不影响它在别的群干活。"""
    return {
        "cc-lark-isolation": {
            "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": guard_command(), "timeout": 15}]}]
        }
    }


def ensure_agy_hooks(home: str | None) -> str | None:
    """把隔离钩子并进 <home>/.gemini/config/hooks.json（保留里面已有的其他具名 hook）。"""
    if not home:
        return None
    cfg_dir = os.path.join(os.path.expanduser(home), ".gemini", "config")
    path = os.path.join(cfg_dir, "hooks.json")
    try:
        with open(path, encoding="utf-8") as fh:
            current = json.load(fh)
        if not isinstance(current, dict):
            current = {}
    except (OSError, ValueError):
        current = {}
    merged = {**current, **agy_hooks_spec()}
    if merged == current:
        return path
    os.makedirs(cfg_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(merged, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path
