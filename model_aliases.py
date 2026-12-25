"""模型名怎么读：`/model`、派活参数里的别名，以及各后端现报的模型表。不依赖其它模块。"""

from collections.abc import Callable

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
    # Codex：/model 卡片的按钮直接用模型 id（照 codex 的模型目录生成，见 codex_model_buttons），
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


# `/model default`、`/effort default`、set_model_effort(…="default")：清掉本对话的覆盖，回到群 / profile 默认
RESET_WORDS = frozenset({"default", "reset", "clear", "默认", "跟随默认"})


# 有些后端能报出「现在到底有哪些模型」（上下架很勤，静态规则跟不上）。后端模块 import 时来登记，
# bot_config 判断模型属于哪个后端时查这里，不用反过来 import 后端。
_LIVE_MODEL_TABLES: dict[str, Callable[[], tuple[str, ...]]] = {}


def register_live_models(runner: str, table: Callable[[], tuple[str, ...]]) -> None:
    """table() 返回最近一次拉到的模型名，不触发拉取；空表 = 还不知道。"""
    _LIVE_MODEL_TABLES[runner] = table


def live_models(runner: str) -> tuple[str, ...]:
    table = _LIVE_MODEL_TABLES.get(runner)
    return table() if table else ()
