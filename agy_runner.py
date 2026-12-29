"""本地调用 Google Antigravity CLI（`agy`）的统一入口。

    agy -p <prompt> --output-format stream-json
        [--conversation <id>] [--model <m> --effort <low|medium|high>]
        [--dangerously-skip-permissions | --mode accept-edits|plan]
        --add-dir <cwd> --print-timeout <go-duration>

背景：Gemini CLI 在 2026-06-18 对免费/AI Pro/Ultra 停服，Google 把终端 agent
换成了闭源 Go 实现的 Antigravity CLI（`agy`）。它是 Gemini 3.x 官方协同优化的
harness，所以这里接的是 agy 而不是老的 `gemini`。

线格式：`--output-format stream-json` 是 agy 自己的 NDJSON（**不是** Anthropic
messages 流），三类事件：
    {"event":"init",        "conversation_id":..., "init":{model,cwd,tools,...}}
    {"event":"step_update", "step_update":{step_index,step_type,state,...}}
    {"event":"result",      "result":{conversation_id,status,response,usage}}
其中 step_type=agent_response 的 `text_delta` 是**增量**正文（ACTIVE 一段、DONE
再补一段，直接拼接即可）；step_type=tool 的 tool_info.{name,parameters} 是工具调用。

会话：conversation_id 稳定，续轮 `--conversation <id>`。传了不存在的 id 时 agy
只在 stderr 打一句 `warning: conversation ... not found` 然后**开新会话**（不报错），
所以这里不需要 grok 那套"resume 哑失败再来一次"的兜底——新 id 会从 init 事件回来。

模型：`agy models` 给的是带档位后缀的 id（gemini-3.8-flash-high/medium/low）；
裸名 `gemini-3.8-flash` 也认，但**必须同时给 `--effort`**，否则 agy 直接报
"invalid model selection"。_resolve_model_effort 负责把两种写法归一。

鉴权：两条互斥通道，由 AGY_MODEL_PROVIDER 单一开关切换，切换时 HOME 与
API key 必须一起跟着走，不能只切一半：
  • provider 非空（如 "gemini"）= API key 通道，settings.json 写
    `modelProvider: "gemini"` + 注入 GEMINI_API_KEY 直连 Gemini API；
  • provider 为空 = OAuth（消费级订阅额度），此时不该注入 GEMINI_API_KEY：
    两个开关本就该一起走，注入了也用不上，还让「现在到底走哪条通道」变得
    难以判断（排查时会以为是 API key 模式）。
⚠️ 免费档 Gemini API key 不给香港/大陆出口服务，走 API key 通道且出口在港区/
大陆时会报 400 User location is not supported。但反过来**不成立**：见下面
run_agy 尾部的长注释，OAuth 通道也会随机报同一句 400，那跟 key、跟地区都无关。
机器出口本身在受支持地区（当前全局节点=日本）时 `agy_proxy` 留空直连即可；
出口回到港区/大陆时再给它单独指一个受支持地区的代理，会以
HTTPS_PROXY/HTTP_PROXY/ALL_PROXY 注入，同时用 NO_PROXY 把 127.0.0.1 排除掉
——不然 cc_mcp_server 回连 bot 的 control API 会被代理吃掉。

Skills：agy 的 skill 就是 Anthropic 那套 SKILL.md（frontmatter name+description +
scripts/references 子目录），全局根目录是 `~/.gemini/config/skills/`。本机把它软链到
了 `~/.claude/skills`，所以 Claude Code 的 skill 对 agy 后端**直接可用**（代价：
skill 索引让每轮基线 input 从 ~9k 涨到 ~20k token）。

MCP：agy 的 MCP 子进程**继承父进程 env**（已实测：run_command 能看到父进程
的 CC_LARK_* 变量，call_mcp_tool 调 cc-lark 的 list_crons 能真拿到 bot 的
定时任务），所以 cc_mcp_server 只要注册一次，per-turn 的 CC_LARK_* 放进本
进程 env 即可，不用像 codex 那样每轮改写配置。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import shutil
import sys
import time
import uuid
from collections.abc import Callable
from typing import Any

from agy_acp import AcpReader, AcpRunInput, AcpUnavailable, agy_transport
from auto_continue import (
    CONTINUE_NUDGE,
    CONTINUE_SYSTEM_HINT,
    DONE_SENTINEL,
    IncompleteTaskError,
    has_final_sentinel,
    split_sentinel,
)
from bot_config import PERMISSION_MODE, resolve_claude_wall_clock_limit
from child_env import child_env
from claude_runner import _fire_callback, _has_children
from model_aliases import MODEL_ALIASES
from runner_errors import is_fatal_error_text

IDLE_TIMEOUT = 300  # 无输出且无子进程 → 视为挂死
STUCK_CHILD_TIMEOUT = int(
    os.getenv("STUCK_CHILD_TIMEOUT_SEC", "3600")
)  # 有子进程但 agy 端持续无输出（tail -f / npm run dev 类）
_CHECK_INTERVAL = 30

# agy 的 --effort 只有三档（比 Claude 少 none/minimal/xhigh/max）
AGY_EFFORT_LEVELS = ("low", "medium", "high")
_EFFORT_FALLBACK = {"none": "low", "minimal": "low", "xhigh": "high", "max": "high"}
DEFAULT_EFFORT = "high"

# 少数模型比上面三档多一档 xhigh（`agy models` 实测：1.5.8 的 gemini-4-hydrogen、
# 1.5.12 的 gemini-4-neon 有 -xhigh 变体；Argon / Carbon 仍是三档）。键是裸模型名。
# 这些模型上 cc-lark 的 xhigh / max 收敛到 xhigh，其余模型照旧收敛到 high。
_MODEL_EXTRA_EFFORTS: dict[str, tuple[str, ...]] = {"gemini-4-hydrogen": ("xhigh",), "gemini-4-neon": ("xhigh",)}

# agy 里**不接受 `--effort`** 的模型（`agy models` 显示它们没有 -high/-medium/-low
# 档位变体）。给它们传 --effort 会直接报
#   `invalid model selection (... --effort "high"): --effort is not supported for model ...`
# 而且 **exit code 仍是 0**，所以不特判就会变成一次静默失败。
# 与 bot_config.AGY_THIRD_PARTY_MODELS 是同一批模型（那边管"能不能选"，
# 这边管"选了之后要不要带档位"）。
_MODELS_WITHOUT_EFFORT = frozenset({"claude-opus-4-6-thinking", "claude-sonnet-4-6", "gpt-oss-120b-medium"})


def model_ignores_effort(model: str | None) -> bool:
    """该模型是否不接受 `--effort`（传了会被 agy 判成 invalid model selection）。

    接受别名（agy-opus）与 google/ 前缀，统一解析后再判定，好让 commands 的
    /effort 与 runner 的实参拼装用同一套口径。
    """
    m = (model or "").strip().lower()
    if not m:
        return False
    if m.startswith("google/"):
        m = m[len("google/") :]
    m = MODEL_ALIASES.get(m, m).lower()
    if m.startswith("google/"):
        m = m[len("google/") :]
    return m in _MODELS_WITHOUT_EFFORT


# agy 自己的配置目录（和桌面版 Antigravity 共用 ~/.gemini）
# ── bot 专用 HOME ──────────────────────────────────────────────────────
# agy 判断走 OAuth 还是 API key，只看全局 settings.json 里的 modelProvider
# （官方 changelog 明说没有 flag / env 可以覆盖）。而 ensure_model_provider()
# 每轮都要把 modelProvider 写回去，于是 bot 一跑，用户在终端手动登录的 OAuth
# 会话就被打回 API key 模式。agy 完整遵守 $HOME（实测：设了 HOME 之后它会在
# 新目录下重建 .gemini/antigravity-cli 整套结构，真 HOME 一个字节不动），所以
# 给 bot 单开一个 HOME 就能彻底隔离：
#   用户手动 `agy`  → ~/.gemini            → OAuth（订阅额度）
#   bot 跑 agy      → AGY_BOT_HOME/.gemini → API key
# 设 AGY_BOT_HOME= （空）可回退到与用户共用 ~/.gemini 的旧行为。
# ⚠️ 致命组合：AGY_BOT_HOME 启用 + AGY_MODEL_PROVIDER 为空。OAuth 凭证是绑
# HOME 的（实测：换了 HOME 就是 "You are not logged in"，keychain 不共享），
# 于是 bot 每个任务都会卡在「等浏览器授权」60s 再失败。想让 bot 也走 OAuth
# （用订阅额度而不是 API key 计费），必须把 AGY_BOT_HOME 留空共用 ~/.gemini。
AGY_BOT_HOME = (
    os.path.expanduser(os.getenv("AGY_BOT_HOME", "~/.feishu-claude/agy-home").strip())
    if os.getenv("AGY_BOT_HOME", "~/.feishu-claude/agy-home").strip()
    else ""
)
_AGY_GEMINI_ROOT = os.path.join(AGY_BOT_HOME, ".gemini") if AGY_BOT_HOME else os.path.expanduser("~/.gemini")
AGY_HOME = os.path.join(_AGY_GEMINI_ROOT, "antigravity-cli")
AGY_SETTINGS_PATH = os.path.join(AGY_HOME, "settings.json")
AGY_MCP_CONFIG_PATH = os.path.join(_AGY_GEMINI_ROOT, "config", "mcp_config.json")
# skill 索引：用户那边是 ~/.gemini/config/skills -> ~/.claude/skills 的软链，
# bot 的 HOME 也照着链一份，不然 agy 后端会丢掉全部 skill。
AGY_SKILLS_LINK = os.path.join(_AGY_GEMINI_ROOT, "config", "skills")
AGY_SKILLS_SRC = os.path.expanduser("~/.claude/skills")

# print 模式的默认上限是 5 分钟，对 bot 场景太短——真正的看门狗是下面的
# idle/stuck 检测，这里给个足够大的值别让 agy 自己先掐断。
DEFAULT_PRINT_TIMEOUT = "24h"

# Gemini 3.x 全系 1M 上下文；run_text._context_window_for 不认 gemini 名字，
# 所以由 runner 自己把窗口塞进 usage。
_GEMINI_CONTEXT_WINDOW = 1_000_000

# agy 内置第三方模型的上下文窗口。agy 的 stream-json 只给 token 计数、**不给窗口
# 大小**（init 事件只有 cwd/model/permission_mode/tools），所以只能在这里维护。
# ⚠️ 这几个数字取自各家公开规格，agy 侧没有接口可核实；若日后发现 footer 的
# 「上下文 x/y」与实际撞限不符，以实测为准来改这里。
_MODEL_CONTEXT_WINDOWS = {
    "claude-opus-4-6-thinking": 200_000,
    "claude-sonnet-4-6": 200_000,
    "gpt-oss-120b-medium": 128_000,
}


def _context_window_for(model: str | None) -> int:
    return _MODEL_CONTEXT_WINDOWS.get((model or "").strip().lower(), _GEMINI_CONTEXT_WINDOW)


# argv 上限（macOS ARG_MAX 1MB）。prompt 只能走 argv（agy 的 print 模式不读
# stdin），超长时从中间截断，保住头尾。
_MAX_PROMPT_BYTES = 700_000

# 已经注册过 cc-lark MCP 的 mcp_config.json 路径。per-profile HOME 各有一份。
_mcp_registered: set[str] = set()

# ── per-profile HOME（<PREFIX>_AGY_HOME，2026-11-03）─────────────────────
# 想让某个 bot 用它自己的 Google 账号，和别的 bot、终端里的 agy 分开时，
# 用这个设置。OAuth 凭证绑 HOME（Linux 上是
# <HOME>/.gemini/antigravity-cli/antigravity-oauth-token），所以 agy 进程要跑在
# 这个 HOME 下。但 agy 起的命令（lark-cli / git / ssh / gh …）要读真 HOME 里的
# 配置，所以还要设 BASH_ENV：agy 的 run_command 走 bash（实测），bash 启动时会先
# source 这个脚本，把 HOME 改回真 HOME 再执行命令。
_RESTORE_HOME_SCRIPT = ".cc-lark-restore-home.sh"


def profile_home_paths(home: str) -> tuple[str, str, str]:
    """给定 HOME 下的 (antigravity-cli 目录, mcp_config.json, 全局 skills 软链)。"""
    groot = os.path.join(home, ".gemini")
    return (
        os.path.join(groot, "antigravity-cli"),
        os.path.join(groot, "config", "mcp_config.json"),
        os.path.join(groot, "config", "skills"),
    )


def ensure_profile_home(home: str, real_home: str | None = None) -> str:
    """幂等地备好 per-profile HOME：目录、skills 软链、还原 HOME 的 BASH_ENV 脚本。

    返回脚本路径。只建缺的东西；凭证要另外在这个 HOME 下用 `agy` 走 OAuth 登录。
    """
    real_home = real_home or os.path.expanduser("~")
    cli_dir, mcp_path, skills_link = profile_home_paths(home)
    for d in (cli_dir, os.path.dirname(mcp_path)):
        os.makedirs(d, exist_ok=True)
    # agy 只认 ~/.gemini/config/skills 这一个全局 skill 根，不读 ~/.claude/skills
    if os.path.isdir(AGY_SKILLS_SRC) and not os.path.lexists(skills_link):
        try:
            os.symlink(AGY_SKILLS_SRC, skills_link)
        except OSError:
            pass
    script = os.path.join(home, _RESTORE_HOME_SCRIPT)
    content = (
        "# cc-lark 生成（agy_runner.ensure_profile_home）：agy 用这个 HOME 里的 Google 登录，\n"
        "# 它起的命令要用真 HOME。只改 HOME 还是这个目录的情况，然后 unset，免得嵌套的 bash\n"
        "# 把有意改过的 HOME 又改回去。\n"
        f'if [ "$HOME" = {shlex.quote(home)} ]; then export HOME={shlex.quote(real_home)}; fi\n'
        "unset BASH_ENV\n"
    )
    try:
        with open(script, encoding="utf-8") as fh:
            current = fh.read()
    except OSError:
        current = None
    if current != content:
        tmp = f"{script}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, script)
    return script


def resolve_agy_bin(configured: str | None = None) -> str:
    if configured:
        return os.path.expanduser(configured)
    found = shutil.which("agy")
    if found:
        return found
    home_bin = os.path.expanduser("~/.local/bin/agy")
    if os.path.exists(home_bin):
        return home_bin
    return "agy"


# `agy models` 的结果按 (agy 二进制, HOME) 缓存：拉一次要联网 1~3 秒，而模型表一天
# 也变不了几次。拉失败（没登录、超时）只记一分钟，免得每次点 /model 都干等。
_AGY_MODELS_TTL = 1800.0
_AGY_MODELS_FAIL_TTL = 60.0
_AGY_MODELS_CACHE: dict[tuple[str, str], tuple[float, tuple[tuple[str, str], ...]]] = {}
_AGY_ID_LEVEL_RE = re.compile(r"-(low|medium|high|xhigh)$")
_AGY_LABEL_LEVEL_RE = re.compile(r"\s*\((low|medium|high|xhigh)\)\s*$", re.IGNORECASE)


def parse_agy_models(text: str) -> tuple[tuple[str, str], ...]:
    """`agy models` 的输出（每行 `id<TAB>显示名`）→ ((模型 id, 显示名), …)，保持原顺序。

    各档位并成一条：id 去掉 -low/-medium/-high/-xhigh，显示名去掉「(High)」，档位交给
    /effort（Gemini 一律并；Ultra 里的 claude-opus-5-5-low/-medium/-high 这种多档的也并）。
    只有一个档位、档位写死在 id 里的（gpt-oss-120b-medium）原样保留，它不接受 --effort。
    """
    rows: list[tuple[str, str]] = []
    for line in (text or "").splitlines():
        if "\t" not in line:
            continue
        mid, label = (part.strip() for part in line.split("\t", 1))
        if mid and " " not in mid:
            rows.append((mid, label))
    # 同一个底名下有 ≥2 个档位（claude-opus-5-5-low/-medium/-high）才并；只有一个档位
    # 的（gpt-oss-120b-medium）那个后缀就是 id 的一部分，去掉反而成了不存在的模型
    variants: dict[str, int] = {}
    for mid, _ in rows:
        base = _AGY_ID_LEVEL_RE.sub("", mid)
        variants[base] = variants.get(base, 0) + 1
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for mid, label in rows:
        base = _AGY_ID_LEVEL_RE.sub("", mid)
        if base != mid and (mid.lower().startswith("gemini-") or variants.get(base, 0) >= 2):
            mid = base
            label = _AGY_LABEL_LEVEL_RE.sub("", label)
        if mid in seen:
            continue
        seen.add(mid)
        out.append((mid, label or mid))
    return tuple(out)


def agy_model_choices(
    agy_bin: str | None = None, home: str | None = None, proxy: str | None = None, *, timeout: float = 20.0
) -> tuple[tuple[str, str], ...]:
    """这个 agy（及其登录所在的 HOME）现在能用的模型；拉不到返回空。

    订阅号的模型表因档而异（免费号只有 3.8 Flash 一类，付费 Pro 有 Gemini 4），
    /model 菜单按它出按钮。
    """
    key = (agy_bin or "", home or "")
    now = time.monotonic()
    hit = _AGY_MODELS_CACHE.get(key)
    if hit:
        ttl = _AGY_MODELS_TTL if hit[1] else _AGY_MODELS_FAIL_TTL
        if now - hit[0] < ttl:
            return hit[1]
    env = child_env()
    env.pop("BASH_ENV", None)
    if home:
        env["HOME"] = home
    if proxy:
        for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            env[k] = proxy
    choices: tuple[tuple[str, str], ...] = ()
    try:
        import subprocess

        r = subprocess.run(
            [resolve_agy_bin(agy_bin), "models"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
            cwd=home or None,
            check=False,
        )
        if r.returncode == 0:
            choices = parse_agy_models(r.stdout)
    except Exception as e:  # 没装 / 超时 / 没登录卡在提示上
        print(f"[agy] agy models 拉取失败: {type(e).__name__}: {str(e)[:120]}", flush=True)
    _AGY_MODELS_CACHE[key] = (now, choices)
    return choices


def ensure_bot_home() -> bool:
    """幂等地把 bot 专用 HOME 备好（目录 + skills 软链）。返回是否发生写入。

    未启用隔离（AGY_BOT_HOME 为空）时直接返回 False，不碰用户的 ~/.gemini。
    """
    if not AGY_BOT_HOME:
        return False
    touched = False
    for d in (AGY_HOME, os.path.dirname(AGY_MCP_CONFIG_PATH)):
        if not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
            touched = True
    # skills：只在源存在、且目标还不是软链时补一次
    if os.path.isdir(AGY_SKILLS_SRC) and not os.path.islink(AGY_SKILLS_LINK):
        if not os.path.exists(AGY_SKILLS_LINK):
            try:
                os.symlink(AGY_SKILLS_SRC, AGY_SKILLS_LINK)
                touched = True
            except OSError:
                pass
    return touched


def ensure_model_provider(
    provider: str = "gemini", path: str = AGY_SETTINGS_PATH, *, clear_when_empty: bool = False
) -> bool:
    """把 modelProvider 写进 agy 的 settings.json。返回是否发生写入。

    provider="gemini" = 用 GEMINI_API_KEY 直连 Gemini API（不走 OAuth）。
    空 provider 默认表示"不管"，交回用户/OAuth 默认。
    clear_when_empty=True（bot 自己的 <PREFIX>_AGY_HOME 用）：空 provider 就是要走
    OAuth，把残留的 modelProvider 删掉——否则从 key 模式切回订阅时，旧值会一直
    把 agy 钉在 API key 通道上，非得手动改 settings.json。
    """
    provider = (provider or "").strip()
    if not provider and not clear_when_empty:
        return False
    path = os.path.expanduser(path)
    if not provider and not os.path.exists(path):
        return False
    data: dict = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh) or {}
        except (OSError, json.JSONDecodeError):
            if not provider:
                return False  # 读不懂就别动，免得把用户的配置清空
            data = {}
    if not provider:
        if "modelProvider" not in data:
            return False
        data.pop("modelProvider")
    elif data.get("modelProvider") == provider:
        return False
    else:
        data["modelProvider"] = provider
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return True


def ensure_cc_lark_mcp(path: str = AGY_MCP_CONFIG_PATH) -> bool:
    """幂等地把 cc_mcp_server 注册进 agy 的 mcp_config.json。返回是否发生写入。

    不写 env：agy 的 MCP 子进程继承父进程环境，per-turn 的 CC_LARK_* 由
    run_agy 放进 agy 进程 env 即可（写死在配置里会在并发话题间串台）。
    已存在同名 server 就不动（尊重用户手改）。
    """
    cc_server = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cc_mcp_server.py")
    if not os.path.isfile(cc_server):
        return False
    path = os.path.expanduser(path)
    data: dict = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh) or {}
        except (OSError, json.JSONDecodeError):
            data = {}
    servers = data.setdefault("mcpServers", {})
    if "cc-lark" in servers:
        return False
    servers["cc-lark"] = {"command": sys.executable, "args": [cc_server], "disabled": False}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return True


def _bare_model(model: str | None) -> str:
    """去掉 google/ 前缀、解析 cc-lark 别名后的小写模型名（不去档位后缀）。"""
    m = (model or "").strip().lower()
    if m.startswith("google/"):
        m = m[len("google/") :]
    m = MODEL_ALIASES.get(m, m).lower()
    if m.startswith("google/"):
        m = m[len("google/") :]
    return m


def effort_levels_for_model(model: str | None) -> tuple[str, ...]:
    """该 agy 模型可用的 `--effort` 档位（Hydrogen / Neon 多一档 xhigh）。"""
    return AGY_EFFORT_LEVELS + _MODEL_EXTRA_EFFORTS.get(_bare_model(model), ())


def _normalize_effort(effort: str | None, model: str | None = None) -> str | None:
    """把 cc-lark 的七档 effort 收敛到该模型支持的档位；空值返回 None。

    一般模型只有 low/medium/high（xhigh/max → high）；有 xhigh 的模型
    （gemini-4-hydrogen / gemini-4-neon）xhigh 原样、max → xhigh。
    """
    e = (effort or "").strip().lower()
    if not e:
        return None
    levels = effort_levels_for_model(model)
    if e == "max" and "xhigh" in levels:
        e = "xhigh"
    elif e not in levels:
        e = _EFFORT_FALLBACK.get(e, e)
    if e not in levels:
        raise ValueError(f"invalid agy effort {effort!r}; expected one of {list(levels)}")
    return e


def _resolve_model_effort(model: str | None, effort: str | None) -> tuple[str | None, str | None]:
    """归一 (model, effort)。

    - `gemini-3.8-flash-high` 这种带档位后缀的 id：原样传，不再给 --effort
      （agy 会报 "model already encodes effort" 之外的组合冲突）。
    - `gemini-3.8-flash` 这种裸名：**必须**配 --effort，没给就用默认（high）。
    - 非 agy 模型（如 opus[1m] / sonnet / fable / gpt 等误传）：自动安全回退为
      AGY_DEFAULT_MODEL 或 gemini-3.8-flash，绝不往 agy CLI 传非法模型。
    """
    m = (model or "").strip()
    if not m:
        return None, _normalize_effort(effort)

    # 别名与格式归一：如 google/gemini-3.8-flash → gemini-3.8-flash
    if m.lower().startswith("google/"):
        m = m[len("google/") :]
    m = MODEL_ALIASES.get(m.lower(), m)
    if m.lower().startswith("google/"):
        m = m[len("google/") :]

    # agy 官方仅支持 Gemini 系列模型；若被外部注入了 Claude / OpenAI 等异构模型则自动拦截
    from bot_config import is_model_compatible_with_runner

    if not is_model_compatible_with_runner(m, "agy"):
        fallback = (os.getenv("AGY_DEFAULT_MODEL") or "gemini-3.8-flash").strip()
        print(
            f"[run_agy] 警告：模型 {m!r} 不是有效的 agy 模型"
            f"（支持 Gemini 系列 + {sorted(_MODELS_WITHOUT_EFFORT)}），"
            f"已自动回退为 {fallback}",
            flush=True,
        )
        m = fallback

    # Claude / GPT-OSS 这些第三方模型自带固定推理深度，传 --effort 直接报错
    if model_ignores_effort(m):
        return m, None

    # 已带档位后缀（gemini-3.8-flash-high / gemini-4-hydrogen-xhigh）：原样传。
    # 注意 "-xhigh" 不以 "-high" 结尾，所以 xhigh 要单独列出来。
    for level in AGY_EFFORT_LEVELS + ("xhigh",):
        if m.endswith(f"-{level}"):
            return m, None
    e = _normalize_effort(effort, m)
    default = (os.getenv("AGY_EFFORT") or DEFAULT_EFFORT).strip().lower()
    try:
        default = _normalize_effort(default, m) or DEFAULT_EFFORT
    except ValueError:
        default = DEFAULT_EFFORT
    return m, e or default


def _build_permission_args(permission_mode: str | None, dangerous_skip: bool) -> list[str]:
    """cc-lark 的权限模式 → agy 的 --mode / --dangerously-skip-permissions。"""
    mode = (permission_mode or PERMISSION_MODE or "").strip()
    if mode == "plan":
        return ["--mode", "plan"]
    if mode in {"acceptEdits", "accept-edits"}:
        return ["--mode", "accept-edits"]
    if mode == "bypassPermissions" or dangerous_skip:
        return ["--dangerously-skip-permissions"]
    # agy 的 print 模式没有"逐个问"的通道——没人值守时只能自动放行，
    # 否则 ask_permission 会一直挂到 print-timeout。
    return ["--dangerously-skip-permissions"]


def _truncate_prompt(prompt: str) -> str:
    raw = prompt.encode("utf-8")
    if len(raw) <= _MAX_PROMPT_BYTES:
        return prompt
    half = _MAX_PROMPT_BYTES // 2
    head = raw[:half].decode("utf-8", errors="ignore")
    tail = raw[-half:].decode("utf-8", errors="ignore")
    dropped = len(raw) - _MAX_PROMPT_BYTES
    return f"{head}\n\n…（中间省略 {dropped} 字节，超出 agy argv 上限）…\n\n{tail}"


def _find_recent_agy_log(after_timestamp: float) -> str | None:
    """兜底寻找在 after_timestamp 之后最近更新的 agy 运行日志。"""
    log_dir = os.path.join(AGY_HOME, "log")
    if not os.path.isdir(log_dir):
        return None
    try:
        candidates = []
        for name in os.listdir(log_dir):
            if name.endswith(".log"):
                path = os.path.join(log_dir, name)
                try:
                    mtime = os.path.getmtime(path)
                    if mtime >= after_timestamp - 2.0:
                        candidates.append((mtime, path))
                except OSError:
                    continue
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]
    except Exception:
        return None


# agy 启动早期（keyring 尚未加载完）必然会刷的假错误。它们出现在日志最前面，
# 但随后 OAuth 就认证成功了，所以绝不能当成本轮失败的原因。
_AGY_STARTUP_NOISE = (
    "not logged into antigravity",
    "error getting token source",
    "failed to get load code assist response",
    "admin controls not applicable",
)


# Google 账号在新地方首次用 agy（比如登到服务器上）会被要求先在浏览器里验证本人：
# stderr「Eligibility check failed: … Verify your account to continue.」，日志里是
# 403 PERMISSION_DENIED + validation_url。重试多少次都一样，得让人去点链接。
_AGY_VERIFY_PATTERNS = ("verify your account", "not eligible for antigravity", "eligibility check failed")
_AGY_VERIFY_URL_RE = re.compile(r"https://accounts\.google\.com/v3/signin/continue\?[^\s\"'<>]+")


def account_verification_hint(text: str) -> str:
    """agy 报「这个 Google 号要先验证」时，给卡片上的一句人话（带验证链接）；否则空串。"""
    low = (text or "").lower()
    if not any(p in low for p in _AGY_VERIFY_PATTERNS):
        return ""
    m = _AGY_VERIFY_URL_RE.search(text or "")
    where = f"打开：{m.group(0)}" if m else "按 agy 给的链接操作（在服务器上跑一次 `agy -p hi` 能看到）"
    return (
        "👉 这个 Google 账号要先在浏览器里验证本人才能用 agy（新地方首次登录常见），"
        f"用登着这个号的浏览器{where}，验证完再发一次就好。"
    )


def _is_agy_startup_noise(line: str) -> bool:
    low = (line or "").lower()
    return any(n in low for n in _AGY_STARTUP_NOISE)


def _read_agy_log_text(log_file: str | None = None, after_ts: float = 0.0, stderr_text: str = "") -> str:
    """读回本轮 agy 进程自己的运行日志（尾部 200KB）+ stderr，拼成一段文本。"""
    target_file = log_file if (log_file and os.path.isfile(log_file)) else None
    if not target_file and after_ts > 0:
        target_file = _find_recent_agy_log(after_ts)

    log_content = ""
    if target_file:
        try:
            with open(target_file, encoding="utf-8", errors="replace") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 200 * 1024), os.SEEK_SET)
                log_content = f.read()
        except Exception:
            pass

    return f"{log_content}\n{stderr_text}" if log_content else stderr_text


def _extract_agy_log_error(log_file: str | None = None, after_ts: float = 0.0, stderr_text: str = "") -> str:
    """从 agy 日志或 stderr 中提取底层的真实错误（HTTP 503/429/529/400、Status、Message 等）。"""
    combined_text = _read_agy_log_text(log_file, after_ts, stderr_text)
    if not combined_text.strip():
        return ""

    # 1. 优先提取 calling model 的结构化错误：Error 503/429/529/400
    m1 = re.search(r"calling model:\s*Error\s*(\d+),\s*Message:\s*(.*?),\s*Status:\s*([A-Z_]+)", combined_text)
    if m1:
        code, msg, status = m1.groups()
        clean_msg = " ".join(msg.split()).strip()
        return f"Error {code} ({status}): {clean_msg}"

    # 2. 匹配 errorreport.go:xxx] agent executor error: ...
    #    ⚠️ 这里必须优先取 `agent executor error:`（执行期的真错），不能直接
    #    re.search 第一条 errorreport 行：agy 启动时 keyring 还没加载完，会先刷
    #    好几条 `error getting token source: You are not logged into Antigravity.`
    #    然后才认证成功（日志随后就有 "OAuth: authenticated successfully"）。
    #    取第一条会稳定抓到这句**假错误**，把上游的 400 User location 误报成
    #    「没登录」，既误导用户去重新登录，也让上层的错误分类全部失准。
    #    （2026-09-10 线上故障就是这么把排查带偏的。）
    executor_errs = re.findall(r"errorreport\.go:\d+\]\s*agent executor error:\s*(.*)", combined_text)
    if not executor_errs:
        executor_errs = [
            line
            for line in re.findall(r"errorreport\.go:\d+\]\s*(.*)", combined_text)
            if not _is_agy_startup_noise(line)
        ]
    if executor_errs:
        line = executor_errs[0].strip()
        line = re.sub(r",\s*Details:.*", "", line).strip()
        if line:
            return " ".join(line.split())

    # 3. 匹配常见 HTTP 状态码错误
    m3 = re.search(r"(Error\s*(?:529|503|500|502|504|429|400|401|403|404|408)\b[^\n]*)", combined_text)
    if m3:
        line = m3.group(1).strip()
        line = re.sub(r",\s*Details:.*", "", line).strip()
        return " ".join(line.split())

    # 4. 匹配网络层连接重置/超时/流中断
    for pattern in (
        r"Received a RST_STREAM[^\n]*",
        r"transport: error while reading[^\n]*",
        r"connection reset by peer",
        r"context deadline exceeded",
        r"broken pipe",
        r"(?:error sending request:[^\n]*unexpected EOF[^\n]*|unexpected EOF\b[^\n]*)",
    ):
        m_net = re.search(pattern, combined_text, re.IGNORECASE)
        if m_net:
            return m_net.group(0).strip()

    # 5. 从 stderr_text 中筛选有效行兜底
    if stderr_text and stderr_text.strip():
        lines = [
            line.strip()
            for line in stderr_text.strip().splitlines()
            if line.strip() and not line.lower().startswith("warning:")
        ]
        if lines:
            return lines[-1]

    return ""


# agy 自己重试时给错误加的前缀，比对日志时要先剥掉（日志里写的是
# `run.go:389] Run: attempt 1 failed (UNAVAILABLE (code 503): ...)`，
# 而 result 事件里写的是 `API error (attempt 1): UNAVAILABLE (code 503): ...`）
_AGY_ERR_PREFIX_RE = re.compile(r"^(?:api\s+)?error\s*\(attempt\s*\d+\)\s*:\s*", re.IGNORECASE)


def _error_signature_phrases(error_text: str) -> list:
    """把一条错误文案切成几段足够有辨识度的短语，用于回日志里对账。"""
    text = " ".join((error_text or "").split())
    text = _AGY_ERR_PREFIX_RE.sub("", text)
    # 剥掉 URL（避免 URL 中的 path 参数如 streamGenerateContent?alt=sse 匹配日常正常请求日志）
    text = re.sub(r"https?://\S+", " ", text)
    phrases = []
    for raw in re.split(r"[:：,，;；]", text):
        piece = raw.strip(" .()[]{}\"'")
        # 只留有实际词义的片段：纯状态码 / 单词太短的（如 "ERROR"）没有辨识度
        if len(re.sub(r"[^A-Za-z一-鿿]", "", piece)) >= 12:
            phrases.append(piece.lower())
    return phrases


def _error_seen_in_run_log(error_text: str, log_text: str) -> bool:
    """这条错误是不是真的在**本轮进程自己**的日志里出现过。

    agy CLI 的 result 事件会把 LastRunErrorDetails 里翻到的**历史** step 错误
    原样回灌（2026-09-17 实测：会话 3327763a 本轮 step 55~75 全部 DONE、本轮日志
    里一条 503 都没有，result 却回了 step 33 留下的 `API error (attempt 1):
    UNAVAILABLE (code 503)`），于是一次已经答完的任务被判成失败，还带着 dispatcher
    白白重试 3 次。真发生在本轮的 API 错误一定会在日志里留痕（`agent executor
    error:` 或 `run.go:389] Run: attempt N failed (...)`），所以「日志里查无此错」
    就是判定历史污染的通用依据——不用再靠穷举错误文案的白名单。

    判不出来时一律返回 True（当成真错误），宁可多报错也不吞掉真失败。
    """
    if not (log_text or "").strip():
        return True
    phrases = _error_signature_phrases(error_text)
    if not phrases:
        return True
    low_log = log_text.lower()
    return any(p in low_log for p in phrases)


LEAK_START_RE = re.compile(
    r"(?:(?:收到来自系统的新消息|系统通知)[：:]?\s*)?"
    r"(?:\[Message\]\s+timestamp=[^\n]+\s+sender=[^\n]+\s+(?:priority=[^\n]+\s+)?content=)?"
    r"(?:Task id \"[^\"]+\" finished with result:\s*)?"
    r"(?:Command execution finished:\s*)?"
    r"(?:(?:Exit code|The command exited with code)[\s:]*(\d+)\.?\s*)?"
    r"Output:\s*",
    re.MULTILINE | re.IGNORECASE,
)


# 只有这些才算"系统注入的回执头"的强信号。裸的 `Exit code: / Output:` 不算——
# 正常回答里讲解某条命令的输出时完全可能出现，据此截断会把用户要的正文砍掉。
_LEAK_STRONG_SIGNS = (
    "Command execution finished",
    "finished with result",
    "收到来自系统的新消息",
    "系统通知",
    "[Message] timestamp=",
    "The command exited with code",
)

# 终端日志段落的硬特征（命中任意一条即判定为 raw log）
_TERMINAL_LOG_MARKERS = (
    "[100%]",
    "passed in",
    "failed in",
    "Traceback (most recent call last)",
    "rootdir:",
    "platform ",
    "collected ",
    "warnings summary",
    "-- Docs:",
    "npm ERR!",
    "node_modules",
    "drwx",
    "-rw-",
)
_LOG_RULE_RE = re.compile(r"^[=~_]{4,}|^-{4,}", re.MULTILINE)
_MD_PREFIXES = ("- ", "* ", "+ ", "#", "> ", "1. ", "2. ", "3. ", "4. ", "5. ")


def _looks_like_terminal_log(para: str) -> bool:
    """判断一个段落是不是原始终端输出而非人话。

    宁可漏判（多留一点日志）也不能误判——误判的代价是把模型真正的结论
    整段吞掉，那比刷屏严重得多。"""
    s = para.strip()
    if not s:
        return True
    if any(mark in para for mark in _TERMINAL_LOG_MARKERS):
        return True
    if _LOG_RULE_RE.search(para):
        return True

    lines = [line.strip() for line in s.splitlines() if line.strip()]
    natural = 0
    for line in lines:
        if re.search(r"[\u4e00-\u9fff]", line):  # 含中文 → 当人话
            natural += 1
        elif line.startswith(_MD_PREFIXES):  # markdown 结构
            natural += 1
        elif re.search(r"[.!?:;]$", line) and len(line.split()) >= 3:  # 英文整句
            natural += 1
    return natural < max(1, len(lines) * 0.5)


def clean_leaked_system_output(text: str) -> str:
    """清理模型误复读的底层异步任务/系统通知回执与原始终端日志。

    常见于 agy/Gemini 等后端在收到 background task 完成通知（如
    `Command execution finished: Exit code: 0 Output: ...`）时，
    把系统注入的回调头及大段终端 log 原样复读输出的情况。

    策略是**从尾部往回保留**：模型的复读形态固定为「回执头 + raw log 在前、
    真结论在后」，所以从最后一段倒着收，遇到第一个确认是日志的段落才停手。
    早期版本靠「结论是否以某些中文词开头」的白名单定边界，白名单没命中就
    把整段正文替换成一句"后台任务已执行完成"，实测会直接吞掉用户要的答案
    （如「全部测试通过…」「我已经把三处改完了…」）。"""
    if not text:
        return ""
    m = LEAK_START_RE.search(text)
    if not m:
        return text

    header_matched = m.group(0)
    prefix = text[: m.start()].strip()
    if not any(sig in header_matched for sig in _LEAK_STRONG_SIGNS):
        # 弱信号（只有 Exit code / Output）时，仅当它就是整段开头才敢认定是泄漏；
        # 出现在正文中间的一律放过，避免误伤正常讲解。
        if prefix:
            return text

    rest = text[m.end() :]
    kept: list[str] = []
    for para in reversed(re.split(r"\n{2,}", rest)):
        if not para.strip():
            continue
        if _looks_like_terminal_log(para):
            break
        kept.append(para.strip())

    human_text = "\n\n".join(reversed(kept)).strip()
    if human_text:
        return f"{prefix}\n\n{human_text}".strip() if prefix else human_text

    exit_code = m.group(1) or "0"
    status_str = "成功" if exit_code == "0" else f"失败（退出码 {exit_code}）"
    fallback = f"后台任务已执行完成：{status_str}。"
    return f"{prefix}\n\n{fallback}".strip() if prefix else fallback


def _usage_from_result(data: dict, last_step: dict | None = None, model: str | None = None) -> dict:
    """agy 的 usage → footer 认的字段名（cache_read_tokens → cache_read_input_tokens）。

    ⚠️ **`result.usage` 是本轮所有内部模型请求的累加**，不是上下文占用。实测一轮
    7 次工具调用：8 个 agent_response 步各自 input=20310/4238/4471/…，result 的
    input_tokens=54235 正好等于这 8 个之和，cache_read_tokens=113975 也是之和。
    直接把它当上下文喂给卡片 footer，会显示成「上下文 528.7k / 1M」这种离谱数字
    （用户 2026-09-03 报的就是这个）。

    所以上下文取**最后一步**的 usage（step_update.usage，单步 input 不含
    cache_read，`total_tokens = input + output`，故上下文 ≈ input + cache_read
    + output，与 Anthropic 语义一致）；累加值另外挂 `_turn_tokens`，footer 拿它
    单独显示"本轮消耗"，不参与上下文百分比。
    """
    raw = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    ctx = last_step if isinstance(last_step, dict) and last_step else raw
    usage = {
        "input_tokens": ctx.get("input_tokens", 0),
        "output_tokens": ctx.get("output_tokens", 0),
        "cache_read_input_tokens": ctx.get("cache_read_tokens", 0),
        "_context_window": _context_window_for(model),
    }
    thinking = ctx.get("thinking_tokens") or 0
    if thinking:
        usage["thinking_tokens"] = thinking
    turn_total = sum(int(raw.get(k) or 0) for k in ("input_tokens", "cache_read_tokens", "output_tokens"))
    if turn_total:
        usage["_turn_tokens"] = turn_total
    return {k: v for k, v in usage.items() if isinstance(v, (int, float))}


async def _run_agy_once(  # noqa: C901
    message: str,
    session_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    cwd: str | None = None,
    permission_mode: str | None = None,
    on_text_chunk: Callable[[str], None] | None = None,
    on_tool_use: Callable[[str, dict], None] | None = None,
    on_process_start: Callable[[asyncio.subprocess.Process], None] | None = None,
    on_usage: Callable[[dict], None] | None = None,
    on_status: Callable[[str, str], None] | None = None,
    append_system_prompt: str | None = None,
    extra_env: dict | None = None,
    agy_bin: str | None = None,
    model_provider: str = "gemini",
    api_key: str | None = None,
    api_key_env: str | None = None,
    proxy: str | None = None,
    print_timeout: str = DEFAULT_PRINT_TIMEOUT,
    dangerously_skip_permissions: bool = True,
    idle_timeout_sec: int = IDLE_TIMEOUT,
    sentinel: str = "",
    home: str | None = None,
    adopt: dict | None = None,
    hot_extra: Callable[[], dict] | None = None,
    on_input_ready: Callable[[object], None] | None = None,
    transport: str = "",
) -> tuple[str, str | None, bool]:
    """跑一次 agy pass。返回 (full_text, conversation_id, saw_sentinel)。

    adopt：热重启接管（hot_restart.py）——挂回交接时那个托管中的 agy 进程，输出从头
    重放：旧进程处理过的那一段只恢复本函数的状态、不回调（卡片由 dispatcher 按交接包恢复）。
    hot_extra：run_agy 补进交接包的字段（第几轮自动续跑等）。
    transport：acp / print，不传就看配置（见 agy_acp.agy_transport）。acp 会回调 on_input_ready，
    拿到的 AcpRunInput 可以往跑着的任务里插话 / 打断；握手没成抛 AcpUnavailable。

    saw_sentinel：最终回答是否以独占一行的 `sentinel` 结尾。
    没开自动续跑（sentinel 为空）时恒为 False —— 这一位在老调用方那里的含义是
    used_fresh_session_fallback，而那一位对 agy 本来就恒为 False（遇到不存在的
    conversation 它会自己开新会话，不需要 runner 再补一次），所以复用不冲突。
    """
    del on_status  # agy 没有独立状态事件通道，正文/工具事件已够用

    # per-profile HOME：这个 bot 用自己那份 Google 登录（见 ensure_profile_home）
    profile_home = os.path.expanduser(home.strip()) if (home or "").strip() else ""
    mcp_config_path = profile_home_paths(profile_home)[1] if profile_home else AGY_MCP_CONFIG_PATH

    if (
        mcp_config_path not in _mcp_registered
        and (extra_env or {}).get("CC_LARK_THREAD_ID")
        and os.getenv("CC_LARK_WAKE_MCP", "1") != "0"
    ):
        try:
            if profile_home:
                ensure_cc_lark_mcp(mcp_config_path)
            else:
                ensure_cc_lark_mcp()
        except OSError as exc:
            print(f"[run_agy] cc-mcp 注册跳过: {type(exc).__name__}: {exc}", flush=True)
        _mcp_registered.add(mcp_config_path)

    restore_home_script = ""
    try:
        if profile_home:
            restore_home_script = ensure_profile_home(profile_home)
            ensure_model_provider(
                model_provider,
                os.path.join(profile_home_paths(profile_home)[0], "settings.json"),
                clear_when_empty=True,
            )
        else:
            ensure_bot_home()
            ensure_model_provider(model_provider)
    except OSError as exc:
        print(f"[run_agy] settings.json 写入跳过: {type(exc).__name__}: {exc}", flush=True)

    resolved_model, resolved_effort = _resolve_model_effort(model, effort)
    idle_limit = idle_timeout_sec if idle_timeout_sec > 0 else IDLE_TIMEOUT

    prompt = f"{append_system_prompt}\n\n{message}" if append_system_prompt else message
    permission_args = _build_permission_args(permission_mode, dangerously_skip_permissions)
    if adopt:
        acp = bool(adopt.get("acp"))
    else:
        # plan / accept-edits 要等人点头，acp 那边没验证过，留在 -p
        transport = transport or agy_transport((extra_env or {}).get("CC_LARK_PROFILE"))
        acp = transport == "acp" and permission_args == ["--dangerously-skip-permissions"]

    work_dir = cwd or os.path.expanduser("~")
    print_args = ["--output-format", "stream-json", "--print-timeout", print_timeout or DEFAULT_PRINT_TIMEOUT]
    cmd = [
        resolve_agy_bin(agy_bin),
        *(["acp"] if acp else print_args),
        # ⚠️ 必须显式把 cwd 加进 workspace：只靠进程 cwd 的话 agy 会把 run_command
        # 扔进 ~/.gemini/antigravity-cli/brain/<id>/scratch 里跑，而且读工作目录外
        # 的文件会被 permission check 拒掉。加了 --add-dir 之后 pwd 才是 cwd。
        "--add-dir",
        work_dir,
    ]
    cmd += permission_args
    if not acp:  # acp 的会话、模型都在握手里给
        if session_id:
            cmd += ["--conversation", session_id]
        if resolved_model:
            cmd += ["--model", resolved_model]
        if resolved_effort:
            cmd += ["--effort", resolved_effort]

    start_wall_time = time.time()
    log_dir = os.path.join(AGY_HOME, "log")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        pass
    run_log_file = os.path.join(log_dir, f"run-{int(start_wall_time)}-{uuid.uuid4().hex[:6]}.log")
    cmd += ["--log-file", run_log_file]

    if not acp:
        # -p 吃紧随其后的那个 token，所以 prompt 必须是最后一段
        cmd += ["-p", _truncate_prompt(prompt)]

    env = child_env()
    # 别让 bot spawn 出来的 agent 被 session-mirror hook 镜像回 Lark
    env["CC_LARK_MIRROR_OFF"] = "1"
    # profile 指定了自己的 HOME：agy 用那里的登录，它起的 bash 由 BASH_ENV 还原真 HOME。
    if profile_home:
        env["HOME"] = profile_home
        if restore_home_script:
            env["BASH_ENV"] = restore_home_script
    # 走 bot 专用 HOME，别动用户手动登录的 ~/.gemini（见文件头 AGY_BOT_HOME）。
    # 但 provider 为空 = 要走 OAuth，而 OAuth 凭证绑 HOME、keychain 不共享，
    # 隔离 HOME 里必然未登录 → 会卡 60s 等授权再失败。这种组合直接退回真 HOME。
    elif AGY_BOT_HOME:
        if (model_provider or "").strip():
            env["HOME"] = AGY_BOT_HOME
        else:
            print(
                "[run_agy] AGY_MODEL_PROVIDER 为空（走 OAuth），忽略 AGY_BOT_HOME "
                "隔离并共用 ~/.gemini —— 隔离 HOME 里没有 OAuth 凭证",
                flush=True,
            )
    # API key 只在 provider 非空（= 真要走 API key 通道）时注入，与上面
    # AGY_BOT_HOME 那支保持同一条闸门：provider 为空就是走 OAuth，此时注入
    # GEMINI_API_KEY 用不上，只会让排查时误以为在跑 API key 模式。
    # （注：注入 key 本身并不会导致 400 User location —— 2026-09-10 实测带与
    # 不带 key 的失败率同为约五成，那个 400 的成因见文件尾部长注释。）
    if api_key:
        if (model_provider or "").strip():
            env[(api_key_env or "GEMINI_API_KEY").strip() or "GEMINI_API_KEY"] = api_key
        else:
            print(
                "[run_agy] AGY_MODEL_PROVIDER 为空（走 OAuth），忽略 AGY_API_KEY "
                "—— 注入 API key 会被 executor 抢用并触发 400 User location",
                flush=True,
            )
    if proxy:
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            env[key] = proxy
        # cc_mcp_server 要回连 bot 的 control API（127.0.0.1:9982），别走代理
        no_proxy = "127.0.0.1,localhost,::1"
        env["NO_PROXY"] = no_proxy
        env["no_proxy"] = no_proxy
    if extra_env:
        env.update(extra_env)

    import run_host

    if adopt:
        proc = await run_host.attach(adopt["host_dir"], "agy")
        mute_until = int(adopt.get("offset") or 0)
        start_wall_time = float(adopt.get("start_wall_time") or start_wall_time)
        run_log_file = adopt.get("run_log_file") or run_log_file
    else:
        proc = await _spawn_agy_proc(cmd, work_dir, env, stdin=acp)
        mute_until = 0
    hosted = isinstance(proc, run_host.HostedProcess)
    await _fire_callback(on_process_start, proc)

    run_input: AcpRunInput | None = None
    stream: Any = proc.stdout
    if acp:
        if adopt:
            run_input = AcpRunInput.from_state(proc, adopt["acp"])
        else:
            tiers = [f"{resolved_model}-{resolved_effort}"] if resolved_model and resolved_effort else []
            run_input = AcpRunInput(
                proc, prompt=prompt, cwd=work_dir, session_id=session_id, models=[*tiers, resolved_model]
            )
        stream = AcpReader(proc, run_input, mute_until)
        await _fire_callback(on_input_ready, run_input)
        if not adopt:
            run_input.begin()

    full_text = ""
    new_session_id = session_id
    error_detail = ""
    last_step_usage: dict = {}
    reported_tools: dict[int, str] = {}  # step_index → 已上报过的最后状态
    current_turn_has_error_step = False
    last_agent_response_done = False
    is_stale_history_error = False
    turn_completed_clean = False
    status = ""
    resp_str = ""
    result_seen = False
    err_str = ""
    current_step_index: int | None = None
    current_step_text: str = ""
    current_step_is_leaked: bool = False
    saw_sentinel = False
    last_response_text = ""
    sentinel_tail = ""  # 攒着的、有可能是完成标记前半截的流式尾巴

    idle_seconds = 0
    loop = asyncio.get_event_loop()
    start_time = loop.time()
    if adopt:
        start_time -= float(adopt.get("elapsed") or 0)
    wall_clock_limit = resolve_claude_wall_clock_limit(extra_env)
    muted = False

    async def _emit(cb, *args):
        if not muted:
            await _fire_callback(cb, *args)

    # 读流循环停在 readline 上（上一行的回调都做完了）才是交接安全点，见 claude_runner
    at_rest = [False]

    def _hot_snapshot() -> dict | None:
        if not at_rest[0] or proc.stdout.offset < mute_until:
            return None  # 正在处理某一行 / 接管后还在重放旧输出
        if run_input is not None and (run_input.busy or stream.pending):
            return None
        snap = {
            "kind": "agy",
            "host_dir": proc.dir,
            "offset": proc.stdout.offset,
            "start_wall_time": start_wall_time,
            "run_log_file": run_log_file,
            "session_id": new_session_id or session_id or "",
            "elapsed": loop.time() - start_time,
        }
        if run_input is not None:
            snap["acp"] = run_input.to_state()
        if hot_extra is not None:
            snap.update(hot_extra() or {})
        return snap

    if hosted:
        proc.hot_snapshot = _hot_snapshot

    try:
        while True:
            if wall_clock_limit > 0 and loop.time() - start_time >= wall_clock_limit:
                proc.kill()
                await proc.wait()
                raise RuntimeError(f"agy 单轮执行超过 wall-clock 最终上限（{int(wall_clock_limit)}秒），已终止进程。")

            try:
                at_rest[0] = True
                try:
                    raw_line = await asyncio.wait_for(stream.readline(), timeout=_CHECK_INTERVAL)
                finally:
                    at_rest[0] = False
                idle_seconds = 0
            except TimeoutError:
                idle_seconds += _CHECK_INTERVAL
                has_kids = _has_children(proc.pid)
                threshold = STUCK_CHILD_TIMEOUT if has_kids else idle_limit
                if idle_seconds >= threshold:
                    proc.kill()
                    await proc.wait()
                    if has_kids:
                        raise RuntimeError(
                            f"agy 执行超时（{threshold}秒有子进程但 agy 端无任何新输出），已终止进程。"
                            f"常见原因：tail -f / watch / npm run dev 等永不退出的阻塞命令。"
                        ) from None
                    raise RuntimeError(f"agy 执行超时（{threshold}秒无输出且无活跃子进程），已终止进程") from None
                continue

            if not raw_line:  # EOF
                break

            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            # 热重启接管：旧进程处理过的输出只恢复状态，不回调
            muted = bool(mute_until) and getattr(proc.stdout, "offset", 0) <= mute_until

            event = data.get("event")

            if event == "init":
                sid = data.get("conversation_id")
                if sid:
                    new_session_id = sid

            elif event == "step_update":
                step = data.get("step_update") or {}
                sid = step.get("conversation_id")
                if sid:
                    new_session_id = sid
                step_type = step.get("step_type")
                state = str(step.get("state") or "").upper()
                idx = step.get("step_index")

                # step 边界重置抑制状态。除了 step_index 变化，DONE/ERROR 收尾也重置：
                # 万一某次事件流没带 step_index（idx 恒为 None），仅靠前者会让抑制
                # 标记一旦置位就再也不复位，后续真回答的流式推送会被永久吞掉。
                if idx != current_step_index:
                    current_step_index = idx
                    current_step_text = ""
                    current_step_is_leaked = False
                    # 上一步攒着的疑似标记前缀到此为止不可能再拼成完整标记了，放行
                    if sentinel_tail:
                        await _emit(on_text_chunk, sentinel_tail)
                        sentinel_tail = ""
                elif step_type == "agent_response" and state in ("DONE", "ERROR") and not step.get("text_delta"):
                    # 仅在收尾事件不再携带正文时复位，免得把 DONE 帧自带的泄漏尾巴放出去
                    current_step_text = ""
                    current_step_is_leaked = False

                if state == "ERROR" and step_type != "tool":
                    current_turn_has_error_step = True

                if step_type == "agent_response":
                    if state == "DONE":
                        last_agent_response_done = True
                    # 每个 agent_response 步都带自己那次请求的 usage —— 最后一步的
                    # 就是本轮真实的上下文占用（result.usage 是全部步骤的累加，见
                    # _usage_from_result 的说明）。
                    step_usage = step.get("usage")
                    if isinstance(step_usage, dict) and step_usage:
                        last_step_usage = step_usage
                    chunk = step.get("text_delta") or ""
                    if chunk:
                        full_text += chunk
                        current_step_text += chunk
                        last_response_text = current_step_text
                        if not current_step_is_leaked:
                            stripped_step = current_step_text.strip()
                            if any(
                                stripped_step.startswith(prefix)
                                for prefix in (
                                    "收到来自系统的新消息",
                                    "Command execution finished:",
                                    'Task id "',
                                    "[Message] timestamp=",
                                )
                            ):
                                current_step_is_leaked = True
                        if not current_step_is_leaked:
                            # 完成标记会被拆成多个 token 吐出来，不能对单个 delta 直接
                            # replace —— 尾巴像标记前缀就先攒着（见 split_sentinel）。
                            emit, sentinel_tail, _ = split_sentinel(sentinel_tail + chunk, sentinel)
                            if emit:
                                await _emit(on_text_chunk, emit)

                elif step_type == "tool":
                    info = step.get("tool_info") or {}
                    name = step.get("tool_name") or info.get("name") or ""
                    idx = step.get("step_index")
                    state = str(step.get("state") or "").upper()
                    # 每个工具上报两次：ACTIVE（开始，带真实入参）+ DONE/ERROR（收尾，
                    # 多带一个 _agy_state 让卡片把 🔧 换成 ✅/❌）。同一 step_index 的
                    # 同一状态只报一次——agy 会重复推同状态的 step_update。
                    if name and state in ("ACTIVE", "DONE", "ERROR") and reported_tools.get(idx) != state:
                        reported_tools[idx] = state
                        raw = info.get("parameters")
                        params = dict(raw) if isinstance(raw, dict) else {}
                        if state != "ACTIVE":
                            params["_agy_state"] = state
                        await _emit(on_tool_use, name, params)

            elif event == "result":
                result_seen = True
                result = data.get("result") or {}
                sid = result.get("conversation_id")
                if sid:
                    new_session_id = sid
                status = str(result.get("status") or "").upper()
                resp_str = str(result.get("response") or "")
                err_str = str(result.get("error") or "")
                # 只有在非 SUCCESS、或 error 字段显式报错、或 response 纯粹是一句简短的错误模版时，才视为中断/崩溃。
                # 避免用户询问该报错时，模型的正常技术分析回答（status=SUCCESS 且长文本）因正文中提及该报错短语而被误伤。
                resp_clean = resp_str.strip().lower()
                is_stream_interrupted = "stream was interrupted" in err_str.lower() or (
                    "stream was interrupted" in resp_clean and (status != "SUCCESS" or len(resp_clean) < 150)
                )
                is_exec_terminated = "execution terminated due to error" in err_str.lower() or (
                    "execution terminated due to error" in resp_clean and (status != "SUCCESS" or len(resp_clean) < 150)
                )

                # 判定是否为 agy CLI LastRunErrorDetails 扫描整个历史 steps 造成的旧错误污染 (stale error contamination)
                is_stale_template = any(
                    tpl in (err_str or resp_str).lower()
                    for tpl in (
                        "stream was interrupted",
                        "execution terminated due to error",
                        "user location is not supported",
                    )
                )
                # 「本轮干干净净地跑完了」：没有任何非工具 step 报错，且回答已完整生成。
                # 这是后面两条净化通道（已知污染模版 / 日志查无此错）共同的前置条件。
                turn_completed_clean = not current_turn_has_error_step and (
                    last_agent_response_done or bool(resp_str.strip()) or bool(full_text.strip())
                )
                # acp 的报错是这一轮当场吐出来的，没有翻历史这回事
                turn_completed_clean = turn_completed_clean and run_input is None
                is_stale_history_error = is_stale_template and turn_completed_clean

                if (status and status != "SUCCESS") or is_stream_interrupted or is_exec_terminated:
                    error_detail = result.get("error") or result.get("response") or status
                final_text = result.get("response") or ""
                if final_text:
                    full_text = final_text
                full_text = clean_leaked_system_output(full_text)
                usage = _usage_from_result(result, last_step_usage, resolved_model)
                if usage:
                    await _emit(on_usage, usage)
    except BaseException:
        if run_input is not None:
            run_input.close()
        if hosted:
            proc.hot_snapshot = None
            run_host.cleanup_later(proc)
        elif run_input is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        raise
    if hosted:
        proc.hot_snapshot = None

    # 流结束了，攒着的尾巴不可能再拼成完整标记，放行
    if sentinel_tail:
        await _fire_callback(on_text_chunk, sentinel_tail)
        sentinel_tail = ""

    # result.response 会整段覆盖 full_text，标记只能在这里统一剥（流式那条通道
    # 是另一份缓冲，两边都要剥）。
    # Intermediate progress and quoted markers must not complete the task.
    # result.response is authoritative when present; otherwise use only the
    # last response step, not the concatenation of every intermediate response.
    saw_sentinel = has_final_sentinel(resp_str if result_seen else last_response_text, sentinel)
    if sentinel and sentinel in full_text:
        full_text = full_text.replace(sentinel, "").strip()

    stderr_output = await proc.stderr.read()
    await proc.wait()
    stderr_text = stderr_output.decode("utf-8", errors="replace").strip()
    if hosted:
        proc.cleanup()

    # 尝试从专属运行日志或 stderr 中提取底层的真实报错
    raw_error = _extract_agy_log_error(run_log_file, after_ts=start_wall_time, stderr_text=stderr_text)

    # 泛化的历史污染判定：本轮跑得干干净净、日志里却查无此错 → 这条错误不是本轮
    # 发生的，只能是 agy 从历史 steps 里翻出来回灌的（见 _error_seen_in_run_log）。
    # 靠日志对账而不是穷举文案，新冒出来的污染文案（如 503 No capacity）也能拦住。
    if error_detail and not is_stale_history_error and turn_completed_clean:
        run_log_text = _read_agy_log_text(run_log_file, after_ts=start_wall_time, stderr_text=stderr_text)
        if not _error_seen_in_run_log(str(error_detail), run_log_text):
            is_stale_history_error = True

    # 历史错误污染防护：若报错属于已知的 agy CLI 历史倒序扫描污染模版，
    # 且本轮没有任何 step 报错、回答已完整生成（last_agent_response_done 或 full_text/resp_str 非空），
    # 则该错误纯属历史幽灵干扰（即使退出码非 0，只要回答完整且无 step 报错，通常只是 LSP shutdown timeout），予以忽略并正常采纳回答。
    if error_detail and is_stale_history_error:
        clean_text = (full_text or resp_str).strip()
        if clean_text:
            print(
                f"[run_agy] 忽略 agy 历史步骤旧错误污染: status={status}, error={err_str}, "
                f"本轮回答已正常完成 (len={len(clean_text)}) 且 exit_code={proc.returncode}",
                flush=True,
            )
            error_detail = ""
            if not full_text:
                full_text = clean_leaked_system_output(resp_str)

    if status == "INCOMPLETE":
        raise IncompleteTaskError(err_str, new_session_id)

    if error_detail or (proc.returncode != 0 and not full_text):
        if not error_detail and proc.returncode != 0:
            error_detail = f"agy exited with code {proc.returncode}: {stderr_text or 'no stderr'}"

        if raw_error and raw_error not in str(error_detail):
            error_detail = f"{error_detail} (上游原始错误: {raw_error})"
        elif "stream was interrupted" in str(error_detail).lower() and not raw_error:
            error_detail = f"{error_detail} (上游连接流式中断，常见于网络抖动、模型服务端超时或会话历史过长)"

        verify_hint = account_verification_hint(f"{error_detail}\n{stderr_text}")
        if verify_hint:
            error_detail = f"{error_detail}\n{verify_hint}"

        exc = RuntimeError(f"agy 执行出错：{error_detail}")
        exc.cc_session_id = new_session_id
        exc.cc_retryable_resume = not verify_hint and not is_fatal_error_text(str(error_detail))
        if run_log_file and os.path.exists(run_log_file):
            print(f"[run_agy] 出错日志已保留: {run_log_file}", flush=True)
        raise exc

    if proc.returncode != 0:
        if run_log_file and os.path.exists(run_log_file):
            try:
                os.unlink(run_log_file)
            except OSError:
                pass
        return clean_leaked_system_output(full_text).strip(), new_session_id, saw_sentinel

    # 成功执行且无错误，清理当前轮的独立临时日志
    if run_log_file and os.path.exists(run_log_file):
        try:
            os.unlink(run_log_file)
        except OSError:
            pass

    return clean_leaked_system_output(full_text).strip(), new_session_id, saw_sentinel


# ── Antigravity 后端的间歇性抽风 ────────────────────────────────────────
# agy 打的是 `daily-cloudcode-pa.googleapis.com`（Google 内部 daily 环境），
# 会**随机**对约半数请求回 400 FAILED_PRECONDITION
# `User location is not supported for the API use.`
# 这句文案具有强误导性：2026-09-10 实测同一时刻、同一出口（日本 IEPL，IP 稳定
# 不变）——
#   · 直连 Gemini API 的 generateContent 探针 6/6 全通  → 出口地区没问题
#   · agy /usage 显示 Weekly 89% / 5h 82%              → 额度没问题
#   · 日志里 OAuth 明确 authenticated 成功              → 鉴权没问题
#   · 换节点（日本Z02，另一 IP）同样约半数失败          → 不是单个 IP 被拉黑
# 也就是说它既不是地区、也不是额度或鉴权问题，是上游自己在抖，本机无法根治。
#
# 它是**独立随机事件**，所以正确的应对是「立刻重试」而不是退避等待：dispatcher
# 那套 10s/30s/60s 的 stall 冷却是为限流设计的，对这里既没用又白等 100 秒，而且
# 只有 3 次预算（半数失败率下有 ~12% 概率整轮打死，用户看到的就是这个）。
# 这里在 runner 内部就地快速重试，不消耗 dispatcher 的 stall 预算。
_AGY_FLAKY_MARKERS = ("user location is not supported",)
_AGY_FLAKY_RETRY_MAX_DEFAULT = 4
_AGY_FLAKY_RETRY_DELAY = 2.0


def is_flaky_upstream_error(text: str) -> bool:
    """是否属于「上游随机抽风、原地重试大概率就好」的错误。"""
    low = (text or "").lower()
    return any(m in low for m in _AGY_FLAKY_MARKERS)


async def _spawn_agy_proc(cmd: list, work_dir: str, env: dict, stdin: bool = False):
    """起 agy：默认经托管壳（热重启时不停，见 run_host.py），壳起不来就直接起。"""
    import run_host

    if run_host.enabled("agy"):
        try:
            return await run_host.spawn(cmd, cwd=work_dir, env=env, kind="agy", stdin=stdin)
        except Exception as e:
            print(f"[run_agy] 托管壳没起来，直接起进程: {type(e).__name__}: {e}", flush=True)
    return await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=work_dir,
        env=env,
        limit=10 * 1024 * 1024,
        # 与其它后端一致：独立进程组，/stop 时 killpg 不会误伤 main.py
        start_new_session=True,
    )


async def _run_agy_pass(**kwargs):
    """_run_agy_once + 针对上游随机抽风的就地快速重试。

    只对 is_flaky_upstream_error 命中的错误重试，其余错误（认证 / 额度 / 参数
    错等）原样抛出，交回 dispatcher 走它自己的续跑或错误卡逻辑。

    acp 握手没成（AcpUnavailable）时任务还没发出去，直接改用 `-p` 重来。
    """
    max_retry = _env_int_agy("AGY_FLAKY_RETRY_MAX", _AGY_FLAKY_RETRY_MAX_DEFAULT)
    attempt = 0
    outer_on_input_ready = kwargs.pop("on_input_ready", None)
    inputs: list = []

    async def _track_input(run_input):
        inputs[:] = [run_input]
        await _fire_callback(outer_on_input_ready, run_input)

    def _carry_over() -> None:
        """上一个进程没来得及看的插话，跟着重来的那次一起说。"""
        for text in inputs[0].undelivered() if inputs else ():
            kwargs["message"] = f"{kwargs['message']}\n\n{text}"
        inputs.clear()

    kwargs["on_input_ready"] = _track_input
    while True:
        try:
            return await _run_agy_once(**kwargs)
        except AcpUnavailable as exc:
            print(f"[run_agy] acp 用不了，这一轮改走 -p: {exc}", flush=True)
            kwargs["transport"] = "print"
            _carry_over()
        except RuntimeError as exc:
            if attempt >= max_retry or not is_flaky_upstream_error(str(exc)):
                raise
            attempt += 1
            kwargs.pop("adopt", None)  # 接管的那个进程已经跑完了，重试要起新进程
            _carry_over()
            # 上一次可能已经建好 conversation 并写入了用户消息，续用同一个会话
            # 重试，避免丢掉本轮之前的上下文（新开会话等于把历史扔了）。
            resumed = getattr(exc, "cc_session_id", None)
            if resumed:
                kwargs["session_id"] = resumed
            print(
                f"[run_agy] 上游随机抽风（400 User location，非真地区问题），就地重试 {attempt}/{max_retry}", flush=True
            )
            await asyncio.sleep(_AGY_FLAKY_RETRY_DELAY)


def _env_int_agy(name: str, default: int) -> int:
    try:
        v = int(os.getenv(name, "").strip())
    except (TypeError, ValueError):
        return default
    return v if v >= 0 else default


# ── 自动续跑（agy 后端"做到一半就停"的治本） ────────────────────────────
# `agy -p` 和 `codex exec` 一样，一次调用只跑一段有界的 agentic pass：gemini 做完
# 一段活、吐一句"当前正在…，完成后向您汇报"，进程 rc=0 退出，turn 就结束了。
# 2026-09-21 实测（SGB 开户回执那条 thread）：模型连续两轮都停在"正在准备下发…"，
# 还顺手给自己排了 10 分钟后的 wake 当"续跑"用，于是每 10 分钟复述一遍同样的计划。
# 根因不是错误处理，而是**最终态判据**——runner 只看得到"进程正常退出 + result
# .status=SUCCESS"，而这两样在"只说不做"时同样成立。真正知道整件事有没有干完的
# 只有模型自己，所以这里照搬 codex 那套：给它一个只在全部完成时才输出的标记，
# 没吐标记就 --conversation 续同一会话催它继续，直到吐标记 / 触顶。
_AGY_MAX_CONTINUE_DEFAULT = 6
_AGY_CONTINUE_BUDGET_SEC_DEFAULT = 2400.0


def _auto_continue_enabled(extra_env: dict | None) -> bool:
    """全局 AGY_AUTO_CONTINUE（默认开）；<PROFILE>_AGY_AUTO_CONTINUE 可 per-profile 覆盖。"""

    def _truthy(v: str) -> bool:
        return (v or "").strip().lower() not in ("0", "false", "no", "off")

    profile = ((extra_env or {}).get("CC_LARK_PROFILE") or "").strip().upper()
    if profile:
        override = os.getenv(f"{profile}_AGY_AUTO_CONTINUE")
        if override is not None:
            return _truthy(override)
    return _truthy(os.getenv("AGY_AUTO_CONTINUE", "1"))


def _max_continue_passes() -> int:
    return _env_int_agy("AGY_MAX_CONTINUE", _AGY_MAX_CONTINUE_DEFAULT)


def _continue_budget_sec() -> float:
    try:
        return max(0.0, float(os.getenv("AGY_CONTINUE_BUDGET_SEC", "").strip()))
    except (TypeError, ValueError):
        return _AGY_CONTINUE_BUDGET_SEC_DEFAULT


async def run_agy(**kwargs):
    """agy 后端入口。默认在内部自动续跑，直到模型宣告整件任务完成或触顶。

    循环里每一轮都是完整的 `_run_agy_pass`（含上游抽风的就地重试），resume 同一
    conversation，直到：① 模型输出完成标记；② 轮数达到 AGY_MAX_CONTINUE；
    ③ 累计墙钟超过 AGY_CONTINUE_BUDGET_SEC；④ /stop。关掉自动续跑
    （AGY_AUTO_CONTINUE=0 或 <PROFILE>_AGY_AUTO_CONTINUE=0）退回单轮老行为。
    流式回调、session、usage 逐轮透传，最终返回最后一轮的干净文本（已剥标记）。
    """
    should_stop = kwargs.pop("should_stop", None)
    extra_env = kwargs.get("extra_env")
    # 热重启接管：交接包里带着交接时跑到第几轮自动续跑
    adopt = kwargs.pop("adopt", None)

    # 记住每一轮的进程句柄：某轮被 /stop、/restart 杀掉时 returncode 会变负，
    # 必须立刻停循环，否则用户已经叫停了还会再 spawn 一个 agy。
    _last_proc: dict[str, Any] = {"p": None}
    outer_on_process_start = kwargs.pop("on_process_start", None)

    async def _track_start(proc):
        _last_proc["p"] = proc
        await _fire_callback(outer_on_process_start, proc)

    kwargs["on_process_start"] = _track_start

    def _stop_requested() -> bool:
        rc = getattr(_last_proc.get("p"), "returncode", None)
        if isinstance(rc, int) and rc < 0:
            return True
        if should_stop is None:
            return False
        try:
            return bool(should_stop())
        except Exception:
            # 外部取消探针不该让 runner 自己崩；进程信号仍是第二道兜底。
            return False

    if _stop_requested():
        return "", kwargs.get("session_id"), False

    if not _auto_continue_enabled(extra_env):
        # 不注入续跑提示，但仍剥掉标记（老会话会惯性吐 ⟦CC_TASK_DONE⟧）。
        if adopt:
            kwargs["adopt"] = adopt
        text, sid, _ = await _run_agy_pass(sentinel=DONE_SENTINEL, **kwargs)
        return text, sid, False

    message = kwargs.pop("message")
    append_system_prompt = kwargs.pop("append_system_prompt", None)
    on_text_chunk = kwargs.get("on_text_chunk")
    sess = kwargs.pop("session_id", None)

    sentinel = DONE_SENTINEL
    hint = CONTINUE_SYSTEM_HINT.format(sentinel=sentinel)
    first_sys = f"{append_system_prompt}\n\n{hint}".strip() if append_system_prompt else hint

    started = time.monotonic()
    budget = _continue_budget_sec()
    max_passes = _max_continue_passes()
    final_text = ""
    session_out: str | None = None
    first_idx = 0
    if adopt:
        first_idx = max(0, int(adopt.get("pass_idx") or 0))
        sess = adopt.get("sess") or adopt.get("session_id") or sess
        session_out = sess or None
        started -= float(adopt.get("pass_elapsed") or 0)

    for pass_idx in range(first_idx, max_passes + 1):
        # /stop 可能正落在两个 pass 之间，此时上一进程已经 rc=0，
        # 光看负 returncode 推断不出取消，必须先读显式状态。
        if _stop_requested():
            break
        if adopt is not None:
            prompt, sysp = message, None  # 接管：进程早就起了，这两个用不上
        elif pass_idx == 0:
            prompt, sysp = message, first_sys
        else:
            prompt, sysp = CONTINUE_NUDGE.format(sentinel=sentinel), None
            # 打一条带编号的分界符，让用户一眼看出这是【本轮内的自动续跑】把同一
            # 任务往前推（同一 conversation），不是外层又触发了一个新任务。
            await _fire_callback(on_text_chunk, f"\n\n━━━━━━━ 🔁 自动续跑 · 第 {pass_idx + 1} 轮 ━━━━━━━\n\n")
            # 上面的异步回调会让出事件循环，/stop 可能正好在这期间到达。
            if _stop_requested():
                break

        pass_kwargs = dict(kwargs)
        if adopt is not None:
            pass_kwargs["adopt"] = adopt
            adopt = None
        final_text, sid, done = await _run_agy_pass(
            message=prompt,
            session_id=sess,
            append_system_prompt=sysp,
            sentinel=sentinel,
            hot_extra=lambda pass_idx=pass_idx, sess=sess, started=started: {
                "pass_idx": pass_idx,
                "sess": sess or "",
                "pass_elapsed": time.monotonic() - started,
            },
            **pass_kwargs,
        )
        if sid:
            session_out = sess = sid  # CLI may replace an expired conversation.

        if done or _stop_requested():
            break
        if time.monotonic() - started >= budget:
            raise IncompleteTaskError(f"自动续跑已达到时间上限（{budget:g} 秒），尚未确认任务完成。", sess)
        if pass_idx == max_passes:
            raise IncompleteTaskError(f"自动续跑已达到次数上限（{max_passes} 次），尚未确认任务完成。", sess)
        if not sess:
            raise IncompleteTaskError("任务尚未完成，且未取得可恢复的会话；已停止以避免重复执行。", None)

    return final_text, session_out, False
