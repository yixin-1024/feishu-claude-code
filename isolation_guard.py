#!/usr/bin/env python3
"""独立空间（隔离工作区）的工具调用拦截钩子。claude / codex / pi / agy 四家后端共用这一份。

2026-12-19 加：有的群要一个「独立空间」——群里的机器人只能在本群的工作目录里干活，
不许读任何其他文件夹，只处理本会话的事。工作目录根下放了 `.cc-lark-isolated` 标记文件，
runner 发现 cwd 落在这种目录里就进隔离模式（见 workspace_isolation.py），并把这个脚本挂成
各后端的 PreToolUse 钩子：

  · claude：隔离专用 CLAUDE_CONFIG_DIR 的 settings.json（hooks.PreToolUse）
  · codex ：系统级 /etc/codex/hooks.json（托管钩子免信任；没装上才退回每轮 -c 注入）
  · pi    ：pi_extensions/cc_lark.ts 的 tool_call 事件里同步调用本脚本
  · agy   ：<agy HOME>/.gemini/config/hooks.json

工作区根从哪来（按顺序）：命令行 `--root` > 环境变量 CC_LARK_ISOLATED_ROOT > 从 cwd 往上找
标记文件。三样都没有 = 不在隔离模式，直接放行——所以这个钩子可以放心挂在共用的配置里。

规则（同一个 Linux 用户下按文本匹配的软隔离，不是操作系统级权限边界；规矩本身写在工作区的
CLAUDE.md / AGENTS.md）：
  · 文件类工具：只能读写工作区里的文件。工作区外落在 DENY_ROOTS（/home /mnt /tmp /etc /proc …）
    下的路径一律拦；/usr /bin 这类系统程序目录不管。只读例外：本轮附件 feishu-*（在 ATTACHMENT_DIRS 里、精确文件名，
    不带通配符）、lark skill 说明文档；读写例外：本工作区在隔离 Claude 配置目录下的会话/记忆目录、
    agy 本会话的 artifact 目录。
  · 工作区根下的规范和配置（CLAUDE.md、AGENTS.md、标记文件、.claude/ .codex/ .agents/ .pi/ .gemini/）不许改。
  · Bash：命令文本里出现工作区外的绝对路径、~ / $HOME、跳出工作区的 ..，或 ssh / sudo / systemctl /
    docker / ps / printenv 这类命令一律拦；lark-cli 必须带本 bot 自己的 --profile，不许出现别的群的
    chat_id，不许列群、搜消息、搜文档。
  · cc-lark 运行时 MCP：dispatch_task / handover 不许带 workspace 参数（不许往别的群派活）。

输出：agy（stdin 里有 toolCall）回 JSON {"decision": "deny", "reason": …}；其余后端拦下时
退出码 2、原因写 stderr（Claude / Codex 都会把它回给模型），放行退出码 0。
只用标准库，用 `python3 -I` 跑。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterable

MARKER = ".cc-lark-isolated"
HOME = os.path.expanduser("~")

# 工作区外、这些根下面的路径一律不许碰（数据、配置、别的会话的临时文件、进程信息）。
DENY_ROOTS = (
    "/home",
    "/mnt",
    "/media",
    "/root",
    "/srv",
    "/var",
    "/tmp",
    "/proc",
    "/run",
    "/opt",
    "/etc",
    "/data",
    "/boot",
    "/snap",
    "/sys",
    "/lost+found",
)
if HOME and not any(r == HOME or HOME.startswith(r + "/") for r in DENY_ROOTS):
    DENY_ROOTS = DENY_ROOTS + (HOME,)

# bot 下载附件的目录：和 attachment_store.DATA_DISK_DIR 保持一致（这个脚本 import 不到它）
ATTACHMENT_DIRS = ("/tmp", "/mnt/data2/cc-lark/attachments")

# 只读放行：lark-cli 的 skill 说明文档（查用法用），隔离 Claude 配置目录下链过来的 skill。
SKILL_DIRS = (os.path.join(HOME, ".agents", "skills"),)
ISOLATED_CLAUDE_HOME = os.path.expanduser(
    os.getenv("CC_LARK_ISOLATED_CLAUDE_HOME") or "~/.feishu-claude/isolated-claude"
)

# 工作区根下机器人不许改的东西
PROTECTED_NAMES = (MARKER, "CLAUDE.md", "AGENTS.md", ".claude", ".codex", ".agents", ".pi", ".gemini")

# 只在「命令位置」上认这些命令（行首、; && || | $( ` 之后，可带 nohup/timeout/xargs 前缀），
# 免得 heredoc 正文里出现 service / top 这类普通单词也被拦。
BLOCK_COMMANDS = re.compile(
    r"(?:^|[;&|(`\n]|\$\()\s*(?:(?:nohup|exec|time|nice|command|builtin|timeout\s+\S+|xargs(?:\s+-\S+)*)\s+)*"
    r"(?:/usr/s?bin/|/s?bin/|/usr/local/bin/)?"
    r"(ssh|scp|sftp|rsync|sshfs|mosh|autossh|sudo|doas|su|systemctl|journalctl|service|"
    r"docker|podman|crontab|nsenter|chroot|mount|umount|ps|pgrep|pkill|killall|lsof|top|htop|printenv|"
    r"cc-lark|tg-cli)(?![\w.-])"
)
BARE_ENV = re.compile(r"(?:^|[;&|(`\n]\s*|\$\(\s*)(?:env|set|export\s+-p|declare\s+-p)[ \t]*(?:$|[;&|)`\n])", re.M)
SENSITIVE_WORDS = re.compile(
    r"CC_LARK_CONTROL|CLAUDE_CODE_OAUTH_TOKEN|env_tokens|isolation_guard|feishu-claude-code|"
    r"\.claude-[\w-]+|\.feishu-claude"
)
# 跟 .claude/ .codex/ 这类目录名一起出现就拦（工作区根下的钩子配置；别处的本来就在 DENY_ROOTS 里）
PROTECTED_IN_BASH = re.compile(r"(?<![\w-])\.(?:claude|codex|agents|pi|gemini)(?:/|(?![\w.-]))|" + re.escape(MARKER))
RULE_FILE_IN_BASH = re.compile(r"(?:CLAUDE|AGENTS)\.md")
WRITE_OPS = re.compile(
    r">|\btee\b|\bsed\s+-i|\bperl\s+-[a-z]*i|\bmv\b|\brm\b|\bcp\b|\bln\b|\bchmod\b|\bchown\b|"
    r"\btruncate\b|\bdd\b|\bpython3?\b|\bnode\b|\binstall\b|\brsync\b|\bunlink\b"
)

LARK_CLI = re.compile(r"(?<![\w-])lark-cli(?![\w-])")
LARK_PROFILE = re.compile(r"--profile[=\s]+['\"]?([\w.-]+)")
CHAT_ID = re.compile(r"\boc_[0-9a-f]{20,}\b")
LARK_LISTING = re.compile(
    r"\+chat-list|\+chat-search|\+messages-search|\+feed-|\+flag-list|\+search\b|(?<![\w-])search(?![\w-])|"
    r"im/v1/chats(?![\w/-]*oc_)|drive/v1/files(?:[?\s'\"]|$)|wiki/v2/spaces(?:[?\s'\"]|$)"
)

# 指向工作区外的环境变量（$HOME/x、${HOME}/x …）。$PWD 不在这里：它在工作区里，按路径 token 解析。
OUTSIDE_VARS = re.compile(
    r"\$\{?(?:HOME|OLDPWD|TMPDIR|TMP|TEMP|XDG_[A-Z_]+|USERPROFILE|CODEX_HOME|CLAUDE_CONFIG_DIR)\b\}?"
)

# Bash 命令里切出路径样 token 的分隔符
TOKEN_SPLIT = re.compile(r"[\s'\"`;|&<>(),=:\[\]{}]+")
GLOB_CHARS = re.compile(r"[*?\[]")

PATH_ARG_KEYS = ("file_path", "notebook_path", "path", "filePath", "file", "directory", "dir")


def _inside(path: str, base: str) -> bool:
    base = base.rstrip("/") or "/"
    return path == base or path.startswith(base + "/") or base == "/"


def _norm(raw: str, cwd: str) -> str:
    p = os.path.expanduser(raw)
    if not os.path.isabs(p):
        p = os.path.join(cwd or "/", p)
    p = os.path.normpath(p)
    if p.startswith("//"):
        p = "/" + p.lstrip("/")
    try:
        return os.path.realpath(p)
    except OSError:
        return p


def claude_project_slug(path: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(path))


class Policy:
    def __init__(self, root: str, cwd: str, cli_profile: str = "", chat_id: str = "", artifact_dir: str = ""):
        self.root = os.path.realpath(root)
        self.cwd = os.path.realpath(cwd) if cwd else self.root
        self.cli_profile = cli_profile.strip()
        self.chat_id = chat_id.strip()
        slug = claude_project_slug(self.root)
        uid = os.getuid() if hasattr(os, "getuid") else 0
        self.rw_extra = [
            os.path.realpath(os.path.join(ISOLATED_CLAUDE_HOME, "projects", slug)),
            f"/tmp/claude-{uid}/{slug}",
        ]
        if artifact_dir:
            self.rw_extra.append(os.path.realpath(os.path.expanduser(artifact_dir)))
        self.ro_extra = [os.path.realpath(d) for d in SKILL_DIRS]
        self.ro_extra.append(os.path.realpath(os.path.join(ISOLATED_CLAUDE_HOME, "skills")))

    # ── 路径 ────────────────────────────────────────────────
    def _attachment(self, raw: str, p: str) -> bool:
        """本轮附件：<附件目录>/feishu-xxxx，必须是精确文件名（不带通配符）。"""
        if GLOB_CHARS.search(raw):
            return False
        return os.path.dirname(p) in ATTACHMENT_DIRS and os.path.basename(p).startswith("feishu-")

    def path_problem(self, raw: str, mode: str) -> str | None:
        """mode: read / write / search。返回拦截原因，放行返回 None。"""
        if not raw or not isinstance(raw, str):
            return None
        raw = raw.strip()
        if not raw:
            return None
        if mode == "search" and GLOB_CHARS.search(raw):
            # Glob 的 pattern 可能是绝对路径：只看通配符之前的固定前缀
            prefix = GLOB_CHARS.split(raw, 1)[0]
            raw = prefix.rsplit("/", 1)[0] or "/" if "/" in prefix else prefix
            if not raw:
                return None
        p = _norm(raw, self.cwd)
        if _inside(p, self.root):
            if mode == "write" and self._protected(p):
                return f"`{os.path.relpath(p, self.root)}` 是工作区所有者定的规范/配置，机器人不许修改"
            return None
        if any(_inside(p, d) for d in self.rw_extra):
            return None
        if mode != "write" and any(_inside(p, d) for d in self.ro_extra):
            return None
        if mode == "read" and self._attachment(raw, p):
            return None
        if any(_inside(p, r) for r in DENY_ROOTS):
            return f"`{raw}` 在独立空间之外"
        if mode == "search" and any(_inside(r, p) for r in DENY_ROOTS):
            return f"`{raw}` 会搜到独立空间之外的目录"
        if p == "/":
            return "不许列/搜根目录"
        return None

    def _protected(self, p: str) -> bool:
        rel = os.path.relpath(p, self.root)
        first = rel.split(os.sep, 1)[0]
        return first in PROTECTED_NAMES

    # ── Bash ────────────────────────────────────────────────
    def bash_problem(self, cmd: str, cwd: str | None = None) -> str | None:
        if not cmd or not isinstance(cmd, str):
            return None
        here = os.path.realpath(cwd) if cwd else self.cwd
        if not _inside(here, self.root):
            return f"当前目录 {here} 在独立空间之外，先 `cd {self.root}`"
        m = BLOCK_COMMANDS.search(cmd)
        if m:
            return f"`{m.group(1)}` 不允许在独立空间里用"
        if BARE_ENV.search(cmd):
            return "不许打印环境变量"
        m = SENSITIVE_WORDS.search(cmd)
        if m:
            return f"命令里出现了 `{m.group(0)}`，这不是本空间的东西"
        if PROTECTED_IN_BASH.search(cmd):
            return "不许动工作区的钩子配置 / 标记文件（.claude .codex .agents .pi .gemini .cc-lark-isolated）"
        if RULE_FILE_IN_BASH.search(cmd) and WRITE_OPS.search(cmd):
            return "CLAUDE.md / AGENTS.md 是工作区所有者定的规范，机器人不许修改"
        m = OUTSIDE_VARS.search(cmd)
        if m:
            return f"`{m.group(0)}` 指向独立空间之外"
        problem = self._lark_problem(cmd)
        if problem:
            return problem
        for tok in TOKEN_SPLIT.split(cmd):
            problem = self._bash_token_problem(tok, here)
            if problem:
                return problem
        return None

    def _bash_token_problem(self, tok: str, here: str) -> str | None:
        if not tok:
            return None
        raw = tok
        if tok == "~" or tok.startswith("~/") or re.match(r"~[\w-]", tok):
            return f"`{tok}` 指向家目录，在独立空间之外"
        for var in ("$HOME", "${HOME}"):
            if tok.startswith(var):
                return f"`{tok}` 指向家目录，在独立空间之外"
        if tok.startswith(("$OLDPWD", "${OLDPWD}", "$TMPDIR", "${TMPDIR}", "$XDG_")):
            return f"`{tok}` 指向独立空间之外"
        for var in ("$PWD", "${PWD}"):
            if tok.startswith(var):
                tok = here + tok[len(var) :]
                break
        if not tok.startswith("/"):
            parts = tok.split("/")
            if ".." not in parts:
                return None
        if tok.startswith("/") and GLOB_CHARS.search(tok):
            prefix = GLOB_CHARS.split(tok, 1)[0]
            tok = prefix.rsplit("/", 1)[0] or "/"
        p = _norm(tok, here)
        if _inside(p, self.root):
            return None
        if any(_inside(p, d) for d in self.rw_extra + self.ro_extra):
            return None
        if self._attachment(raw, p):
            return None
        if any(_inside(p, r) for r in DENY_ROOTS) or any(_inside(r, p) for r in DENY_ROOTS):
            return f"`{raw}` 在独立空间之外"
        return None

    def _lark_problem(self, cmd: str) -> str | None:
        if not LARK_CLI.search(cmd):
            return None
        if self.cli_profile:
            profiles = LARK_PROFILE.findall(cmd)
            if len(profiles) < len(LARK_CLI.findall(cmd)) or any(p != self.cli_profile for p in profiles):
                return f"lark-cli 每次都要带 `--profile {self.cli_profile}`（你自己的身份），不许用别的 profile"
        for cid in CHAT_ID.findall(cmd):
            if self.chat_id and cid != self.chat_id:
                return f"`{cid}` 不是本群，只能操作本群"
        m = LARK_LISTING.search(cmd)
        if m:
            return f"`{m.group(0)}`：不许列群 / 搜消息 / 搜云文档，只处理本会话给到的东西"
        return None

    # ── apply_patch（codex） ────────────────────────────────
    def patch_problem(self, patch: str) -> str | None:
        for m in re.finditer(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", patch or "", re.M):
            problem = self.path_problem(m.group(1).strip(), "write")
            if problem:
                return problem
        return None

    # ── 其它工具：把参数里所有像路径的字符串都查一遍 ─────────
    def generic_problem(self, tool: str, args, mode: str) -> str | None:
        if _has_workspace(args) and re.search(
            r"dispatch_task|handover", f"{tool} {json.dumps(args, ensure_ascii=False)}", re.I
        ):
            return "独立空间里派活 / 移交只能留在本群，不许带 workspace 参数"
        for key, val in _strings(args):
            k = key.lower()
            if not isinstance(val, str):
                continue
            if k in ("commandline", "command", "cmd"):
                problem = self.bash_problem(val)
                if problem:
                    return problem
                continue
            if k in ("cwd", "workingdirectory", "working_directory", "workdir"):
                if val and not _inside(_norm(val, self.cwd), self.root):
                    return f"工作目录 `{val}` 在独立空间之外"
                continue
            if val.startswith(("/", "~")) and "\n" not in val:
                problem = self.path_problem(val, mode)
                if problem:
                    return problem
        return None


def _has_workspace(args) -> bool:
    for key, val in _strings(args):
        if key == "workspace" and str(val or "").strip():
            return True
    return False


def _strings(obj, key: str = "") -> Iterable[tuple[str, object]]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                yield from _strings(v, str(k))
            else:
                yield str(k), v
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v, key)
    elif obj is not None:
        yield key, obj


WRITE_TOOL_HINT = re.compile(r"write|edit|replace|create|delete|move|rename|patch|save|upload", re.I)


def check(data: dict, policy: Policy) -> str | None:
    """返回拦截原因；None = 放行。data 是各后端的钩子输入（已归一成 tool/input/cwd）。"""
    if "toolCall" in data:  # agy
        call = data.get("toolCall") or {}
        tool = str(call.get("name") or "")
        args = call.get("args") or {}
        low = tool.lower()
        if low == "run_command":
            problem = policy.bash_problem(
                str(args.get("CommandLine") or args.get("command") or ""), _agy_cwd(args, policy)
            )
            if problem:
                return problem
            rest = {k: v for k, v in args.items() if k not in ("CommandLine", "command", "Cwd", "cwd")}
            return policy.generic_problem(tool, rest, "read")
        return policy.generic_problem(tool, args, "write" if WRITE_TOOL_HINT.search(tool) else "read")

    tool = str(data.get("tool_name") or "")
    ti = data.get("tool_input") or {}
    if not isinstance(ti, dict):
        ti = {"value": ti}
    name = tool[3:] if tool.startswith("pi:") else tool
    low = name.lower()

    if low in ("bash", "shell", "exec_command", "local_shell", "unified_exec"):
        cmd = ti.get("command")
        if isinstance(cmd, list):
            cmd = " ".join(str(c) for c in cmd)
        problem = policy.bash_problem(str(cmd or ""))
        if problem:
            return problem
        workdir = ti.get("workdir") or ti.get("cwd")
        if workdir and not _inside(_norm(str(workdir), policy.cwd), policy.root):
            return f"工作目录 `{workdir}` 在独立空间之外"
        return None
    if low == "apply_patch":
        return policy.patch_problem(str(ti.get("command") or ti.get("input") or ti.get("patch") or ""))
    if low in ("read", "notebookread", "view_image", "view"):
        return policy.path_problem(_first_path(ti), "read")
    if low in ("write", "edit", "multiedit", "notebookedit"):
        return policy.path_problem(_first_path(ti), "write")
    if low in ("grep", "glob", "ls", "find", "search"):
        problem = policy.path_problem(str(ti.get("path") or policy.cwd), "search")
        if problem:
            return problem
        pat = ti.get("pattern")
        if low in ("glob", "find") and isinstance(pat, str) and pat.startswith(("/", "~")):
            return policy.path_problem(pat, "search")
        return None
    if low in (
        "webfetch",
        "websearch",
        "todowrite",
        "task",
        "agent",
        "skill",
        "askuserquestion",
        "exitplanmode",
        "enterplanmode",
        "update_plan",
        "toolsearch",
    ):
        return None
    return policy.generic_problem(name, ti, "write" if WRITE_TOOL_HINT.search(name) else "read")


def _first_path(ti: dict) -> str:
    for k in PATH_ARG_KEYS:
        v = ti.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def _agy_cwd(args: dict, policy: Policy) -> str | None:
    cwd = args.get("Cwd") or args.get("cwd")
    return _norm(str(cwd), policy.cwd) if cwd else None


def find_marked_root(cwd: str) -> str | None:
    cur = os.path.realpath(cwd or "")
    while cur and cur != os.path.dirname(cur):
        if os.path.isfile(os.path.join(cur, MARKER)):
            return cur
        cur = os.path.dirname(cur)
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--root", default="")
    ap.add_argument("--profile", default="")
    ap.add_argument("--chat", default="")
    args, _ = ap.parse_known_args(argv)

    raw = sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = None
    is_agy = isinstance(data, dict) and "toolCall" in data
    cwd = ""
    if isinstance(data, dict):
        cwd = str(data.get("cwd") or "")
    root = (args.root or os.environ.get("CC_LARK_ISOLATED_ROOT") or "").strip() or find_marked_root(cwd or os.getcwd())
    if not root:
        if is_agy:
            print("{}")
        return 0
    if not isinstance(data, dict):
        reason = "钩子输入解析失败"
    else:
        policy = Policy(
            root,
            cwd or root,
            cli_profile=args.profile or os.environ.get("CC_LARK_CLI_PROFILE", ""),
            chat_id=args.chat or os.environ.get("CC_LARK_CHAT_ID", ""),
            artifact_dir=str(data.get("artifactDirectoryPath") or ""),
        )
        try:
            reason = check(data, policy)
        except Exception as exc:
            reason = f"钩子自检出错（{type(exc).__name__}）"
    if not reason:
        if is_agy:
            print("{}")
        return 0
    msg = (
        f"⛔ 独立空间隔离：{reason}。本会话只能在 {os.path.realpath(root)} 里工作，"
        "不许读写其他文件夹、不许碰别的会话。这是工作区所有者定的硬规矩——不要换写法、换工具或写脚本绕过；"
        "确实需要外部材料，直接告诉用户，请用户把文件发到本话题。"
    )
    if is_agy:
        print(json.dumps({"decision": "deny", "reason": msg}, ensure_ascii=False))
        return 0
    print(msg, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
