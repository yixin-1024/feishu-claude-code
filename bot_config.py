"""
多 profile 配置：每个 profile 是一个独立的 Lark/Feishu 机器人实例，
拥有自己的 app_id、app_secret、默认目录、用户白名单、群白名单以及
对应的 lark-cli profile 名。

.env 示例：
    PROFILES=work,personal

    WORK_APP_ID=cli_xxx
    WORK_APP_SECRET=xxx
    WORK_PLATFORM=lark
    WORK_DEFAULT_CWD=/Users/me/work-project
    WORK_ALLOWED_OPEN_IDS=ou_xxx
    WORK_ALLOWED_GROUP_CHAT_IDS=oc_xxx
    WORK_LARK_CLI_PROFILE=work

    # 可选：按 chat_id 覆盖默认 cwd（新群第一次接入时生效；
    # 已有 sessions.json 记录的群不受影响，仍走持久化值）
    WORK_CHAT_CWD_oc_aaa=/Users/me/spx
    WORK_CHAT_CWD_oc_bbb=/Users/me/tools/feishu-claude-code

    # 可选：按 chat_id 钉默认模型（这个群和它的所有话题没有 /model 覆盖时用它，
    # 不跟 WORK_DEFAULT_MODEL 走；实时生效到老话题，不落进 sessions.json）
    WORK_CHAT_MODEL_oc_aaa=opus[1m]
    # 同理按 chat_id 钉默认推理强度（只对 claude runner 生效；话题里 /effort 覆盖仍优先）。
    # 这两行都可以在群里用 /all 卡上的「本群默认」按钮改，实时生效 + 自动写回 .env
    WORK_CHAT_EFFORT_oc_aaa=high

    PERSONAL_APP_ID=cli_yyy
    PERSONAL_APP_SECRET=yyy
    PERSONAL_PLATFORM=feishu
    PERSONAL_DEFAULT_CWD=/Users/me/personal-project
    PERSONAL_ALLOWED_OPEN_IDS=ou_yyy
    PERSONAL_ALLOWED_GROUP_CHAT_IDS=oc_yyy
    PERSONAL_LARK_CLI_PROFILE=personal

当 PROFILES 缺省时退回到旧版单实例行为（读 FEISHU_APP_ID / FEISHU_APP_SECRET）。
"""

import io
import json
import os
import re
import shutil
import threading
from dataclasses import dataclass, field
from typing import Optional

from dotenv import dotenv_values, load_dotenv

import group_allowlist
import user_acl

# override=True：让 .env 文件成为唯一事实源。
# 必须 override —— /restart 是以"当前运行进程"为父进程跑 `open .app` 拉起新实例，
# 新进程会继承老进程的环境变量；而老进程启动时 load_dotenv 已把 .env 的值灌进了
# os.environ。若用默认 override=False，下次重启时这些"上一代灌进来的旧值"会粘住，
# 改了 .env 也读不到（实测 <PROFILE>_CLAUDE_ENV_FILE 跨重启一直卡在旧文件）。
# override=True 强制每次启动都以磁盘上的 .env 为准，根治这个跨重启粘滞。
# 灌 .env 之前的进程环境：热重读名单时以它为底、再叠 .env（和启动时 override=True 同一语义），
# 这样从 .env 删掉的名单行，热重读后也会回到"没配"，而不是粘着启动时灌进来的旧值。
_BASE_ENVIRON: dict[str, str] = dict(os.environ)
load_dotenv(override=not bool(os.getenv("PYTEST_CURRENT_TEST")))

# cc-lark 代码目录——用于解析相对路径的 claude env 覆盖文件
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))

_DOMAIN_MAP = {
    "feishu": "https://open.feishu.cn",
    "lark": "https://open.larksuite.com",
    # 第三个渠道：Telegram。走 Bot API 长轮询而不是 Lark 长连接，鉴权只有一个
    # bot token（没有 app_id/app_secret 的概念），见 _load_profile 的分支。
    "telegram": "https://api.telegram.org",
}

_PLATFORMS = ", ".join(_DOMAIN_MAP)

# /effort 对外展示的稳定档位。Codex 底层还接受 none/minimal，但并非当前
# gpt-5.6-sol 的可选档位，因此不暴露在聊天按钮中。
CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
CODEX_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max", "ultra")

# 定时任务 / dispatch 里 effort 字段的合法档位：claude ∪ codex（外加 codex 底层还认的
# none/minimal）。这里不按 runner 分开校验——task 只绑 profile，profile 的 runner
# 可能事后被改；填了本 runner 不支持的档位由 runner 自己报错。
_EFFORT_LEVELS = {*CLAUDE_EFFORT_LEVELS, *CODEX_EFFORT_LEVELS, "none", "minimal"}


# ── /model /effort 字符串归一 ────────────────────────────────
# 定时任务（scheduled_tasks.yaml / schedule_cron）和 dispatch_task 起的都是**全新
# session**，拿不到任何 /model /effort 历史设置，要指定模型/强度只能显式传串。
# 两条路必须同一口径，所以归一逻辑放在这里共用，而不是各自实现一份。


def normalize_model(raw: str) -> str:
    """把 model 字段解析成 CLI 认的串，支持 /model 的别名（opus / sonnet / ...）。"""
    value = (raw or "").strip()
    if not value:
        return ""
    # 局部 import：commands 会拉起一大票模块，顶层引入容易成环
    from commands import MODEL_ALIASES
    return MODEL_ALIASES.get(value.lower(), value)


# agy(Antigravity CLI) 内置的第三方模型（`agy models` 实测）。它们走
# "Claude and GPT models" 配额池，与 Gemini 池**独立计量**。
# ⚠️ 必须精确匹配，不能用 `claude-*` / `gpt-*` 前缀放行：
#   · Claude Code 自己的 opus/sonnet（claude-opus-5、opus[1m] 等）agy 根本没有，
#     前缀放行会让它们被误注入 agy；
#   · 反过来这几个 id 也不是 Claude Code / codex 能跑的，所以那两个 runner 的
#     分支要把它们排除掉，否则在 claude 会话里发 /model agy-opus 会被放行。
# ⚠️ 另见 agy_runner._MODELS_WITHOUT_EFFORT：它们都不接受 --effort。
AGY_THIRD_PARTY_MODELS = frozenset({
    "claude-opus-4-6-thinking",
    "claude-sonnet-4-6",
    "gpt-oss-120b-medium",
})

# 上面那批里**只有 agy 能跑**的。用于把它们挡在 claude / codex 之外。
# ⚠️ `claude-sonnet-4-6` 故意不在此列：它同时是 Claude Code 自己的真实模型名，
# 两个后端各有一个同名模型，都合法。早先把它一起排除，导致 Claude 会话里
# `/model claude-sonnet-4-6` 被判不兼容、静默回退成默认模型
# （tests/test_session_store.py 三个用例当场抓到）。
AGY_SUBSCRIPTION_CLAUDE_RE = re.compile(r"^claude-(opus|sonnet|haiku)-\d+-\d+(-(low|medium|high))?$")

AGY_ONLY_MODELS = frozenset({
    "claude-opus-4-6-thinking",
    "gpt-oss-120b-medium",
})


# qoder 的模型名：权威是 `qodercli --list-models` 的实时表（qoder_runner.qoder_models，
# 拉到过就按它判）。还没拉到时按下面的静态规则：档位 + 具体模型的家族前缀
# （新版本出 Qwen4.1 之类不用跟着改）。Performance 11 月已下架，不再放行。
QODER_TIER_MODELS = frozenset({"auto", "ultimate", "efficient", "sonus", "cantus"})
QODER_MODEL_PREFIXES = ("qwen", "kimi-", "glm-", "deepseek-v", "deepseek-flash", "minimax-", "qoder")

# 所有 runner 名（profile 的 RUNNER、会话的 runner 都只能是这几个）。新后端加这里，
# session_store / commands 的校验都引用它，别再各写一份集合。
RUNNERS = frozenset({"claude", "codex", "opencode", "mimo", "grok", "maka", "agy", "qoder", "kiro", "pi", "dots"})

# 不用专门开 bot、任何 bot 的话题里都能换成它跑的后端（本机实测过的才放进来）：
#   · 话题里 /runner 切过去会钉住（session_store 的 runner_pinned），不会被打回 profile runner；
#   · dispatch_task(agent=…) 点名它而本机没有 RUNNER=它 的 bot 时，派发方自己的 bot 换后端开子话题。
# 别的后端各自一个 bot（profile 的 RUNNER），话题里 /runner 切过去下一条就回到 profile runner（老行为）。
SWITCHABLE_RUNNERS = frozenset({"pi"})

# pi 只接这几款 Gemini（用户 11-20 定：Gemini 4 全家 + 3.8 Flash），传给 pi 时写成 google/<id>。
# ⚠️ 必须和 pi_runner.PI_GEMINI_MODELS 的键一致（那边有价格 / 档位，tests 里有断言）。
PI_MODELS = frozenset({
    "gemini-3.8-flash", "gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-argon",
})


# pi 的本地模型（OpenAI 兼容接口：Ollama / LM Studio / llama.cpp server）。只在配了
# PI_LOCAL_MODELS 的机器上有（11-22 起 mini2 跑 Ollama 上的 Qwen3.6 去审查版）。
#   PI_LOCAL_MODELS=qwen36-uncensored[,...]   本地服务里的模型名（Ollama 的 `ollama list` 那列）
#   PI_LOCAL_PROVIDER=ollama                  pi 里的 provider 名，模型写成 <provider>/<id>
# 接口地址、上下文窗口等在 pi_runner.local_provider_config 里读。
#
# 同时挂几家（11-22 起服务器上 Venice + Lebrel，/model 面板一家一个按钮）：
#   PI_LOCAL_MORE_PROVIDERS=venice[,...]      上面那家之外再注册的 provider
#   PI_LOCAL_VENICE_MODELS=...                每家的配置 = PI_LOCAL_<名字大写>_<项>，
#   PI_LOCAL_VENICE_BASE_URL=...              项和上面那家一样（MODELS / BASE_URL / API_KEY_ENV /
#                                             CONTEXT_WINDOW / MAX_TOKENS / COST / EXTRA_BODY / LABEL …）
def pi_local_provider() -> str:
    """主 provider（不带名字前缀的 PI_LOCAL_* 那套）的名字。"""
    return (os.getenv("PI_LOCAL_PROVIDER") or "ollama").strip().lower() or "ollama"


def pi_local_env(provider: Optional[str], key: str) -> str:
    """某家本地 provider 的一项配置：主 provider 读 PI_LOCAL_<项>，其余读 PI_LOCAL_<名字>_<项>。"""
    prov = (provider or "").strip().lower()
    if not prov or prov == pi_local_provider():
        name = f"PI_LOCAL_{key}"
    else:
        name = "PI_LOCAL_" + re.sub(r"[^A-Z0-9]", "_", prov.upper()) + f"_{key}"
    return (os.getenv(name) or "").strip()


def pi_local_models(provider: Optional[str] = None) -> tuple[str, ...]:
    """某家（默认主 provider）配置的模型 id。"""
    raw = pi_local_env(provider, "MODELS")
    return tuple(dict.fromkeys(m.strip() for m in raw.split(",") if m.strip()))


def pi_local_providers() -> tuple[str, ...]:
    """配了模型的本地 provider，主 provider 在前。"""
    names = [pi_local_provider()]
    names += [p.strip().lower() for p in (os.getenv("PI_LOCAL_MORE_PROVIDERS") or "").split(",") if p.strip()]
    return tuple(p for p in dict.fromkeys(names) if pi_local_models(p))


def pi_local_ref(model: Optional[str]) -> Optional[tuple[str, str]]:
    """<provider>/<id> 或裸 id 是配置里的本地模型 → (provider, 配置里的原样 id)，否则 None。

    id 自己可能带斜杠（Lebrel 的 lebrel/deepseek-…），所以先按「provider/ 前缀 + id」找，
    再把整串当裸 id 找。"""
    low = (model or "").strip().lower()
    if not low:
        return None
    providers = pi_local_providers()
    for prov in providers:
        prefix = prov + "/"
        if low.startswith(prefix):
            for mid in pi_local_models(prov):
                if mid.lower() == low[len(prefix):]:
                    return prov, mid
    for prov in providers:
        for mid in pi_local_models(prov):
            if mid.lower() == low:
                return prov, mid
    return None


def pi_local_model_id(model: Optional[str]) -> Optional[str]:
    """<provider>/<id> 或裸 id 是配置里的本地模型 → 返回配置里的原样 id，否则 None。"""
    ref = pi_local_ref(model)
    return ref[1] if ref else None


def _pi_model_id(model: str) -> str:
    """pi 的模型统一成 google/<id> 或 <本地 provider>/<id>：裸 id 补上前缀，不认识的原样返回。"""
    low = (model or "").strip().lower()
    bare = low[len("google/"):] if low.startswith("google/") else low
    if bare in PI_MODELS:
        return f"google/{bare}"
    ref = pi_local_ref(model)
    return f"{ref[0]}/{ref[1]}" if ref else model

# kiro 的模型名（kiro-cli chat --list-models，2.28.0）：auto + Claude / GPT-5.6 / 开源权重。
# Claude 那批写法是 claude-opus-5.5（点号），和 Claude Code 的 claude-opus-5-5 不是一回事。
KIRO_MODEL_PREFIXES = ("gpt-5", "glm-", "deepseek-", "minimax-", "qwen3-", "kiro")
_KIRO_CLAUDE_MODEL_RE = re.compile(r"^claude-(opus|sonnet|haiku)-\d+(\.\d+)?$")


def is_model_compatible_with_runner(model: str, runner: str) -> bool:
    """判定 model 是否属于该 runner，防止把 Claude 模型（如 opus）误注入 agy/codex 等异构后端。"""
    raw = (model or "").strip()
    if not raw:
        return True
    runner = (runner or "").strip().lower()
    from commands import MODEL_ALIASES
    resolved = MODEL_ALIASES.get(raw.lower(), raw)
    low = resolved.lower()

    if runner == "claude":
        # agy 专属的模型（claude-opus-4-6-thinking）Claude CLI 跑不了，必须先
        # 排除，否则会被下面的 claude-* 前缀误放行。注意用 AGY_ONLY_MODELS 而不是
        # AGY_THIRD_PARTY_MODELS —— claude-sonnet-4-6 两边都合法。
        if low in AGY_ONLY_MODELS:
            return False
        # kiro 的点号写法（claude-opus-5.5）Claude CLI 不认
        if re.match(r"^claude-[a-z]+-\d+\.\d+$", low):
            return False
        # claude: opus, sonnet, haiku, fable, opusplan, best, 或 claude-* 开头，或 [1m] 结尾（非 google/quotio）
        if low.startswith("claude") or low in {"opus", "sonnet", "haiku", "fable", "opusplan", "best"}:
            return True
        if low.endswith("[1m]") and not low.startswith(("google/", "quotio/")):
            return True
        return False

    if runner == "agy":
        # agy: Gemini 3.x（gemini-* 或 agy 别名）+ 内置的第三方模型
        if low.startswith("google/"):
            low = low[len("google/"):]
        if low in AGY_THIRD_PARTY_MODELS:
            return True
        # 高档订阅（Ultra / 付费 Pro）里的 Claude 5.x：claude-opus-5-5[-low|-medium|-high]，
        # 档位走 --effort（2026-11-28 实测 agy 1.5.18 接受 `--model claude-opus-5-5 --effort high`）
        if AGY_SUBSCRIPTION_CLAUDE_RE.match(low):
            return True
        return low.startswith("gemini-") or low.startswith("agy")

    if runner == "codex":
        # gpt-oss-120b-medium 是 agy 内置的，codex 跑不了 —— 别被 gpt-* 前缀放行
        if low in AGY_ONLY_MODELS:
            return False
        # codex: gpt-* 或 codex*
        return low.startswith("gpt-") or "codex" in low

    if runner == "opencode":
        # opencode: google/gemini-* 或 gemini-*
        return low.startswith("google/") or low.startswith("gemini")

    if runner == "mimo":
        # mimo: quotio/* 或 mimo
        return low.startswith("quotio/") or low.startswith("mimo")

    if runner == "grok":
        # grok: wow-* 或 grok
        return low.startswith("wow-") or low.startswith("grok")

    if runner == "qoder":
        # qoder: CLI 实时表里有的才算（大小写不敏感）——下架的名字 CLI 不报错、悄悄退回
        # auto，会话里存着的旧名字在这里被判掉、回落默认模型。还没拉到表时退回静态规则。
        try:
            from qoder_runner import known_qoder_models
            known = known_qoder_models()
        except Exception:  # noqa: BLE001 — 取不到实时表就按静态规则
            known = ()
        if known:
            return low in {m.lower() for m in known}
        return (
            low in QODER_TIER_MODELS
            or low.startswith(QODER_MODEL_PREFIXES)
        )

    if runner == "kiro":
        # kiro: auto + 它托管的模型（kiro-cli chat --list-models），或 kiro-* 别名
        return (
            low == "auto"
            or low.startswith(KIRO_MODEL_PREFIXES)
            or bool(_KIRO_CLAUDE_MODEL_RE.match(low))
        )

    if runner == "pi":
        # pi: PI_MODELS 那几款 Gemini（google/<id> 或裸 id，pi-* 别名已在上面解析），
        # 加上本机配了的本地模型（PI_LOCAL_MODELS）
        bare = low[len("google/"):] if low.startswith("google/") else low
        return bare in PI_MODELS or pi_local_model_id(low) is not None

    if runner == "dots":
        # dots: 模型是 Dot 自己的（服务端决定），这里只认占位名
        return low in {"dots", "dot"}

    if runner == "maka":
        # maka: deepseek-*, nemotron-*, maka
        return low.startswith("deepseek-") or low.startswith("nemotron-") or low.startswith("maka")

    return True


def normalize_model_for_runner(model: str, runner: str, fallback: str = "") -> str:
    """把 model 字段归一化为适合该 runner 的串；若不兼容则回落至 fallback。"""
    runner = (runner or "").strip().lower()
    # 和 `/model` 同一套解析：后端专属名不带前缀也认（agy 上 carbon → gemini-4-carbon）
    from commands import resolve_model_alias

    target = (model or "").strip()
    if target:
        resolved = resolve_model_alias(target, runner)
        if runner == "agy" and resolved.lower().startswith("google/"):
            resolved = resolved[len("google/"):]
        if runner == "pi":
            resolved = _pi_model_id(resolved)
        if is_model_compatible_with_runner(resolved, runner):
            return resolved

    fb = (fallback or "").strip()
    if not fb:
        return ""
    resolved_fb = resolve_model_alias(fb, runner)
    if runner == "agy" and resolved_fb.lower().startswith("google/"):
        resolved_fb = resolved_fb[len("google/"):]
    if runner == "pi":
        resolved_fb = _pi_model_id(resolved_fb)
    return resolved_fb


def normalize_effort(raw: str, ctx: str) -> str:
    """校验并归一 effort；空 / "default" = 不覆盖（跟随 profile 或 CLI 默认）。"""
    value = (raw or "").strip().lower()
    if not value or value == "default":
        return ""
    if value not in _EFFORT_LEVELS:
        raise ValueError(
            f"{ctx}: effort {raw!r} 非法（可选：{', '.join(sorted(_EFFORT_LEVELS))}）"
        )
    return value


def _split_csv(value: str) -> set[str]:
    return {s.strip() for s in (value or "").split(",") if s.strip()}


def _load_tg_allowlist(profile: str) -> set[str]:
    """读 Telegram 自助授权落盘的 id（模块缺失/文件坏了都当空，绝不影响启动）。"""
    try:
        import tg_allowlist

        return tg_allowlist.load(profile)
    except Exception as e:  # noqa: BLE001 — 白名单读失败不能让 bot 起不来
        print(f"⚠️ 读取 {profile} 的 Telegram 自助授权白名单失败（当作空）: {e}")
        return set()


def _env_flag(value: str, default: bool) -> bool:
    """"1/true/yes/on" → True，"0/false/no/off" → False，空 → default。"""
    text = (value or "").strip().lower()
    if not text:
        return default
    return text in ("1", "true", "yes", "on")


@dataclass
class Profile:
    """一个 Lark/Feishu 机器人实例的完整配置。"""
    name: str
    app_id: str
    app_secret: str
    platform: str
    domain: str
    default_cwd: str
    # 执行后端：claude（默认）或 codex。按 profile 绑定，用于让不同 bot
    # 走不同 agent；后续可在 chat 维度继续覆盖。
    runner: str = "claude"
    default_model: str = ""
    # 可选：dispatch_task 派出的子会话默认用的模型（空=沿用 default_model）。
    # 场景：主对话想用便宜/快的模型聊天，派出去干活的子 agent 想用最强的模型 ——
    # 例如 DEFAULT_MODEL=fable[1m] + DISPATCH_MODEL=opus[1m]。派发方显式传
    # dispatch_task(model=...) 时以显式值为准。
    # ⚠️ 必须是**本 profile runner 认识的**模型串（codex profile 别填 opus）。
    dispatch_model: str = ""
    # 可选：chat_id -> cwd 映射。新群初次进入时按此初始化 cwd（缺省回退到 default_cwd）。
    # 不影响 sessions.json 已记录的群——那些走持久化值，可被 /ws set / /ws use 继续覆盖。
    chat_default_cwd: dict[str, str] = field(default_factory=dict)
    # 可选：chat_id -> 模型。这个群（含它的所有话题、派进来的子会话）没有 /model
    # 覆盖时用它，而不是 profile 的 default_model。来自 <PREFIX>_CHAT_MODEL_<chat_id>。
    # 和 chat_default_cwd 不同，它不落进 sessions.json，每次取模型时实时查，
    # 所以对老话题也生效。值保留原样（别名在取用时解析）。
    chat_default_model: dict[str, str] = field(default_factory=dict)
    # 可选：chat_id -> 推理强度。同上，来自 <PREFIX>_CHAT_EFFORT_<chat_id>，取用时实时查；
    # 只对 claude runner 生效（档位是 Claude 的 low~max）。
    chat_default_effort: dict[str, str] = field(default_factory=dict)
    # 可选：open_id -> cwd。给个别用户钉一个不同于 default_cwd 的初始工作目录，用来做
    # 「按人隔离」：不同人跟同一个 bot 说话各自落在各自的目录里，默认看不到对方的文件。
    # 来自 <PREFIX>_USER_CWD_<open_id>。优先级 USER_CWD > CHAT_CWD > default_cwd。
    # ⚠️ 只在「会话按发送人分桶」时生效：私聊和非话题群按人分桶（生效）；话题群共享模式
    # 下一个话题全员共享一个 session（THREAD_SHARED_SESSION=1），落到哨兵桶、匹配不到
    # 任何 open_id，于是回退到 CHAT_CWD / default_cwd（即话题群仍是共享工作区）。
    user_default_cwd: dict[str, str] = field(default_factory=dict)
    allowed_open_ids: set[str] = field(default_factory=set)
    allowed_group_chat_ids: set[str] = field(default_factory=set)
    # ── 操作者白名单（判定和 /acl 命令都在 user_acl.py）──────────
    # 管理员：永远放行，只有他们能用 /acl /group /restart。空 = 老行为（过了白名单都算）。
    admin_open_ids: set[str] = field(default_factory=set)
    # chat_id -> 本群能 @ bot 的人（<PREFIX>_CHAT_USERS_<chat_id>）。有 key 就替代全局
    # allowed_open_ids（空集 = 只有管理员）；没有 key / 值为 * = 沿用全局。
    chat_allowed_open_ids: dict[str, set[str]] = field(default_factory=dict)
    # 私聊开关（<PREFIX>_ALLOW_P2P，默认开）；关了只有管理员能私聊。
    allow_p2p: bool = True
    # 私聊名单（<PREFIX>_P2P_USERS）：非空时只有这些人能私聊；空 = 沿用全局。
    p2p_allowed_open_ids: set[str] = field(default_factory=set)
    # 名单热重读（reload_acl_from_env）：启动时从哪份 .env 读的、读的时候它长什么样
    # （mtime_ns, size, inode）。为空 = 这个 profile 不参与热重读（测试里手搓的 Profile）。
    acl_env_file: str = field(default="", repr=False, compare=False)
    acl_env_sig: tuple = field(default=(), repr=False, compare=False)
    # 热重读改了模型那几项之后要通知的回调（BotInstance 注册：把新默认模型同步进 SessionStore）。
    env_reload_hooks: list = field(default_factory=list, repr=False, compare=False)
    # Webhook callback source verification. Long-connection callbacks are already
    # authenticated by the SDK; HTTP callbacks should also set this per profile.
    verification_token: str = ""
    lark_cli_profile: str = ""  # 告诉 Claude 用 `lark-cli --profile <name>` 发消息
    # ── Telegram 渠道（platform=telegram 时生效）──────────────────
    # BotFather 给的 token（`<id>:<secret>`）。app_id 取它的数字前缀，app_secret
    # 就是整串 token（只在本机内部当 HMAC key / 调 API，不外发）。
    bot_token: str = ""
    # 群里裸 `/cmd` 是否算"@ 到我"。Telegram 客户端从命令菜单点出来的就是裸 `/cmd`，
    # 不认它等于斜杠命令在群里全部失效；群里有第二个 bot 时可关掉。
    tg_commands_imply_mention: int = 1
    # 未授权的人私聊时，是否回一句"你的 user id 是 X"方便机主加白名单。
    tg_reveal_unauthorized: int = 1
    # 自助授权口令：机主**私聊** bot 原样发这串口令 → 当场把他的 user id 记进白名单
    # 并落盘，不用改 .env 也不用再重启。空 = 关闭这条通道。见 tg_allowlist.py。
    claim_code: str = ""
    # 可选：该 profile spawn claude 时额外注入的 env 覆盖文件（相对 cc-lark 目录或绝对路径）。
    # 用于把某个 bot 路由到不同的模型供应商（如 .env.deepseek 走 DeepSeek 的 Anthropic 兼容端点）。
    # 文件格式见 load_claude_extra_env：支持 JSON {"env":{...}} 或 dotenv KEY=VALUE。
    claude_env_file: str = ""
    # 可选：Claude Code 子后端。空=沿用全局 CLAUDE_RUNNER；pty=交互式 JSONL tail；
    # print=`claude --print --output-format stream-json`。用于单独绕开某个 profile
    # 的 PTY/JSONL 兼容性问题。
    claude_runner: str = ""
    codex_bin: str = ""
    codex_sandbox_mode: str = ""
    codex_approval_policy: str = ""
    codex_dangerous_bypass: int = 0
    codex_idle_timeout_sec: int = 3600
    # opencode runner 配置。opencode 走 provider/model 形式；裸 model 名按
    # opencode_provider 补前缀。api_key 注入到子进程的 opencode_api_key_env
    # 环境变量（google provider 默认读 GOOGLE_GENERATIVE_AI_API_KEY）。
    opencode_bin: str = ""
    opencode_provider: str = "google"
    opencode_api_key: str = ""
    opencode_api_key_env: str = "GOOGLE_GENERATIVE_AI_API_KEY"
    opencode_dangerous_skip: int = 1
    opencode_idle_timeout_sec: int = 300
    # mimo runner 配置（MiMo Code，小米 fork 自 opencode）。走 provider/model 形式，
    # 裸 model 名按 mimo_provider 补前缀（默认 quotio）。自定义 OpenAI 兼容 provider
    # 写在 ~/.config/mimocode/mimocode.json；若给定 mimo_base_url + mimo_api_key，
    # runner 启动时会幂等地把该 provider 合并进配置（已存在则不动）。
    mimo_bin: str = ""
    mimo_provider: str = "quotio"
    mimo_base_url: str = ""
    mimo_api_key: str = ""
    mimo_variant: str = ""  # 推理强度：high / max / minimal（provider 相关）
    mimo_dangerous_skip: int = 1
    mimo_idle_timeout_sec: int = 600
    # grok runner 配置（xAI Grok CLI / Grok Build）。grok 只是 harness，模型可换：
    # 自定义 OpenAI 兼容端点写在 ~/.grok/config.toml 的 [model.<name>]（base_url +
    # env_key），这里的 model 传的就是那个 <name>。api_key 注入到子进程的
    # grok_api_key_env（默认 XAI_API_KEY），供 config.toml 的 env_key 取用。
    # grok_home 可把 bot 的 session/配置隔离到独立目录（默认沿用 ~/.grok）。
    grok_bin: str = ""
    grok_home: str = ""
    grok_api_key: str = ""
    grok_api_key_env: str = "XAI_API_KEY"
    grok_max_turns: int = 0  # 0 = 不限；>0 时给 agent loop 加护栏
    grok_dangerous_skip: int = 1
    grok_idle_timeout_sec: int = 300
    # maka runner 配置（Apache Maka Incubating）。maka 的模型连接存在 workspace 的
    # connection-catalog.json 里；首次启动 bootstrap 会按环境变量种一条连接，所以
    # maka_api_key 默认注入 DEEPSEEK_API_KEY、maka_base_url 注入 DEEPSEEK_BASE_URL
    # （deepseek 是三个 bootstrap 通道里唯一能自定义 base_url 的，正好接中转站）。
    # maka_connection 指定用哪条连接（如 opencode-free / env-deepseek）。
    # ⚠️ maka_idle_timeout_sec 是整轮 wall-clock 上限，不是"多久没输出"——maka run
    # 全程没有流式输出，idle 检测在这个后端上没有意义。
    maka_bin: str = ""
    maka_workspace_root: str = ""
    maka_connection: str = ""
    maka_api_key: str = ""
    maka_api_key_env: str = "DEEPSEEK_API_KEY"
    maka_base_url: str = ""
    maka_base_url_env: str = "DEEPSEEK_BASE_URL"
    maka_max_steps: int = 0  # 0 = 不限；>0 给工具步数加护栏
    maka_dangerous_skip: int = 1
    maka_idle_timeout_sec: int = 1800
    # agy runner 配置（Google Antigravity CLI，Gemini CLI 的官方继任者）。
    # 鉴权走 1.1.13+ 的 API key 通道：agy_model_provider="gemini" 会把
    # modelProvider 写进 ~/.gemini/antigravity-cli/settings.json，agy_api_key
    # 注入 agy_api_key_env（默认 GEMINI_API_KEY）。
    # ⚠️ Gemini API 不服务香港/大陆出口，agy_proxy 指向本机 launchd 起的日本
    # 出口（com.yixinlu.gemini-jp-proxy，127.0.0.1:7899）；只注入给 agy 子进程，
    # 不影响 bot 本身和其它后端。
    agy_bin: str = ""
    agy_model_provider: str = "gemini"
    agy_api_key: str = ""
    agy_api_key_env: str = "GEMINI_API_KEY"
    agy_proxy: str = "http://127.0.0.1:7899"
    agy_print_timeout: str = "24h"
    agy_dangerous_skip: int = 1
    agy_idle_timeout_sec: int = 600
    # 这个 profile 的 agy 跑在哪个 HOME 下，也就是用哪份 Google 登录（OAuth 凭证绑
    # HOME）。只认 <PREFIX>_AGY_HOME，没有全局回退。空 = 老行为：API key 模式用
    # AGY_BOT_HOME，OAuth 模式共用真 ~/.gemini。设了就让这个 bot 用自己的号，
    # agy 起的命令仍拿真 HOME（见 agy_runner.ensure_profile_home），/usage 也按它查。
    agy_home: str = ""
    # qoder runner 配置（Qoder CLI，qodercli）。默认沿用本机 `qodercli login` /
    # Qoder 桌面 App 的登录态（~/.qoder）；qoder_api_key 注入 QODER_PERSONAL_ACCESS_TOKEN
    # （CLI 优先用它，适合没开浏览器登录的服务器）。qoder_config_dir 对应 --config-dir，
    # 可把 bot 的会话/配置隔离到独立目录（默认沿用 ~/.qoder）。
    qoder_bin: str = ""
    qoder_config_dir: str = ""
    qoder_api_key: str = ""
    qoder_dangerous_skip: int = 1
    qoder_idle_timeout_sec: int = 600
    # kiro runner 配置（Kiro CLI，kiro-cli）。沿用本机 `kiro-cli login` 的登录态。
    kiro_bin: str = ""
    kiro_dangerous_skip: int = 1
    kiro_idle_timeout_sec: int = 600
    # pi runner 配置（earendil-works/pi，CLI 名 pi）。凭据走 pi 自己的 auth.json + 环境变量
    # 里的各家 API key；pi_agent_dir 对应 PI_CODING_AGENT_DIR（默认 ~/.pi/agent）。
    pi_bin: str = ""
    pi_agent_dir: str = ""
    pi_dangerous_skip: int = 1
    pi_idle_timeout_sec: int = 600
    # "会话群" chat_id：bot 在其它群被 @ 时（=调度 session），会被指引把任务派单到
    # 这个群的新话题里，由独立 session 承接处理。空字符串=禁用派单。
    dispatch_chat_id: str = ""

    # ── Trinity 三省体系 ─────────────────────────────────────────
    # 角色：yushitai / zhongshu / menxia / shangshu / ganhuode
    # 空 = 普通 bot（保留原 dispatch_chat_id 派单行为）
    role: str = ""
    # 朝廷群 chat_id：所有 trinity bot 在这个群里协作。等同于 dispatch_chat_id
    # 但语义更明确——为了让 trinity 模式和遗留派单模式可以共存。
    court_chat_id: str = ""
    # 当前 bot 自己的 open_id（lark-cli 发出去的 sender_id），用于其他 bot
    # 识别"是不是同体系内的 bot 在 @ 我"。
    bot_open_id: str = ""
    # 链路上 5 个 bot 的 open_id（每个 bot 都要知道全员，权限矩阵校验时用）
    yushitai_open_id: str = ""
    zhongshu_open_id: str = ""
    menxia_open_id: str = ""
    shangshu_open_id: str = ""
    ganhuode_open_id: str = ""
    # Boss（皇帝）本人的 open_id —— 只有 yushitai 实际需要，但放 Profile
    # 里方便 prompt 模板统一引用。
    boss_open_id: str = ""

    @property
    def brand_label(self) -> str:
        if self.platform == "telegram":
            return "Telegram"
        return "飞书" if self.platform == "feishu" else "Lark"

    @property
    def is_telegram(self) -> bool:
        return self.platform == "telegram"

    @property
    def is_trinity(self) -> bool:
        """是否启用 trinity 三省体系。

        需要同时满足：
            1. 全局开关 ENABLE_TRINITY=true（加载时清空 role 字段实现"软关闭"）
            2. 本 profile 配置了 role
        """
        return bool(self.role)

    def bot_open_id_for(self, role: str) -> str:
        """根据角色名拿 open_id；未配置返回空串。"""
        return {
            "yushitai": self.yushitai_open_id,
            "zhongshu": self.zhongshu_open_id,
            "menxia": self.menxia_open_id,
            "shangshu": self.shangshu_open_id,
            "ganhuode": self.ganhuode_open_id,
        }.get(role, "")


def _acl_from_env(name: str, platform: str, environ) -> dict:
    """群白名单 + 操作者名单这几项（启动加载和热重读共用，唯一解析入口）。"""
    prefix = name.upper()

    def env(suffix: str) -> str:
        return environ.get(f"{prefix}_{suffix}", "") or ""

    # 扫描 <PREFIX>_CHAT_USERS_<chat_id>：本群操作者名单（值为空 = 只有管理员，* = 不单独限制）。
    chat_users_prefix = f"{prefix}_CHAT_USERS_"
    chat_allowed_open_ids: dict[str, set[str]] = {}
    for env_key, env_val in environ.items():
        if env_key.startswith(chat_users_prefix):
            chat_id = env_key[len(chat_users_prefix):]
            users = user_acl.parse_chat_users(env_val)
            if chat_id and users is not None:
                chat_allowed_open_ids[chat_id] = users

    return dict(
        # 白名单 = .env 里配的 ∪ 自助授权落盘的（见 tg_allowlist）
        allowed_open_ids=(
            _split_csv(env("ALLOWED_OPEN_IDS"))
            | (_load_tg_allowlist(name) if platform == "telegram" else set())
        ),
        allowed_group_chat_ids=_split_csv(env("ALLOWED_GROUP_CHAT_IDS")),
        admin_open_ids=_split_csv(env("ADMIN_OPEN_IDS")),
        chat_allowed_open_ids=chat_allowed_open_ids,
        allow_p2p=_env_flag(env("ALLOW_P2P"), True),
        p2p_allowed_open_ids=_split_csv(env("P2P_USERS")),
    )


def _models_from_env(name: str, environ) -> dict:
    """选模型那几项（启动加载和热重读共用，唯一解析入口）：默认模型、派活模型、
    群级模型 / 推理强度，以及 agy 走订阅还是 API key（决定哪些模型能用）。
    语义同老代码：<PREFIX>_X 有这一行（哪怕值为空）就用它，没有才落到全局 X。"""
    prefix = name.upper()

    def env(suffix: str, default: str = "") -> str:
        key = f"{prefix}_{suffix}"
        if key in environ:
            return environ.get(key) or ""
        return environ.get(suffix, default) or ""

    def scan(suffix: str, lower: bool = False) -> dict[str, str]:
        head = f"{prefix}_{suffix}_"
        out: dict[str, str] = {}
        for env_key, env_val in environ.items():
            if env_key.startswith(head) and (env_val or "").strip():
                chat_id = env_key[len(head):]
                if chat_id:
                    val = env_val.strip()
                    out[chat_id] = val.lower() if lower else val
        return out

    return dict(
        default_model=env("DEFAULT_MODEL"),
        dispatch_model=env("DISPATCH_MODEL").strip(),
        # <PREFIX>_CHAT_MODEL_<chat_id>：给个别群钉一个不同于 profile 默认的模型。
        chat_default_model=scan("CHAT_MODEL"),
        # <PREFIX>_CHAT_EFFORT_<chat_id>：给个别群钉一个默认推理强度。
        chat_default_effort=scan("CHAT_EFFORT", lower=True),
        agy_model_provider=env("AGY_MODEL_PROVIDER", "gemini").strip(),
        agy_api_key=env("AGY_API_KEY", environ.get("GEMINI_API_KEY", "") or "").strip(),
        agy_api_key_env=env("AGY_API_KEY_ENV", "GEMINI_API_KEY").strip() or "GEMINI_API_KEY",
    )


# 不在 Profile 上、而是 runner 每次现读 os.environ 的模型配置（pi 的默认模型、各后端的默认
# 推理强度）。热重读时把 .env 里的新值同步进进程环境，它们也就不用重启了。
# 2026-12-02 起各后端的默认 effort 全部在这里（yixin：改默认 effort 不该要重启服务）。
_LIVE_ENV_MODEL_KEYS = (
    "{prefix}_PI_MODEL", "PI_MODEL",
    # 默认推理强度：话题里 /effort 钉过的仍优先，这里只管没钉的
    "{prefix}_AGY_EFFORT", "AGY_EFFORT",
    "{prefix}_CODEX_REASONING_EFFORT", "CODEX_REASONING_EFFORT",
    "CLAUDE_EFFORT",  # profile 自己的 claude env 文件里写了 CLAUDE_EFFORT 的，以那份为准（本来就每次现读）
    "{prefix}_PI_EFFORT", "PI_EFFORT",
    "{prefix}_KIRO_EFFORT", "KIRO_EFFORT",
    "{prefix}_GROK_EFFORT", "GROK_EFFORT",
    "{prefix}_QODER_EFFORT", "QODER_EFFORT",
    # 这个 bot 聊到多少 token 就自动压缩（只管 claude 后端，compact_window.bot_env 每轮现读）
    "{prefix}_COMPACT_AT",
    # 不是模型项，借同一条同步通道：暂停 / 恢复「Claude Max 用量通报」（quota_watcher 每次 poll 现读）
    "QUOTA_NOTIFY_PAUSED",
    # 同上：Lark 请求复用连接的开关（=0 退回每次新建连接）和空闲连接保留秒数，lark_keepalive 每次现读
    "CC_LARK_HTTP_KEEPALIVE", "CC_LARK_HTTP_KEEPALIVE_IDLE",
)


def _env_file_sig(path: str) -> tuple:
    try:
        st = os.stat(path)
    except OSError:
        return ()
    return (st.st_mtime_ns, st.st_size, st.st_ino)


_ACL_RELOAD_LOCK = threading.Lock()


def reload_acl_from_env(profile: "Profile") -> bool:
    """.env 改过（mtime/大小/inode 变了）就把这个 profile 的名单和模型配置重读进内存，不用重启。

    每次判定权限前（user_acl.refresh）、每次取会话模型前（SessionStore）、派活前都调一次，
    没变时只多一次 stat。重读的是 `_acl_from_env`（管理员、全局名单、群白名单、本群名单、
    私聊开关与名单）和 `_models_from_env`（默认模型、派活模型、群级模型 / 强度、agy 走订阅
    还是 API key）。set/dict 原地改，别的模块手里拿着的引用（如 ALLOWED_OPEN_IDS、
    SessionStore 的群级模型表）跟着变；默认模型改了再调 env_reload_hooks 同步进 SessionStore。
    .env 读坏了（半截文件之类）就保留旧配置、下次再试。返回这次有没有重读。
    """
    path = getattr(profile, "acl_env_file", "") or ""
    old_sig = getattr(profile, "acl_env_sig", ()) or ()
    if not path or not old_sig:
        return False
    sig = _env_file_sig(path)
    if not sig or sig == old_sig:
        return False
    with _ACL_RELOAD_LOCK:
        if sig == profile.acl_env_sig:
            return False
        try:
            file_vals = {k: v for k, v in dotenv_values(path).items() if v is not None}
            merged = {**_BASE_ENVIRON, **file_vals}
            acl = _acl_from_env(profile.name, profile.platform, merged)
            models = _models_from_env(profile.name, merged)
        except Exception as e:  # noqa: BLE001 — 读坏了就用旧配置，不能让收消息挂掉
            print(f"[acl] {profile.name} 重读 .env 失败，沿用旧配置: {e}", flush=True)
            return False
        before = (set(profile.admin_open_ids), set(profile.allowed_open_ids),
                  set(profile.allowed_group_chat_ids),
                  {k: set(v) for k, v in profile.chat_allowed_open_ids.items()},
                  profile.allow_p2p, set(profile.p2p_allowed_open_ids))
        for attr in ("admin_open_ids", "allowed_open_ids", "allowed_group_chat_ids",
                     "p2p_allowed_open_ids"):
            cur = getattr(profile, attr)
            cur.clear()
            cur.update(acl[attr])
        profile.chat_allowed_open_ids.clear()
        profile.chat_allowed_open_ids.update(acl["chat_allowed_open_ids"])
        profile.allow_p2p = acl["allow_p2p"]
        after = (set(profile.admin_open_ids), set(profile.allowed_open_ids),
                 set(profile.allowed_group_chat_ids),
                 {k: set(v) for k, v in profile.chat_allowed_open_ids.items()},
                 profile.allow_p2p, set(profile.p2p_allowed_open_ids))
        model_changes = _apply_models(profile, models)
        _sync_live_env_models(profile.name, merged)
        profile.acl_env_sig = sig
    if before != after:
        print(
            f"[acl] {profile.name} .env 改了，名单已热重读："
            f"管理员 {len(after[0])}、全局 {len(after[1]) or '不限'}、"
            f"群白名单 {len(after[2])}、单独设名单的群 {len(after[3])}、"
            f"私聊 {'开' if after[4] else '关'}",
            flush=True,
        )
    if model_changes:
        print(f"[env] {profile.name} .env 改了，模型配置已热重读：{'；'.join(model_changes)}",
              flush=True)
        for hook in list(getattr(profile, "env_reload_hooks", ()) or ()):
            try:
                hook(profile)
            except Exception as e:  # noqa: BLE001
                print(f"[env] {profile.name} 模型热重读回调失败: {e}", flush=True)
    return True


def _apply_models(profile: "Profile", models: dict) -> list[str]:
    """把重读出来的模型配置写回 profile，返回改了哪些（给日志看；密钥只说变没变）。"""
    changes: list[str] = []
    for attr in ("default_model", "dispatch_model", "agy_model_provider", "agy_api_key_env"):
        old, new = getattr(profile, attr, ""), models[attr]
        if old != new:
            setattr(profile, attr, new)
            changes.append(f"{attr} {old or '(空)'} → {new or '(空)'}")
    if profile.agy_api_key != models["agy_api_key"]:
        profile.agy_api_key = models["agy_api_key"]
        changes.append("agy_api_key 已换" if models["agy_api_key"] else "agy_api_key 已清空")
    for attr in ("chat_default_model", "chat_default_effort"):
        cur = getattr(profile, attr)
        if cur != models[attr]:
            cur.clear()
            cur.update(models[attr])  # 原地改：SessionStore 持有的是同一个 dict
            changes.append(f"{attr} {len(models[attr])} 个群")
    return changes


def _sync_live_env_models(name: str, merged: dict) -> None:
    """pi 这类每次现读 os.environ 的模型配置：.env 里的新值同步进进程环境。
    行被删了就退回启动前的进程环境（_BASE_ENVIRON），不粘旧值。"""
    for tmpl in _LIVE_ENV_MODEL_KEYS:
        key = tmpl.format(prefix=name.upper())
        if key in merged:
            os.environ[key] = merged[key]
        else:
            os.environ.pop(key, None)


def _load_profile(name: str) -> Profile:
    prefix = name.upper()

    def env(suffix: str, default: str = "") -> str:
        return os.getenv(f"{prefix}_{suffix}", default)

    platform = env("PLATFORM", "feishu").lower()
    if platform not in _DOMAIN_MAP:
        raise ValueError(
            f"profile {name!r} 的 {prefix}_PLATFORM 必须是 {_PLATFORMS} 之一，当前: {platform}"
        )

    # Telegram 没有 app_id/app_secret，只有一个 bot token。为了让下游（thread_context
    # 的"这条是不是我发的"、card_security 的 HMAC key）不必分渠道，这里把 token 拆成
    # app_id=数字 bot id、app_secret=整串 token 填进同名字段。
    bot_token = ""
    if platform == "telegram":
        bot_token = env("BOT_TOKEN").strip()
        if not bot_token or ":" not in bot_token:
            raise ValueError(
                f"profile {name!r} 是 telegram 渠道，需要 {prefix}_BOT_TOKEN"
                f"（BotFather 给的 `<id>:<secret>` 形式）"
            )
        app_id = bot_token.split(":", 1)[0]
        app_secret = bot_token
    else:
        app_id = env("APP_ID")
        app_secret = env("APP_SECRET")
        if not app_id or not app_secret:
            raise ValueError(
                f"profile {name!r} 缺少 {prefix}_APP_ID 或 {prefix}_APP_SECRET"
            )

    default_cwd = os.path.expanduser(env("DEFAULT_CWD", os.path.expanduser("~")))

    # 扫描 <PREFIX>_CHAT_CWD_<chat_id> 形式的环境变量（chat_id 大小写按用户写的原样）。
    chat_cwd_prefix = f"{prefix}_CHAT_CWD_"
    chat_default_cwd: dict[str, str] = {}
    for env_key, env_val in os.environ.items():
        if env_key.startswith(chat_cwd_prefix) and env_val:
            chat_id = env_key[len(chat_cwd_prefix):]
            if chat_id:
                chat_default_cwd[chat_id] = os.path.expanduser(env_val)

    # 扫描 <PREFIX>_USER_CWD_<open_id>：给个别用户钉一个独立的初始工作目录（按人隔离）。
    # open_id 大小写原样（飞书 open_id 是小写 ou_...，环境变量名区分大小写，不会被改写）。
    user_cwd_prefix = f"{prefix}_USER_CWD_"
    user_default_cwd: dict[str, str] = {}
    for env_key, env_val in os.environ.items():
        if env_key.startswith(user_cwd_prefix) and env_val.strip():
            open_id = env_key[len(user_cwd_prefix):]
            if open_id:
                user_default_cwd[open_id] = os.path.expanduser(env_val.strip())

    role = env("ROLE").strip().lower()
    runner = env("RUNNER", "claude").strip().lower()
    if runner not in RUNNERS:
        raise ValueError(
            f"profile {name!r} 的 {prefix}_RUNNER 必须是 claude / codex / opencode / mimo / grok / maka / agy / qoder / kiro / pi / dots，"
            f"当前: {runner}"
        )
    claude_runner = env("CLAUDE_RUNNER").strip().lower()
    if claude_runner and claude_runner not in {"pty", "print"}:
        raise ValueError(
            f"profile {name!r} 的 {prefix}_CLAUDE_RUNNER 必须是 pty / print，当前: {claude_runner}"
        )
    try:
        codex_bypass = int(env("CODEX_DANGEROUS_BYPASS", os.getenv("CODEX_DANGEROUS_BYPASS", "2")) or "2")
    except ValueError:
        codex_bypass = 0
    codex_bypass = max(0, min(2, codex_bypass))
    try:
        codex_idle = int(env("CODEX_IDLE_TIMEOUT_SEC", os.getenv("CODEX_IDLE_TIMEOUT_SEC", "3600")) or "3600")
    except ValueError:
        codex_idle = 3600
    try:
        oc_skip = int(env("OPENCODE_DANGEROUS_SKIP", os.getenv("OPENCODE_DANGEROUS_SKIP", "1")) or "1")
    except ValueError:
        oc_skip = 1
    try:
        oc_idle = int(env("OPENCODE_IDLE_TIMEOUT_SEC", os.getenv("OPENCODE_IDLE_TIMEOUT_SEC", "300")) or "300")
    except ValueError:
        oc_idle = 300
    try:
        mimo_skip = int(env("MIMO_DANGEROUS_SKIP", os.getenv("MIMO_DANGEROUS_SKIP", "1")) or "1")
    except ValueError:
        mimo_skip = 1
    try:
        mimo_idle = int(env("MIMO_IDLE_TIMEOUT_SEC", os.getenv("MIMO_IDLE_TIMEOUT_SEC", "600")) or "600")
    except ValueError:
        mimo_idle = 600
    try:
        grok_skip = int(env("GROK_DANGEROUS_SKIP", os.getenv("GROK_DANGEROUS_SKIP", "1")) or "1")
    except ValueError:
        grok_skip = 1
    try:
        grok_idle = int(env("GROK_IDLE_TIMEOUT_SEC", os.getenv("GROK_IDLE_TIMEOUT_SEC", "300")) or "300")
    except ValueError:
        grok_idle = 300
    try:
        grok_turns = int(env("GROK_MAX_TURNS", os.getenv("GROK_MAX_TURNS", "0")) or "0")
    except ValueError:
        grok_turns = 0
    try:
        maka_skip = int(env("MAKA_DANGEROUS_SKIP", os.getenv("MAKA_DANGEROUS_SKIP", "1")) or "1")
    except ValueError:
        maka_skip = 1
    try:
        maka_idle = int(env("MAKA_IDLE_TIMEOUT_SEC", os.getenv("MAKA_IDLE_TIMEOUT_SEC", "1800")) or "1800")
    except ValueError:
        maka_idle = 1800
    try:
        maka_steps = int(env("MAKA_MAX_STEPS", os.getenv("MAKA_MAX_STEPS", "0")) or "0")
    except ValueError:
        maka_steps = 0
    try:
        agy_skip = int(env("AGY_DANGEROUS_SKIP", os.getenv("AGY_DANGEROUS_SKIP", "1")) or "1")
    except ValueError:
        agy_skip = 1
    try:
        agy_idle = int(env("AGY_IDLE_TIMEOUT_SEC", os.getenv("AGY_IDLE_TIMEOUT_SEC", "600")) or "600")
    except ValueError:
        agy_idle = 600
    try:
        qoder_skip = int(env("QODER_DANGEROUS_SKIP", os.getenv("QODER_DANGEROUS_SKIP", "1")) or "1")
    except ValueError:
        qoder_skip = 1
    try:
        qoder_idle = int(env("QODER_IDLE_TIMEOUT_SEC", os.getenv("QODER_IDLE_TIMEOUT_SEC", "600")) or "600")
    except ValueError:
        qoder_idle = 600
    try:
        kiro_skip = int(env("KIRO_DANGEROUS_SKIP", os.getenv("KIRO_DANGEROUS_SKIP", "1")) or "1")
    except ValueError:
        kiro_skip = 1
    try:
        kiro_idle = int(env("KIRO_IDLE_TIMEOUT_SEC", os.getenv("KIRO_IDLE_TIMEOUT_SEC", "600")) or "600")
    except ValueError:
        kiro_idle = 600
    try:
        pi_skip = int(env("PI_DANGEROUS_SKIP", os.getenv("PI_DANGEROUS_SKIP", "1")) or "1")
    except ValueError:
        pi_skip = 1
    try:
        pi_idle = int(env("PI_IDLE_TIMEOUT_SEC", os.getenv("PI_IDLE_TIMEOUT_SEC", "600")) or "600")
    except ValueError:
        pi_idle = 600
    return Profile(
        name=name,
        app_id=app_id,
        app_secret=app_secret,
        platform=platform,
        domain=_DOMAIN_MAP[platform],
        default_cwd=default_cwd,
        runner=runner,
        chat_default_cwd=chat_default_cwd,
        user_default_cwd=user_default_cwd,
        **_acl_from_env(name, platform, os.environ),
        **_models_from_env(name, os.environ),
        verification_token=env("VERIFICATION_TOKEN").strip(),
        lark_cli_profile=env("LARK_CLI_PROFILE", name),
        bot_token=bot_token,
        claim_code=env("CLAIM_CODE").strip(),
        tg_commands_imply_mention=1 if _env_flag(
            env("COMMANDS_IMPLY_MENTION"), True) else 0,
        tg_reveal_unauthorized=1 if _env_flag(
            env("REVEAL_UNAUTHORIZED"), True) else 0,
        claude_env_file=env("CLAUDE_ENV_FILE").strip(),
        claude_runner=claude_runner,
        codex_bin=env("CODEX_BIN", os.getenv("CODEX_BIN", "")).strip(),
        codex_sandbox_mode=env("CODEX_SANDBOX_MODE", os.getenv("CODEX_SANDBOX_MODE", "")).strip(),
        codex_approval_policy=env("CODEX_APPROVAL_POLICY", os.getenv("CODEX_APPROVAL_POLICY", "")).strip(),
        codex_dangerous_bypass=codex_bypass,
        codex_idle_timeout_sec=max(0, codex_idle),
        opencode_bin=env("OPENCODE_BIN", os.getenv("OPENCODE_BIN", "")).strip(),
        opencode_provider=env("OPENCODE_PROVIDER", os.getenv("OPENCODE_PROVIDER", "google")).strip() or "google",
        opencode_api_key=env("OPENCODE_API_KEY", os.getenv("OPENCODE_API_KEY", "")).strip(),
        opencode_api_key_env=env("OPENCODE_API_KEY_ENV", os.getenv("OPENCODE_API_KEY_ENV", "GOOGLE_GENERATIVE_AI_API_KEY")).strip() or "GOOGLE_GENERATIVE_AI_API_KEY",
        opencode_dangerous_skip=max(0, min(1, oc_skip)),
        opencode_idle_timeout_sec=max(0, oc_idle),
        mimo_bin=env("MIMO_BIN", os.getenv("MIMO_BIN", "")).strip(),
        mimo_provider=env("MIMO_PROVIDER", os.getenv("MIMO_PROVIDER", "quotio")).strip() or "quotio",
        mimo_base_url=env("MIMO_BASE_URL", os.getenv("MIMO_BASE_URL", "")).strip(),
        mimo_api_key=env("MIMO_API_KEY", os.getenv("MIMO_API_KEY", "")).strip(),
        mimo_variant=env("MIMO_VARIANT", os.getenv("MIMO_VARIANT", "")).strip(),
        mimo_dangerous_skip=max(0, min(1, mimo_skip)),
        mimo_idle_timeout_sec=max(0, mimo_idle),
        grok_bin=env("GROK_BIN", os.getenv("GROK_BIN", "")).strip(),
        grok_home=env("GROK_HOME_DIR", os.getenv("GROK_HOME_DIR", "")).strip(),
        grok_api_key=env("GROK_API_KEY", os.getenv("GROK_API_KEY", "")).strip(),
        grok_api_key_env=env("GROK_API_KEY_ENV", os.getenv("GROK_API_KEY_ENV", "XAI_API_KEY")).strip() or "XAI_API_KEY",
        grok_max_turns=max(0, grok_turns),
        grok_dangerous_skip=max(0, min(1, grok_skip)),
        grok_idle_timeout_sec=max(0, grok_idle),
        maka_bin=env("MAKA_BIN", os.getenv("MAKA_BIN", "")).strip(),
        maka_workspace_root=env("MAKA_WORKSPACE_ROOT", os.getenv("MAKA_WORKSPACE_ROOT", "")).strip(),
        maka_connection=env("MAKA_CONNECTION", os.getenv("MAKA_CONNECTION", "")).strip(),
        maka_api_key=env("MAKA_API_KEY", os.getenv("MAKA_API_KEY", "")).strip(),
        maka_api_key_env=env("MAKA_API_KEY_ENV", os.getenv("MAKA_API_KEY_ENV", "DEEPSEEK_API_KEY")).strip() or "DEEPSEEK_API_KEY",
        maka_base_url=env("MAKA_BASE_URL", os.getenv("MAKA_BASE_URL", "")).strip(),
        maka_base_url_env=env("MAKA_BASE_URL_ENV", os.getenv("MAKA_BASE_URL_ENV", "DEEPSEEK_BASE_URL")).strip() or "DEEPSEEK_BASE_URL",
        maka_max_steps=max(0, maka_steps),
        maka_dangerous_skip=max(0, min(1, maka_skip)),
        maka_idle_timeout_sec=max(0, maka_idle),
        agy_bin=env("AGY_BIN", os.getenv("AGY_BIN", "")).strip(),
        agy_proxy=env("AGY_PROXY", os.getenv("AGY_PROXY", "http://127.0.0.1:7899")).strip(),
        agy_print_timeout=env("AGY_PRINT_TIMEOUT", os.getenv("AGY_PRINT_TIMEOUT", "24h")).strip() or "24h",
        agy_dangerous_skip=max(0, min(1, agy_skip)),
        agy_idle_timeout_sec=max(0, agy_idle),
        agy_home=os.path.expanduser(env("AGY_HOME").strip()) if env("AGY_HOME").strip() else "",
        qoder_bin=env("QODER_BIN", os.getenv("QODER_BIN", "")).strip(),
        qoder_config_dir=env("QODER_CONFIG_DIR", os.getenv("QODER_CONFIG_DIR", "")).strip(),
        qoder_api_key=env("QODER_API_KEY", os.getenv("QODER_API_KEY", "")).strip(),
        qoder_dangerous_skip=max(0, min(1, qoder_skip)),
        qoder_idle_timeout_sec=max(0, qoder_idle),
        kiro_bin=env("KIRO_BIN", os.getenv("KIRO_BIN", "")).strip(),
        kiro_dangerous_skip=max(0, min(1, kiro_skip)),
        kiro_idle_timeout_sec=max(0, kiro_idle),
        pi_bin=env("PI_BIN", os.getenv("PI_BIN", "")).strip(),
        pi_agent_dir=env("PI_AGENT_DIR", os.getenv("PI_AGENT_DIR", "")).strip(),
        pi_dangerous_skip=max(0, min(1, pi_skip)),
        pi_idle_timeout_sec=max(0, pi_idle),
        dispatch_chat_id=env("DISPATCH_CHAT_ID").strip(),
        role=role,
        court_chat_id=env("COURT_CHAT_ID").strip(),
        bot_open_id=env("BOT_OPEN_ID").strip(),
        # 5 个角色 open_id 可以放在共享配置里（5 个 profile 都引用同一组），
        # 也可以单独覆盖。这里先读 profile 专属，没有再回落到全局。
        yushitai_open_id=env("YUSHITAI_OPEN_ID", os.getenv("YUSHITAI_OPEN_ID", "")).strip(),
        zhongshu_open_id=env("ZHONGSHU_OPEN_ID", os.getenv("ZHONGSHU_OPEN_ID", "")).strip(),
        menxia_open_id=env("MENXIA_OPEN_ID", os.getenv("MENXIA_OPEN_ID", "")).strip(),
        shangshu_open_id=env("SHANGSHU_OPEN_ID", os.getenv("SHANGSHU_OPEN_ID", "")).strip(),
        ganhuode_open_id=env("GANHUODE_OPEN_ID", os.getenv("GANHUODE_OPEN_ID", "")).strip(),
        boss_open_id=env("BOSS_OPEN_ID", os.getenv("BOSS_OPEN_ID", "")).strip(),
    )


def _load_legacy_profile() -> Optional[Profile]:
    """兼容旧版单实例 .env：FEISHU_APP_ID / FEISHU_APP_SECRET / LARK_PLATFORM / DEFAULT_CWD / ALLOWED_OPEN_IDS / ALLOWED_GROUP_CHAT_IDS"""
    app_id = os.getenv("FEISHU_APP_ID", "")
    app_secret = os.getenv("FEISHU_APP_SECRET", "")
    if not app_id or not app_secret:
        return None
    platform = os.getenv("LARK_PLATFORM", "feishu").lower()
    if platform not in _DOMAIN_MAP:
        raise ValueError(f"LARK_PLATFORM 必须是 feishu 或 lark，当前: {platform}")
    legacy_name = os.getenv("LEGACY_PROFILE_NAME", "default")
    try:
        codex_bypass = int(os.getenv("CODEX_DANGEROUS_BYPASS", "2") or "2")
    except ValueError:
        codex_bypass = 0
    try:
        codex_idle = int(os.getenv("CODEX_IDLE_TIMEOUT_SEC", "3600") or "3600")
    except ValueError:
        codex_idle = 3600
    try:
        oc_skip = int(os.getenv("OPENCODE_DANGEROUS_SKIP", "1") or "1")
    except ValueError:
        oc_skip = 1
    try:
        oc_idle = int(os.getenv("OPENCODE_IDLE_TIMEOUT_SEC", "300") or "300")
    except ValueError:
        oc_idle = 300
    try:
        mimo_skip = int(os.getenv("MIMO_DANGEROUS_SKIP", "1") or "1")
    except ValueError:
        mimo_skip = 1
    try:
        mimo_idle = int(os.getenv("MIMO_IDLE_TIMEOUT_SEC", "600") or "600")
    except ValueError:
        mimo_idle = 600
    try:
        grok_skip = int(os.getenv("GROK_DANGEROUS_SKIP", "1") or "1")
    except ValueError:
        grok_skip = 1
    try:
        grok_idle = int(os.getenv("GROK_IDLE_TIMEOUT_SEC", "300") or "300")
    except ValueError:
        grok_idle = 300
    try:
        grok_turns = int(os.getenv("GROK_MAX_TURNS", "0") or "0")
    except ValueError:
        grok_turns = 0
    try:
        maka_skip = int(os.getenv("MAKA_DANGEROUS_SKIP", "1") or "1")
    except ValueError:
        maka_skip = 1
    try:
        maka_idle = int(os.getenv("MAKA_IDLE_TIMEOUT_SEC", "1800") or "1800")
    except ValueError:
        maka_idle = 1800
    try:
        maka_steps = int(os.getenv("MAKA_MAX_STEPS", "0") or "0")
    except ValueError:
        maka_steps = 0
    try:
        agy_skip = int(os.getenv("AGY_DANGEROUS_SKIP", "1") or "1")
    except ValueError:
        agy_skip = 1
    try:
        agy_idle = int(os.getenv("AGY_IDLE_TIMEOUT_SEC", "600") or "600")
    except ValueError:
        agy_idle = 600
    try:
        qoder_skip = int(os.getenv("QODER_DANGEROUS_SKIP", "1") or "1")
    except ValueError:
        qoder_skip = 1
    try:
        qoder_idle = int(os.getenv("QODER_IDLE_TIMEOUT_SEC", "600") or "600")
    except ValueError:
        qoder_idle = 600
    try:
        kiro_skip = int(os.getenv("KIRO_DANGEROUS_SKIP", "1") or "1")
    except ValueError:
        kiro_skip = 1
    try:
        kiro_idle = int(os.getenv("KIRO_IDLE_TIMEOUT_SEC", "600") or "600")
    except ValueError:
        kiro_idle = 600
    try:
        pi_skip = int(os.getenv("PI_DANGEROUS_SKIP", "1") or "1")
    except ValueError:
        pi_skip = 1
    try:
        pi_idle = int(os.getenv("PI_IDLE_TIMEOUT_SEC", "600") or "600")
    except ValueError:
        pi_idle = 600
    return Profile(
        name=legacy_name,
        app_id=app_id,
        app_secret=app_secret,
        platform=platform,
        domain=_DOMAIN_MAP[platform],
        default_cwd=os.path.expanduser(os.getenv("DEFAULT_CWD", "~")),
        runner=os.getenv("RUNNER", "claude").strip().lower() or "claude",
        default_model=os.getenv("DEFAULT_MODEL", ""),
        dispatch_model=os.getenv("DISPATCH_MODEL", "").strip(),
        allowed_open_ids=_split_csv(os.getenv("ALLOWED_OPEN_IDS", "")),
        allowed_group_chat_ids=_split_csv(os.getenv("ALLOWED_GROUP_CHAT_IDS", "")),
        verification_token=os.getenv("FEISHU_VERIFICATION_TOKEN", "").strip(),
        lark_cli_profile=os.getenv("LARK_CLI_PROFILE", legacy_name),
        claude_env_file=os.getenv("CLAUDE_ENV_FILE", "").strip(),
        claude_runner=os.getenv("CLAUDE_RUNNER", "").strip().lower(),
        codex_bin=os.getenv("CODEX_BIN", "").strip(),
        codex_sandbox_mode=os.getenv("CODEX_SANDBOX_MODE", "").strip(),
        codex_approval_policy=os.getenv("CODEX_APPROVAL_POLICY", "").strip(),
        codex_dangerous_bypass=max(0, min(2, codex_bypass)),
        codex_idle_timeout_sec=max(0, codex_idle),
        opencode_bin=os.getenv("OPENCODE_BIN", "").strip(),
        opencode_provider=os.getenv("OPENCODE_PROVIDER", "google").strip() or "google",
        opencode_api_key=os.getenv("OPENCODE_API_KEY", "").strip(),
        opencode_api_key_env=os.getenv("OPENCODE_API_KEY_ENV", "GOOGLE_GENERATIVE_AI_API_KEY").strip() or "GOOGLE_GENERATIVE_AI_API_KEY",
        opencode_dangerous_skip=max(0, min(1, oc_skip)),
        opencode_idle_timeout_sec=max(0, oc_idle),
        mimo_bin=os.getenv("MIMO_BIN", "").strip(),
        mimo_provider=os.getenv("MIMO_PROVIDER", "quotio").strip() or "quotio",
        mimo_base_url=os.getenv("MIMO_BASE_URL", "").strip(),
        mimo_api_key=os.getenv("MIMO_API_KEY", "").strip(),
        mimo_variant=os.getenv("MIMO_VARIANT", "").strip(),
        mimo_dangerous_skip=max(0, min(1, mimo_skip)),
        mimo_idle_timeout_sec=max(0, mimo_idle),
        grok_bin=os.getenv("GROK_BIN", "").strip(),
        grok_home=os.getenv("GROK_HOME_DIR", "").strip(),
        grok_api_key=os.getenv("GROK_API_KEY", "").strip(),
        grok_api_key_env=os.getenv("GROK_API_KEY_ENV", "XAI_API_KEY").strip() or "XAI_API_KEY",
        grok_max_turns=max(0, grok_turns),
        grok_dangerous_skip=max(0, min(1, grok_skip)),
        grok_idle_timeout_sec=max(0, grok_idle),
        maka_bin=os.getenv("MAKA_BIN", "").strip(),
        maka_workspace_root=os.getenv("MAKA_WORKSPACE_ROOT", "").strip(),
        maka_connection=os.getenv("MAKA_CONNECTION", "").strip(),
        maka_api_key=os.getenv("MAKA_API_KEY", "").strip(),
        maka_api_key_env=os.getenv("MAKA_API_KEY_ENV", "DEEPSEEK_API_KEY").strip() or "DEEPSEEK_API_KEY",
        maka_base_url=os.getenv("MAKA_BASE_URL", "").strip(),
        maka_base_url_env=os.getenv("MAKA_BASE_URL_ENV", "DEEPSEEK_BASE_URL").strip() or "DEEPSEEK_BASE_URL",
        maka_max_steps=max(0, maka_steps),
        maka_dangerous_skip=max(0, min(1, maka_skip)),
        maka_idle_timeout_sec=max(0, maka_idle),
        agy_bin=os.getenv("AGY_BIN", "").strip(),
        agy_model_provider=os.getenv("AGY_MODEL_PROVIDER", "gemini").strip(),
        agy_api_key=os.getenv("AGY_API_KEY", os.getenv("GEMINI_API_KEY", "")).strip(),
        agy_api_key_env=os.getenv("AGY_API_KEY_ENV", "GEMINI_API_KEY").strip() or "GEMINI_API_KEY",
        agy_proxy=os.getenv("AGY_PROXY", "http://127.0.0.1:7899").strip(),
        agy_print_timeout=os.getenv("AGY_PRINT_TIMEOUT", "24h").strip() or "24h",
        agy_dangerous_skip=max(0, min(1, agy_skip)),
        agy_idle_timeout_sec=max(0, agy_idle),
        qoder_bin=os.getenv("QODER_BIN", "").strip(),
        qoder_config_dir=os.getenv("QODER_CONFIG_DIR", "").strip(),
        qoder_api_key=os.getenv("QODER_API_KEY", "").strip(),
        qoder_dangerous_skip=max(0, min(1, qoder_skip)),
        qoder_idle_timeout_sec=max(0, qoder_idle),
        kiro_bin=os.getenv("KIRO_BIN", "").strip(),
        kiro_dangerous_skip=max(0, min(1, kiro_skip)),
        kiro_idle_timeout_sec=max(0, kiro_idle),
        pi_bin=os.getenv("PI_BIN", "").strip(),
        pi_agent_dir=os.getenv("PI_AGENT_DIR", "").strip(),
        pi_dangerous_skip=max(0, min(1, pi_skip)),
        pi_idle_timeout_sec=max(0, pi_idle),
    )


def _load_profiles() -> list[Profile]:
    names_env = os.getenv("PROFILES", "").strip()
    if names_env:
        names = [n.strip() for n in names_env.split(",") if n.strip()]
        if not names:
            raise ValueError("PROFILES 不能为空")
        return [_load_profile(n) for n in names]

    legacy = _load_legacy_profile()
    if legacy is None:
        raise RuntimeError(
            "未找到任何 profile 配置。"
            "请在 .env 里设置 PROFILES=xxx,yyy 并分别配置 XXX_APP_ID/APP_SECRET/...，"
            "或使用旧版 FEISHU_APP_ID/FEISHU_APP_SECRET。"
        )
    return [legacy]


PROFILES: list[Profile] = _load_profiles()


def _arm_acl_reload(profiles: list[Profile]) -> None:
    """给从 .env 加载的 profile 记下 .env 的样子，之后它一改名单就热重读。
    旧版单实例配置（没设 PROFILES，键不带前缀）不参与。"""
    if not os.getenv("PROFILES", "").strip():
        return
    path = group_allowlist.default_env_path()
    sig = _env_file_sig(path)
    if not sig:
        return
    for p in profiles:
        p.acl_env_file = path
        p.acl_env_sig = sig


_arm_acl_reload(PROFILES)
user_acl.set_env_reloader(reload_acl_from_env)

# 名字 → profile 索引，供 callback 路由使用
PROFILES_BY_NAME: dict[str, Profile] = {p.name: p for p in PROFILES}


# ── Trinity 三省体系开关 ─────────────────────────────────────
#
# 默认 OFF。设 ENABLE_TRINITY=true 才启用三省体系。即使 profile 配了 ROLE，
# 没有这个开关也不会走 trinity 路径——保持 100% 向后兼容。
#
# 接受的真值：true / 1 / yes / on（大小写不敏感）

_TRUTHY = {"true", "1", "yes", "on", "y"}
TRINITY_ENABLED: bool = os.getenv("ENABLE_TRINITY", "").strip().lower() in _TRUTHY

# ── 话题群共享 session ─────────────────────────────────────────
#
# 默认开启：同一话题群的同一个话题（thread）里，不管谁 @ bot，都续同一个
# claude/codex session（SessionStore 把 "oc_xxx:omt_yyy" 复合 chat_id 归到
# 哨兵用户桶；ActiveRunRegistry 同样按话题聚合，任何人都能 /stop 话题内任务）。
# 设 THREAD_SHARED_SESSION=0 恢复旧版"每人各自一个 session"行为。
THREAD_SHARED_SESSION: bool = (
    os.getenv("THREAD_SHARED_SESSION", "1").strip().lower() in _TRUTHY
)


# 关闭时把 trinity 相关属性置零，让 Profile.is_trinity / PROFILES_BY_ROLE 等
# 全部"看不见"角色配置，dispatcher/lark_prompts 走遗留路径。
if not TRINITY_ENABLED:
    for _p in PROFILES:
        _p.role = ""

# bot_open_id → profile 索引，供 trinity 路径识别"发件人是不是同体系内 bot"
# 只有配置了 bot_open_id 的 profile 才会进入这张表
PROFILES_BY_BOT_OPEN_ID: dict[str, Profile] = (
    {p.bot_open_id: p for p in PROFILES if p.bot_open_id}
    if TRINITY_ENABLED else {}
)

# role → profile 索引（只看 trinity profile）
PROFILES_BY_ROLE: dict[str, Profile] = (
    {p.role: p for p in PROFILES if p.role}
    if TRINITY_ENABLED else {}
)

# ── 共享配置 ───────────────────────────────────────────────────

CLAUDE_CLI = os.getenv("CLAUDE_CLI_PATH") or shutil.which("claude") or "claude"

DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "opus[1m]")
DEFAULT_RUNNER = os.getenv("RUNNER", "claude").strip().lower() or "claude"
PERMISSION_MODE = os.getenv("PERMISSION_MODE", "bypassPermissions")

# session 数据目录（每个 profile 写一个独立 json 文件）
SESSIONS_DIR = os.path.expanduser("~/.feishu-claude")

# 卡片按钮回调 HTTP 端口（ngrok 暴露），所有 profile 共用同一个端口。
# control API 必须使用独立 loopback 端口，不能和 callback/ngrok 共面。
CALLBACK_PORT = int(os.getenv("CALLBACK_PORT", "9981"))
CONTROL_PORT = int(os.getenv("CONTROL_PORT", str(CALLBACK_PORT + 1)))

# 流式卡片更新：每积累多少字符推送一次
STREAM_CHUNK_SIZE = int(os.getenv("STREAM_CHUNK_SIZE", "20"))


# ── 按 profile 注入 claude env 覆盖（多供应商路由）────────────────
#
# 某些 bot 可以走非 Anthropic 的模型供应商：在 .env 里给该 profile
# 配 <PREFIX>_CLAUDE_ENV_FILE=.env.deepseek，spawn claude 时这个文件里的 env
# 会 update 进子进程环境，从而覆盖 ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN /
# ANTHROPIC_MODEL 等，把这一路 bot 整体路由到别的端点。

# claude_env_file 解析缓存：abspath -> (mtime, parsed_dict)
_CLAUDE_ENV_CACHE: dict[str, tuple[float, dict[str, str]]] = {}


def _parse_claude_env_text(text: str) -> dict[str, str]:
    """解析 claude env 覆盖文件文本。支持两种写法，value 一律转成 str：

    1) JSON —— 直接粘贴 settings.json 的 ``{"env": {...}}`` 块，或扁平 ``{"K":"V"}``
    2) dotenv —— 逐行 ``KEY=VALUE``
    """
    text = (text or "").strip()
    if not text:
        return {}
    # 先按 JSON 解析（兼容用户直接粘 settings.json 的 env 块）
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        obj = None
    if isinstance(obj, dict):
        env_obj = obj["env"] if isinstance(obj.get("env"), dict) else obj
        return {str(k): str(v) for k, v in env_obj.items()}
    # 回退 dotenv（KEY=VALUE 逐行）
    vals = dotenv_values(stream=io.StringIO(text))
    return {str(k): str(v) for k, v in vals.items() if v is not None}


def load_claude_extra_env(profile: "Profile") -> dict[str, str]:
    """读取某 profile 配置的 claude env 覆盖文件，返回要注入 spawn 的环境变量。

    - 没配置 / 文件不存在 / 解析失败 → 返回 {}（绝不抛，避免拖垮 bot）。
    - 按 mtime 缓存：编辑覆盖文件后，下次 spawn 自动生效，无需重启 cc-lark。
    """
    rel = (getattr(profile, "claude_env_file", "") or "").strip()
    if not rel:
        return {}
    path = rel if os.path.isabs(rel) else os.path.join(_BASE_DIR, rel)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _CLAUDE_ENV_CACHE.pop(path, None)
        return {}
    cached = _CLAUDE_ENV_CACHE.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        with open(path, "r", encoding="utf-8") as f:
            parsed = _parse_claude_env_text(f.read())
    except Exception:
        parsed = {}
    _CLAUDE_ENV_CACHE[path] = (mtime, parsed)
    return parsed


# ── cc-lark 运行时 MCP 能力闸门（支持 per-profile 覆盖）──────────
#
# 三个闸门决定 spawn 出的 claude 里注册哪几个 cc-lark 运行时工具：
#   CC_LARK_ALLOW_DISPATCH（dispatch_task + handover + read_thread + append/steer）
#   CC_LARK_ALLOW_WAKE    （wake_me_in）
#   CC_LARK_ALLOW_CRON    （schedule_cron + list_crons）
# 优先级：<PROFILE>_<FLAG>（该 profile 专属）> <FLAG>（全局）> 未设（=开，由
# cc_mcp_server._allow 默认放行）。profile 段大写、非字母数字转下划线，与 env
# 命名惯例一致（如 profile "spx" → SPX_CC_LARK_ALLOW_DISPATCH）。
# 这样"从不编排的 bot（regtank/seesaw 等）默认关掉 dispatch/cron，省掉每 turn
# 白背的工具描述 context"就能单独配，而不必全局一刀切。

_CC_LARK_GATE_FLAGS = ("CC_LARK_ALLOW_DISPATCH", "CC_LARK_ALLOW_WAKE", "CC_LARK_ALLOW_CRON",
                       "CC_LARK_ALLOW_SELF_TUNE")


def _profile_env_prefix(profile_name: str) -> str:
    """把 profile 名归一成 env 前缀：大写 + 非字母数字→下划线 + 尾随下划线。"""
    import re
    if not profile_name:
        return ""
    return re.sub(r"[^A-Za-z0-9]", "_", profile_name).upper() + "_"


def resolve_cc_lark_gates(profile_name: str = "") -> dict[str, str]:
    """解析 cc-lark 运行时 MCP 三个能力闸门，支持 per-profile 覆盖。

    只返回**显式设了值**的闸门键（per-profile 优先，回退全局）；没设的键不放进
    返回值 → 交给 cc_mcp_server._allow 默认放行。给 runner 注入 --mcp-config 用。
    """
    prefix = _profile_env_prefix(profile_name)
    gates: dict[str, str] = {}
    for flag in _CC_LARK_GATE_FLAGS:
        val = os.getenv(prefix + flag) if prefix else None
        if val is None:
            val = os.getenv(flag)
        if val is not None:
            gates[flag] = val
    return gates


# ── Claude 单轮 wall-clock 上限（支持 per-profile 覆盖 / 关闭）──────
#
# 历史上 claude_runner / claude_pty 各自硬编码 3600s：无论是否还在正常产出，
# 到点一律强杀，理由是"防 runaway loop"。但真实长任务（大批量重构、批量开户、
# 长 E2E）跑穿 60min 是常态，被这条兜底掐掉会丢掉整轮进度——runaway 已经有
# IDLE_TIMEOUT / STUCK_CHILD_TIMEOUT / watchdog 三层在管，wall-clock 只是最后
# 一道粗兜底，应该可配。
# 优先级：extra_env（profile 注入的子进程 env）> <PROFILE>_<VAR> > <VAR> > 默认。
#   CLAUDE_WALL_CLOCK_LIMIT_SEC=0     → 永不因 wall-clock 强杀
#   CLAUDE_WALL_CLOCK_LIMIT_SEC=7200  → 2 小时
# 非法值（负数 / 非数字）按 0（不限）处理，并且不抛异常——这条兜底本身
# 不值得因为配置写错就让整轮跑不起来。

CLAUDE_WALL_CLOCK_LIMIT_ENV = "CLAUDE_WALL_CLOCK_LIMIT_SEC"
CLAUDE_WALL_CLOCK_LIMIT_DEFAULT = 3600.0  # 60 分钟，保持历史行为


def resolve_claude_wall_clock_limit(
    extra_env: Optional[dict] = None,
    profile_name: str = "",
) -> float:
    """解析单轮 wall-clock 上限（秒）。返回 0 表示不限时。

    profile_name 缺省时会从 extra_env["CC_LARK_PROFILE"] 取，调用点不必重复传。
    """
    raw = None
    if extra_env:
        raw = extra_env.get(CLAUDE_WALL_CLOCK_LIMIT_ENV)
        if not profile_name:
            profile_name = str(extra_env.get("CC_LARK_PROFILE") or "")
    if raw is None:
        prefix = _profile_env_prefix(profile_name)
        if prefix:
            raw = os.getenv(prefix + CLAUDE_WALL_CLOCK_LIMIT_ENV)
    if raw is None:
        raw = os.getenv(CLAUDE_WALL_CLOCK_LIMIT_ENV)
    if raw is None or str(raw).strip() == "":
        return CLAUDE_WALL_CLOCK_LIMIT_DEFAULT
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        print(
            f"[bot_config] {CLAUDE_WALL_CLOCK_LIMIT_ENV}={raw!r} 不是数字，按不限时处理",
            flush=True,
        )
        return 0.0
    return val if val > 0 else 0.0


# ── 旧代码兼容：有些模块可能仍读这些名字，保留向后兼容 ─────────
# 取第一个 profile 作为"默认"值，仅用于没有 profile 上下文的场景
_primary = PROFILES[0]
FEISHU_APP_ID = _primary.app_id
FEISHU_APP_SECRET = _primary.app_secret
LARK_PLATFORM = _primary.platform
LARK_DOMAIN = _primary.domain
DEFAULT_CWD = _primary.default_cwd
ALLOWED_OPEN_IDS = _primary.allowed_open_ids
ALLOWED_GROUP_CHAT_IDS = _primary.allowed_group_chat_ids
