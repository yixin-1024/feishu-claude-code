"""
斜杠命令解析与处理。
返回要发送给用户的回复文本。
"""

import asyncio
import glob
import json
import math
import os
import re
import select
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime

import group_allowlist
import user_acl
from agy_runner import AGY_EFFORT_LEVELS, resolve_agy_bin
from bg_tasks import spawn
from bot_config import CLAUDE_CLI, CLAUDE_EFFORT_LEVELS, CODEX_EFFORT_LEVELS, DEFAULT_CWD, load_claude_extra_env
from grok_runner import GROK_EFFORT_LEVELS
from kiro_runner import KIRO_EFFORT_LEVELS
from pi_runner import model_buttons as pi_model_buttons
from qoder_runner import QODER_EFFORT_LEVELS
from run_control import RUN_GATE
from session_store import SessionStore, _find_session_file, scan_cli_sessions

PLUGINS_DIR = os.path.expanduser("~/.claude/plugins")


VALID_MODES = {
    "default": "每次工具调用需确认",
    "acceptEdits": "自动接受文件编辑，其余需确认",
    "plan": "只规划不执行工具",
    "bypassPermissions": "全部自动执行（无确认）",
    "dontAsk": "全部自动执行（静默）",
}

MODE_ALIASES = {"bypass": "bypassPermissions", "accept": "acceptEdits", "auto": "bypassPermissions"}

MODEL_ALIASES = {
    # Claude 系：直接用 CLI 自带的「系列最新」别名（`claude --model` 认
    # sonnet / opus / haiku / fable / best / sonnet[1m] / opus[1m] /
    # fable[1m] / opusplan），出新版自动跟上，不用改这张表。
    # 想钉死具体版本用下面的 opus5 / opus-4-8 之类。
    "fable": "fable[1m]",
    "opus": "opus[1m]",
    "sonnet": "sonnet[1m]",
    "haiku": "haiku",  # haiku 只有 200K，没有 [1m] 变体
    "opusplan": "opusplan",
    "best": "best",
    "opus5": "claude-opus-5[1m]",
    "opus-4-8": "claude-opus-4-8[1m]",
    "opus4.8": "claude-opus-4-8[1m]",
    "sonnet5": "claude-sonnet-5[1m]",
    "sonnet-5": "claude-sonnet-5[1m]",
    "sonnet-4-6": "claude-sonnet-4-6",
    "sonnet4.6": "claude-sonnet-4-6",
    # Codex：/model 卡片的按钮直接用模型 id（照 codex 的模型目录生成，见 _codex_model_buttons），
    # 这两个是老习惯/老派活参数里的叫法，指向当前最强的 Astra
    "codex": "gpt-6.3-astra",
    "codex-max": "gpt-6.3-astra",
    "gemini": "google/gemini-3.8-flash",
    "gemini38": "google/gemini-3.8-flash",
    "gemini-3.8-flash": "google/gemini-3.8-flash",
    "g38": "google/gemini-3.8-flash",
    "flash38": "google/gemini-3.8-flash",
    "gemini37": "google/gemini-3.7-flash",
    "gemini-3.7-flash": "google/gemini-3.7-flash",
    "gemini36": "google/gemini-3.6-flash",
    "gemini-3.6-flash": "google/gemini-3.6-flash",
    "gemini35": "google/gemini-3.5-flash",
    "gemini-3.5-flash": "google/gemini-3.5-flash",
    "gemini-pro-ct-31": "google/gemini-3.1-pro-preview-customtools",
    "gemini-pro": "google/gemini-3.1-pro-preview",
    "customtools": "google/gemini-3.1-pro-preview-customtools",
    "gemini-ct": "google/gemini-3.1-pro-preview-customtools",
    "gemini-pro-ct": "google/gemini-3.1-pro-preview-customtools",
    "ct": "google/gemini-3.1-pro-preview-customtools",
    "gemini31": "google/gemini-3.1-pro-preview",
    "gemini31pro": "google/gemini-3.1-pro-preview",
    "gemini-3.1-pro": "google/gemini-3.1-pro-preview",
    "g31": "google/gemini-3.1-pro-preview",
    "gemini3": "google/gemini-3-pro-preview",
    "gemini3pro": "google/gemini-3-pro-preview",
    "gemini-3-pro": "google/gemini-3-pro-preview",
    "g3": "google/gemini-3-pro-preview",
    "gemini25pro": "google/gemini-2.5-pro",
    "gemini-2.5-pro": "google/gemini-2.5-pro",
    "gemini-flash": "google/gemini-2.5-flash",
    "gemini25flash": "google/gemini-2.5-flash",
    "gemini-2.5-flash": "google/gemini-2.5-flash",
    "flash": "google/gemini-3.8-flash",
    # MiMo Code（quotio 本地 OpenAI 兼容中转）
    "mimo": "quotio/claude-opus-4-8",
    "mimo-opus": "quotio/claude-opus-4-8",
    "mimo-sonnet": "quotio/claude-sonnet-4-6",
    # Grok CLI（grok 只是 harness，模型取 ~/.grok/config.toml 的 [model.<name>]）
    "grok": "wow-gpt",
    "wow-gpt": "wow-gpt",
    "wow-glm": "wow-glm",
    "wow-deepseek": "wow-deepseek",
    "wow-kimi": "wow-kimi",
    # Apache Maka（模型 id 取 maka 连接目录里 enabled 的那些）
    "maka": "deepseek-v4-flash",
    "maka-free": "nemotron-3-ultra-free",
    "maka-deepseek": "deepseek-v4-flash",
    "maka-deepseek-pro": "deepseek-v4-pro",
    # Antigravity CLI（agy）：Gemini 官方 harness，档位由 /effort 单独给
    "agy": "gemini-3.8-flash",
    "agy-flash": "gemini-3.8-flash",
    "agy-38": "gemini-3.8-flash",
    "agy-37": "gemini-3.7-flash",
    "agy-36": "gemini-3.6-flash",
    # 3.1 Pro 只有 high/low 两档（没有 medium），直接钉带档位的 id，
    # 免得裸名 + /effort medium 被 agy 判成 invalid model selection
    "agy-pro": "gemini-3.1-pro-high",
    "agy-pro-low": "gemini-3.1-pro-low",
    # Gemini 4（agy 1.5.8 起内置，Neon 1.5.12 起）。只在 API key 通道可用——
    # 订阅 OAuth 的 `agy models` 里没有它们；Argon / Carbon 还要求 key 所在项目
    # 开了计费（免费档配额是 0，直接 429），Hydrogen 免费档能跑。
    # Hydrogen / Neon 多一档 xhigh。
    "agy-neon": "gemini-4-neon",
    "agy-hydrogen": "gemini-4-hydrogen",
    "agy-carbon": "gemini-4-carbon",
    "agy-argon": "gemini-4-argon",
    # agy 内置的第三方模型：走 "Claude and GPT models" 配额池（与 Gemini 池
    # 独立计量），且**都不接受 /effort**——见 agy_runner._MODELS_WITHOUT_EFFORT。
    # 必须用 agy- 前缀的别名，不能复用 opus/sonnet：那两个是 Claude Code 的模型，
    # agy 里并不存在。
    "agy-opus": "claude-opus-4-6-thinking",
    "agy-sonnet": "claude-sonnet-4-6",
    "agy-gpt": "gpt-oss-120b-medium",
    # Qoder CLI（qodercli）：档位 + 它托管的具体模型，名字照 `qodercli --list-models`
    # （1.1.67 / 11-22）。/model 卡片的按钮直接用 CLI 实时表里的原名，这些只是好敲的简称；
    # 上新下架后简称指向的名字没了，/model 会拒绝并列出现有的。
    "qoder": "Auto",
    "qoder-auto": "Auto",
    "qoder-ultimate": "Ultimate",
    "qoder-efficient": "Efficient",
    "qoder-sonus": "Sonus",
    "qoder-cantus": "Cantus",
    "qoder-qwen": "Qwen4-Max",
    "qoder-qwen38": "Qwen3.8-Max",
    "qoder-qwen-flash": "Qwen3.8-Flash",
    "qoder-kimi": "Kimi-K3.1-Pro",
    "qoder-kimi-k28": "Kimi-K2.8-Preview",
    "qoder-glm": "GLM-5.3",
    "qoder-glm-flash": "GLM-5.3-Flash",
    "qoder-deepseek": "DeepSeek-V4-Pro",
    "qoder-deepseek-flash": "DeepSeek-Flash",
    "qoder-minimax": "MiniMax-M3.1-Flash",
    # Kiro CLI（kiro-cli）：名字照 `kiro-cli chat --list-models`，Claude 那批是点号写法
    "kiro": "auto",
    "kiro-auto": "auto",
    "kiro-opus": "claude-opus-5.5",
    "kiro-sonnet": "claude-sonnet-5.5",
    "kiro-haiku": "claude-haiku-4.5",
    "kiro-gpt": "gpt-5.6-terra",
    "kiro-gpt-sol": "gpt-5.6-sol",
    "kiro-gpt-luna": "gpt-5.6-luna",
    "kiro-deepseek": "deepseek-3.2",
    "kiro-glm": "glm-5",
    "kiro-minimax": "minimax-m2.5",
    "kiro-qwen": "qwen3-coder-next",
    # pi（earendil-works/pi）：只接 Gemini 4 全家 + 3.8 Flash（用户 11-20 定），走本机的
    # Gemini API key（AGY_API_KEY）。Neon / Hydrogen 多一档 xhigh。
    "pi": "google/gemini-3.8-flash",
    "pi-flash": "google/gemini-3.8-flash",
    "pi-neon": "google/gemini-4-neon",
    "pi-hydrogen": "google/gemini-4-hydrogen",
    "pi-carbon": "google/gemini-4-carbon",
    "pi-argon": "google/gemini-4-argon",
    # OpenAI Dots（网页里的 Dot）：模型由 Dot 自己决定，只有一个占位名
    "dots": "dots",
    "dot": "dots",
}


def resolve_model_alias(name: str, runner: str = "") -> str:
    """`/model` 的名字 → 模型串：通用别名优先，没有再找本 runner 带前缀的别名。

    后端专属的别名都带 runner 前缀（agy-carbon / pi-neon …），用户在本后端里不用再敲
    前缀：agy 上 `/model carbon` = `/model agy-carbon`。通用表里已有的名字（opus /
    sonnet / flash …）**不**被前缀版顶掉——agy 上 `/model opus` 仍按 Claude 的 opus
    解析、被判不兼容而拒绝，不会悄悄换成 agy 的 claude-opus-4-6-thinking（API key
    通道根本没有它）。agy 的模型名不带 `google/`，这里顺手去掉（flash → gemini-3.8-flash）。
    """
    raw = (name or "").strip()
    key = raw.lower()
    runner = (runner or "").strip().lower()
    resolved = MODEL_ALIASES.get(key)
    if resolved is None and key and runner:
        resolved = MODEL_ALIASES.get(f"{runner}-{key}")
    if resolved is None:
        resolved = raw
    if runner == "agy" and resolved.lower().startswith("google/"):
        resolved = resolved[len("google/") :]
    return resolved


def _profile_default_effort(store: SessionStore, bot, runner: str) -> str | None:
    """Return the configured runner default for display; None means CLI default."""
    runner = (runner or "").strip().lower()
    profile = getattr(bot, "profile", None)
    profile_name = (getattr(profile, "name", "") or getattr(store, "profile", "") or "").strip()

    if runner == "codex":
        raw = os.getenv(f"{profile_name.upper()}_CODEX_REASONING_EFFORT") if profile_name else None
        if raw is None:
            raw = os.getenv("CODEX_REASONING_EFFORT")
        value = (raw or "").strip().lower()
        return value if value in {*CODEX_EFFORT_LEVELS, "none", "minimal"} else None

    if runner == "claude":
        profile_env = load_claude_extra_env(profile) if profile is not None else {}
        raw = profile_env.get("CLAUDE_EFFORT") or os.getenv("CLAUDE_EFFORT")
        value = (raw or "").strip().lower()
        return value if value in CLAUDE_EFFORT_LEVELS else None

    if runner == "grok":
        raw = os.getenv(f"{profile_name.upper()}_GROK_EFFORT") if profile_name else None
        if raw is None:
            raw = os.getenv("GROK_EFFORT")
        value = (raw or "").strip().lower()
        return value if value in GROK_EFFORT_LEVELS else None

    if runner == "agy":
        raw = os.getenv(f"{profile_name.upper()}_AGY_EFFORT") if profile_name else None
        if not (raw or "").strip():
            raw = os.getenv("AGY_EFFORT")
        value = (raw or "").strip().lower()
        # Hydrogen / Neon 多一档 xhigh（其它模型由 runner 收敛到 high）
        return value if value in (*AGY_EFFORT_LEVELS, "xhigh") else None

    if runner == "qoder":
        raw = os.getenv(f"{profile_name.upper()}_QODER_EFFORT") if profile_name else None
        if raw is None:
            raw = os.getenv("QODER_EFFORT")
        value = (raw or "").strip().lower()
        return value if value in QODER_EFFORT_LEVELS else None

    if runner == "kiro":
        from kiro_runner import default_effort

        return default_effort(profile_name)

    if runner == "pi":
        from pi_runner import default_effort as pi_default_effort

        return pi_default_effort(profile_name)

    return None


def _default_effort_for(store: SessionStore, bot, runner: str, chat_id: str = "") -> tuple[str | None, bool]:
    """没有 /effort 覆盖时实际用的默认强度：群级默认（<PREFIX>_CHAT_EFFORT_<chat_id>）> profile/全局。
    返回 (档位或 None=CLI 默认, 是不是群级的)。"""
    resolver = getattr(store, "default_effort_for", None)
    if resolver is not None and chat_id:
        value = resolver(chat_id, runner)
        if value:
            return value, True
    return _profile_default_effort(store, bot, runner), False


def _effective_effort_label(store: SessionStore, bot, runner: str, override: str | None, chat_id: str = "") -> str:
    return override or _default_effort_for(store, bot, runner, chat_id)[0] or "CLI 默认"


# codex 自己从服务端拉的模型目录（登录的那个号能用哪些模型、各支持哪些档位），codex 每次
# 启动会刷新。/model 按钮和 /effort 档位都照它来，OpenAI 出新模型不用改代码。
CODEX_MODELS_CACHE = "~/.codex/models_cache.json"

# 目录还没有（这台机器上 codex 一次都没跑过）时 /model 卡片的兜底按钮
_CODEX_FALLBACK_MODEL_BUTTONS: tuple[tuple[str, str], ...] = (
    ("gpt-6.3-astra", "GPT-6.3-Astra"),
    ("gpt-6.2-sol", "GPT-6.2-Sol"),
    ("gpt-6.1-terra", "GPT-6.1 Terra"),
)

_CODEX_SLUG_RE = re.compile(r"^gpt-(\d+(?:\.\d+)*)-([a-z]+)$")


def _codex_catalog() -> list[dict]:
    """codex 模型目录里的模型，按目录原顺序；读不到就是空表。"""
    try:
        with open(os.path.expanduser(CODEX_MODELS_CACHE), encoding="utf-8") as cache_file:
            models = (json.load(cache_file) or {}).get("models", [])
    except (OSError, TypeError, ValueError, AttributeError):
        return []
    if not isinstance(models, list):
        return []
    return [m for m in models if isinstance(m, dict) and isinstance(m.get("slug"), str) and m["slug"]]


def _codex_model_buttons() -> list[tuple[str, str]]:
    """/model 卡片上 codex 的按钮 (模型 id, 显示名)。

    取目录里公开列出（visibility=list）的模型，同一系列（sol / astra / terra / luna …）
    只留版本号最大的那款，旧款要用就直接发 `/model gpt-6-astra`。按目录的 priority 排序。
    """
    newest: dict[str, tuple[tuple[int, ...], dict]] = {}
    for item in _codex_catalog():
        if item.get("visibility", "list") != "list":
            continue
        slug = item["slug"]
        m = _CODEX_SLUG_RE.match(slug)
        family, version = (m.group(2), tuple(int(p) for p in m.group(1).split("."))) if m else (slug, ())
        if family not in newest or version > newest[family][0]:
            newest[family] = (version, item)
    if not newest:
        return list(_CODEX_FALLBACK_MODEL_BUTTONS)

    def _priority(item: dict) -> float:
        p = item.get("priority")
        return p if isinstance(p, (int, float)) else float("inf")

    picked = sorted((item for _, item in newest.values()), key=_priority)
    return [(item["slug"], str(item.get("display_name") or item["slug"])) for item in picked]


async def _qoder_live_models(bot) -> tuple[str, ...]:
    """这个 bot 的 qodercli 现在能用的模型（实时表，缓存半小时）；拉不到是空表。"""
    from qoder_runner import qoder_models

    profile = getattr(bot, "profile", None)
    return await asyncio.to_thread(
        qoder_models,
        getattr(profile, "qoder_bin", "") or None,
        getattr(profile, "qoder_config_dir", "") or None,
        getattr(profile, "qoder_api_key", "") or None,
    )


_AGY_MODEL_EMOJI = {
    "gemini-4-neon": "✴️",
    "gemini-4-hydrogen": "💧",
    "gemini-4-carbon": "🪨",
    "gemini-4-argon": "🔆",
    "gemini-3.8-flash": "🚀",
    "gemini-3.1-pro": "💎",
    "claude-opus-4-6-thinking": "🧠",
    "claude-sonnet-4-6": "⚡",
    "claude-opus-5-5": "🧠",
    "claude-sonnet-5-5": "⚡",
}


async def _agy_live_models(bot) -> tuple[tuple[str, str], ...]:
    """这个 bot 的 agy（用它自己的 HOME 登录）现在能用的模型；没 profile 或拉不到是空。"""
    profile = getattr(bot, "profile", None)
    if profile is None or os.getenv("CC_LARK_AGY_LIVE_MODELS", "1").strip() == "0":
        return ()
    from agy_runner import agy_model_choices

    return await asyncio.to_thread(
        agy_model_choices,
        getattr(profile, "agy_bin", "") or None,
        getattr(profile, "agy_home", "") or None,
        getattr(profile, "agy_proxy", "") or None,
    )


def _agy_model_cmd(model_id: str) -> str:
    """模型 id → `/model` 后面写什么：有别名用别名（neon / flash / agy-opus），否则用 id。

    Gemini 用短名（要能解析回同一个模型）；Claude / GPT-OSS 这些第三方模型照旧留 agy- 前缀，
    跟兜底菜单一致（裸 opus 是 Claude Code 的模型）。
    """
    for key, val in MODEL_ALIASES.items():
        if key.startswith("agy-") and val == model_id:
            short = key[len("agy-") :]
            if model_id.startswith("gemini-") and resolve_model_alias(short, "agy") == model_id:
                return short
            return key
    return model_id


def _codex_effort_levels(model: str) -> tuple[str, ...]:
    """Use Codex's local model catalog when available; fall back to the stable UI set."""
    for item in _codex_catalog():
        if item.get("slug") != model:
            continue
        levels = item.get("supported_reasoning_levels")
        supported = tuple(
            level.get("effort")
            for level in (levels if isinstance(levels, list) else [])
            if isinstance(level, dict) and level.get("effort") in CODEX_EFFORT_LEVELS
        )
        if supported:
            return supported
    return CODEX_EFFORT_LEVELS


HELP_TEXT = """\
📖 **可用命令**

**Bot 管理：**
`/help` — 显示此帮助
`/stop` — 停止当前正在运行的任务（请单独发送；同条消息后的文字不会执行）
`/new` 或 `/clear` — 开始新 session
`/defaults` — 新开 session，并把当前 chat 参数重置为配置默认值
`/resume` — 查看历史 sessions / `/resume [序号]` 恢复
`/runner [codex|claude|opencode|mimo|grok|maka|agy|qoder|kiro|pi]` — 切换当前 chat 使用 Codex / Claude Code / opencode / MiMo Code / Grok CLI / Apache Maka / Antigravity / Qoder CLI / Kiro CLI / pi
`/model [名称]` — 切换当前 bot 后端支持的模型（也可填完整 ID；会重开 session；后端专属名不用带前缀，如 agy 上 `/model carbon`）
`/fable` `/opus` `/sonnet` `/haiku` `[指令]` — 快捷切模型并**直接执行后面的指令**，沿用当前 session 不丢上下文（例：`/opus 帮我查一下数据库`；仅 claude runner 可用）
`/flash` `/neon` `/hydrogen` `/carbon` `/argon` `[指令]` — 同上，快捷切到 Gemini 3.8 Flash / Gemini 4 Neon / Hydrogen / Carbon / Argon（仅 agy runner 可用；例：`/carbon 帮我查一下数据库`）
`/effort [级别]` — 设置当前对话推理强度（default / low / medium / high / xhigh / max / ultra）
`/low` `/medium` `/high` `/xhigh` `/max` `[指令]` — 快捷切推理强度并**直接执行后面的指令**，沿用当前 session（例：`/max 帮我查一下数据库`；单发只切档）
`/mode [模式]` — 切换权限模式（default / plan / acceptEdits / bypassPermissions）
`/status` — 显示当前 session 信息
`/cd [路径]` — 切换工具执行的工作目录
`/ls [路径]` — 查看当前工作目录下的文件/目录
`/exec <命令>` — 在当前 cwd 执行 shell 命令（30s 超时）
`/workspace` 或 `/ws` — 保存/切换群组工作空间

**查看能力：**
`/skills` — 列出已安装的 Claude Skills
`/mcp` — 列出已配置的 MCP Servers
`/usage` — 查看当前 runner 的上下文/用量信息
`/accounts` — 账户全景（Claude runner：Max 用量 + 智能切换状态；agy runner：Antigravity 账号；codex runner：ChatGPT 账号的套餐 / 7 天用量 / 重置时间）
`/switch <账户>` — 切换本机全局账户（Claude Code；agy runner 下切 Antigravity 账号，`/switch save [名字]` 存当前号；codex runner 下切 ChatGPT 账号，本机所有 codex bot 共用，`/switch add` 手机设备码登录加新号、`/switch remove <名字>` 删快照）
`/server` 或 `/sys` — 本机 CPU / 负载 / 内存 / 磁盘 / 进程一屏看
`/cron` — 本群的定时任务，卡片上直接暂停 / 恢复 / 删除
`/all` — 用量 + 服务器状态一张卡（刷新按钮两块一起刷）；管理员还能在卡上一键换默认模型（Fable / Opus / Sonnet / Haiku）和默认推理强度（Low ~ Max）：**私聊里改全局**（所有 Claude bot），**群里改只对本群生效**（有「跟随全局」按钮）；也可发 `/all model fable`、`/all effort high`、`/all model global`

**审计：**
`/verify [关注点]` — 在话题群里开新 session，审上方整段对话（既审 bot 的回答也审代码改动）

**服务管理：**
`/restart` — 热重启：换上新代码，正在跑的 Claude / Codex / agy 任务不中断（群聊需 @ 当前 bot）；新代码起不来就不重启。`/restart cold` 冷重启（打断任务、起来后自动续跑），`/restart force` 冷重启且跳过预检
`/group add <chat_id> [cwd]` — 把群加白名单并设默认 cwd（实时生效 + 持久化到 .env）
`/acl` — 操作者名单：`/acl add @某人`、`/acl remove @某人`、`/acl clear`、`/acl dm on|off`（只有管理员能用）


**对话控制（Claude）：**
`/btw <问题>` — 任务在跑时顺便问一句：马上单独回答，**不打断任务、不写进主对话**（没任务在跑就当普通消息）
`/rewind [轮数]` — 对话退回 1 轮（或 N 轮），下一条消息从那之前接着聊；只退对话，改过的文件不会撤销
`/fork [标题]` — 在本群新开一个话题，带着到现在为止的对话分叉出去，原话题不受影响（仅话题群）
`/goal <条件>` — 没达到条件就不让它停（如「测试全过」）；`/goal clear` 取消
`/context` — 看上下文都被什么占了 · `/recap` — 一句话总结本会话 · `/skill-doctor` — 找出白占上下文的技能 · `/compact` — 压缩上下文
任务在跑时撤回刚插的话：还没被处理的会一并取消

**Runner Skills / Slash 透传：**
`/commit` — 提交代码
其他 `/xxx` — 自动转发给当前 runner 处理

**MCP 工具：** 已配置的 MCP servers 自动可用，直接对话即可调用。

**发送任意普通消息即可与当前 runner 对话。**\
"""


def _fmt_next_run(raw) -> str:
    if not raw:
        return "—"
    try:
        dt = datetime.fromisoformat(str(raw))
        return dt.strftime("%m-%d %H:%M")
    except Exception:
        return str(raw)[:16]


def cron_overview(chat_id: str, headline: str = "") -> "str | dict":
    """/cron：本群的重复定时任务，每个一行，带暂停 / 恢复 / 删除按钮。"""
    import card_ui
    import cron_store

    raw_chat = (chat_id or "").split(":", 1)[0]
    if not raw_chat.startswith("oc_"):
        return "⏰ 定时任务是按群归属的，请在群里（或群里的话题里）发 `/cron`。"
    try:
        active = cron_store.list_active(raw_chat)
        paused = cron_store.list_paused(raw_chat)
    except Exception as e:
        return f"❌ 读取定时任务失败：{type(e).__name__}: {e}"
    next_runs: dict[str, str] = {}
    try:
        import scheduler

        res = scheduler.list_crons(raw_chat)
        for j in res.get("jobs") or []:
            next_runs[str(j.get("name"))] = j.get("next_run") or ""
    except Exception:
        pass

    head = f"⏰ **本群定时任务**　{len(active)} 个在跑" + (f"，{len(paused)} 个暂停" if paused else "")
    lines = ([headline, ""] if headline else []) + [head]
    if not active and not paused:
        lines.append("（本群还没有定时任务。让 AI 用 schedule_cron 排一个，或者说「每天 9 点帮我…」）")
        return {
            "text": "\n".join(lines),
            "buttons": [{"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/cron", "cid": chat_id}}],
        }

    def _btn(text, op, name, typ="default", confirm=None):
        return card_ui.button(
            text, {"action": "cron_op", "op": op, "name": name, "cid": chat_id}, type=typ, confirm=confirm
        )

    els = card_ui.md("\n".join(lines))
    for t in active:
        title = t["title"] or t["name"]
        when = cron_human(t["cron"])
        nxt = _fmt_next_run(next_runs.get(t["name"]))
        if t.get("once"):
            # 只跑一次的任务：不说「每月 27 号」，说哪一刻跑
            bits = ["只跑一次" + (f" · {nxt}" if nxt != "—" else "")] + ([t["model"]] if t["model"] else [])
        else:
            bits = [when] + ([f"下次 {nxt}"] if nxt != "—" else []) + ([t["model"]] if t["model"] else [])
        lines.append(f"- ▶️ **{title}**　{' · '.join(bits)}　`{t['cron']}`　<font color='grey'>{t['name']}</font>")
        els += _cron_item(
            f"▶️ **{title}**",
            " · ".join(bits),
            [
                _btn("⏸ 暂停", "pause", t["name"]),
                _btn(
                    "🗑",
                    "cancel",
                    t["name"],
                    "danger",
                    ("删除这个定时任务？", f"「{title}」会被删掉（留档可人工找回）。"),
                ),
            ],
        )
    for t in paused:
        title = t["title"] or t["name"]
        when = cron_human(t["cron"])
        lines.append(f"- ⏸ **{title}**　{when}（已暂停）　`{t['cron']}`　<font color='grey'>{t['name']}</font>")
        els += _cron_item(
            f"⏸ **{title}**",
            f"{when} · 已暂停",
            [
                _btn("▶️ 恢复", "resume", t["name"], "primary"),
                _btn(
                    "🗑",
                    "cancel",
                    t["name"],
                    "danger",
                    ("删除这个定时任务？", f"「{title}」会被删掉（留档可人工找回）。"),
                ),
            ],
        )
    els.append(card_ui.note("改时间、改内容直接跟 AI 说；🗑 是删除"))
    return {
        "text": "\n".join(lines),
        "buttons": [{"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/cron", "cid": chat_id}}],
        "body": els,
    }


_DOW_CN = {"mon": "一", "tue": "二", "wed": "三", "thu": "四", "fri": "五", "sat": "六", "sun": "日"}


def cron_human(expr: str) -> str:
    """常见的 cron 写法翻成人话（上海时间）；认不出的原样返回。

    星期只认英文缩写：本机 APScheduler 的数字星期 0=周一（和标准 cron 不一样，
    见 memory project_apscheduler_crontab_dow_bug），数字的不翻，免得翻错。
    """
    parts = (expr or "").split()
    if len(parts) != 5:
        return expr
    mi, hr, dom, mon, dow = parts
    if mon != "*":
        return expr
    if mi.startswith("*/") and mi[2:].isdigit() and hr == dom == dow == "*":
        return f"每 {mi[2:]} 分钟"
    if not mi.isdigit():
        return expr
    m = int(mi)
    if hr == "*" and dom == dow == "*":
        return "每小时整点" if m == 0 else f"每小时第 {m} 分"
    if hr.startswith("*/") and hr[2:].isdigit() and dom == dow == "*":
        return f"每 {hr[2:]} 小时" + (f"（第 {m} 分）" if m else "")
    hours = hr.split(",")
    if not all(h.isdigit() for h in hours):
        return expr
    at = "、".join(f"{int(h):02d}:{m:02d}" for h in hours)
    if dom == "*" and dow == "*":
        return f"每天 {at}"
    if dom.isdigit() and dow == "*":
        return f"每月 {int(dom)} 号 {at}"
    if dom != "*":
        return expr
    d = dow.lower()
    if d == "mon-fri":
        return f"工作日 {at}"
    if d in ("sat,sun", "sun,sat", "sat-sun"):
        return f"周末 {at}"
    days = d.split(",")
    if all(x in _DOW_CN for x in days):
        return "每周" + "、".join(_DOW_CN[x] for x in days) + f" {at}"
    return expr


def _cron_item(title_md: str, meta: str, buttons: list[dict]) -> list[dict]:
    """一个定时任务：标题和按钮一行（按钮靠右），下面一行灰字写时间。

    时间放到整行宽度的第二行：和按钮挤一行的话手机上左边只剩半屏，cron 被折成好几截。
    """
    import card_ui

    return [
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "8px",
            "margin": "8px 0px 0px 0px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "vertical_align": "center",
                    "elements": [{"tag": "markdown", "content": title_md}],
                },
                {
                    "tag": "column",
                    "width": "auto",
                    "vertical_align": "center",
                    "elements": [
                        {
                            "tag": "column_set",
                            "flex_mode": "none",
                            "horizontal_spacing": "4px",
                            "columns": [{"tag": "column", "width": "auto", "elements": [b]} for b in buttons],
                        }
                    ],
                },
            ],
        },
        card_ui.plain_line(meta, lines=2),
    ]


def _status_card_elements(lines: list[str], *, model: str, context_line: str) -> list[dict]:
    """/status 的卡片版：上面 2×2 指标卡（模型 / 推理强度 / 上下文 / 周额度），下面细项。

    细项不用表格：两列表在手机上会把长值（工作目录、并发说明）截成「…」（12-03 截图）。
    """
    import card_ui

    kv: dict[str, str] = {}
    rest: list[tuple[str, str]] = []
    for line in lines[1:]:
        m = re.match(r"^([^:：`]{1,12})[:：]\s*(.*)$", line)
        k, v = (m.group(1).strip(), m.group(2).strip()) if m else ("", line.strip())
        if not v:
            continue
        kv[k] = v
        rest.append((k, v))
    if not rest:
        return []
    plain = lambda v: re.sub(r"[`*]", "", v or "").strip()  # noqa: E731
    effort = plain(kv.get("推理强度", "")).split("（")[0].strip()
    pct = re.search(r"\(([\d.]+)%\)", context_line or "") or re.search(r"([\d.]+)%", context_line or "")
    ctx_val = f"{float(pct.group(1)):.0f}%" if pct else "—"
    ctx_color = (
        "red" if pct and float(pct.group(1)) >= 80 else "orange" if pct and float(pct.group(1)) >= 50 else "green"
    )
    short_model = re.sub(r"^claude-", "", plain(model)) or "—"
    kpis = [("模型", short_model, "", "blue")]
    shown = {"模型", "上下文"}
    if effort:
        kpis.append(("推理强度", effort, "", "violet"))
        shown.add("推理强度")
    ctx_sub = re.sub(r"[`]", "", (context_line or "").split(":", 1)[-1]).split("(")[0].strip()
    kpis.append(("上下文", ctx_val, ctx_sub if pct else "", ctx_color))
    quota = kv.get("Claude 配额", "")
    q7 = re.search(r"7d ([\d.]+)%", quota)
    if q7:
        used = float(q7.group(1))
        q5 = re.search(r"5h ([\d.]+)%", quota)
        kpis.append(
            (
                "周额度已用",
                f"{used:.0f}%",
                f"5 小时 {float(q5.group(1)):.0f}%" if q5 else "",
                "red" if used >= 90 else "orange" if used >= 70 else "green",
            )
        )
        shown.add("Claude 配额")
    if len(kpis) < 4 and kv.get("Runner"):
        kpis.append(("Runner", plain(kv["Runner"]), "", "default"))
        shown.add("Runner")
    detail = [f"<font color='grey'>{k}</font>　{v}" if k else v for k, v in rest if k not in shown]
    return card_ui.md(lines[0]) + [card_ui.kpi_row(kpis)] + (card_ui.md("\n".join(detail)) if detail else [])


def _current_option_cmd(buttons: list[dict], prefix: str, current: str, runner: str = "") -> str:
    """一排切换按钮里，哪个对应当前值（下拉框默认选中它）。认别名：/model opus ↔ claude-opus-…"""
    cur = (current or "").strip().lower()
    if not cur:
        return ""
    for btn in buttons:
        cmd = str((btn.get("value") or {}).get("cmd") or "")
        if not cmd.startswith(prefix):
            continue
        arg = cmd[len(prefix) :].strip()
        if not arg or arg in ("default",):
            continue
        try:
            resolved = resolve_model_alias(arg, runner) if prefix.startswith("/model") else arg
        except Exception:
            resolved = arg
        if arg.lower() == cur or str(resolved or "").lower() == cur:
            return cmd
    return ""


def parse_command(text: str) -> tuple[str, str] | None:
    """
    尝试解析斜杠命令。
    返回 (command, args) 或 None（不是命令）。
    """
    text = text.strip()
    if not text.startswith("/"):
        return None
    parts = text[1:].split(None, 1)
    if not parts:
        # 裸 "/"（Telegram 手机端点开命令菜单最容易手滑发出来的东西）。
        # 不返回 None 的话 parts[0] 直接越界，异常一路冒出 handler，用户什么都收不到，
        # 连 "/" 的命令菜单也永远出不来。
        return None
    cmd = parts[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    return cmd, args


# Bot 自身处理的命令，其余 /xxx 转发给 Claude
# `/fable xxx` `/opus xxx` `/sonnet xxx` `/haiku xxx`：一条消息完成「切模型 + 执行指令」。
# 与 `/model X` 的区别：不重开 session（Claude CLI 支持 --resume 时换 --model），
# 用户在一个会话里临时换个模型接着问、上下文不丢。带指令时由 dispatcher 拦截、
# 切完模型把指令当普通消息继续跑；不带指令时走 handle_command 只切模型。
# `/flash` `/neon` `/hydrogen` `/carbon` `/argon` 是 agy 的同款：切到 Gemini 3.8 Flash /
# Gemini 4 四款。agy `--conversation <id>` 续轮时可以换 `--model`，上下文照样在
# （2026-11-20 实测 Neon → 3.8 Flash，以及 Flash → Carbon → Argon → Hydrogen → Neon
# 轮流续轮都记得前文）。3.8 Flash 两条鉴权通道都有；Gemini 4 只有 API key 通道有，
# 本机三个 agy bot 都走 API key。
#
# 快捷指令 → {能用它的 runner: 切到的模型}，模型和 `/model <同名>` 在该 runner 上解析出来的
# 一致。runner 由 profile 钉死、快捷指令切不了，当前 runner 不在表里就拒绝执行
# （别把 Claude 模型塞给 agy，或反过来）。
MODEL_SHORTCUT_TARGETS: dict[str, dict[str, str]] = {
    **{k: {"claude": MODEL_ALIASES[k]} for k in ("fable", "opus", "sonnet", "haiku")},
    **{k: {"agy": MODEL_ALIASES[f"agy-{k}"]} for k in ("flash", "neon", "hydrogen", "carbon", "argon")},
}
MODEL_SHORTCUTS: tuple[str, ...] = tuple(MODEL_SHORTCUT_TARGETS)

# `/low` `/medium` `/high` `/xhigh` `/max` [指令]：同上，换的是推理强度（= `/effort X`），
# 本来就不动 session。带指令由 dispatcher 拦截后继续跑；裸命令走 handle_command 只切档。
# 档位是否可用按当前 runner/模型判断（和 `/effort` 同一份档位表），不支持就拒绝、不执行。
EFFORT_SHORTCUTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")

BOT_COMMANDS = {
    "help",
    "h",
    "new",
    "clear",
    "resume",
    "runner",
    "model",
    "effort",
    "mode",
    "status",
    "cd",
    "ls",
    "exec",
    "workspace",
    "ws",
    "skills",
    "mcp",
    "usage",
    "accounts",
    "switch",
    "stop",
    "restart",
    "group",
    "acl",
    "defaults",
    "server",
    "sys",
    "all",
    "cron",
    "crons",
    *MODEL_SHORTCUTS,
    *EFFORT_SHORTCUTS,
}

# ── 免排队（lock-free）命令 ───────────────────────────────────────────────
# 这些 /xxx 只读当前状态、不改 session、不拉 runner，和「前面那条消息在跑什么」
# 毫无关系。让它们跟在 per-chat 锁后面排队，只会得到"任务跑 20 分钟、想看一眼
# /usage 也得等 20 分钟"这种纯粹的体验损失，所以 dispatcher 在锁外直接放行。
#
# 判定必须保守：只要**可能写 session**（开新会话 / 换 runner / 换模型 / 改 cwd），
# 就得留在锁里 —— 正在跑的那个 run 结束时会把 session_id 写回 store，并发改写会串台。
READONLY_COMMANDS = frozenset({"help", "h", "status", "usage", "accounts", "skills", "mcp", "ls"})

# 这些只有「不带参数」时是纯展示（列当前值 + 给切换按钮）；一带参数就落库。
# 按钮点出去走的是 handle_menu_command，本来就在锁外，行为一致。
READONLY_WHEN_BARE = frozenset(
    {
        "resume",
        "workspace",
        "ws",
        "model",
        "runner",
        "effort",
        "mode",
        # `/all switch <token>` 是卡片上的切号按钮，会改本机全局凭证
        "all",
        # 裸 /cron 只列本群定时任务；暂停 / 恢复 / 删除走卡片按钮（cron_op）
        "cron",
        "crons",
    }
)


def run_cmd_toast(cmd_text: str) -> str:
    """点 run_cmd 按钮后弹的 toast。"""
    if cmd_text == "/usage":
        return "正在刷新用量…"
    if cmd_text == "/all":
        return "正在刷新…"
    if cmd_text.startswith(ALL_SWITCH_PREFIX):
        return f"正在切换到 {switch_target_label(cmd_text[len(ALL_SWITCH_PREFIX) :])}…"
    for prefix, what in ((ALL_MODEL_PREFIX, "模型"), (ALL_EFFORT_PREFIX, "推理强度")):
        if cmd_text.startswith(prefix):
            value = cmd_text[len(prefix) :].strip().lower()
            if value in _FOLLOW_GLOBAL_WORDS:
                return f"正在把默认{what}改成跟随全局…"
            name = _effort_name(value) if prefix == ALL_EFFORT_PREFIX else value.capitalize()
            return f"正在把默认{what}改成 {name}…"
    return cmd_text


def is_lock_free_command(cmd: str, args: str = "") -> bool:
    """这条命令能不能绕过 per-chat 锁、和正在跑的任务并行处理。"""
    cmd = (cmd or "").lower()
    if cmd in READONLY_COMMANDS:
        return True
    return cmd in READONLY_WHEN_BARE and not (args or "").strip()


REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
APP_PATH = "/Applications/cc-lark.app"


async def _build_session_list(
    user_id: str, chat_id: str, store: SessionStore, cli_all: list[dict] | None = None
) -> list[dict]:
    """构建合并、去重、排序后的 session 列表（不含当前 session）。
    /resume 列表展示和 /resume N 选择都用这一个函数，保证索引一致。"""
    cur_sid = (await store.get_current_raw(user_id, chat_id)).get("session_id")

    if cli_all is None:
        cli_all = scan_cli_sessions(30)
    cli_preview_map = {s["session_id"]: s for s in cli_all}

    feishu_sessions = [{**s, "source": "feishu"} for s in await store.list_sessions(user_id, chat_id)]
    for s in feishu_sessions:
        cli_info = cli_preview_map.get(s["session_id"])
        if cli_info and cli_info.get("preview"):
            s["preview"] = cli_info["preview"]

    feishu_ids = {s["session_id"] for s in feishu_sessions}
    cli_sessions = [s for s in cli_all if s["session_id"] not in feishu_ids and len(s.get("preview", "")) > 5]
    all_sessions = feishu_sessions + cli_sessions

    seen = set()
    if cur_sid:
        seen.add(cur_sid)
    deduped = []
    for s in all_sessions:
        sid = s["session_id"]
        if sid not in seen:
            seen.add(sid)
            deduped.append(s)

    deduped.sort(key=lambda s: s.get("started_at", ""), reverse=True)
    return deduped[:15]


def _strip_md(text: str) -> str:
    """去除 markdown 格式 + 压成单行纯文本"""
    text = " ".join(text.split())
    while text.startswith("#"):
        text = text.lstrip("#").lstrip()
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = text.replace("<", "").replace(">", "")
    return text.strip()


async def _format_session_list(user_id: str, chat_id: str, store: SessionStore):
    """生成历史 sessions 列表，每个会话一个按钮。返回 dict(text, buttons) 或 str。"""
    from session_store import _clean_preview

    cur = await store.get_current_raw(user_id, chat_id)
    cur_sid = cur.get("session_id")

    cli_all = scan_cli_sessions(30)
    cli_preview_map = {s["session_id"]: s for s in cli_all}
    all_sessions = await _build_session_list(user_id, chat_id, store, cli_all=cli_all)

    if not cur_sid and not all_sessions:
        return "暂无历史 sessions。"

    # 收集已缓存的摘要，缺失的后台生成（不阻塞列表展示）
    summaries = {}
    missing = []
    all_sids = [cur_sid] if cur_sid else []
    all_sids += [s["session_id"] for s in all_sessions]
    for sid in all_sids:
        cached = store.get_summary(user_id, sid)
        if cached:
            summaries[sid] = cached
        else:
            missing.append(sid)
    if missing:
        for sid in missing[:5]:
            spawn(store._bg_generate_summary(user_id, sid), name="session-summary")

    def _desc(sid: str, preview_raw: str) -> str:
        s = summaries.get(sid, "")
        if s:
            s = _strip_md(s)
            return s if len(s) <= 30 else s[:28] + ".."
        p = _clean_preview(preview_raw or "")
        if not p:
            return "（无预览）"
        p = _strip_md(p)
        return p if len(p) <= 30 else p[:28] + ".."

    def _fmt_time(raw: str) -> str:
        t = raw[:16].replace("T", " ")
        if len(t) >= 16:
            t = t[5:16].replace("-", "/")
        return t

    # 当前 session 信息
    lines = []
    if cur_sid:
        cli_info = cli_preview_map.get(cur_sid)
        preview = cli_info.get("preview") if cli_info and cli_info.get("preview") else cur.get("preview") or ""
        lines.append(f"当前：{_desc(cur_sid, preview)} ({_fmt_time(cur.get('started_at', ''))})")

    lines.append(f"共 {len(all_sessions)} 个历史会话")

    # 每个历史会话一个按钮
    buttons = []
    for s in all_sessions[:10]:
        sid = s["session_id"]
        preview = s.get("preview", "")
        desc = _desc(sid, preview)
        time_str = _fmt_time(s.get("started_at", ""))
        buttons.append(
            {"text": f"{desc} ({time_str})", "value": {"action": "resume_session", "sid": sid, "cid": chat_id}}
        )

    if buttons:
        return {"text": "\n".join(lines), "buttons": buttons}
    return "\n".join(lines)


def _list_skills(chat_id: str = ""):
    """扫描 ~/.claude/plugins + ~/.claude/skills 目录，返回 dict(text, buttons) 或 str"""
    skills = []
    # 扫描 plugins (旧格式)
    if os.path.isdir(PLUGINS_DIR):
        for root, _dirs, files in os.walk(PLUGINS_DIR):
            if os.path.basename(root) != "commands":
                continue
            for fname in files:
                if not fname.endswith(".md"):
                    continue
                name = fname[:-3]
                fpath = os.path.join(root, fname)
                desc = _read_skill_desc(fpath)
                skills.append((name, desc))

    # 扫描 skills (新格式)
    skills_dir = os.path.expanduser("~/.claude/skills")
    if os.path.isdir(skills_dir):
        for entry in os.listdir(skills_dir):
            skill_md = os.path.join(skills_dir, entry, "SKILL.md")
            if os.path.isfile(skill_md):
                desc = _read_skill_desc(skill_md)
                skills.append((entry, desc))

    if not skills:
        return "暂无已安装的 skills。"

    skills.sort(key=lambda x: x[0])
    # 去重
    seen = set()
    unique = []
    for name, desc in skills:
        if name not in seen:
            seen.add(name)
            unique.append((name, desc))

    buttons = [
        {"text": f"/{name}", "value": {"action": "reply", "reply": f"/{name}", "cid": chat_id}}
        for name, desc in unique[:15]
    ]
    return {"text": f"🛠 **可用 Skills** ({len(unique)} 个)", "buttons": buttons}


def _read_skill_desc(fpath: str) -> str:
    """从 skill/command 的 md 文件中提取 description"""
    try:
        with open(fpath, encoding="utf-8") as f:
            in_frontmatter = False
            for line in f:
                line = line.strip()
                if line == "---" and not in_frontmatter:
                    in_frontmatter = True
                    continue
                if line == "---" and in_frontmatter:
                    break
                if in_frontmatter and line.startswith("description:"):
                    return line[len("description:") :].strip().strip('"')
    except OSError:
        pass
    return ""


def fetch_quota_headers() -> dict:
    """发轻量 API 请求拉 Claude Max 用量 headers。

    返回结构：
        {"ok": True,  "u5h": 0.31, "u7d": 0.33, "r5h": 1736900000, "r7d": ...,
         "s5h": "allowed", "s7d": "allowed"}
        {"ok": False, "error": "..."}

    quota_watcher 和 /usage / /status 都共用这一个入口。
    """
    import ssl
    import urllib.error
    import urllib.request

    # 凭证读取由 account_switcher 按平台分流（macOS keychain / Linux
    # ~/.claude/.credentials.json），不再限定 macOS。
    try:
        from account_switcher import (
            _read_keychain_blob,
            credentials_store_label,
            ensure_keychain_intact,
            pinned_env_credential,
        )

        # 凭证被 env 钉死时 claude CLI 只认 env 那份 token，额度也必须按它探——
        # 否则 /usage、quota 预检都在探 credentials.json 里名义上的号（2026-09-28
        # 财务机实测：账户池清空后 /usage 报 credentials.json 403，实际 env token 正常）
        pin_key, token = pinned_env_credential()
        if pin_key:
            token_src = f"env `{pin_key}`"
        else:
            ensure_keychain_intact()  # /restart 周期里凭证被写丢时自愈
            # 统一走 account_switcher 的读取（macOS 上优先 -a <用户名>）：keychain 可能
            # 残留同 service 名的历史死条目，无 -a 读取会长期命中过期 token → 永远 401
            blob = _read_keychain_blob()
            if not blob:
                return {
                    "ok": False,
                    "error": f"读取凭证失败：{credentials_store_label()} 里没有 Claude 凭证，"
                    f"先在本机 `claude` 登录一次",
                }
            creds = json.loads(blob)
            token = creds["claudeAiOauth"]["accessToken"]
            token_src = credentials_store_label()
    except Exception as e:
        return {"ok": False, "error": f"读取凭证失败：{e}"}

    body = json.dumps(
        {"model": "claude-haiku-4-5-20251001", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}]}
    ).encode()

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    http_status = None
    try:
        from account_switcher import urlopen_with_retry

        ctx = ssl.create_default_context()
        with urlopen_with_retry(req, context=ctx, timeout=10) as resp:
            headers = dict(resp.headers)
    except urllib.error.HTTPError as e:
        # 401/403 = token 失效，明说要重登，别报成"无用量 headers"误导排障
        if e.code in (401, 403):
            return {
                "ok": False,
                "error": f"认证失败（HTTP {e.code}）：{token_src} 里的 token 已失效，请重新 `claude /login`",
            }
        http_status = e.code
        headers = dict(e.headers)
    except Exception as e:
        return {"ok": False, "error": f"获取用量失败：{e}"}

    def h(key):
        return headers.get(key) or headers.get(key.lower()) or headers.get(key.replace("-", "_"))

    def _to_float(v):
        try:
            return float(v) if v is not None else None
        except Exception:
            return None

    def _to_int(v):
        try:
            return int(v) if v is not None else None
        except Exception:
            return None

    out = {
        "ok": True,
        "u5h": _to_float(h("anthropic-ratelimit-unified-5h-utilization")),
        "u7d": _to_float(h("anthropic-ratelimit-unified-7d-utilization")),
        "r5h": _to_int(h("anthropic-ratelimit-unified-5h-reset")),
        "r7d": _to_int(h("anthropic-ratelimit-unified-7d-reset")),
        "s5h": h("anthropic-ratelimit-unified-5h-status") or "unknown",
        "s7d": h("anthropic-ratelimit-unified-7d-status") or "unknown",
    }
    if out["u5h"] is None and out["u7d"] is None:
        # 5xx / 529 = Anthropic 服务端过载/暂时不可用，这类响应本就不带用量
        # headers；别再吞成"响应中无用量 headers"误导成账户挂了。
        if http_status == 429:
            return {"ok": False, "error": "触发限流（HTTP 429），稍后重试"}
        if http_status and http_status >= 500:
            return {"ok": False, "error": f"Anthropic 服务暂时不可用（HTTP {http_status}），稍后重试"}
        return {"ok": False, "error": "响应中无用量 headers"}
    # 分模型周额度（Fable 7d 等）不在 headers 里，补一发 OAuth usage 端点
    try:
        from account_switcher import fetch_scoped_weekly_limits

        out["scoped7d"] = fetch_scoped_weekly_limits(token)
    except Exception:
        out["scoped7d"] = []
    return out


def _fmt_pct_bar(val) -> str:
    if val is None:
        return "未知"
    pct = float(val) * 100
    bar_len = 20
    filled = round(pct / 100 * bar_len)
    bar = "█" * filled + "░" * (bar_len - filled)
    return f"{bar} {pct:.1f}%"


# /usage 卡片主要在手机上看，一行大约只放得下 17 个汉字：每个额度只占一行，
# 写「剩多少」而不是「用了多少」，不再画进度条（20 格的条自己就占满一行）。
# 周额度就叫「剩余」，不写「7天窗口」；Ultra（原 Max 20x）2026-10-31 起陆续取消
# 5 小时限额，没有这个窗口的号就不显示那一行（还有的号才多一行「5 小时剩余」）。

# 只有真撞墙才标出来；allowed / allowed_warning 看剩余百分比就够了
_QUOTA_BLOCKED_STATUSES = ("rejected", "blocked")


def _usage_title(account_label: str | None = None) -> str:
    title = "📊 **Claude 用量**"
    return f"{title} · 当前 `{account_label}`" if account_label else title


def _fmt_left_pct(used) -> str:
    """已用比例（0~1）→ 剩余百分比；没用完但剩不到 1% 写 `<1%`，免得看着像 0%。"""
    if used is None:
        return "未知"
    left = max(0.0, 1.0 - float(used)) * 100
    if 0 < left < 1:
        return "<1%"
    return f"{left:.0f}%"


def _fmt_reset_when(ts) -> str:
    """重置时刻的口语短串：今天/明天/后天 HH:MM，再远写 MM/DD HH:MM。"""
    try:
        dt = datetime.fromtimestamp(int(ts))
    except Exception:
        return str(ts)
    day = {0: "今天", 1: "明天", 2: "后天"}.get((dt.date() - datetime.now().date()).days)
    return f"{day or dt.strftime('%m/%d')} {dt.strftime('%H:%M')}"


def _fmt_reset_in(ts) -> str:
    """距重置还有多久：`1天5小时后` / `6小时59分后` / `12分钟后`；已过 / 读不出来返回空串。"""
    try:
        secs = int(ts) - int(time.time())
    except Exception:
        return ""
    if secs <= 0:
        return ""
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days}天{hours}小时后"
    if hours:
        return f"{hours}小时{mins}分后"
    return f"{max(mins, 1)}分钟后"


def _fmt_reset(ts, countdown: bool = False) -> str:
    """`明天 18:00 重置`；countdown=True 时后面再跟 ` (1天5小时后)`（/all 用）。"""
    text = f"{_fmt_reset_when(ts)} 重置"
    left = _fmt_reset_in(ts) if countdown else ""
    return f"{text} ({left})" if left else text


def _quota_line(label: str, used, status=None, reset_ts=None, countdown: bool = False) -> str:
    """一个额度一行：`剩余 **58%** · 明天 18:00 重置`，撞墙时中间多一个 ⛔。"""
    line = f"{label} **{_fmt_left_pct(used)}**"
    if status in _QUOTA_BLOCKED_STATUSES:
        line += " · ⛔ 已撞墙"
    if reset_ts:
        line += f" · {_fmt_reset(reset_ts, countdown)}"
    return line


def _usage_single_account_lines(data: dict, account_label: str | None = None, countdown: bool = False) -> list[str]:
    """当前账户的额度（共用片段）：周额度一行；还有 5 小时限额的号多一行；分模型周额度
    （Fable）各一行，重置时刻和周额度显示出来一样就不重复写。"""
    r7d = data.get("r7d")
    lines = [_usage_title(account_label), "", _quota_line("剩余", data.get("u7d"), data.get("s7d"), r7d, countdown)]
    if data.get("u5h") is not None or data.get("r5h") is not None:
        lines.append(_quota_line("5 小时剩余", data.get("u5h"), data.get("s5h"), data.get("r5h"), countdown))
    for sc in data.get("scoped7d") or []:
        if sc.get("u") is None:
            continue
        r = sc.get("r")
        if r and r7d and _fmt_reset_when(r) == _fmt_reset_when(r7d):
            r = None
        lines.append(_quota_line(f"{sc.get('name') or '?'} 剩余", sc["u"], sc.get("sev"), r, countdown))
    return lines


def _usage_other_line(a, tail: str = "", countdown: bool = False) -> str:
    """/usage 里其他账户 / token 的一行：能不能切 + 周额度剩余和它的重置时刻。
    还有 5 小时限额的多一段，后面跟 5 小时窗口自己的重置时刻；分模型周额度（Fable）
    探到了就写，重置时刻和周额度显示出来一样就不重复写。

    每个额度的 ⛔ 和重置时刻都紧跟在它自己后面：2026-12-06 以前整行只有一个重置
    时刻（周额度的），5 小时撞墙的号看着像要等到周额度重置才解除。
    Fable 以前只在比周额度还紧时才写，12-19 起 token 池分了 Fable 档、要挑号，
    yixin 嫌 M1/P1 看不出 Fable 剩多少，改成一直写。"""
    if a.probe_error:
        return f"`{a.name}` ⚠️ {a.probe_error}"
    parts = [f"剩 {_fmt_left_pct(a.u7d)}"]
    if a.s7d in _QUOTA_BLOCKED_STATUSES:
        parts.append("⛔ 已撞墙")
    if a.r7d:
        parts.append(_fmt_reset(a.r7d, countdown))
    if a.u5h is not None:
        parts.append(f"5 小时剩 {_fmt_left_pct(a.u5h)}")
        if a.s5h in _QUOTA_BLOCKED_STATUSES:
            parts.append("⛔ 已撞墙")
        if a.r5h:
            parts.append(_fmt_reset(a.r5h, countdown))
    elif a.s5h in _QUOTA_BLOCKED_STATUSES and a.s7d not in _QUOTA_BLOCKED_STATUSES:
        parts.append("⛔ 已撞墙")  # 5 小时撞墙但没回用量：没有那一段可挂，照旧标一次
    r7d_when = _fmt_reset_when(a.r7d) if a.r7d else None
    for sc in getattr(a, "scoped7d", None) or []:
        if sc.get("u") is None:
            continue
        parts.append(f"{sc.get('name') or '?'} 剩 {_fmt_left_pct(sc['u'])}")
        if sc.get("sev") in _QUOTA_BLOCKED_STATUSES:
            parts.append("⛔ 已撞墙")
        r = sc.get("r")
        if r and _fmt_reset_when(r) != r7d_when:
            parts.append(_fmt_reset(r, countdown))
    mark = "✅" if a.usable else "❌"
    return f"`{a.name}` {mark} " + " · ".join(parts) + tail


def _usage_chart(accounts, current: str | None) -> list[dict] | None:
    """/usage 的柱状图：每个账户 / token 的周额度、5 小时额度还剩多少（%）。

    返回 [图, 图例那行字]。Lark 手机端不画 VChart 的 title / legends（12-03 截图），
    两种颜色各代表什么只能自己写一行；图的配色钉死，和那行字的颜色对上。
    """
    import card_ui

    values = []
    for a in accounts:
        if getattr(a, "probe_error", None) or getattr(a, "u7d", None) is None:
            continue
        name = ("● " if a.name == current else "") + a.name
        values.append({"acct": name, "kind": "周额度剩余", "left": round(max(0.0, 1 - a.u7d) * 100)})
        if getattr(a, "u5h", None) is not None:
            values.append({"acct": name, "kind": "5 小时剩余", "left": round(max(0.0, 1 - a.u5h) * 100)})
    if not values:
        return None
    has_5h = any(v["kind"] == "5 小时剩余" for v in values)
    legend = "<font color='blue'>■</font> 周额度还剩（%）" + (
        "　<font color='wathet'>■</font> 5 小时额度还剩（%）" if has_5h else ""
    )
    return [
        card_ui.chart(
            {
                "type": "bar",
                "data": {"values": values},
                "xField": ["acct", "kind"],
                "yField": "left",
                "seriesField": "kind",
                "color": ["#3370FF", "#7DC3F7"],
                "axes": [{"orient": "left", "min": 0, "max": 100}],
                "label": {"visible": True},
                "legends": {"visible": True, "orient": "bottom"},
            },
            aspect_ratio="16:9" if len(values) > 4 else "2:1",
        ),
        {"tag": "markdown", "text_size": "notation", "content": legend},
    ]


def _account_usage_data(acc) -> dict:
    """Account → _usage_single_account_lines 吃的 dict。"""
    return {
        "u5h": acc.u5h,
        "u7d": acc.u7d,
        "r5h": acc.r5h,
        "r7d": acc.r7d,
        "s5h": acc.s5h,
        "s7d": acc.s7d,
        "scoped7d": getattr(acc, "scoped7d", None) or [],
    }


def _get_env_token_usage(chat_id: str | None = None, compact: bool = False) -> "str | dict":
    """登记了 env token 池时的 /usage：顶部是正在用的 token，下面每个其他 token 一行，
    底部切换按钮分两排：Opus 等用哪个号、Fable 用哪个号（token 池分档，见
    account_switcher.TIER_*）。两档选的是同一个号时顶部和以前一样一块；不是同一个时
    顶部按档各一块（「Opus 等用 `P1`」「Fable 用 `温泉`」），下面列剩下的号。

    compact=True 是 /all 用的精简版（用户 2026-11-04 定的样式）：标题不带 token 名
    （按钮上有 ●），重置时刻后面跟倒计时，不写「其他 token」小标题和自动切换那行。"""
    from account_switcher import (
        TIER_FABLE,
        TIER_MAIN,
        active_env_token_name,
        evaluate,
        probe_env_tokens,
        switch_on_limit_enabled,
    )

    active = active_env_token_name(TIER_MAIN)
    fable = active_env_token_name(TIER_FABLE)
    accounts = probe_env_tokens()
    for a in accounts.values():
        evaluate(a, active)

    def _block(name: str, label: str | None) -> list[str]:
        acc = accounts.get(name)
        if acc is not None and not acc.probe_error and acc.u7d is not None:
            return _usage_single_account_lines(_account_usage_data(acc), account_label=label, countdown=compact)
        err = (acc.probe_error if acc is not None else None) or "未知"
        return [_usage_title(label), "", f"⚠️ 用量获取失败：{err}"]

    lines: list[str] = []
    if fable == active:
        lines.extend(_block(active, None if compact else active))
    else:
        lines.append(_usage_title())
        for tier, name in ((TIER_MAIN, active), (TIER_FABLE, fable)):
            lines += ["", f"**{TOKEN_TIER_USES[tier]} `{name}`**"]
            lines.extend(_block(name, None)[2:])  # 去掉每块自己的标题和空行

    others = [a for a in accounts.values() if a.name not in (active, fable)]
    if others:
        lines.append("")
        if not compact:
            lines.append("**其他 token**")
        lines.extend(_usage_other_line(a, countdown=compact) for a in others)
    if len(accounts) > 1:
        lines.append("")
        if not compact:
            lines.append(
                "撞墙自动切换：✅ 已开（只切撞墙那一档）"
                if switch_on_limit_enabled()
                else "撞墙自动切换：⏸ 已关（`.env` 里 `ACCOUNT_SWITCH_ON_LIMIT=0`）"
            )

    buttons = _account_switch_buttons(chat_id, for_usage=True) if chat_id else []
    if not buttons:
        return "\n".join(lines).rstrip()
    switch = [b for b in buttons if b.get("value", {}).get("action") == "switch_usage"]
    if switch and not any(b.get("group") for b in switch):
        lines.append("👇 点按钮切 token" if compact else "👇 点按钮切 token（只影响新任务）")
    elif switch and not compact:
        lines.append("👇 点下面的按钮给两档各选一个号（只影响新任务）")
    reply = {"text": "\n".join(lines).rstrip(), "buttons": buttons}
    if not compact and len(accounts) > 1:
        chart = _usage_chart(accounts.values(), active)
        if chart:
            reply["trail"] = chart  # 正文下面、按钮上面
    return reply


def _get_usage(chat_id: str | None = None, compact: bool = False) -> "str | dict":
    """渲染 /usage 命令的完整输出。

    保存了多个账户时：顶部是当前 active 账户的额度（一个额度一行，写剩余），下方
    每个其他账户一行（能不能切 / 剩余 / 重置），再显示自动切换开关，最后
    附上账户切换按钮（与 `/switch` 同款）——传入 chat_id 时才带按钮，返回
    `{"text", "buttons"}` dict；否则（或没保存账户）返回纯文本。

    登记了 env token 池（account_switcher.ENV_TOKENS_FILE）时整页换成 token 视图。
    """
    try:
        from account_switcher import env_token_names

        if env_token_names():
            return _get_env_token_usage(chat_id, compact=compact)
    except Exception:
        pass
    accounts: dict = {}
    current: str | None = None
    try:
        from account_switcher import current_account_name, evaluate, probe_all

        accounts = probe_all()
        current = current_account_name()
        for a in accounts.values():
            evaluate(a, current)
    except Exception:
        accounts = {}
        current = None

    # 没保存账户 → 老路径
    if not accounts:
        data = fetch_quota_headers()
        if not data.get("ok"):
            err_text = f"❌ {data.get('error', '获取用量失败')}"
            if chat_id:
                return {
                    "text": err_text,
                    "buttons": [{"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/usage", "cid": chat_id}}],
                }
            return err_text
        try:
            from account_switcher import pinned_env_credential

            pinned = bool(pinned_env_credential()[0])
        except Exception:
            pinned = False
        lines = _usage_single_account_lines(data, account_label=("env-token（钉死）" if pinned else None))
        if chat_id:
            return {
                "text": "\n".join(lines),
                "buttons": [{"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/usage", "cid": chat_id}}],
            }
        return "\n".join(lines)

    # 凭证被 env 钉死时，credentials.json 的活跃 slot 只是个名义值 —— 真正在跑的是
    # env 那份 token。顶部必须按它展示，否则账户名和额度全是错的（2026-09-14 实测：
    # 卡片说在跑 info，实际一直是 env token 的 reg 席位）。
    pin_key = ""
    pinned_acc = None
    try:
        from account_switcher import pinned_env_credential, probe_pinned_env_credential

        pin_key, _ = pinned_env_credential()
        if pin_key:
            pinned_acc = probe_pinned_env_credential()
    except Exception:
        pin_key, pinned_acc = "", None

    # 顶部：当前 active 账户的详尽 bar
    cur = pinned_acc if pin_key else (accounts.get(current) if current else None)
    lines: list[str] = []
    if pin_key:
        lines.append(
            f"📌 凭证被 env `{pin_key}` 钉死，真正在跑的是它（不是账户池里的 "
            f"`{current or '?'}`）；下面「其他账户」切了都**不生效**，"
            "要换号得改 .env 里的 token 或注释掉该行后重启服务。"
        )
        lines.append("")
    if cur and not cur.probe_error and cur.u7d is not None:
        lines.extend(
            _usage_single_account_lines(
                _account_usage_data(cur), account_label=("env-token（钉死）" if pin_key else cur.name)
            )
        )
    else:
        # current 探测失败 / 没识别 → 直接 fetch keychain 兜底
        data = fetch_quota_headers()
        if data.get("ok"):
            label = current or "未识别"
            lines.extend(_usage_single_account_lines(data, account_label=label))
        else:
            lines.append(f"⚠️ 当前账户用量获取失败：{data.get('error', '未知')}")

    # 其他账户的一行简表（按 score 降序，可用的先排）
    others = [a for a in accounts.values() if a.name != current]
    if others:
        # usable 在前；usable 段内按 score 降序；unusable 在后按 name
        others.sort(key=lambda a: (0 if a.usable else 1, -a.score, a.name))
        lines.append("")
        lines.append("**其他账户**")
        best_other = max((a for a in others if a.usable), key=lambda a: a.score, default=None)
        cur_score = cur.score if cur else 0.0
        cur_usable = bool(cur and cur.usable)
        for a in others:
            tail = ""
            if a is best_other and cur_usable and (a.score - cur_score) >= 0.15:
                tail = "（推荐切换）"
            elif a is best_other and not cur_usable:
                tail = "（当前不可用，候选）"
            lines.append(_usage_other_line(a, tail))

    # 自动切换开关状态
    auto_on = os.getenv("ACCOUNT_AUTO_SWITCH", "0").strip().lower() in ("1", "true", "yes", "on")
    cooldown = int(os.getenv("ACCOUNT_SWITCH_COOLDOWN_SEC", "1800"))
    lines.append("")
    if auto_on:
        lines.append(f"自动切换：✅ 已启用（冷却 {cooldown // 60} min · `/accounts` 看全景）")
    else:
        lines.append("自动切换：⏸ 未启用（`.env` 设 `ACCOUNT_AUTO_SWITCH=1` 打开）")

    # 底部账户切换按钮（点击即切换本机全局 Claude Code 账户，并原地重渲染 /usage）
    buttons = _account_switch_buttons(chat_id, for_usage=True) if chat_id else []
    if buttons:
        if any(b.get("value", {}).get("action") == "switch_usage" for b in buttons):
            lines.append("👇 点按钮切换 Claude Code 账户")
        reply = {"text": "\n".join(lines), "buttons": buttons}
        if not compact and len(accounts) > 1:
            chart = _usage_chart(accounts.values(), current)
            if chart:
                reply["trail"] = chart  # 正文下面、按钮上面
        return reply
    return "\n".join(lines)


# /all 卡片上切号按钮发的命令：`/all switch <名字>`，切完原地重出整张 /all
ALL_SWITCH_PREFIX = "/all switch "


def _all_buttons(buttons: list[dict], chat_id: str) -> list[dict]:
    """把 /usage 的按钮改成 /all 用的：刷新 → 重跑 /all，切号 → `/all switch <名字>`
    （切完还是这张 /all 卡，不会被换成 /usage）。没有刷新按钮就补一个。"""
    out: list[dict] = []
    for b in buttons or []:
        val = dict(b.get("value") or {})
        if val.get("action") == "switch_usage" and val.get("name"):
            val = {"action": "run_cmd", "cmd": ALL_SWITCH_PREFIX + val["name"], "cid": chat_id}
        elif val.get("action") == "run_cmd" and val.get("cmd") == "/usage":
            val = {**val, "cmd": "/all"}
        out.append({**b, "value": val})
    if not any((b["value"] or {}).get("cmd") == "/all" for b in out):
        out.append({"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/all", "cid": chat_id}})
    return out


# /all 卡片上「全局默认模型」那排按钮：`/all model <别名>`（用户 2026-11-15 要的）。
# 改的是本进程里**所有 Claude bot** 的 profile 默认模型：实时生效 + 写进 .env（重启后仍在）。
# 优先级不变：话题里 /model、/opus 钉的覆盖 > 群级默认（<PREFIX>_CHAT_MODEL_<chat_id>）> 这里。
ALL_MODEL_PREFIX = "/all model "
GLOBAL_MODEL_CHOICES: tuple[str, ...] = ("fable", "opus", "sonnet", "haiku")
GLOBAL_MODEL_LABEL = "**全局默认模型**"


def _registered_bots(bot) -> list:
    """本进程所有 bot（dispatcher 启动时注入的注册表）；拿不到就只有当前这个。"""
    try:
        import dispatcher

        bots = list(getattr(dispatcher, "_bots", {}).values())
    except Exception:
        bots = []
    if not bots and bot is not None:
        bots = [bot]
    return bots


def _claude_bots(bot) -> list:
    return [b for b in _registered_bots(bot) if str(getattr(b.profile, "runner", "")).lower() == "claude"]


def _global_model_alias(model: str) -> str:
    """模型串 → 按钮上的别名（fable / opus / sonnet / haiku），不是这四个就返回空串。"""
    value = (model or "").strip()
    resolved = MODEL_ALIASES.get(value.lower(), value)
    for alias in GLOBAL_MODEL_CHOICES:
        if MODEL_ALIASES[alias] == resolved:
            return alias
    return ""


def _set_global_default_model(bot, alias: str) -> str:
    """把所有 Claude bot 的默认模型改成 alias：内存里实时改 + 写 .env。
    返回要写在卡片标题下面的一行；完全成功返回空串（按钮上的 ● 自己会换）。"""
    alias = (alias or "").strip().lower()
    if not alias:
        return f"用法：`/all model {'|'.join(GLOBAL_MODEL_CHOICES)}`"
    if alias not in GLOBAL_MODEL_CHOICES:
        return f"❌ 不认识的模型 `{alias}`，可选 {' / '.join(GLOBAL_MODEL_CHOICES)}"
    targets = _claude_bots(bot)
    if not targets:
        return "❌ 本机没有 Claude bot，没改"
    model = MODEL_ALIASES[alias]

    for b in targets:
        b.profile.default_model = model
        b.store.set_default_model(model)

    # 多 profile 模式读 <PREFIX>_DEFAULT_MODEL，老的单 profile 模式读 DEFAULT_MODEL；
    # DEFAULT_MODEL 也是没写自己那行的 profile 的兜底，一起改才算「全局」。
    keys = [f"{b.profile.name.upper()}_DEFAULT_MODEL" for b in targets] if os.getenv("PROFILES") else []
    keys.append("DEFAULT_MODEL")
    errors: list[str] = []
    for key in dict.fromkeys(keys):
        os.environ[key] = model
        _, info = group_allowlist.set_env_line(key, model)
        if info.startswith("❌"):
            errors.append(info)
    if errors:
        return f"⚠️ 已生效，但没写进 .env（重启会丢）：{errors[0]}"
    return ""


def _all_model_buttons(bot, chat_id: str) -> list[dict]:
    """「全局默认模型」那排按钮，当前的前面带 ●。`group` 让卡片把它们单独排一行、上面写标题。"""
    current = getattr(bot.profile, "default_model", "") or bot.store.default_model
    on = _global_model_alias(current)
    label = GLOBAL_MODEL_LABEL if on else f"{GLOBAL_MODEL_LABEL}：`{current}`"
    return [
        {
            "text": ("● " if alias == on else "") + alias.capitalize(),
            "group": label,
            "value": {"action": "run_cmd", "cmd": ALL_MODEL_PREFIX + alias, "cid": chat_id},
        }
        for alias in GLOBAL_MODEL_CHOICES
    ]


# /all 卡片上「全局默认推理强度」那排按钮：`/all effort <档位>`（用户 2026-11-15 要的）。
# Claude bot 的默认强度只有一个来源：进程环境 CLAUDE_EFFORT（runner 每次 spawn 时实时读），
# 所以改它就是改所有 Claude bot。实时改 os.environ + 写 .env（重启后仍在）。
# 话题里 /effort、/max 这类钉的覆盖仍然优先；profile 的 claude env 文件里单独写了
# CLAUDE_EFFORT 的 bot 也不跟（runner 里那个优先级更高），会在卡上提示。
ALL_EFFORT_PREFIX = "/all effort "
GLOBAL_EFFORT_CHOICES: tuple[str, ...] = CLAUDE_EFFORT_LEVELS
GLOBAL_EFFORT_LABEL = "**全局默认推理强度**"
_EFFORT_NAMES = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh", "max": "Max"}


def _effort_name(level: str) -> str:
    return _EFFORT_NAMES.get(level, level.capitalize())


def _set_global_default_effort(bot, level: str) -> str:
    """把 Claude bot 的默认推理强度改成 level：内存（os.environ）实时改 + 写 .env。
    返回要写在卡片标题下面的一行；完全成功返回空串（按钮上的 ● 自己会换）。"""
    level = (level or "").strip().lower()
    if not level:
        return f"用法：`/all effort {'|'.join(GLOBAL_EFFORT_CHOICES)}`"
    if level not in GLOBAL_EFFORT_CHOICES:
        return f"❌ 不认识的强度 `{level}`，可选 {' / '.join(GLOBAL_EFFORT_CHOICES)}"

    os.environ["CLAUDE_EFFORT"] = level
    _, info = group_allowlist.set_env_line("CLAUDE_EFFORT", level)
    if info.startswith("❌"):
        return f"⚠️ 已生效，但没写进 .env（重启会丢）：{info}"

    pinned = []
    for b in _claude_bots(bot):
        own = (load_claude_extra_env(b.profile).get("CLAUDE_EFFORT") or "").strip().lower()
        if own and own != level:
            pinned.append(f"{b.profile.name}={own}")
    if pinned:
        return f"⚠️ 这些 bot 自己的 env 文件钉了强度，不跟：{'、'.join(pinned)}"
    return ""


def _all_effort_buttons(chat_id: str) -> list[dict]:
    """「全局默认推理强度」那排按钮，当前的前面带 ●；没配就是 CLI 默认，写在小标题里。"""
    current = (os.getenv("CLAUDE_EFFORT") or "").strip().lower()
    on = current if current in GLOBAL_EFFORT_CHOICES else ""
    if on:
        label = GLOBAL_EFFORT_LABEL
    elif current:
        label = f"{GLOBAL_EFFORT_LABEL}：`{current}`"
    else:
        label = f"{GLOBAL_EFFORT_LABEL}：CLI 默认"
    return [
        {
            "text": ("● " if level == on else "") + _effort_name(level),
            "group": label,
            "value": {"action": "run_cmd", "cmd": ALL_EFFORT_PREFIX + level, "cid": chat_id},
        }
        for level in GLOBAL_EFFORT_CHOICES
    ]


# ── 本群默认模型 / 推理强度（用户 2026-11-15 要的）─────────────────────────
# 同一张 /all 卡、同一组按钮，**在哪儿按决定改哪儿**：私聊里改的是全局（上面两个函数），
# 群里改的只是这个群（含它所有话题），落在 <PREFIX>_CHAT_MODEL_<chat_id> /
# <PREFIX>_CHAT_EFFORT_<chat_id>（bot_config 启动时扫、SessionStore 取用时实时查）。
# 「跟随全局」= 删掉本群那行，回到全局默认。优先级：话题里 /model、/effort 覆盖 > 本群 > 全局。
FOLLOW_GLOBAL = "global"
_FOLLOW_GLOBAL_WORDS = {"global", "reset", "default", "全局", "跟随全局"}


def _is_group_chat(chat_id: str, user_id: str) -> bool:
    """和 dispatcher 同一个判定：私聊的会话键就是 user_id。"""
    return bool(chat_id) and chat_id.split(":", 1)[0] != user_id


def _set_chat_default(bot, chat_id: str, kind: str, value: str) -> str:
    """改本群的默认模型（kind="model"）或推理强度（kind="effort"）：内存实时改 + 写 .env。
    返回要写在卡片标题下面的一行；完全成功返回空串。"""
    raw_chat = (chat_id or "").split(":", 1)[0]
    profile = bot.profile
    if kind == "model":
        mapping, choices, suffix, what = profile.chat_default_model, GLOBAL_MODEL_CHOICES, "MODEL", "模型"
    else:
        mapping, choices, suffix, what = profile.chat_default_effort, GLOBAL_EFFORT_CHOICES, "EFFORT", "强度"
    key = f"{profile.name.upper()}_CHAT_{suffix}_{raw_chat}"

    value = (value or "").strip().lower()
    if not value:
        return f"用法：`/all {kind} {'|'.join(choices)}|{FOLLOW_GLOBAL}`"
    if value in _FOLLOW_GLOBAL_WORDS:
        mapping.pop(raw_chat, None)
        os.environ.pop(key, None)
        _, info = group_allowlist.remove_env_line(key)
    elif value in choices:
        stored = MODEL_ALIASES[value] if kind == "model" else value
        mapping[raw_chat] = stored
        os.environ[key] = stored
        _, info = group_allowlist.set_env_line(key, stored)
    else:
        return f"❌ 不认识的{what} `{value}`，可选 {' / '.join(choices)} / {FOLLOW_GLOBAL}"
    if info.startswith("❌"):
        return f"⚠️ 已生效，但没写进 .env（重启会丢）：{info}"
    return ""


def _global_model_name(bot) -> str:
    current = getattr(bot.profile, "default_model", "") or bot.store.default_model
    alias = _global_model_alias(current)
    return alias.capitalize() if alias else current


def _chat_model_buttons(bot, chat_id: str) -> list[dict]:
    """群里的「本群默认模型」那排：跟随全局 + 四个模型，当前的前面带 ●。"""
    own = (getattr(bot.profile, "chat_default_model", {}) or {}).get(chat_id.split(":", 1)[0])
    on = _global_model_alias(own) if own else FOLLOW_GLOBAL
    label = f"**本群默认模型**（全局 {_global_model_name(bot)}）"
    if own and not on:
        label += f"：`{own}`"
    options = [(FOLLOW_GLOBAL, "跟随全局")] + [(a, a.capitalize()) for a in GLOBAL_MODEL_CHOICES]
    return [
        {
            "text": ("● " if key == on else "") + text,
            "group": label,
            "value": {"action": "run_cmd", "cmd": ALL_MODEL_PREFIX + key, "cid": chat_id},
        }
        for key, text in options
    ]


def _chat_effort_buttons(bot, chat_id: str) -> list[dict]:
    """群里的「本群默认推理强度」那排：跟随全局 + low~max，当前的前面带 ●。"""
    own = (getattr(bot.profile, "chat_default_effort", {}) or {}).get(chat_id.split(":", 1)[0])
    own = (own or "").strip().lower()
    on = own if own in GLOBAL_EFFORT_CHOICES else ("" if own else FOLLOW_GLOBAL)
    glob = _profile_default_effort(bot.store, bot, "claude")
    label = f"**本群默认推理强度**（全局 {_effort_name(glob) if glob else 'CLI 默认'}）"
    if own and not on:
        label += f"：`{own}`"
    options = [(FOLLOW_GLOBAL, "跟随全局")] + [(lv, _effort_name(lv)) for lv in GLOBAL_EFFORT_CHOICES]
    return [
        {
            "text": ("● " if key == on else "") + text,
            "group": label,
            "value": {"action": "run_cmd", "cmd": ALL_EFFORT_PREFIX + key, "cid": chat_id},
        }
        for key, text in options
    ]


def _codex_left_line(row: dict) -> str:
    """codex /all 的一个号一行：`● `gulibowa` 剩 **95%** · 12/23 14:04 重置 (6天13小时后)`。
    有两个窗口时按更紧的那个算剩余和重置时刻。"""
    head = ("● " if row.get("active") else "") + f"`{row['name']}`"
    u = row.get("usage") or {}
    if not u.get("ok"):
        return f"{head} ⚠️ 查不到：{u.get('error') or '?'}"
    used, reset = u.get("used"), u.get("reset_at")
    sec = u.get("secondary_used")
    if sec is not None and (used is None or sec > used):
        used, reset = sec, u.get("secondary_reset_at") or reset
    parts = [f"剩 **{_fmt_left_pct(None if used is None else used / 100)}**"]
    if u.get("limit_reached"):
        parts.append("⛔ 已撞墙")
    if reset:
        parts.append(_fmt_reset(reset, countdown=True))
    return f"{head} " + " · ".join(parts)


def _codex_all_view(chat_id: str) -> tuple[str, list[dict]]:
    """codex runner 的 /all（用户 2026-12-17：「只显示俩账户剩多少并且可以点击切换就行，简单点」）：
    每个保存的号一行剩余，按钮一个号一个（● 是正在用的）+ 刷新。
    不放上下文 / Runner / 模型 / 服务器状态。"""
    from codex_account_switcher import list_accounts_summary

    rows = list_accounts_summary(with_usage=True)
    lines = ["📊 **Codex 账号**", ""]
    lines += [_codex_left_line(r) for r in rows]
    if not rows:
        lines.append("还没有保存任何 codex 账号：先发 `/switch save` 把当前号存下来")
    elif not any(r.get("active") for r in rows):
        lines.append("⚠️ 当前登录的号没保存，切走就回不来了——先发 `/switch save`")
    buttons = (
        [
            {
                "text": ("● " if r.get("active") else "") + r["name"],
                "value": {"action": "run_cmd", "cmd": ALL_SWITCH_PREFIX + r["name"], "cid": chat_id},
            }
            for r in rows
        ]
        if len(rows) > 1
        else []
    )
    buttons.append({"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/all", "cid": chat_id}})
    return "\n".join(lines), buttons


async def _get_all(args: str, user_id: str, chat_id: str, store: SessionStore, bot=None) -> "str | dict":
    """/all：用量 + 服务器状态一张卡，刷新按钮两块一起刷，右上角是刷新时间。

    样式按用户 2026-11-04 给的样板：用量用精简版（见 _get_env_token_usage compact），
    服务器用 server_stats 的精简版；切号按钮紧跟在用量下面，服务器状态在按钮下面。
    返回 dict 多两个键给卡片排版：`corner`（右上角小字）、`after`（按钮下面的正文）。
    """
    import server_stats

    cur = await store.get_current_raw(user_id, chat_id)
    runner = str(cur.get("runner") or getattr(getattr(bot, "profile", None), "runner", "claude")).lower()

    is_admin = bot is not None and user_acl.is_admin(bot.profile, user_id)
    in_group = _is_group_chat(chat_id, user_id)
    headline = ""
    sub = (args or "").split(None, 1)
    if len(sub) == 2 and sub[0].lower() == "switch":
        switch = {"agy": _switch_agy_account, "codex": _switch_codex_account}.get(runner, _switch_claude_account)
        if runner == "codex" and not _codex_is_admin(bot, user_id):
            result = _CODEX_ADMIN_ONLY
        else:
            result = await asyncio.to_thread(switch, sub[1].strip())
        first = (result or "").split("\n", 1)[0].strip()
        if first and not first.startswith("✅"):
            headline = first  # 切成功了卡上自然能看出来（● 换了），只有失败才写一行
    elif sub and sub[0].lower() in ("model", "effort"):
        # 私聊里改全局（所有 Claude bot、所有群），群里只改本群。都只给管理员。
        kind = sub[0].lower()
        value = sub[1] if len(sub) == 2 else ""
        what = "模型" if kind == "model" else "推理强度"
        scope = "本群" if in_group else "全局"
        if bot is None:
            headline = "❌ 内部错误：缺少 bot 上下文"
        elif not is_admin:
            headline = f"⛔ 只有管理员能改{scope}默认{what}"
        elif in_group:
            headline = await asyncio.to_thread(_set_chat_default, bot, chat_id, kind, value)
        else:
            setter = _set_global_default_model if kind == "model" else _set_global_default_effort
            headline = await asyncio.to_thread(setter, bot, value)

    if runner == "codex":
        try:
            text, buttons = await asyncio.to_thread(_codex_all_view, chat_id)
        except Exception as e:
            text, buttons = (
                f"📊 **Codex 账号**\n\n❌ 读取账号失败：{type(e).__name__}",
                [{"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/all", "cid": chat_id}}],
            )
        if headline:
            title, _, rest = text.partition("\n")
            text = f"{title}\n\n{headline}\n{rest}"
        if not chat_id:
            return text
        return {
            "text": text,
            "buttons": buttons,
            "corner": datetime.now(server_stats._TZ).strftime("%m-%d %H:%M:%S 刷新"),
        }

    async def _usage():
        if runner == "claude":
            # 走线程：会给每个 token 发一次真实 API 探测（见 /usage 的说明）
            return await asyncio.to_thread(_get_usage, chat_id, True)
        return await handle_command("usage", "", user_id, chat_id, store, bot=bot)

    usage, server = await asyncio.gather(_usage(), asyncio.to_thread(server_stats.get_report, True))
    if isinstance(usage, dict):
        usage_text, buttons = usage.get("text") or "", usage.get("buttons") or []
    else:
        usage_text, buttons = usage or "", []
    if headline:
        title, _, rest = usage_text.partition("\n")
        usage_text = f"{title}\n\n{headline}\n{rest}"

    if not chat_id:
        return f"{usage_text}\n\n{server}"
    all_buttons = _all_buttons(buttons, chat_id)
    if is_admin and str(getattr(bot.profile, "runner", "")).lower() == "claude":
        if in_group:
            all_buttons += _chat_model_buttons(bot, chat_id) + _chat_effort_buttons(bot, chat_id)
        else:
            all_buttons += _all_model_buttons(bot, chat_id) + _all_effort_buttons(chat_id)
    now = datetime.now(server_stats._TZ)
    return {"text": usage_text, "buttons": all_buttons, "after": server, "corner": now.strftime("%m-%d %H:%M:%S 刷新")}


def _list_mcp() -> str:
    """调用 claude mcp list 获取已配置的 MCP servers"""
    try:
        result = subprocess.run([CLAUDE_CLI, "mcp", "list"], capture_output=True, text=True, timeout=10, check=False)
        output = result.stdout.strip()
    except Exception as e:
        return f"❌ 获取 MCP 列表失败：{e}"

    if not output:
        return "暂无已配置的 MCP servers。\n\n用 `claude mcp add` 在终端添加。"

    return f"🔌 **已配置的 MCP Servers**\n\n{output}"


def _context_window_for(model: str) -> int:
    m = (model or "").lower()
    if "gemini" in m:
        return 1_048_576
    if "1m" in m:
        return 1_000_000
    if m.startswith("gpt-5") or "codex" in m:
        return 258_400
    return 200_000


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if n >= 1000:
        return f"{n / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    return str(n)


def _find_codex_session_file(session_id: str) -> str:
    if not session_id:
        return ""
    root = os.path.expanduser("~/.codex/sessions")
    if not os.path.isdir(root):
        return ""
    suffix = f"{session_id}.jsonl"
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            if name.endswith(suffix):
                return os.path.join(dirpath, name)
    return ""


def _normalize_codex_usage(raw: dict) -> dict:
    input_tokens = int(raw.get("input_tokens", 0) or 0)
    cached = int(raw.get("cached_input_tokens", 0) or 0)
    usage = {
        "input_tokens": input_tokens,
        "output_tokens": int(raw.get("output_tokens", 0) or 0),
        "reasoning_output_tokens": int(raw.get("reasoning_output_tokens", 0) or 0),
    }
    if cached:
        usage["_cached_input_tokens"] = cached
    return usage


def _read_last_usage(session_id: str | None, runner: str = "claude") -> dict:
    """从 runner session 文件倒着找最后一次 usage。"""
    if not session_id:
        return {}
    runner = (runner or "claude").lower()
    fpath = _find_codex_session_file(session_id) if runner == "codex" else _find_session_file(session_id)
    if not fpath:
        return {}
    try:
        with open(fpath, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return {}
    for raw in reversed(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if runner == "codex":
            payload = d.get("payload") or {}
            if d.get("type") == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info") or {}
                usage = _normalize_codex_usage(info.get("last_token_usage") or {})
                window = int(info.get("model_context_window") or 0)
                if window:
                    usage["_context_window"] = window
                return usage
            if d.get("type") == "turn.completed" and isinstance(d.get("usage"), dict):
                return _normalize_codex_usage(d["usage"])
        else:
            if d.get("type") != "assistant":
                continue
            usage = (d.get("message") or {}).get("usage") or {}
            if usage:
                return usage
    return {}


def _format_context_line(
    session_id: str | None, model: str, runner: str = "claude", current_usage: dict | None = None
) -> str:
    usage = current_usage or _read_last_usage(session_id, runner=runner)
    if not usage:
        return "上下文: （暂无数据，发一条消息后可见）"
    total = (
        int(usage.get("input_tokens", 0) or 0)
        + int(usage.get("cache_read_input_tokens", 0) or 0)
        + int(usage.get("cache_creation_input_tokens", 0) or 0)
        + int(usage.get("output_tokens", 0) or 0)
    )
    # qoder 不回 token 数，只给上下文占比：runner 按「占比 × 模型窗口」估出 _context_tokens
    ratio = usage.get("_context_ratio")
    if total <= 0:
        total = int(usage.get("_context_tokens") or 0)
    if total <= 0:
        if isinstance(ratio, (int, float)) and ratio > 0:
            return f"上下文: `{ratio * 100:.1f}%`"
        return "上下文: （无）"
    window = int(usage.get("_context_window") or 0) or _context_window_for(model)
    pct = ratio * 100 if isinstance(ratio, (int, float)) and ratio > 0 else total / window * 100
    return f"上下文: `{_fmt_tokens(total)} / {_fmt_tokens(window)} ({pct:.1f}%)`"


def _fetch_codex_rate_limits(timeout: float = 8.0) -> dict:
    """通过 Codex app-server 读取当前账户的实时额度快照。"""
    proc = None
    try:
        from codex_runner import resolve_codex_bin

        proc = subprocess.Popen(
            [resolve_codex_bin(os.getenv("CODEX_BIN", "").strip() or None), "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        assert proc.stdin is not None and proc.stdout is not None

        def _send(message: dict) -> None:
            proc.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
            proc.stdin.flush()

        def _read_response(request_id: int, deadline: float) -> dict:
            while time.monotonic() < deadline:
                remaining = max(0.0, deadline - time.monotonic())
                ready, _, _ = select.select([proc.stdout], [], [], remaining)
                if not ready:
                    break
                raw = proc.stdout.readline()
                if not raw:
                    break
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if message.get("id") == request_id:
                    return message
            return {}

        deadline = time.monotonic() + timeout
        _send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "cc-lark", "version": "1"}}})
        initialized = _read_response(1, deadline)
        if not initialized.get("result"):
            return {}
        _send({"method": "initialized", "params": {}})
        _send({"id": 2, "method": "account/rateLimits/read"})
        response = _read_response(2, deadline)
        snapshot = (response.get("result") or {}).get("rateLimits") or {}
        if snapshot:
            snapshot = dict(snapshot)
            snapshot["_source"] = "live"
        return snapshot
    except (OSError, BrokenPipeError, ValueError):
        return {}
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def _read_latest_codex_rate_limits() -> dict:
    """实时 RPC 暂不可用时，读取所有 Codex 任务中最新上报的额度。"""
    root = os.path.expanduser("~/.codex/sessions")
    try:
        paths = glob.glob(os.path.join(root, "*", "*", "*", "*.jsonl"))
        paths.sort(key=os.path.getmtime, reverse=True)
    except OSError:
        return {}
    for path in paths[:30]:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            continue
        for raw in reversed(lines):
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            payload = event.get("payload") or {}
            if event.get("type") != "event_msg" or payload.get("type") != "token_count":
                continue
            limits = payload.get("rate_limits") or {}
            if not limits:
                continue
            snapshot = {"_source": "reported"}
            for key in ("primary", "secondary"):
                window = limits.get(key) or {}
                if window.get("used_percent") is not None:
                    snapshot[key] = {
                        "usedPercent": window.get("used_percent"),
                        "windowDurationMins": window.get("window_minutes"),
                        "resetsAt": window.get("resets_at"),
                    }
            if snapshot.keys() - {"_source"}:
                return snapshot
    return {}


def _codex_window_label(minutes) -> str:
    """把窗口时长（分钟）翻成中文标签：7天 / 1天 / 5小时 / …"""
    if minutes and minutes % 10080 == 0:
        return f"{minutes // 10080 * 7}天"
    if minutes and minutes % 1440 == 0:
        return f"{minutes // 1440}天"
    if minutes and minutes % 60 == 0:
        return f"{minutes // 60}小时"
    if minutes:
        return f"{minutes}分钟"
    return "当前窗口"


def _format_codex_window(window: dict) -> str:
    used = window.get("usedPercent")
    if used is None:
        return ""
    label = _codex_window_label(window.get("windowDurationMins"))
    return f"{label} {float(used):.1f}%"


def _fmt_codex_reset_ts(ts) -> str:
    """codex resets_at（unix 秒）→ '07/26 23:01（6天3h 后）'。窗口常跨天，故带天。"""
    if not ts:
        return "未知"
    try:
        dt = datetime.fromtimestamp(int(ts))
        diff = (dt - datetime.now()).total_seconds()
        if diff <= 0:
            return f"{dt.strftime('%m/%d %H:%M')}（已重置）"
        days = int(diff // 86400)
        hours = int((diff % 86400) // 3600)
        minutes = int((diff % 3600) // 60)
        if days:
            rel = f"{days}天{hours}h 后"
        elif hours:
            rel = f"{hours}h{minutes}m 后"
        else:
            rel = f"{minutes}m 后"
        return f"{dt.strftime('%m/%d %H:%M')}（{rel}）"
    except Exception:
        return str(ts)


def _get_codex_rate_limits() -> dict:
    """实时拉 Codex 额度快照；实时 RPC 不可用时回退到最近任务上报。"""
    rate_limits = _fetch_codex_rate_limits()
    if not rate_limits:
        # app-server 传输运行中推送的快照（几分钟内就有一份）比翻 session 文件新
        from codex_quota_watcher import read_pushed_rate_limits

        rate_limits = read_pushed_rate_limits()
        if rate_limits:
            rate_limits = {**rate_limits, "_source": "reported"}
    if not rate_limits:
        rate_limits = _read_latest_codex_rate_limits()
    return rate_limits


def _format_codex_rate_line(_session_id: str | None = None) -> str:
    """实时获取 Codex 额度的紧凑一行版（用于 /status）；失败不回退历史快照。"""
    rate_limits = _get_codex_rate_limits()
    parts = [part for key in ("primary", "secondary") if (part := _format_codex_window(rate_limits.get(key) or {}))]
    if not parts:
        return "Codex 配额: `实时获取失败，请稍后重试`"
    suffix = "（最近任务上报）" if rate_limits.get("_source") == "reported" else ""
    return f"Codex 配额{suffix}: `{' · '.join(parts)}`"


def _codex_usage_bar_lines(rate_limits: dict) -> list[str]:
    """把 codex 各窗口渲染成 cloud（Claude Max）风格的进度条 + 重置倒计时。

    每个有 usedPercent 的窗口生成 3 行：空行 + **X窗口** + 进度条(+重置)。
    """
    lines: list[str] = []
    for key in ("primary", "secondary"):
        window = rate_limits.get(key) or {}
        used = window.get("usedPercent")
        if used is None:
            continue
        label = _codex_window_label(window.get("windowDurationMins"))
        lines.append("")
        lines.append(f"**{label}窗口**")
        lines.append(_fmt_pct_bar(float(used) / 100))
        resets = window.get("resetsAt")
        if resets:
            lines.append(f"重置时间：{_fmt_codex_reset_ts(resets)}")
    return lines


# agy 的 /usage 在 print 模式下可用（slash command 默认展开，要禁才用
# --disable-slash-commands），输出是每行 tab 分隔的四段：
#   Gemini Models\tWeekly Limit Remaining\t100%\t2026-09-14T04:41:43Z
# 实测连跑两次百分比不变 → 查额度本身不消耗额度。只有 OAuth 登录才有额度概念，
# API key 模式（modelProvider=gemini）拿不到，此时返回空列表。
_AGY_QUOTA_TIMEOUT = 60


def _agy_iso_to_unix(text: str) -> int | None:
    """agy 的重置时刻是 ISO8601 UTC（...Z）→ unix 秒，好复用 codex 那套渲染。"""
    if not text:
        return None
    try:
        return int(datetime.fromisoformat(text.strip().replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _agy_profile_home(profile) -> str:
    """profile 的 agy 跑在哪个 HOME 下（<PREFIX>_AGY_HOME）；空串 = bot 进程自己的 HOME。"""
    return (getattr(profile, "agy_home", "") or "").strip() if profile is not None else ""


def _agy_api_key_provider(profile) -> str:
    """profile 走 API key 时返回 provider 名（如 "gemini"），走 OAuth 返回空串。"""
    return (getattr(profile, "agy_model_provider", "") or "").strip() if profile is not None else ""


def _agy_oauth_email(home: str = "") -> str:
    """从 agy 的 OAuth 凭证文件读登录邮箱。

    这是 Linux 的存法（`<HOME>/.gemini/antigravity-cli/antigravity-oauth-token`，
    JSON 里有 `id_token_email`）；macOS 存在 keychain，归 agy_account_switcher 管。
    读不到返回空串。
    """
    path = os.path.join(home or os.path.expanduser("~"), ".gemini", "antigravity-cli", "antigravity-oauth-token")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    email = data.get("id_token_email") if isinstance(data, dict) else None
    return email.strip() if isinstance(email, str) else ""


def _fetch_agy_quota(profile=None) -> list[dict]:
    """实时拉 agy 的订阅额度快照；拿不到就返回空列表（调用方降级提示）。

    传了 profile 就照 runner 的方式起 agy：用它的 agy_bin，HOME 用它的 agy_home。
    这样查到的是这个 bot 自己那个号的额度，不是本机全局登录的那个号。
    """
    home = _agy_profile_home(profile)
    env = None
    if home:
        env = os.environ.copy()
        env["HOME"] = home
    try:
        proc = subprocess.run(
            [
                resolve_agy_bin(getattr(profile, "agy_bin", "") or None),
                "--add-dir",
                tempfile.gettempdir(),
                "--print-timeout",
                f"{_AGY_QUOTA_TIMEOUT}s",
                "-p",
                "/usage",
            ],
            capture_output=True,
            text=True,
            timeout=_AGY_QUOTA_TIMEOUT + 15,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    rows: list[dict] = []
    for line in (proc.stdout or "").splitlines():
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 3 or not parts[2].endswith("%"):
            continue
        try:
            pct = float(parts[2].rstrip("%"))
        except ValueError:
            continue
        # float() 会接受 "NaN"/"inf"，放过去会渲染成 `nan%` 和错乱的条形
        if not math.isfinite(pct):
            continue
        pct = max(0.0, min(100.0, pct))
        rows.append(
            {
                "group": parts[0],
                "window": parts[1],
                "remaining_pct": pct,
                "resets_at": parts[3] if len(parts) > 3 else "",
            }
        )
    return rows


def _agy_usage_bar_lines(rows: list[dict]) -> list[str]:
    """按模型组分节渲染。注意 agy 报的是**剩余**，条形填充即剩余量。"""
    lines: list[str] = []
    for group in dict.fromkeys(r["group"] for r in rows):  # 去重但保留出现顺序
        lines.append("")
        lines.append(f"**{group}**")
        for row in (r for r in rows if r["group"] == group):
            label = row["window"].replace("Limit Remaining", "").strip() or row["window"]
            lines.append(f"{label} 剩余 {_fmt_pct_bar(row['remaining_pct'] / 100)}")
            ts = _agy_iso_to_unix(row["resets_at"])
            if ts:
                lines.append(f"重置时间：{_fmt_codex_reset_ts(ts)}")
    return lines


def _qoder_plan_lines(profile) -> list[str]:
    """Qoder 套餐额度（交互式 /usage 面板里那几行）；读不到就给一句原因。"""
    from qoder_runner import fetch_qoder_plan_usage

    try:
        u = fetch_qoder_plan_usage(
            getattr(profile, "qoder_bin", "") or None,
            getattr(profile, "qoder_config_dir", "") or None,
            getattr(profile, "qoder_api_key", "") or None,
        )
    except Exception as e:
        return [f"**订阅额度**：读取失败（{type(e).__name__}: {str(e)[:120]}）"]
    head = "**订阅额度**"
    if u.get("plan"):
        head += f" — {u['plan']}"
        if u.get("expires"):
            head += f"（{u['expires']} 到期）"
    lines = [head]
    for key, label in (("plan_credits", "套餐 credits"), ("addon_credits", "加购 credits")):
        used_total = u.get(key)
        if not used_total:
            continue
        used, total = used_total
        if total <= 0:
            lines.append(f"{label}：已用 {used:g}（无额度）")
            continue
        left = max(total - used, 0)
        lines.append(f"{label} 剩余 {_fmt_pct_bar(left / total)}")
        lines.append(f"已用 {used:g} / {total:g}，剩 {left:g}")
    org = u.get("org_package")
    if org and org.upper() != "N/A":
        lines.append(f"组织资源包：{org}")
    return lines


def _kiro_plan_lines(profile) -> list[str]:
    """Kiro 套餐额度（交互式 /usage 面板）；读不到就给一句原因。"""
    from kiro_runner import fetch_kiro_plan_usage

    try:
        u = fetch_kiro_plan_usage(getattr(profile, "kiro_bin", "") or None)
    except Exception as e:
        return [f"**订阅额度**：读取失败（{type(e).__name__}: {str(e)[:120]}）"]
    head = "**订阅额度**"
    if u.get("plan"):
        head += f" — {u['plan']}"
    if u.get("resets"):
        head += f"（{u['resets']} 重置）"
    lines = [head]
    used, total = u["plan_credits"]
    if total > 0:
        left = max(total - used, 0)
        lines.append(f"套餐 credits 剩余 {_fmt_pct_bar(left / total)}")
        lines.append(f"已用 {used:g} / {total:g}，剩 {left:g}")
    else:
        lines.append(f"套餐 credits：已用 {used:g}（无额度）")
    if u.get("overage"):
        lines.append(f"超额：{u['overage']}")
    return lines


def _session_model(store, cur: dict, chat_id: str, runner: str = "") -> str:
    """会话实际用的模型：/model 覆盖 > 群级默认（<PREFIX>_CHAT_MODEL_<chat_id>）> profile 默认。"""
    override = cur.get("model_override")
    if override:
        return override
    resolver = getattr(store, "default_model_for", None)
    if resolver is None:
        return store.default_model
    return resolver(chat_id, runner or cur.get("runner"))


def _runner_default_model(bot, runner: str) -> str:
    profile = getattr(bot, "profile", None)
    if profile and getattr(profile, "runner", "") == runner and getattr(profile, "default_model", ""):
        return profile.default_model
    if runner == "codex":
        return _codex_model_buttons()[0][0]
    if runner == "opencode":
        return "google/gemini-3.8-flash"
    if runner == "mimo":
        return "quotio/claude-opus-4-8"
    if runner == "grok":
        return "wow-gpt"
    if runner == "maka":
        return "deepseek-v4-flash"
    if runner == "agy":
        return "gemini-3.8-flash"
    if runner == "qoder":
        # Qwen3.8-Flash 限时免费（/model 面板 0.10x、实测 0 credits），Auto 一轮能吃掉几十 credits
        return "Qwen3.8-Flash"
    if runner == "kiro":
        return "auto"
    if runner == "pi":
        from pi_runner import default_model as pi_default_model

        return pi_default_model(getattr(profile, "name", "") if profile else "")
    if runner == "dots":
        return "dots"
    return "sonnet[1m]"


def _get_quota_compact() -> str:
    """获取 Claude Max 5h/7d 用量的紧凑一行版本，失败返回空串。"""
    data = fetch_quota_headers()
    if not data.get("ok"):
        return ""
    parts = []
    if data["u5h"] is not None:
        parts.append(f"5h {data['u5h'] * 100:.1f}%")
    if data["u7d"] is not None:
        parts.append(f"7d {data['u7d'] * 100:.1f}%")
    tail = ""
    if data["r5h"]:
        try:
            dt = datetime.fromtimestamp(data["r5h"])
            diff = dt - datetime.now()
            h_ = int(diff.total_seconds() // 3600)
            m_ = int((diff.total_seconds() % 3600) // 60)
            tail = f"（5h 重置 {h_}h{m_}m 后）"
        except Exception:
            pass
    return f"Claude 配额: `{' · '.join(parts)}` {tail}".strip()


def _get_accounts() -> str:
    """渲染 /accounts 命令——展示所有保存账户的 5h/7d 用量、score、可用性。"""
    try:
        from account_switcher import AccountSwitcher, current_account_name, probe_all
    except Exception as e:
        return f"❌ account_switcher 加载失败：{e}"
    try:
        from account_switcher import active_env_token_name, env_token_names, probe_env_tokens

        if env_token_names():
            accounts, current = probe_env_tokens(), active_env_token_name()
        else:
            accounts, current = probe_all(), current_account_name()
    except Exception as e:
        return f"❌ 探测账户失败：{e}"
    sw = AccountSwitcher()  # 无 send_fn、纯渲染
    return sw.render_matrix(accounts, current)


def _claude_switch_rows() -> tuple[list[dict], bool]:
    """切换按钮的数据源 → (rows, token_mode)。每行至少有 name / active。

    登记了 env token 池时切的是 token（账户池被 env 钉死、切了也不生效）；
    否则是 ~/.claude/accounts 里的 saved 账户。"""
    from account_switcher import env_token_names, list_accounts_summary, list_env_tokens

    if env_token_names():
        return list_env_tokens(), True
    return list_accounts_summary(), False


# token 池分两档（account_switcher.TIER_*）：Fable 档的切换目标写成 `fable:<名>`
# （token 名不许带冒号，不会撞名）。`/switch fable:温泉`、`/switch fable 温泉`、
# `/all switch fable:温泉`、/usage 按钮的 name 都用这个写法；不带前缀的是 Opus 等那档。
FABLE_SWITCH_PREFIX = "fable:"
TOKEN_TIER_USES = {"main": "Opus 等用", "fable": "Fable 用"}
TOKEN_TIER_GROUPS = {t: f"**{u}哪个号**" for t, u in TOKEN_TIER_USES.items()}


def _parse_switch_target(raw: str) -> tuple[str, str]:
    """切号目标 → (档位, 名字)：`fable:温泉` / `fable 温泉` → ("fable", "温泉")，
    其余 → ("main", 原样)。"""
    text = (raw or "").strip()
    low = text.lower()
    if low.startswith(FABLE_SWITCH_PREFIX):
        return "fable", text[len(FABLE_SWITCH_PREFIX) :].strip()
    head, _, rest = text.partition(" ")
    if head.lower() == "fable" and rest.strip():
        return "fable", rest.strip()
    return "main", text


def switch_target_label(raw: str) -> str:
    """toast 上的人话：`fable:温泉` → `温泉（Fable 用）`。"""
    tier, name = _parse_switch_target(raw)
    return f"{name}（Fable 用）" if tier == "fable" else name


def _account_switch_buttons(chat_id: str, *, for_usage: bool = False) -> list[dict]:
    """账户切换按钮列表——`/switch` 无参选择卡与 `/usage` 底部复用同一份。

    active 账户前缀 `●`。读取失败或没有保存账户时返回空列表（调用方自行降级）。
    登记了 token 池（>1 个）时按钮分两排（带 `group` 小标题）：「Opus 等用哪个号」
    「Fable 用哪个号」，Fable 那排的目标名写成 `fable:<名>`（见 _parse_switch_target）。

    for_usage=False（`/switch` 选择卡）：点击发 `/switch <名称>`，把当前卡片刷成
    切换结果文本。
    for_usage=True（`/usage` 底部）：
    - 仅当保存了 >1 个账户时，才展示各账户的切换按钮（点击走 `switch_usage` 动作原地重渲染）；
    - 若只有 1 个账户或没有保存账户，不展示无意义的切换按钮；
    - 只要 for_usage=True 且有 chat_id，末尾必带「🔄 刷新」按钮，点击原地重跑 `/usage`。
    """
    try:
        rows, token_mode = _claude_switch_rows()
    except Exception:
        rows, token_mode = [], False
    # (档位前缀, ● 看哪个字段, 小标题)；不是 token 池就只有一排、不带小标题
    tiers = [("", "active", None)]
    if token_mode and len(rows) > 1:
        tiers = [
            ("", "active", TOKEN_TIER_GROUPS["main"]),
            (FABLE_SWITCH_PREFIX, "fable_active", TOKEN_TIER_GROUPS["fable"]),
        ]

    def _btn(row: dict, prefix: str, flag: str, group: str | None, value: dict) -> dict:
        b = {"text": ("● " if row.get(flag) else "") + row["name"], "value": value}
        if group:
            b["group"] = group
        return b

    buttons: list[dict] = []
    if for_usage:
        if len(rows) > 1:
            for prefix, flag, group in tiers:
                for row in rows:
                    value = {"action": "switch_usage", "name": prefix + row["name"], "cid": chat_id}
                    buttons.append(_btn(row, prefix, flag, group, value))
        if chat_id:
            buttons.append({"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/usage", "cid": chat_id}})
        return buttons

    for prefix, flag, group in tiers:
        for row in rows:
            value = {"action": "run_cmd", "cmd": f"/switch {prefix}{row['name']}", "cid": chat_id}
            buttons.append(_btn(row, prefix, flag, group, value))
    return buttons


def _get_account_switch_picker(chat_id: str) -> dict | str:
    """构建 `/switch` 无参数时的账户选择卡片，不发 quota 探测请求。"""
    try:
        rows, token_mode = _claude_switch_rows()
    except Exception as e:
        return f"❌ 读取 Claude Code 账户失败：{e}"
    if not rows:
        return "❌ 没有已保存的 Claude Code 账户。请先在本机运行 `claude-switch save <名称>`。"

    current = next((row["name"] for row in rows if row.get("active")), None)
    if token_mode:
        fable = next((row["name"] for row in rows if row.get("fable_active")), current)
        cur_line = (
            f"当前 token：`{current}`" if fable == current else f"当前 token：Opus 等用 `{current}`，Fable 用 `{fable}`"
        )
        return {
            "text": (
                "👤 **切换 Claude token**\n"
                f"{cur_line}\n"
                "新启动的任务立即用选中的 token；不改变当前 chat 的 runner / model。"
            ),
            "buttons": _account_switch_buttons(chat_id),
        }
    current_line = f"当前账户：`{current}`" if current else "当前账户：`未识别`"
    return {
        "text": (
            "👤 **切换 Claude Code 账户**\n"
            f"{current_line}\n"
            "该操作只切换本机全局 Claude Code 凭证，不改变当前 chat 的 runner / model。"
        ),
        "buttons": _account_switch_buttons(chat_id),
    }


def _switch_claude_account(name: str) -> str:
    """同步执行一次显式 Claude Code 账户切换，供 asyncio.to_thread 调用。

    token 池模式下 `fable:<名>` / `fable <名>` 只切 Fable 那档，其余只切 Opus 等那档。"""
    tier, name = _parse_switch_target(name)
    try:
        from account_switcher import env_token_names, switch_env_token

        if env_token_names():
            ok, detail = switch_env_token(name, tier)
            if not ok:
                return f"❌ 切换 token 失败：{detail}"
            who = TOKEN_TIER_USES[tier]
            if detail == "already":
                return f"✅ 当前已经是 token `{name}`（{who}它）。"
            return (
                f"✅ 已切换到 token `{name}`（{who}它）。\n新启动的 Claude Code 任务会使用它；正在运行的任务不受影响。"
            )
    except Exception as e:
        return f"❌ 切换 token 失败：{e}"
    if tier == "fable":
        return "❌ 只有登记了 token 池（`token-add`）才能给 Fable 单独选号。"
    try:
        from account_switcher import list_account_files, manual_switch_hold_seconds, switch_account_manually

        ok, detail = switch_account_manually(name)
    except Exception as e:
        return f"❌ Claude Code 账户切换失败：{e}"

    try:
        available = list_account_files()
    except Exception:
        available = []
    available_line = "、".join(f"`{item}`" for item in available) or "（无）"
    if not ok:
        return f"❌ Claude Code 账户切换失败：{detail}\n可用账户：{available_line}"

    if detail.startswith("already using "):
        headline = f"✅ 当前已经是 Claude Code 账户 `{name}`。"
    else:
        headline = f"✅ Claude Code 账户已切换为 `{name}`。"
    lines = [
        headline,
        "新启动的 Claude Code 任务会使用该账户；正在运行的任务不受影响。",
        "当前 chat 的 runner / model 保持不变。",
    ]
    hold_sec = manual_switch_hold_seconds()
    if hold_sec:
        minutes = max(1, hold_sec // 60)
        lines.append(f"自动切换将在约 {minutes} 分钟的手动保护期后恢复判断。")
    if "identity missing" in detail:
        lines.append("⚠️ 该账户缺少 identity 快照，Claude Code 可能要求重新登录。")
    return "\n".join(lines)


# ── agy（Antigravity）账号切换：与 Claude 那套同形，但底层只有 keychain 一份态 ──

# `/switch` 在 agy runner 下的保留子命令（不能当账号名用）
_AGY_SWITCH_SUBCMDS = {"save", "remove", "rm", "list", "ls", "logout"}


def _agy_switch_buttons(chat_id: str, *, for_usage: bool = False, include_accounts: bool = True) -> list[dict]:
    """agy 账号切换按钮——`/accounts`、`/switch` 选择卡、`/usage` 底部共用。

    active 账号前缀 `●`。与 Claude 版 `_account_switch_buttons` 同语义：

    for_usage=False：点击发 `/switch <名称>`，整张卡换成切换结果文本。
    for_usage=True（`/usage` 底部）：
    - 仅当保存了 >1 个账号时才给切换按钮（点击走 `switch_usage` 动作原地重渲染）；
    - 只要有 chat_id，末尾必带「🔄 刷新」按钮。
    include_accounts=False：不列账号按钮。profile 用自己的 agy_home 时就这样，
    因为切号按钮切的是本机全局那份登录，跟这个 bot 用的号无关。
    """
    rows: list[dict] = []
    if include_accounts:
        try:
            from agy_account_switcher import list_accounts_summary

            rows = list_accounts_summary()
        except Exception:
            rows = []
    buttons: list[dict] = []
    if for_usage:
        if len(rows) > 1:
            for row in rows:
                text = ("● " if row.get("active") else "") + row["name"]
                buttons.append({"text": text, "value": {"action": "switch_usage", "name": row["name"], "cid": chat_id}})
        if chat_id:
            buttons.append({"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/usage", "cid": chat_id}})
        return buttons

    for row in rows:
        text = ("● " if row.get("active") else "") + row["name"]
        buttons.append({"text": text, "value": {"action": "run_cmd", "cmd": f"/switch {row['name']}", "cid": chat_id}})
    return buttons


def _agy_current_account() -> tuple[str, str]:
    """当前 agy 账号 (快照名, email)。读不到就回 ("", "")——调用方按需降级。"""
    try:
        from agy_account_switcher import current_account_name, current_email

        return (current_account_name() or "", current_email() or "")
    except Exception:
        return ("", "")


def _get_agy_accounts(chat_id: str) -> dict | str:
    """渲染 agy 版 `/accounts`：当前账号 + token 到期 + 已存账号列表 + 切换按钮。"""
    try:
        from agy_account_switcher import render_accounts_text

        text = render_accounts_text()
    except Exception as e:
        return f"❌ agy_account_switcher 加载失败：{e}"
    buttons = _agy_switch_buttons(chat_id) if chat_id else []
    return {"text": text, "buttons": buttons} if buttons else text


def _get_agy_switch_picker(chat_id: str) -> dict | str:
    """`/switch` 无参数（agy runner）时的账号选择卡。"""
    try:
        from agy_account_switcher import current_email, list_accounts_summary

        rows = list_accounts_summary()
        cur_email = current_email()
    except Exception as e:
        return f"❌ 读取 agy 账号失败：{e}"
    if not rows:
        return (
            "❌ 还没有保存任何 agy 账号。\n"
            f"当前 keychain 里的是：`{cur_email or '（无）'}`\n"
            "发 `/switch save <名字>` 先把它存下来，再去 `agy` 里登另一个号并同样保存。"
        )
    current = next((row["name"] for row in rows if row.get("active")), None)
    current_line = (
        f"当前账号：`{current}`（{cur_email}）" if current else f"当前账号：`未保存`（{cur_email or '无凭证'}）"
    )
    return {
        "text": (
            "👤 **切换 agy（Antigravity）账号**\n"
            f"{current_line}\n"
            "切换只改本机全局 agy 凭证（终端里的 `agy` 和 bot 共用同一份），"
            "不改当前 chat 的 runner / model。"
        ),
        "buttons": _agy_switch_buttons(chat_id),
    }


def _switch_agy_account(name: str) -> str:
    """执行一次 agy 账号切换。"""
    try:
        from agy_account_switcher import list_account_files, use_account

        ok, detail = use_account(name)
    except Exception as e:
        return f"❌ agy 账号切换失败：{e}"
    if not ok:
        available = "、".join(f"`{n}`" for n in list_account_files()) or "（无）"
        return f"❌ agy 账号切换失败：{detail}\n可用账号：{available}"
    if detail.startswith("already using"):
        return f"✅ 当前已经是 agy 账号 `{name}`。"
    return (
        f"✅ agy 账号已切换：{detail}\n"
        "新启动的 agy 任务会用该账号；正在运行的任务不受影响。\n"
        "发 `/usage` 可以看这个号的额度。"
    )


def _save_agy_account(args: str) -> str:
    """`/switch save [名字] [--force]`——把当前 keychain 里的 agy 号存成快照。"""
    parts = args.split()
    force = "--force" in parts
    names = [p for p in parts if not p.startswith("--")]
    try:
        from agy_account_switcher import save_current_account

        ok, detail = save_current_account(names[0] if names else None, guard_email=not force)
    except Exception as e:
        return f"❌ 保存 agy 账号失败：{e}"
    if not ok:
        return f"❌ 保存 agy 账号失败：{detail}"
    return f"✅ 已保存 agy 账号：{detail}\n之后 `/switch <名字>` 即可切回来。"


def _remove_agy_account(name: str) -> str:
    try:
        from agy_account_switcher import remove_account

        ok, detail = remove_account(name)
    except Exception as e:
        return f"❌ 删除 agy 账号失败：{e}"
    return ("✅ " if ok else "❌ ") + detail


def _logout_agy_account(args: str) -> str:
    """`/switch logout [--force]`——清空 keychain，好让 agy 下次启动重新登号。"""
    force = "--force" in args.split()
    try:
        from agy_account_switcher import logout

        ok, detail = logout(require_saved=not force)
    except Exception as e:
        return f"❌ agy 登出失败：{e}"
    if not ok:
        return f"❌ agy 登出失败：{detail}"
    return f"✅ {detail}\n⚠️ 登录要在本机终端里跑 `agy` 完成（要开浏览器授权），bot 代不了。"


def _handle_agy_switch(args: str, chat_id: str) -> dict | str:
    """agy runner 下的 `/switch`：无参出选择卡，`save`/`logout`/`remove` 走管理分支。"""
    args = (args or "").strip()
    if not args:
        return _get_agy_switch_picker(chat_id)
    head, _, rest = args.partition(" ")
    head_l = head.lower()
    if head_l == "save":
        return _save_agy_account(rest.strip())
    if head_l == "logout":
        return _logout_agy_account(rest.strip())
    if head_l in ("remove", "rm"):
        target = rest.strip()
        if not target:
            return "⚠️ 用法：`/switch remove <名字>`"
        return _remove_agy_account(target)
    if head_l in ("list", "ls"):
        return _get_agy_accounts(chat_id)
    return _switch_agy_account(head)


# ── codex（ChatGPT）账号切换：本机所有 codex bot 共用一份 ~/.codex/auth.json ──

# `/switch` 在 codex runner 下的保留子命令（不能当账号名用）
_CODEX_SWITCH_SUBCMDS = {"save", "remove", "rm", "list", "ls", "add", "login", "login-check", "login-cancel"}
_CODEX_ADMIN_ONLY = "⛔ 只有管理员能切换 / 添加 / 删除 codex 账号。"


def _codex_is_admin(bot, user_id: str) -> bool:
    return bot is None or user_acl.is_admin(bot.profile, user_id)


def _codex_switch_buttons(chat_id: str, *, for_usage: bool = False, rows: list[dict] | None = None) -> list[dict]:
    """codex 账号按钮——`/accounts`、`/switch` 选择卡、`/usage` 底部共用。

    for_usage=False：每个号一个 `/switch <名字>` 按钮 + 「➕ 添加账号」。
    for_usage=True（`/usage` 底部）：>1 个号才给 switch_usage 按钮（原地重渲染），
    末尾「👤 账号」（看全景）+「🔄 刷新」。
    """
    if rows is None:
        try:
            from codex_account_switcher import list_accounts_summary

            rows = list_accounts_summary()
        except Exception:
            rows = []
    buttons: list[dict] = []
    if for_usage:
        if len(rows) > 1:
            for row in rows:
                buttons.append(
                    {
                        "text": ("● " if row.get("active") else "") + row["name"],
                        "value": {"action": "switch_usage", "name": row["name"], "cid": chat_id},
                    }
                )
        if chat_id:
            buttons.append({"text": "👤 账号", "value": {"action": "run_cmd", "cmd": "/accounts", "cid": chat_id}})
            buttons.append({"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/usage", "cid": chat_id}})
        return buttons
    for row in rows:
        buttons.append(
            {
                "text": ("● " if row.get("active") else "") + row["name"],
                "value": {"action": "run_cmd", "cmd": f"/switch {row['name']}", "cid": chat_id},
            }
        )
    if chat_id:
        buttons.append({"text": "➕ 添加账号", "value": {"action": "run_cmd", "cmd": "/switch add", "cid": chat_id}})
    return buttons


def _get_codex_accounts(chat_id: str) -> dict | str:
    """codex 版 `/accounts`：每个号 email（打码）/ 套餐 / 7 天用量 / 重置时间 + 切换按钮。"""
    try:
        from codex_account_switcher import list_accounts_summary, render_accounts_text

        text = render_accounts_text(with_usage=True)
        rows = list_accounts_summary()
    except Exception as e:
        return f"❌ codex_account_switcher 加载失败：{type(e).__name__}"
    buttons = _codex_switch_buttons(chat_id, rows=rows) if chat_id else []
    return {"text": text, "buttons": buttons} if buttons else text


def _get_codex_switch_picker(chat_id: str) -> dict | str:
    """`/switch` 无参数（codex runner）时的选择卡，不查额度（快）。"""
    try:
        from codex_account_switcher import SHARED_NOTE, current_email, list_accounts_summary, mask_email

        rows = list_accounts_summary()
        cur_email = mask_email(current_email()) if current_email() else "无"
    except Exception as e:
        return f"❌ 读取 codex 账号失败：{type(e).__name__}"
    current = next((row["name"] for row in rows if row.get("active")), None)
    current_line = f"当前账号：`{current}`（{cur_email}）" if current else f"当前账号：`未保存`（{cur_email}）"
    hint = "" if rows else "\n还没有保存任何账号：先 `/switch save` 把当前号存下来，再点「➕ 添加账号」用手机登新号。"
    return {
        "text": (
            "👤 **切换 codex（ChatGPT）账号**\n"
            f"{current_line}\n"
            f"{SHARED_NOTE}；新起的任务用新号，正在跑的不受影响。{hint}"
        ),
        "buttons": _codex_switch_buttons(chat_id, rows=rows),
    }


def _switch_codex_account(name: str) -> str:
    try:
        from codex_account_switcher import SHARED_NOTE, list_account_files, use_account

        ok, detail = use_account(name)
    except Exception as e:
        return f"❌ codex 账号切换失败：{type(e).__name__}"
    if not ok:
        available = "、".join(f"`{n}`" for n in list_account_files()) or "（无）"
        return f"❌ codex 账号切换失败：{detail}\n可用账号：{available}"
    if detail.startswith("already using"):
        return f"✅ 当前已经是 codex 账号 `{name}`。"
    return (
        f"✅ codex 账号已切换：{detail}\n"
        f"{SHARED_NOTE}。新启动的任务用这个号；正在跑的那一轮不受影响。\n"
        "发 `/usage` 可以看这个号的额度。"
    )


def _save_codex_account(args: str) -> str:
    parts = args.split()
    force = "--force" in parts
    names = [p for p in parts if not p.startswith("--")]
    if names and names[0].lower() in _CODEX_SWITCH_SUBCMDS:
        return f"❌ `{names[0]}` 是保留字，换个名字"
    try:
        from codex_account_switcher import save_current_account

        ok, detail = save_current_account(names[0] if names else None, guard_email=not force)
    except Exception as e:
        return f"❌ 保存 codex 账号失败：{type(e).__name__}"
    if not ok:
        return f"❌ 保存 codex 账号失败：{detail}"
    return f"✅ 已保存 codex 账号：{detail}\n之后 `/switch <名字>` 即可切回来。"


def _remove_codex_account(name: str) -> str:
    try:
        from codex_account_switcher import remove_account

        ok, detail = remove_account(name)
    except Exception as e:
        return f"❌ 删除 codex 账号失败：{type(e).__name__}"
    return ("✅ " if ok else "❌ ") + detail


def _codex_login_card(info: dict, chat_id: str) -> dict:
    from codex_account_switcher import SHARED_NOTE

    exp = datetime.fromtimestamp(float(info.get("expires_at") or 0)).strftime("%H:%M")
    reused = "（上一次发起的登录还在等，沿用同一组码）\n" if info.get("reused") else ""
    text = (
        "➕ **添加 codex（ChatGPT）账号**\n"
        f"{reused}"
        f"1. 手机/电脑浏览器打开：{info.get('url')}\n"
        f"2. 登录**要加的那个 ChatGPT 账号**，输入一次性码：`{info.get('code')}`\n"
        f"3. 登完回到这里点「✅ 我登好了」（{exp} 前有效，约 15 分钟）\n\n"
        "登录在临时目录里完成，存成新快照；**不会动当前正在用的号**。"
        f"存好后点它的按钮才会切过去（{SHARED_NOTE}）。\n"
        "⚠️ 这串码只给你自己用，别转发给别人。"
    )
    lid = info.get("id") or ""
    return {
        "text": text,
        "buttons": [
            {
                "text": "✅ 我登好了",
                "value": {"action": "run_cmd", "cmd": f"/switch login-check {lid}", "cid": chat_id},
            },
            {"text": "✖ 取消", "value": {"action": "run_cmd", "cmd": f"/switch login-cancel {lid}", "cid": chat_id}},
        ],
    }


def _codex_login_result_text(info: dict) -> str:
    state = info.get("state")
    if state == "saved":
        return (
            f"✅ codex 新账号{info.get('result')}\n还没切过去——发 `/switch {info.get('saved_name')}` 或点下面按钮切换。"
        )
    if state == "waiting":
        return "⏳ 还没检测到登录完成。手机上登完、页面显示成功后再点一次「✅ 我登好了」。"
    if state == "cancelled":
        return "✖ 这次登录已取消。"
    return f"❌ 添加 codex 账号没成功：{info.get('result') or state}\n可以 `/switch add` 重来。"


async def _start_codex_login(args: str, user_id: str, chat_id: str, bot) -> dict | str:
    import codex_account_switcher as cas

    loop = asyncio.get_running_loop()

    def _on_done(info: dict) -> None:
        # 后台线程回调：私聊发起人一条结果（不含 token / 完整邮箱）
        if bot is None or not user_id:
            return
        text = _codex_login_result_text(info)
        try:
            asyncio.run_coroutine_threadsafe(bot.feishu.send_text_to_user(user_id, text), loop)
        except Exception:
            pass

    name = (args or "").strip().split()[0] if (args or "").strip() else ""
    if name and name.lower() in _CODEX_SWITCH_SUBCMDS:
        return f"❌ `{name}` 是保留字，换个名字"
    ok, info = await asyncio.to_thread(cas.start_device_login, name, user_id, _on_done)
    if not ok:
        return f"❌ 发起 codex 登录失败：{info}"
    return _codex_login_card(info, chat_id)


def _codex_login_check(login_id: str, chat_id: str) -> dict | str:
    import codex_account_switcher as cas

    info = cas.login_status(login_id) if login_id else None
    if not info:
        return "❌ 找不到这次登录（bot 可能重启过），发 `/switch add` 重新发起。"
    if info["state"] == "waiting":
        card = _codex_login_card(info, chat_id)
        card["text"] = _codex_login_result_text(info) + "\n\n" + card["text"]
        return card
    text = _codex_login_result_text(info)
    if info["state"] == "saved":
        return {"text": text, "buttons": _codex_switch_buttons(chat_id)}
    return text


async def _handle_codex_switch(args: str, user_id: str, chat_id: str, bot) -> dict | str:
    """codex runner 下的 `/switch`：无参出选择卡；save / add / remove / login-* 管理分支。"""
    args = (args or "").strip()
    if not args:
        return await asyncio.to_thread(_get_codex_switch_picker, chat_id)
    head, _, rest = args.partition(" ")
    head_l, rest = head.lower(), rest.strip()
    if head_l in ("list", "ls"):
        return await asyncio.to_thread(_get_codex_accounts, chat_id)
    if not _codex_is_admin(bot, user_id):
        return _CODEX_ADMIN_ONLY
    if head_l == "save":
        return await asyncio.to_thread(_save_codex_account, rest)
    if head_l in ("remove", "rm"):
        if not rest:
            return "⚠️ 用法：`/switch remove <名字>`"
        return await asyncio.to_thread(_remove_codex_account, rest)
    if head_l in ("add", "login"):
        return await _start_codex_login(rest, user_id, chat_id, bot)
    if head_l == "login-check":
        return await asyncio.to_thread(_codex_login_check, rest, chat_id)
    if head_l == "login-cancel":
        import codex_account_switcher as cas

        ok, msg = cas.cancel_login(rest)
        return ("✅ " if ok else "❌ ") + msg
    return await asyncio.to_thread(_switch_codex_account, head)


_EXEC_TIMEOUT_SEC = 30
_EXEC_MAX_OUTPUT = 3000


async def _exec_shell(user_id: str, chat_id: str, store: SessionStore, args: str) -> str:
    if not args:
        return "⚠️ 用法：`/exec <shell命令>`，例如：`/exec git status`"
    cur = await store.get_current_raw(user_id, chat_id)
    cwd = cur.get("cwd", DEFAULT_CWD)
    if not os.path.isdir(cwd):
        return f"❌ 当前 cwd 不存在：`{cwd}`"

    try:
        proc = await asyncio.create_subprocess_shell(
            args, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except Exception as e:
        return f"❌ 启动失败：{type(e).__name__}: {e}"

    timed_out = False
    try:
        out_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=_EXEC_TIMEOUT_SEC)
    except TimeoutError:
        timed_out = True
        try:
            proc.kill()
        except Exception:
            pass
        out_bytes = b""

    output = (out_bytes or b"").decode("utf-8", errors="replace")
    truncated = len(output) > _EXEC_MAX_OUTPUT
    if truncated:
        output = output[:_EXEC_MAX_OUTPUT] + f"\n...（输出超过 {_EXEC_MAX_OUTPUT} 字符已截断）"
    if not output.strip():
        output = "（无输出）"

    header = [f"💻 `$ {args}`", f"📂 cwd: `{cwd}`"]
    if timed_out:
        header.append(f"⏱ 超时（>{_EXEC_TIMEOUT_SEC}s），已终止")
    else:
        header.append(f"返回码：`{proc.returncode}`")
    return "\n".join(header) + f"\n```\n{output}\n```"


async def _list_directory(user_id: str, chat_id: str, store: SessionStore, args: str) -> str:
    cur = await store.get_current_raw(user_id, chat_id)
    base_dir = cur.get("cwd", DEFAULT_CWD)
    raw_target = args.strip()

    if not raw_target:
        target = base_dir
        display_target = "."
    elif os.path.isabs(raw_target):
        target = os.path.expanduser(raw_target)
        display_target = target
    else:
        target = os.path.abspath(os.path.join(base_dir, os.path.expanduser(raw_target)))
        display_target = raw_target

    if not os.path.exists(target):
        return f"❌ 路径不存在：`{display_target}`\n当前工作目录：`{base_dir}`"

    if not os.path.isdir(target):
        return f"❌ 目标不是目录：`{display_target}`"

    try:
        entries = []
        with os.scandir(target) as it:
            for entry in it:
                suffix = "/" if entry.is_dir() else ""
                entries.append((not entry.is_dir(), entry.name.lower(), f"`{entry.name}{suffix}`"))
    except OSError as e:
        return f"❌ 读取目录失败：{e}"

    entries.sort()
    preview = [item[2] for item in entries[:50]]
    hidden_count = max(0, len(entries) - len(preview))

    lines = ["📁 **目录内容**", f"请求路径：`{display_target}`", f"绝对路径：`{target}`"]
    if not preview:
        lines.append("（空目录）")
        return "\n".join(lines)

    lines.append("")
    lines.extend(preview)
    if hidden_count:
        lines.append("")
        lines.append(f"…… 还有 {hidden_count} 项未显示")
    return "\n".join(lines)


async def _format_workspace_list(user_id: str, chat_id: str, store: SessionStore):
    cur = await store.get_current_raw(user_id, chat_id)
    current_name = cur.get("workspace", "")
    current_cwd = cur.get("cwd", "~")
    workspaces = store.list_workspaces(user_id)

    lines = ["🗂 **工作空间**"]
    lines.append(f"当前：`{current_name or '（未命名）'}` → `{current_cwd}`")

    buttons = []
    if workspaces:
        for name, _path in workspaces.items():
            marker = " ✓" if name == current_name else ""
            buttons.append(
                {"text": f"📁 {name}{marker}", "value": {"action": "run_cmd", "cmd": f"/ws use {name}", "cid": chat_id}}
            )

    if buttons:
        lines.append(f"已保存 {len(workspaces)} 个，点击切换：")
        return {"text": "\n".join(lines), "buttons": buttons}

    lines.append("还没有已保存的工作空间。")
    lines.append("`/ws save 名称 [路径]` 保存")
    return "\n".join(lines)


async def _handle_workspace_command(args: str, user_id: str, chat_id: str, store: SessionStore) -> str:
    if not args:
        return await _format_workspace_list(user_id, chat_id, store)

    try:
        parts = shlex.split(args)
    except ValueError as e:
        return f"❌ 参数解析失败：{e}"

    if not parts:
        return await _format_workspace_list(user_id, chat_id, store)

    action = parts[0].lower()

    if action in {"list", "ls"}:
        return await _format_workspace_list(user_id, chat_id, store)

    if action in {"save", "add"}:
        if len(parts) < 2:
            return "⚠️ 用法：`/ws save 名称 [路径]`"
        name = parts[1]
        path = (await store.get_current_raw(user_id, chat_id)).get("cwd", DEFAULT_CWD)
        if len(parts) >= 3:
            path = os.path.expanduser(parts[2])
        if not os.path.isdir(path):
            return f"❌ 路径不存在：`{path}`"
        await store.save_workspace(user_id, name, path)
        return f"✅ 已保存工作空间 `{name}` → `{path}`"

    if action == "use":
        if len(parts) != 2:
            return "⚠️ 用法：`/ws use 名称`"
        name = parts[1]
        path = await store.bind_workspace(user_id, chat_id, name)
        if not path:
            return f"❌ 未找到工作空间：`{name}`，先用 `/ws save {name} 路径` 保存。"
        return f"✅ 当前群组已绑定工作空间 `{name}`\n工作目录：`{path}`\n如需清空旧上下文，可继续发送 `/new`。"

    if action == "set":
        if len(parts) != 2:
            return "⚠️ 用法：`/ws set 路径`"
        path = os.path.expanduser(parts[1])
        if not os.path.isdir(path):
            return f"❌ 路径不存在：`{path}`"
        old_name = (await store.get_current_raw(user_id, chat_id)).get("workspace", "")
        await store.set_cwd(user_id, chat_id, path)
        suffix = "，并解除原工作空间绑定" if old_name else ""
        return f"✅ 当前群组工作目录已切换为 `{path}`{suffix}"

    if action in {"remove", "delete", "rm"}:
        if len(parts) != 2:
            return "⚠️ 用法：`/ws remove 名称`"
        name = parts[1]
        if not await store.delete_workspace(user_id, name):
            return f"❌ 未找到工作空间：`{name}`"
        return f"✅ 已删除工作空间 `{name}`"

    return f"❌ 未知子命令：`{action}`\n可用：`list`、`save`、`use`、`set`、`remove`"


def _modify_env_add_chat_to_profile(profile_name: str, chat_id: str, cwd: str | None) -> tuple[bool, str]:
    """
    把 chat_id 追加到 .env 的 <PREFIX>_ALLOWED_GROUP_CHAT_IDS；
    若 cwd 非空，再追加/覆盖 <PREFIX>_CHAT_CWD_<chat_id>=<cwd>。
    返回 (是否改动, 提示信息)。实现在 group_allowlist（外部 API 加群走同一份）。
    """
    return group_allowlist.persist_chat_to_env(profile_name, chat_id, cwd, os.path.join(REPO_ROOT, ".env"))


async def _handle_group_command(args: str, bot) -> str:
    """/group add <chat_id> [cwd] — 加白名单 + 设默认 cwd"""
    if bot is None:
        return "❌ 内部错误：handler 缺少 bot 上下文"
    parts = args.split(None, 2)
    if not parts or parts[0].lower() != "add":
        return "⚠️ 用法：`/group add <chat_id> [cwd]`"
    if len(parts) < 2:
        return "⚠️ 用法：`/group add <chat_id> [cwd]`"

    chat_id = parts[1].strip()
    cwd_arg = parts[2].strip() if len(parts) >= 3 else ""
    cwd: str | None = None
    if cwd_arg:
        cwd = os.path.expanduser(cwd_arg)
        if not os.path.isdir(cwd):
            return f"❌ cwd 不存在: `{cwd}`"

    if not chat_id.startswith("oc_"):
        return f"⚠️ chat_id 看起来不对（应以 `oc_` 开头）: `{chat_id}`"

    if not group_allowlist.CHAT_ID_RE.match(chat_id):
        return f"⚠️ chat_id 含非法字符（只允许 `oc_` + 字母数字）: `{chat_id}`"

    profile = bot.profile
    changed, info = group_allowlist.add_chat_to_profile(profile, chat_id, cwd, os.path.join(REPO_ROOT, ".env"))

    lines = [f"✅ 已加白群 `{chat_id}` 到 profile **{profile.name}** —— 实时生效"]
    if cwd:
        lines.append(f"   默认 cwd: `{cwd}`")
    if changed:
        lines.append(f"   .env 已更新: `{info}`")
    elif info.startswith("❌"):
        lines.append(f"   ⚠️ .env 未落盘（重启后会丢）: {info}")
    else:
        lines.append("   .env 无变化（已存在）")
    lines.append("ℹ️  立即可用，无需 `/restart`。")
    return "\n".join(lines)


# launchd 托管时的服务 label（可用 env 覆盖）。生产部署是 `launchctl submit`
# 出来的 KeepAlive 任务，进程退出即被拉起 —— 这才是当前真实的重启入口。
LAUNCHD_LABEL = os.getenv("CC_LARK_LAUNCHD_LABEL", "cc-lark-main")


def _launchd_target() -> str | None:
    """若当前进程由 launchd KeepAlive 托管，返回 `gui/<uid>/<label>`，否则 None。

    判定：label 在 launchd 里可查到（`launchctl print` 成功）。生产部署下
    main.py 由该任务 exec 出来，父进程是 launchd(PID 1)；这里以 label 可查为准，
    PPID 仅作辅助信号（exec 部署下为 1）。

    非 macOS 直接 None：launchd 是 macOS 独有的，Linux 上没必要每次 /restart 都
    去 spawn 一个必然 ENOENT 的 `launchctl`（restart_strategy 会接着探 systemd）。
    """
    if sys.platform != "darwin":
        return None
    target = f"gui/{os.getuid()}/{LAUNCHD_LABEL}"
    try:
        r = subprocess.run(
            ["launchctl", "print", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False
        )
        return target if r.returncode == 0 else None
    except Exception:
        return None


def _systemd_unit() -> str | None:
    """Return the current systemd service unit when it can safely relaunch us.

    The unit name comes from the kernel-owned cgroup path rather than config, then
    ``systemctl show`` must confirm all three safety properties:

    - the unit is active;
    - this process is the unit's MainPID;
    - ``Restart=always`` will relaunch it after a clean exit.

    Any ambiguity is treated as unsupported so ``/restart`` can never turn into
    an accidental service stop.
    """
    if not sys.platform.startswith("linux"):
        return None

    try:
        with open("/proc/self/cgroup", encoding="utf-8") as cgroup_file:
            cgroup_lines = cgroup_file.readlines()
    except OSError:
        return None

    unit = None
    for line in cgroup_lines:
        cgroup_path = line.rstrip("\n").split(":", 2)[-1]
        for component in reversed(cgroup_path.split("/")):
            if component.endswith(".service"):
                unit = component
                break
        if unit:
            break
    if not unit:
        return None

    try:
        result = subprocess.run(
            [
                "systemctl",
                "show",
                "--property=MainPID",
                "--property=ActiveState",
                "--property=Restart",
                "--no-pager",
                "--",
                unit,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None

    properties = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            properties[key] = value
    if (
        properties.get("MainPID") != str(os.getpid())
        or properties.get("ActiveState") != "active"
        or properties.get("Restart") != "always"
    ):
        return None
    return unit


def restart_strategy() -> str:
    """返回当前会走哪条重启路径：launchd / systemd / app / bare。"""
    if _launchd_target():
        return "launchd"
    if _systemd_unit():
        return "systemd"
    if os.path.isdir(APP_PATH):
        return "app"
    return "bare"


def _trigger_restart() -> None:
    """重启当前 cc-lark 进程，按部署形态自动选路径：

    1. **launchd**（当前生产形态）：`launchctl kickstart -k <target>` 让 launchd
       原子地杀掉当前进程并重新拉起。**绝不 `open .app`** —— 老逻辑同时 open .app
       又被 KeepAlive 拉起会变双实例抢 9981 端口（历史 bug 根源）。kickstart 没
       生效时 3s 兜底 os._exit，由 KeepAlive 补拉。
    2. **systemd**（Linux）：确认当前进程是 active unit 的 MainPID，且
       `Restart=always`，再正常退出并由 systemd 拉起；不需要 sudo 或 shell。
    3. **app**（旧 .app 部署）：清 .app 残留进程树再 open，保留兼容。
    4. **bare**（手动 `python main.py`，无 supervisor）：拒绝退出，避免停服。
    """
    target = _launchd_target()
    if target:
        # detached：先等我们把 ack 发完，再 kickstart -k（kill + relaunch 原子）。
        script = f"sleep 1; launchctl kickstart -k {shlex.quote(target)}"
        subprocess.Popen(
            ["sh", "-c", script],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        # 兜底：kickstart 若未能杀掉我们，自退让 KeepAlive 拉起（不会双实例：
        # KeepAlive 只维持一个；kickstart 已把旧的杀掉时这个 _die 不会触发）。
        asyncio.get_event_loop().call_later(3.0, lambda: os._exit(0))
        return

    if _systemd_unit():
        # Dispatcher 已经发完回执并中断 active runs；稍作延迟让最后的 Lark
        # 请求落地，然后 clean-exit。Restart=always 会在 RestartSec 后原子拉起。
        asyncio.get_event_loop().call_later(1.0, lambda: os._exit(0))
        return

    if os.path.isdir(APP_PATH):
        quoted_app = shlex.quote(APP_PATH)
        # 按 wrapper 的显式 PID 收尾，**绝不用 `pkill -f <APP_PATH>`** —— 那个
        # pattern 会命中本 detached 脚本自身的命令行（含 `open` 的路径参数），
        # 把脚本在跑到 open 之前就 kill 掉（self-match 自杀，历史隐患）。
        # main.py 一旦 os._exit，wrapper 的 `wait` 返回即自跑 cleanup（杀 ngrok+退出），
        # 这里 kill -TERM 只是 wrapper 卡死时的兜底（不 KILL，留 trap 收 ngrok）；
        # 随后 sleep 让 ngrok 远端 endpoint 释放，再全新 open。
        wrapper_pid = os.getppid()
        script = f"sleep 2; kill -TERM {int(wrapper_pid)} 2>/dev/null || true; sleep 3; open {quoted_app}"
        subprocess.Popen(
            ["sh", "-c", script],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        asyncio.get_event_loop().call_later(2.0, lambda: os._exit(0))
        return

    raise RuntimeError("no supported supervisor; refusing to stop the service")


class ModelShortcutUnavailable(RuntimeError):
    """当前 runner 用不了这个模型快捷指令（如 codex 上发 `/opus`、claude 上发 `/flash`）。
    message 可直接回给用户。"""


async def apply_model_shortcut(cmd: str, user_id: str, chat_id: str, store: SessionStore) -> str:
    """执行 `/opus` `/flash` `/carbon` 等模型快捷指令的「切模型」部分，返回生效的模型串。

    只改 model_override、**不动 session**——Claude CLI `--resume`、agy
    `--conversation` 续轮时都可以换 `--model`，同一会话接着聊，上下文不丢
    （这正是它和 `/model X` 的区别）。

    每个快捷指令只对应特定 runner 的模型（见 MODEL_SHORTCUT_TARGETS），硬塞给别的
    后端只会报错或被静默回退；而 runner 由 profile 钉死（SessionStore._ensure_current_defaults
    每次都把 runner 拉回 profile 默认），这里切不了 runner，所以当前 runner 不在表里
    直接抛 ModelShortcutUnavailable，让调用方把话说清楚、别静默跑错模型。
    """
    key = (cmd or "").strip().lower()
    targets = MODEL_SHORTCUT_TARGETS.get(key)
    if targets is None:
        raise ValueError(f"not a model shortcut: {cmd!r}")
    cur = await store.get_current(user_id, chat_id)
    runner = (cur.runner or "claude").lower()
    model = targets.get(runner)
    if model is None:
        where = " / ".join(targets)
        raise ModelShortcutUnavailable(
            f"`/{key}` 这个快捷指令只在 {where} runner 下可用（当前 runner：`{runner}`）。"
            f"这条消息**没有执行**；去掉 `/{key}` 前缀重发，或换用 `/model` 选本 runner 支持的模型。"
        )
    await store.set_model_override(user_id, chat_id, model)
    return model


def _effort_levels_for(runner: str, model: str) -> tuple[tuple[str, ...] | None, str]:
    """当前 runner/模型能用的推理强度档位。`/effort` 和 `/max` 等快捷指令共用这一份。

    返回 (levels, "")；不支持调档时返回 (None, 可直接回给用户的说明)。
    """
    runner = (runner or "claude").lower()
    if runner == "claude":
        return CLAUDE_EFFORT_LEVELS, ""
    if runner == "codex":
        return _codex_effort_levels(model), ""
    if runner == "grok":
        return GROK_EFFORT_LEVELS, ""
    if runner == "qoder":
        return QODER_EFFORT_LEVELS, ""
    if runner == "kiro":
        return KIRO_EFFORT_LEVELS, ""
    if runner == "pi":
        # Gemini 只有 low/medium/high，Neon / Hydrogen 多一档 xhigh。会话里没 /model 覆盖时
        # 记的是 profile 默认（如 opus[1m]），先换成 pi 实际会跑的模型再看档位。
        from pi_runner import effort_levels_for_model, resolve_model

        return effort_levels_for_model(resolve_model(model)), ""
    if runner == "maka":
        # maka 的 --thinking 档位（off 对应 cc-lark 的 none，由 maka_runner 归一）
        return ("minimal", "low", "medium", "high", "xhigh", "max"), ""
    if runner == "agy":
        # agy 的第三方模型（Claude/GPT-OSS）自带固定推理深度，传 --effort 会被
        # agy 判成 invalid model selection，所以这里直接挡掉而不是静默无效。
        from agy_runner import model_ignores_effort

        if model_ignores_effort(model):
            return None, (
                f"ℹ️ 当前模型 `{model}` 不支持 `/effort`——它自带固定推理深度。\n"
                f"要调档位请先切到 Gemini 系列（如 `/flash`）。"
            )
        from agy_runner import effort_levels_for_model

        return effort_levels_for_model(model), ""
    return None, (
        f"❌ 当前 runner `{runner}` 暂不支持 `/effort`；请先切换到 `claude`、`codex`、`grok`、"
        f"`maka`、`agy`、`qoder`、`kiro` 或 `pi`。"
    )


class EffortShortcutUnavailable(RuntimeError):
    """当前 runner/模型不支持该档位，`/max` 等快捷指令不可用。message 可直接回给用户。"""


async def apply_effort_shortcut(cmd: str, user_id: str, chat_id: str, store: SessionStore) -> str:
    """执行 `/low` … `/max` 的「切推理强度」部分（= `/effort X`），返回生效的档位。

    只写 effort_override、不动 session。当前 runner/模型没有这一档（如 agy 只有
    low/medium/high、agy 上的 Claude 模型不接受档位）时抛 EffortShortcutUnavailable，
    调用方据此拒绝执行后面的指令，不静默按旧档位跑。
    """
    key = (cmd or "").strip().lower()
    if key not in EFFORT_SHORTCUTS:
        raise ValueError(f"not an effort shortcut: {cmd!r}")
    cur = await store.get_current(user_id, chat_id)
    runner = (cur.runner or "claude").lower()
    levels, unsupported = _effort_levels_for(runner, cur.model)
    if levels is None:
        raise EffortShortcutUnavailable(
            f"{unsupported.lstrip('❌ℹ️ ')}\n这条消息**没有执行**；去掉 `/{key}` 前缀重发即可。"
        )
    if key not in levels:
        options = "、".join(f"`{level}`" for level in levels)
        raise EffortShortcutUnavailable(
            f"`{runner}`（模型 `{cur.model}`）没有 `{key}` 这一档，可选：{options}。"
            f"这条消息**没有执行**；换个档位或去掉 `/{key}` 前缀重发。"
        )
    await store.set_effort(user_id, chat_id, key)
    return key


# agent 自己调档（MCP set_model_effort）时「回到默认」的写法，同 `/model default`、`/effort default`
_SELF_TUNE_DEFAULT_WORDS = frozenset({"default", "reset", "clear", "默认", "跟随默认"})
# 同一个会话里换模型接着聊（不开新 session）确认可行的后端：Claude CLI `--resume`、
# codex `thread/resume`、agy `--conversation` 都能在续轮时带新的模型。其它后端没验过，
# 让用户自己发 `/model`（那条会开新会话）。
_IN_SESSION_MODEL_RUNNERS = frozenset({"claude", "codex", "agy"})


async def apply_model_effort(
    user_id: str, chat_id: str, store: SessionStore, bot=None, *, model: str = "", effort: str = ""
) -> dict:
    """agent 自己给本话题换模型 / 推理强度的落库部分（MCP set_model_effort 的后端）。

    效果等于人发 `/effort X` 加「不开新会话的 `/model X`」：只写 model_override /
    effort_override，session 不动，下一轮起生效，一直留到有人改回去。两个参数各自可选，
    传 default 表示清掉覆盖、回到群 / profile 默认。先全部校验再落库，一个不合法就
    什么都不改。

    返回 {"ok": True, "changed": bool, "runner", "model_before", "model_after",
    "effort_before", "effort_after"}；不合法返回 {"ok": False, "error": 可直接给 agent 看的说明}。
    """
    model_req = (model or "").strip()
    effort_req = (effort or "").strip().lower()
    if not model_req and not effort_req:
        return {"ok": False, "error": "model 和 effort 至少传一个"}

    cur = await store.get_current(user_id, chat_id)
    raw = await store.get_current_raw(user_id, chat_id)
    runner = (cur.runner or "claude").lower()
    model_before = cur.model
    effort_before = _effective_effort_label(store, bot, runner, raw.get("effort_override"), chat_id)

    # ── 模型 ──
    new_model: str | None = None  # None=不动；""=清掉覆盖
    target_model = model_before
    if model_req:
        if model_req.lower() in _SELF_TUNE_DEFAULT_WORDS:
            new_model = ""
            target_model = _session_model(store, {}, chat_id, runner)
        else:
            if runner not in _IN_SESSION_MODEL_RUNNERS:
                return {
                    "ok": False,
                    "error": (
                        f"runner `{runner}` 不支持在同一个会话里换模型；"
                        f"请让用户自己发 `/model {model_req}`（会开新会话）。"
                    ),
                }
            resolved = resolve_model_alias(model_req, runner)
            from bot_config import is_model_compatible_with_runner

            if not is_model_compatible_with_runner(resolved, runner):
                return {
                    "ok": False,
                    "error": (
                        f"模型 `{model_req}` 不是当前 runner `{runner}` 能跑的模型（当前模型 `{model_before}`）。"
                    ),
                }
            new_model = resolved
            target_model = resolved

    # ── 推理强度（按换完之后的模型判断档位）──
    new_effort: str | None = None  # None=不动；""=清掉覆盖
    if effort_req:
        if effort_req in _SELF_TUNE_DEFAULT_WORDS:
            new_effort = ""
        else:
            levels, unsupported = _effort_levels_for(runner, target_model)
            if levels is None:
                return {"ok": False, "error": unsupported.lstrip("❌ℹ️ ")}
            if effort_req not in levels:
                options = "、".join(f"`{level}`" for level in levels)
                return {
                    "ok": False,
                    "error": (
                        f"`{runner}`（模型 `{target_model}`）没有 `{effort_req}` 这一档，可选：{options}、`default`。"
                    ),
                }
            new_effort = effort_req

    if new_model is not None:
        await store.set_model_override(user_id, chat_id, new_model)
    if new_effort is not None:
        await store.set_effort(user_id, chat_id, new_effort)

    cur = await store.get_current(user_id, chat_id)
    raw = await store.get_current_raw(user_id, chat_id)
    model_after = cur.model
    effort_after = _effective_effort_label(store, bot, runner, raw.get("effort_override"), chat_id)
    return {
        "ok": True,
        "changed": (model_after != model_before) or (effort_after != effort_before),
        "runner": runner,
        "model_before": model_before,
        "model_after": model_after,
        "effort_before": effort_before,
        "effort_after": effort_after,
    }


async def handle_command(  # noqa: C901
    cmd: str, args: str, user_id: str, chat_id: str, store: SessionStore, bot=None
) -> str | None:
    """处理命令，返回回复文本。返回 None 表示不是 bot 命令，应转发给 Claude。"""

    if cmd not in BOT_COMMANDS:
        return None  # 不认识的 /xxx → 转发给 Claude（如 /commit 等 skill）

    if cmd in MODEL_SHORTCUTS:
        # 带指令的形态（`/opus 帮我查一下`）在 dispatcher 里就被拦下：切完模型把
        # 指令当普通消息继续跑，不会走到这里。这里只处理裸 `/opus`：只切模型。
        try:
            model = await apply_model_shortcut(cmd, user_id, chat_id, store)
        except ModelShortcutUnavailable as e:
            return f"❌ {e}"
        return (
            f"✅ 已切换模型为 `{model}`（沿用当前 session，上下文不丢；/model default 可清除）。\n"
            f"直接发消息即可；也可以 `/{cmd} <指令>` 一步到位。"
        )

    if cmd in EFFORT_SHORTCUTS:
        # 同上：带指令的 `/max 帮我查一下` 由 dispatcher 拦截，这里只处理裸 `/max`。
        try:
            level = await apply_effort_shortcut(cmd, user_id, chat_id, store)
        except EffortShortcutUnavailable as e:
            return f"❌ {e}"
        return (
            f"✅ 当前对话推理强度已设为 `{level}`（沿用当前 session；`/effort default` 可清除）。\n"
            f"直接发消息即可；也可以 `/{cmd} <指令>` 一步到位。"
        )

    if cmd == "ws":
        cmd = "workspace"

    if cmd in ("help", "h"):
        return HELP_TEXT

    elif cmd in ("new", "clear"):
        # /new [mode] — 开新 session，可选指定模式
        new_mode = None
        if args:
            alias = MODE_ALIASES.get(args.lower(), args)
            if alias in VALID_MODES:
                new_mode = alias

        old_title = await store.new_session(user_id, chat_id)
        if new_mode:
            await store.set_permission_mode(user_id, chat_id, new_mode)

        cur = await store.get_current(user_id, chat_id)
        parts = []
        if old_title:
            parts.append(f"✅ 已开始新 session。\n上个会话：「{old_title}」")
        else:
            parts.append("✅ 已开始新 session。")
        parts.append(f"Runner：**{cur.runner}**")
        parts.append(f"模型：**{cur.model}**")
        if cur.runner in {"claude", "codex"}:
            parts.append(f"推理强度：**{_effective_effort_label(store, bot, cur.runner, cur.effort)}**")
        parts.append(f"当前模式：**{cur.permission_mode}**")
        return {
            "text": "\n".join(parts),
            "buttons": [
                {"text": "📋 规划", "value": {"action": "set_mode", "mode": "plan", "cid": chat_id}},
                {"text": "✏️ 接受编辑", "value": {"action": "set_mode", "mode": "acceptEdits", "cid": chat_id}},
                {"text": "🚀 全自动", "value": {"action": "set_mode", "mode": "bypassPermissions", "cid": chat_id}},
                {"text": "🔒 需确认", "value": {"action": "set_mode", "mode": "default", "cid": chat_id}},
            ],
        }

    elif cmd == "defaults":
        old_title = await store.reset_current_to_defaults(user_id, chat_id)
        cur = await store.get_current(user_id, chat_id)
        lines = ["✅ 已重置为配置默认参数，并开始新 session。"]
        if old_title:
            lines.append(f"上个会话：「{old_title}」")
        lines.extend([f"Runner: `{cur.runner}`", f"模型: `{cur.model}`"])
        if cur.runner in {"claude", "codex"}:
            lines.append(f"推理强度: `{_effective_effort_label(store, bot, cur.runner, cur.effort)}`")
        lines.extend([f"权限模式: `{cur.permission_mode}`", f"工作目录: `{cur.cwd}`"])
        return "\n".join(lines)

    elif cmd == "resume":
        if not args:
            return await _format_session_list(user_id, chat_id, store)
        # 如果是数字序号，先在合并列表中找到对应 session_id
        try:
            idx = int(args) - 1
            all_sessions = await _build_session_list(user_id, chat_id, store)
            if 0 <= idx < len(all_sessions):
                args = all_sessions[idx]["session_id"]
            else:
                return f"❌ 序号 {int(args)} 超出范围（共 {len(all_sessions)} 条）。"
        except ValueError:
            pass  # 直接用 session ID 字符串
        session_id, old_title = await store.resume_session(user_id, chat_id, args)
        if not session_id:
            return f"❌ 未找到 session：`{args}`，用 `/resume` 查看列表。"
        # 用摘要作为会话名，没有就用 ID 前缀
        name = store.get_summary(user_id, session_id) or f"#{session_id[:8]}"
        reply = f"✅ 已恢复会话「{name}」，继续对话吧。"
        if old_title:
            reply += f"\n上个会话：「{old_title}」"
        return reply

    elif cmd == "runner":
        cur = await store.get_current(user_id, chat_id)
        if not args:
            runner = (cur.runner or "claude").lower()
            return {
                "text": f"当前 runner：**{runner}**\n当前模型：**{cur.model}**",
                "buttons": [
                    {"text": "Codex", "value": {"action": "run_cmd", "cmd": "/runner codex", "cid": chat_id}},
                    {"text": "Claude Code", "value": {"action": "run_cmd", "cmd": "/runner claude", "cid": chat_id}},
                    {"text": "opencode", "value": {"action": "run_cmd", "cmd": "/runner opencode", "cid": chat_id}},
                    {"text": "MiMo Code", "value": {"action": "run_cmd", "cmd": "/runner mimo", "cid": chat_id}},
                    {"text": "Grok CLI", "value": {"action": "run_cmd", "cmd": "/runner grok", "cid": chat_id}},
                    {"text": "Maka", "value": {"action": "run_cmd", "cmd": "/runner maka", "cid": chat_id}},
                    {"text": "Antigravity", "value": {"action": "run_cmd", "cmd": "/runner agy", "cid": chat_id}},
                    {"text": "Qoder", "value": {"action": "run_cmd", "cmd": "/runner qoder", "cid": chat_id}},
                    {"text": "Kiro", "value": {"action": "run_cmd", "cmd": "/runner kiro", "cid": chat_id}},
                    {"text": "pi", "value": {"action": "run_cmd", "cmd": "/runner pi", "cid": chat_id}},
                    {"text": "OpenAI Dots", "value": {"action": "run_cmd", "cmd": "/runner dots", "cid": chat_id}},
                ],
            }
        requested = args.strip().lower().replace("_", "-")
        if requested in {"claude-code", "claudecode"}:
            requested = "claude"
        if requested in {"mimo-code", "mimocode"}:
            requested = "mimo"
        if requested in {"grok-cli", "grokcli", "xai"}:
            requested = "grok"
        if requested in {"maka-agent", "apache-maka"}:
            requested = "maka"
        if requested in {"antigravity", "antigravity-cli"}:
            requested = "agy"
        if requested in {"dot", "openai-dots", "openai-dot"}:
            requested = "dots"
        if requested in {"qodercli", "qoder-cli"}:
            requested = "qoder"
        if requested in {"kiro-cli", "kirocli"}:
            requested = "kiro"
        if requested in {"pi-agent", "pi-coding-agent", "pi-mono"}:
            requested = "pi"
        from bot_config import RUNNERS

        if requested not in RUNNERS:
            return f"❌ 未知 runner：`{args}`\n可选：`codex`、`claude`（Claude Code）、`opencode`、`mimo`（MiMo Code）、`grok`（Grok CLI）、`maka`（Apache Maka）、`agy`（Antigravity CLI）、`qoder`（Qoder CLI）、`kiro`（Kiro CLI）、`pi`（earendil-works/pi）、`dots`（网页版 OpenAI Dots）"
        model = _runner_default_model(bot, requested)
        await store.set_runner(user_id, chat_id, requested, model=model)
        return f"✅ 已切换 runner 为 `{requested}`，模型 `{model}`。已开始新 session。"

    elif cmd == "model":
        if not args:
            cur = await store.get_current(user_id, chat_id)
            raw = await store.get_current_raw(user_id, chat_id)
            overridden = bool(raw.get("model_override"))
            runner = (getattr(cur, "runner", "") or getattr(getattr(bot, "profile", None), "runner", "claude")).lower()
            pi_balance_hint = ""
            if runner == "dots":
                return "当前 runner：**dots**（网页版 OpenAI Dots）\n模型由 Dot 自己决定，这里没有可切换的模型。"
            if runner == "codex":
                buttons = [
                    {"text": label, "value": {"action": "run_cmd", "cmd": f"/model {slug}", "cid": chat_id}}
                    for slug, label in _codex_model_buttons()
                ]
            elif runner == "opencode":
                buttons = [
                    {
                        "text": "🚀 Gemini 3.8 Flash",
                        "value": {"action": "run_cmd", "cmd": "/model gemini38", "cid": chat_id},
                    },
                    {
                        "text": "Gemini 3.7 Flash",
                        "value": {"action": "run_cmd", "cmd": "/model gemini37", "cid": chat_id},
                    },
                    {
                        "text": "🛠 3.1 Pro CustomTools",
                        "value": {"action": "run_cmd", "cmd": "/model customtools", "cid": chat_id},
                    },
                    {
                        "text": "💎 Gemini 3.1 Pro",
                        "value": {"action": "run_cmd", "cmd": "/model gemini-pro", "cid": chat_id},
                    },
                    {
                        "text": "⚡ Gemini 2.5 Flash",
                        "value": {"action": "run_cmd", "cmd": "/model gemini-flash", "cid": chat_id},
                    },
                ]
            elif runner == "mimo":
                buttons = [
                    {"text": "🧠 Opus 4.8", "value": {"action": "run_cmd", "cmd": "/model mimo-opus", "cid": chat_id}},
                    {
                        "text": "⚡ Sonnet 4.6",
                        "value": {"action": "run_cmd", "cmd": "/model mimo-sonnet", "cid": chat_id},
                    },
                ]
            elif runner == "maka":
                buttons = [
                    {
                        "text": "🐋 DeepSeek V4 Flash",
                        "value": {"action": "run_cmd", "cmd": "/model maka-deepseek", "cid": chat_id},
                    },
                    {
                        "text": "🐋 DeepSeek V4 Pro",
                        "value": {"action": "run_cmd", "cmd": "/model maka-deepseek-pro", "cid": chat_id},
                    },
                    {
                        "text": "🆓 Nemotron 3 Ultra",
                        "value": {"action": "run_cmd", "cmd": "/model maka-free", "cid": chat_id},
                    },
                ]
            elif runner == "agy":
                # 两条鉴权通道的模型表不重叠（agy 1.5.9 `agy models` 实测）：
                #   API key：Gemini 4 四款 + 3.8/3.7/3.6 Flash + 3.1 Pro，没有 Claude/GPT；
                #   OAuth 订阅：按号的档位不同（免费/赠送号只有 3.8 Flash + Claude 4.6 + GPT-OSS，
                #   付费 Pro 有 Gemini 4），所以按这个 bot 的 `agy models` 实时出，拉不到才用兜底表。
                # 点了另一边的模型 agy 会直接报 not recognized，所以只列本 bot 那条通道的。
                # 拿不到 profile 时按 bot_config 的默认（agy_model_provider="gemini"）算 API key。
                agy_profile = getattr(bot, "profile", None)
                agy_api_key_mode = bool(_agy_api_key_provider(agy_profile)) if agy_profile is not None else True
                if agy_api_key_mode:
                    buttons = [
                        {
                            "text": "✴️ Gemini 4 Neon",
                            "value": {"action": "run_cmd", "cmd": "/model neon", "cid": chat_id},
                        },
                        {
                            "text": "💧 Gemini 4 Hydrogen",
                            "value": {"action": "run_cmd", "cmd": "/model hydrogen", "cid": chat_id},
                        },
                        {
                            "text": "🪨 Gemini 4 Carbon",
                            "value": {"action": "run_cmd", "cmd": "/model carbon", "cid": chat_id},
                        },
                        {
                            "text": "🔆 Gemini 4 Argon",
                            "value": {"action": "run_cmd", "cmd": "/model argon", "cid": chat_id},
                        },
                        {
                            "text": "🚀 Gemini 3.8 Flash",
                            "value": {"action": "run_cmd", "cmd": "/model flash", "cid": chat_id},
                        },
                        {
                            "text": "Gemini 3.7 Flash",
                            "value": {"action": "run_cmd", "cmd": "/model 37", "cid": chat_id},
                        },
                        {
                            "text": "Gemini 3.6 Flash",
                            "value": {"action": "run_cmd", "cmd": "/model 36", "cid": chat_id},
                        },
                        {
                            "text": "💎 Gemini 3.1 Pro",
                            "value": {"action": "run_cmd", "cmd": "/model pro", "cid": chat_id},
                        },
                    ]
                elif live_models := await _agy_live_models(bot):
                    # 订阅号的模型表因档而异（付费 Pro 有 Gemini 4），按 `agy models` 实时出
                    buttons = [
                        {
                            "text": f"{_AGY_MODEL_EMOJI.get(mid, '')} {label}".strip(),
                            "value": {"action": "run_cmd", "cmd": f"/model {_agy_model_cmd(mid)}", "cid": chat_id},
                        }
                        for mid, label in live_models
                    ]
                else:
                    # 拉不到实时表时的兜底（免费/赠送号的那几款）。
                    # 第三方模型保留 agy- 前缀：裸 opus / sonnet 是 Claude 的通用别名
                    buttons = [
                        {
                            "text": "🚀 Gemini 3.8 Flash",
                            "value": {"action": "run_cmd", "cmd": "/model flash", "cid": chat_id},
                        },
                        {
                            "text": "🧠 Claude Opus 4.6",
                            "value": {"action": "run_cmd", "cmd": "/model agy-opus", "cid": chat_id},
                        },
                        {
                            "text": "⚡ Claude Sonnet 4.6",
                            "value": {"action": "run_cmd", "cmd": "/model agy-sonnet", "cid": chat_id},
                        },
                        {
                            "text": "GPT-OSS 120B",
                            "value": {"action": "run_cmd", "cmd": "/model agy-gpt", "cid": chat_id},
                        },
                    ]
            elif runner == "qoder":
                # 按钮跟着 `qodercli --list-models` 的实时表走（上下架很勤），拉不到才用内置表
                from qoder_runner import QODER_FALLBACK_MODELS, qoder_model_label

                buttons = [
                    {
                        "text": qoder_model_label(name),
                        "value": {"action": "run_cmd", "cmd": f"/model {name}", "cid": chat_id},
                    }
                    for name in (await _qoder_live_models(bot) or QODER_FALLBACK_MODELS)
                ]
            elif runner == "kiro":
                buttons = [
                    {"text": "🧭 Auto 1x", "value": {"action": "run_cmd", "cmd": "/model kiro-auto", "cid": chat_id}},
                    {
                        "text": "🧠 Opus 5.5 2x",
                        "value": {"action": "run_cmd", "cmd": "/model kiro-opus", "cid": chat_id},
                    },
                    {
                        "text": "⚡ Sonnet 5.5 1.3x",
                        "value": {"action": "run_cmd", "cmd": "/model kiro-sonnet", "cid": chat_id},
                    },
                    {
                        "text": "🪶 Haiku 4.5 0.4x",
                        "value": {"action": "run_cmd", "cmd": "/model kiro-haiku", "cid": chat_id},
                    },
                    {
                        "text": "🤖 GPT-5.6 Terra 2.2x",
                        "value": {"action": "run_cmd", "cmd": "/model kiro-gpt", "cid": chat_id},
                    },
                    {
                        "text": "☀️ GPT-5.6 Sol 4.4x",
                        "value": {"action": "run_cmd", "cmd": "/model kiro-gpt-sol", "cid": chat_id},
                    },
                    {
                        "text": "🌙 GPT-5.6 Luna 0.6x",
                        "value": {"action": "run_cmd", "cmd": "/model kiro-gpt-luna", "cid": chat_id},
                    },
                    {
                        "text": "🐋 DeepSeek 3.2 0.25x",
                        "value": {"action": "run_cmd", "cmd": "/model kiro-deepseek", "cid": chat_id},
                    },
                    {
                        "text": "🇨🇳 Qwen3 Coder 0.05x",
                        "value": {"action": "run_cmd", "cmd": "/model kiro-qwen", "cid": chat_id},
                    },
                ]
            elif runner == "pi":
                # 当前用的那款前面带 ●；收费的本地 provider（Venice / Lebrel）在正文里报余额
                from pi_runner import local_balance_lines
                from pi_runner import resolve_model as pi_resolve_model

                try:
                    pi_current = pi_resolve_model(
                        cur.model, getattr(getattr(bot, "profile", None), "name", None)
                    ).lower()
                except Exception:
                    pi_current = ""
                buttons = [
                    {
                        "text": ("● " if alias.lower() == pi_current else "") + label,
                        "value": {"action": "run_cmd", "cmd": f"/model {alias}", "cid": chat_id},
                    }
                    for alias, label in pi_model_buttons()
                ]
                try:
                    balance_lines = await asyncio.wait_for(asyncio.to_thread(local_balance_lines), timeout=8)
                except Exception:
                    balance_lines = []
                if balance_lines:
                    pi_balance_hint = "\n" + "\n".join(balance_lines)
            elif runner == "grok":
                buttons = [
                    {"text": "🤖 GPT-5.4", "value": {"action": "run_cmd", "cmd": "/model wow-gpt", "cid": chat_id}},
                    {"text": "🇨🇳 GLM-5.2", "value": {"action": "run_cmd", "cmd": "/model wow-glm", "cid": chat_id}},
                    {
                        "text": "🐋 DeepSeek V4",
                        "value": {"action": "run_cmd", "cmd": "/model wow-deepseek", "cid": chat_id},
                    },
                    {"text": "🌙 Kimi K2.7", "value": {"action": "run_cmd", "cmd": "/model wow-kimi", "cid": chat_id}},
                ]
            else:
                buttons = [
                    {"text": "📖 Fable", "value": {"action": "run_cmd", "cmd": "/model fable", "cid": chat_id}},
                    {"text": "🧠 Opus", "value": {"action": "run_cmd", "cmd": "/model opus", "cid": chat_id}},
                    {"text": "⚡ Sonnet", "value": {"action": "run_cmd", "cmd": "/model sonnet", "cid": chat_id}},
                    {"text": "🐇 Haiku", "value": {"action": "run_cmd", "cmd": "/model haiku", "cid": chat_id}},
                ]
            # 清除 override、回到 profile 默认（仅在已覆盖时给按钮）
            if overridden:
                buttons.append(
                    {"text": "↩️ 跟随默认", "value": {"action": "run_cmd", "cmd": "/model default", "cid": chat_id}}
                )
            status = "（本 session 覆盖）" if overridden else "（跟随默认）"
            followed = _session_model(store, {}, chat_id, runner)
            default_line = (
                f"profile 默认：**{store.default_model}**"
                if followed == store.default_model
                else f"本群默认：**{followed}**（profile 默认 {store.default_model}）"
            )
            hint = "\n按钮上是每轮 credits 倍率；◑ 每天 22:00–8:00 打折" if runner == "qoder" else pi_balance_hint
            return {
                "text": (f"当前 runner：**{runner}**\n当前模型：**{cur.model}** {status}\n{default_line}{hint}"),
                "buttons": buttons,
                # 飞书卡片上收成一个下拉框（当前模型默认选中）；Telegram 仍是一排按钮
                "select": {
                    "prefix": "/model ",
                    "placeholder": "切换模型",
                    "initial": _current_option_cmd(buttons, "/model ", cur.model, runner),
                    "keep": ["/model default"],
                },
            }
        # /model default|reset|clear|默认 → 清除 override，回落 profile 默认
        if args.strip().lower() in {"default", "reset", "clear", "默认", "跟随默认"}:
            await store.set_model(user_id, chat_id, "")
            raw = await store.get_current_raw(user_id, chat_id)
            followed = _session_model(store, {}, chat_id, raw.get("runner") or "")
            scope = "profile 默认" if followed == store.default_model else "本群默认"
            return f"✅ 已清除模型覆盖，跟随{scope} `{followed}`。已开始新 session。"
        cur = await store.get_current(user_id, chat_id)
        model = resolve_model_alias(args, cur.runner)
        if (cur.runner or "").lower() == "qoder":
            # 下架的名字 qodercli 不报错、悄悄退回 auto，所以拿实时表先对一遍（顺便纠正大小写）
            from qoder_runner import canonical_qoder_model

            available = await _qoder_live_models(bot)
            if available:
                found = canonical_qoder_model(model, available)
                if not found:
                    return (
                        f"❌ Qoder 现在没有模型 `{model}`。\n"
                        f"可选：{'、'.join(f'`{m}`' for m in available)}（发 `/model` 出按钮）"
                    )
                model = found
        from bot_config import is_model_compatible_with_runner

        if not is_model_compatible_with_runner(model, cur.runner):
            return (
                f"❌ 模型 `{model}` 与当前 runner `{cur.runner}` 不兼容。\n"
                f"请使用适用于 `{cur.runner}` 的模型（输入 `/model` 查看可选列表）。"
            )
        await store.set_model(user_id, chat_id, model)
        return f"✅ 已切换模型为 `{model}`（仅本 session 覆盖，/model default 可清除）。已开始新 session。"

    elif cmd == "effort":
        cur = await store.get_current(user_id, chat_id)
        runner = (cur.runner or "claude").lower()
        levels, unsupported = _effort_levels_for(runner, cur.model)
        if levels is None:
            return unsupported

        raw = await store.get_current_raw(user_id, chat_id)
        overridden = bool(raw.get("effort_override"))
        configured_default, from_chat = _default_effort_for(store, bot, runner, chat_id)
        default_scope = "本群默认" if from_chat else "profile 默认"
        effective = raw.get("effort_override") or configured_default or "CLI 默认"

        if not args:
            buttons = [
                {
                    "text": level.upper() if level in {"xhigh", "max", "ultra"} else level.title(),
                    "value": {"action": "run_cmd", "cmd": f"/effort {level}", "cid": chat_id},
                }
                for level in levels
            ]
            if overridden:
                buttons.append(
                    {"text": "↩️ 跟随默认", "value": {"action": "run_cmd", "cmd": "/effort default", "cid": chat_id}}
                )
            status = "当前对话覆盖" if overridden else "跟随默认"
            return {
                "text": (
                    f"当前 runner：**{runner}**\n"
                    f"当前模型：**{cur.model}**\n"
                    f"当前推理强度：**{effective}**（{status}）\n"
                    f"{default_scope}：**{configured_default or 'CLI 默认'}**\n"
                    "可用档位受当前模型能力限制。"
                ),
                "buttons": buttons,
                "select": {
                    "prefix": "/effort ",
                    "placeholder": "切换推理强度",
                    "initial": f"/effort {str(effective).lower()}",
                    "keep": ["/effort default"],
                },
            }

        requested = args.strip().lower()
        if requested in {"default", "reset", "clear", "默认", "跟随默认"}:
            await store.set_effort(user_id, chat_id, "")
            default_label = configured_default or "CLI 默认"
            return f"✅ 已清除推理强度覆盖，当前对话跟随 {default_scope} `{default_label}`；下一轮调用生效。"
        if requested not in levels:
            options = "、".join(f"`{level}`" for level in levels)
            return f"❌ `{runner}` 不支持推理强度 `{args}`。可选：{options}、`default`。"
        await store.set_effort(user_id, chat_id, requested)
        return f"✅ 当前对话推理强度已设为 `{requested}`，下一轮调用生效（session 保持不变）。"

    elif cmd == "status":
        cur = await store.get_current_raw(user_id, chat_id)
        sid = cur.get("session_id") or "（新 session）"
        runner = cur.get("runner") or getattr(getattr(bot, "profile", None), "runner", "claude")
        model = _session_model(store, cur, chat_id, runner)
        cwd = cur.get("cwd", "~")
        workspace = cur.get("workspace") or "（未绑定）"
        started = cur.get("started_at", "")[:16].replace("T", " ")
        mode = cur.get("permission_mode") or "bypassPermissions"
        runner = str(runner).lower()
        context_line = _format_context_line(
            cur.get("session_id"), model, runner=runner, current_usage=cur.get("last_usage") or None
        )
        quota_line = (
            await asyncio.to_thread(_format_codex_rate_line, cur.get("session_id"))
            if runner == "codex"
            else ""
            if runner in {"opencode", "mimo", "grok", "maka", "agy", "qoder", "kiro", "pi", "dots"}
            else await asyncio.to_thread(_get_quota_compact)
        )

        lines = ["📊 **当前 Session 状态**", f"Session ID: `{sid}`", f"Runner: `{runner}`", f"模型: `{model}`"]
        if runner in {"claude", "codex", "grok", "maka", "agy", "qoder", "kiro", "pi"}:
            effort_override = cur.get("effort_override")
            effort = _effective_effort_label(store, bot, runner, effort_override, chat_id)
            if effort_override:
                effort_status = "当前对话覆盖"
            elif _default_effort_for(store, bot, runner, chat_id)[1]:
                effort_status = "跟随本群默认"
            else:
                effort_status = "跟随默认"
            lines.append(f"推理强度: `{effort}`（{effort_status}）")
        lines.extend(
            [
                f"权限模式: `{mode}`",
                f"工作空间: `{workspace}`",
                f"工作目录: `{cwd}`",
                f"开始时间: {started}",
                # 全局并发闸门现状（跨所有 profile / 群）：卡在"排队中"时看这行就知道
                # 是被上限挡住了，还是真在跑。
                f"全局并发: {RUN_GATE.describe()}",
            ]
        )
        if context_line:
            lines.append(context_line)
        if quota_line:
            lines.append(quota_line)
        text = "\n".join(lines)
        if not chat_id:
            return text
        body = _status_card_elements(lines, model=model, context_line=context_line)
        return {"text": text, "buttons": [], "body": body} if body else text

    elif cmd == "mode":
        if not args:
            cur = await store.get_current(user_id, chat_id)
            return {
                "text": f"当前模式：**{cur.permission_mode}**\n{VALID_MODES.get(cur.permission_mode, '')}",
                "buttons": [
                    {"text": "📋 规划", "value": {"action": "set_mode", "mode": "plan", "cid": chat_id}},
                    {"text": "✏️ 接受编辑", "value": {"action": "set_mode", "mode": "acceptEdits", "cid": chat_id}},
                    {"text": "🚀 全自动", "value": {"action": "set_mode", "mode": "bypassPermissions", "cid": chat_id}},
                    {"text": "🔒 需确认", "value": {"action": "set_mode", "mode": "default", "cid": chat_id}},
                ],
            }
        mode = MODE_ALIASES.get(args.lower(), args)
        if mode not in VALID_MODES:
            return f"❌ 未知模式：`{args}`\n可选：{', '.join(f'`{m}`' for m in VALID_MODES)}"
        await store.set_permission_mode(user_id, chat_id, mode)
        return f"✅ 已切换为 **{mode}** — {VALID_MODES[mode]}"

    elif cmd == "cd":
        if not args:
            return "⚠️ 用法：`/cd [路径]`"
        path = os.path.expanduser(args)
        if not os.path.isdir(path):
            return f"❌ 路径不存在：`{path}`"
        old_name = (await store.get_current_raw(user_id, chat_id)).get("workspace", "")
        await store.set_cwd(user_id, chat_id, path)
        suffix = "，并解除原工作空间绑定" if old_name else ""
        return f"✅ 工作目录已切换为 `{path}`{suffix}"

    elif cmd == "ls":
        return await _list_directory(user_id, chat_id, store, args)

    elif cmd == "exec":
        return await _exec_shell(user_id, chat_id, store, args)

    elif cmd == "workspace":
        return await _handle_workspace_command(args, user_id, chat_id, store)

    elif cmd == "skills":
        # 走线程：要 os.walk 整个 plugins/skills 目录树，插件多时能卡住事件循环
        return await asyncio.to_thread(_list_skills, chat_id)

    elif cmd == "mcp":
        # 走线程：内部是 `claude mcp list` 子进程，最长 10s
        return await asyncio.to_thread(_list_mcp)

    elif cmd == "usage":
        cur = await store.get_current_raw(user_id, chat_id)
        runner = str(cur.get("runner") or getattr(getattr(bot, "profile", None), "runner", "claude")).lower()

        def _wrap_usage_output(text_lines: list[str], buttons: list[dict] | None = None) -> "str | dict":
            if buttons:
                return {"text": "\n".join(text_lines), "buttons": buttons}
            if chat_id:
                return {
                    "text": "\n".join(text_lines),
                    "buttons": [{"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/usage", "cid": chat_id}}],
                }
            return "\n".join(text_lines)

        if runner == "dots":
            # Dot 的额度算在 ChatGPT 账号上，这里查不到；顺手做一次连通性体检更有用
            import dots_runner

            profile_name = getattr(getattr(bot, "profile", None), "name", "") or ""
            lines = ["🫧 **OpenAI Dots 连接状态**", ""]
            try:
                st = await dots_runner.run_driver_oneshot(profile_name, "status")
                lines.append(f"Dot：`{st.get('name') or '?'}`（房间 `{(st.get('room') or '?')[:12]}…`）")
                lines.append("状态：" + (f"忙（{st.get('label')}）" if st.get("busy") else "空闲"))
            except Exception as e:
                lines.append(f"❌ 连不上 Dots 页面：{e}")
            relay = "运行中" if dots_runner.relay_running(profile_name) else "没在跑"
            lines.append(f"回复转发器：{relay}（豆包说的每一条都转到私聊）")
            lines.append("额度：算在 ChatGPT 账号上，cc-lark 这边查不到。")
            return "\n".join(lines)
        if runner == "codex":
            model = _session_model(store, cur, chat_id, runner)
            lines = ["📊 **Codex 用量**", ""]
            lines.append(
                _format_context_line(
                    cur.get("session_id"), model, runner="codex", current_usage=cur.get("last_usage") or None
                )
            )
            rate_limits = await asyncio.to_thread(_get_codex_rate_limits)
            bar_lines = _codex_usage_bar_lines(rate_limits)
            if bar_lines:
                suffix = "（最近任务上报）" if rate_limits.get("_source") == "reported" else ""
                lines.append("")
                lines.append(f"**Codex 配额{suffix}**")
                lines.extend(bar_lines)
            else:
                lines.append("Codex 配额: `实时获取失败，请稍后重试`")
            codex_rows: list[dict] = []
            try:
                from codex_account_switcher import SHARED_NOTE, list_accounts_summary, mask_email

                codex_rows = await asyncio.to_thread(list_accounts_summary)
                active_row = next((r for r in codex_rows if r.get("active")), None)
                if active_row:
                    lines.append("")
                    lines.append(f"账号：`{active_row['name']}`（{mask_email(active_row['email'])}）· {SHARED_NOTE}")
            except Exception:
                codex_rows = []
            lines.append("")
            lines.append("Runner: `codex`")
            lines.append(f"模型: `{model}`")
            codex_buttons = _codex_switch_buttons(chat_id, for_usage=True, rows=codex_rows) if chat_id else []
            if any(b["value"].get("action") == "switch_usage" for b in codex_buttons):
                lines.append("👇 点按钮切 codex 账号（只影响新任务）")
            return _wrap_usage_output(lines, codex_buttons or None)
        if runner == "opencode":
            model = _session_model(store, cur, chat_id, runner)
            lines = ["📈 **opencode 用量**"]
            ctx_line = _format_context_line(
                cur.get("session_id"), model, runner="opencode", current_usage=cur.get("last_usage") or None
            )
            if ctx_line:
                lines.append(ctx_line)
            lines.append("Runner: `opencode`")
            lines.append(f"模型: `{model}`")
            return _wrap_usage_output(lines)
        if runner == "qoder":
            model = _session_model(store, cur, chat_id, runner)
            lines = ["📈 **Qoder CLI 用量**"]
            last_usage = cur.get("last_usage") or None
            ctx_line = _format_context_line(cur.get("session_id"), model, runner="qoder", current_usage=last_usage)
            if ctx_line:
                lines.append(ctx_line)
            from qoder_runner import format_credits_suffix

            credits = format_credits_suffix(last_usage or {})
            if credits:
                lines.append(f"上一轮 credits: {credits}")
            lines.append("Runner: `qoder`")
            lines.append(f"模型: `{model}`")
            lines.append("")
            lines.extend(await asyncio.to_thread(_qoder_plan_lines, getattr(bot, "profile", None)))
            return _wrap_usage_output(lines)
        if runner == "kiro":
            model = _session_model(store, cur, chat_id, runner)
            lines = ["📈 **Kiro CLI 用量**"]
            last_usage = cur.get("last_usage") or None
            ctx_line = _format_context_line(cur.get("session_id"), model, runner="kiro", current_usage=last_usage)
            if ctx_line:
                lines.append(ctx_line)
            turn = (last_usage or {}).get("_turn_credits")
            if isinstance(turn, (int, float)):
                lines.append(f"上一轮 credits: {turn:.2f}")
            lines.append("Runner: `kiro`")
            lines.append(f"模型: `{model}`")
            lines.append("")
            lines.extend(await asyncio.to_thread(_kiro_plan_lines, getattr(bot, "profile", None)))
            return _wrap_usage_output(lines)
        if runner == "pi":
            from pi_runner import format_cost, is_local_model, resolve_model, session_cost

            profile_name = getattr(getattr(bot, "profile", None), "name", "") or ""
            model = resolve_model(_session_model(store, cur, chat_id, runner), profile_name)
            lines = ["📈 **pi 用量**"]
            last_usage = cur.get("last_usage") or None
            ctx_line = _format_context_line(cur.get("session_id"), model, runner="pi", current_usage=last_usage)
            if ctx_line:
                lines.append(ctx_line)
            # PI_LOCAL_* 也接收费的兼容服务，不能凭注册路径判断是否免费。
            turn = (last_usage or {}).get("_turn_cost_usd")
            total = await asyncio.to_thread(session_cost, cur.get("session_id"))
            if isinstance(turn, (int, float)) and turn > 0:
                lines.append(f"上一轮估算：{format_cost(turn)}")
            if isinstance(total, (int, float)) and total > 0:
                lines.append(f"本会话累计估算：{format_cost(total)}")
            lines.append("Runner: `pi`")
            lines.append(f"模型: `{model}`")
            if is_local_model(model):
                lines.append("费用按 Pi 记录的价目估算。未记录费用不代表免费。")
            else:
                lines.append("走本机的 Gemini API key 计费；Gemini 4 价格是估算。")
            return _wrap_usage_output(lines)
        if runner == "grok":
            model = _session_model(store, cur, chat_id, runner)
            lines = ["📈 **Grok CLI 用量**"]
            ctx_line = _format_context_line(
                cur.get("session_id"), model, runner="grok", current_usage=cur.get("last_usage") or None
            )
            if ctx_line:
                lines.append(ctx_line)
            lines.append("Runner: `grok`")
            lines.append(f"模型: `{model}`")
            return _wrap_usage_output(lines)
        if runner == "agy":
            model = _session_model(store, cur, chat_id, runner)
            profile = getattr(bot, "profile", None)
            agy_home = _agy_profile_home(profile)
            api_key_provider = _agy_api_key_provider(profile)
            if agy_home:
                # 这个 bot 有自己的 Google 登录：账号和额度都只看它的 HOME
                acct_name, acct_email = "", await asyncio.to_thread(_agy_oauth_email, agy_home)
            else:
                acct_name, acct_email = await asyncio.to_thread(_agy_current_account)
                if not (acct_name or acct_email) and not api_key_provider:
                    # Linux 没有 keychain，OAuth 登录态在 ~/.gemini 的凭证文件里
                    acct_email = await asyncio.to_thread(_agy_oauth_email)
            title = "📈 **Antigravity CLI 用量**"
            if acct_name:
                title += f" — 当前 `{acct_name}`"
            elif acct_email:
                title += f" — 当前 `{acct_email}`"
            lines = [title]
            ctx_line = _format_context_line(
                cur.get("session_id"), model, runner="agy", current_usage=cur.get("last_usage") or None
            )
            if ctx_line:
                lines.append(ctx_line)
            lines.append("")
            if api_key_provider:
                # API key 按量计费，没有订阅额度；别去查本机 OAuth 那个号的额度
                lines.append(
                    f"订阅额度: `无——这个 bot 的 agy 走 API key（AGY_MODEL_PROVIDER={api_key_provider}），"
                    "按量计费、没有额度概念`"
                )
            else:
                bar_lines = _agy_usage_bar_lines(await asyncio.to_thread(_fetch_agy_quota, profile))
                if bar_lines:
                    lines.append("**订阅额度**")
                    lines.extend(bar_lines)
                else:
                    lines.append("订阅额度: `拿不到——agy 没登录，或 /usage 查询失败`")
            lines.append("")
            lines.append("Runner: `agy`")
            lines.append(f"模型: `{model}`")
            # 底部账号切换按钮：点击即切本机全局 agy 凭证并原地重渲染 /usage。
            # bot 用自己的 agy_home 时只留刷新按钮，因为全局那份不是它在用的号。
            buttons = _agy_switch_buttons(chat_id, for_usage=True, include_accounts=not agy_home) if chat_id else []
            if any(b.get("value", {}).get("action") == "switch_usage" for b in buttons):
                lines.append("")
                lines.append("👇 点账号按钮切换 Antigravity 账号 · 🔄 刷新用量：")
            return _wrap_usage_output(lines, buttons)
        if runner == "mimo":
            model = _session_model(store, cur, chat_id, runner)
            lines = ["📈 **MiMo Code 用量**"]
            ctx_line = _format_context_line(
                cur.get("session_id"), model, runner="mimo", current_usage=cur.get("last_usage") or None
            )
            if ctx_line:
                lines.append(ctx_line)
            lines.append("Runner: `mimo`")
            lines.append(f"模型: `{model}`")
            return _wrap_usage_output(lines)
        if runner == "maka":
            model = _session_model(store, cur, chat_id, runner)
            lines = ["📈 **Apache Maka 用量**"]
            ctx_line = _format_context_line(
                cur.get("session_id"), model, runner="maka", current_usage=cur.get("last_usage") or None
            )
            if ctx_line:
                lines.append(ctx_line)
            lines.append("Runner: `maka`")
            lines.append(f"模型: `{model}`")
            return _wrap_usage_output(lines)
        # 走线程：_get_usage 内部 probe_all() 会给**每个账户**发一次真实 API 请求
        # （单次就有 10s 超时）。留在事件循环里跑 = 这段时间全 profile 的卡片推送、
        # 流式刷新、WS 回调集体冻住，正是「/usage 一点整个 bot 就卡住」的根因。
        return await asyncio.to_thread(_get_usage, chat_id)

    elif cmd == "all":
        return await _get_all(args, user_id, chat_id, store, bot)

    elif cmd in ("cron", "crons"):
        return await asyncio.to_thread(cron_overview, chat_id)

    elif cmd in ("server", "sys"):
        import server_stats

        if not chat_id:
            return await asyncio.to_thread(server_stats.get_report)
        text, elements = await asyncio.to_thread(server_stats.get_report_rich)
        reply = {
            "text": text,
            "buttons": [{"text": "🔄 刷新", "value": {"action": "run_cmd", "cmd": "/server", "cid": chat_id}}],
        }
        if elements:
            reply["body"] = elements  # 卡片上画指标卡 + 表格，text 是文字版
        return reply

    elif cmd == "accounts":
        cur = await store.get_current(user_id, chat_id)
        runner = str(getattr(cur, "runner", "") or getattr(getattr(bot, "profile", None), "runner", "claude")).lower()
        if runner == "agy":
            return await asyncio.to_thread(_get_agy_accounts, chat_id)
        if runner == "codex":
            return await asyncio.to_thread(_get_codex_accounts, chat_id)
        return await asyncio.to_thread(_get_accounts)

    elif cmd == "switch":
        cur = await store.get_current(user_id, chat_id)
        runner = str(getattr(cur, "runner", "") or getattr(getattr(bot, "profile", None), "runner", "claude")).lower()
        # agy 也有多号切换（凭证在 keychain 的 gemini/antigravity 条目里）
        if runner == "agy":
            return await asyncio.to_thread(_handle_agy_switch, args, chat_id)
        # codex 也能切 ChatGPT 号（本机所有 codex bot 共用 ~/.codex/auth.json）
        if runner == "codex":
            return await _handle_codex_switch(args, user_id, chat_id, bot)
        if runner != "claude":
            return (
                "⚠️ `/switch` 只用于 Claude Code / agy / codex 账号切换。\n"
                f"当前 chat runner 是 `{runner}`；可先发送 `/runner claude` 或 `/runner agy`。"
            )
        name = args.strip()
        if not name:
            return await asyncio.to_thread(_get_account_switch_picker, chat_id)
        return await asyncio.to_thread(_switch_claude_account, name)

    elif cmd == "stop":
        return "⏹ /stop 命令在消息队列外处理，如果看到这条说明当前没有运行中的任务。"

    elif cmd == "restart":
        # 真正重启必须由 dispatcher 统一编排：先把提醒发出去，再中断 active
        # runs，最后触发 supervisor。这里绝不能先 _trigger_restart 再等调用方回复。
        return "⚠️ 请单独发送 `/restart`；重启将由消息分发器安全执行。"

    elif cmd == "group":
        if bot is not None and not user_acl.is_admin(bot.profile, user_id):
            return "⛔ 只有管理员能用 `/group`。"
        return await _handle_group_command(args, bot)

    elif cmd == "acl":
        # 纯文本的 /acl 在 dispatcher 锁外处理（能拿到 @ 的人）；走到这里的是富文本 /
        # 卡片按钮，没有 @ 目标，只能看名单、开关私聊、或写 ou_ id。
        if bot is None:
            return "❌ 内部错误：handler 缺少 bot 上下文"
        return await user_acl.handle_acl_command(bot, user_id, chat_id, args)

    else:
        return None  # fallback: 转发给 Claude
