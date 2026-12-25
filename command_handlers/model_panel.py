"""/model 和 /runner：会话在用什么模型、每个 runner 的面板列哪些、切换。"""

import asyncio

import model_aliases
from command_handlers import agy_quota, card_buttons, model_catalog
from command_handlers.registry import CommandContext, LockFree, Reply, command
from pi_runner import model_buttons as pi_model_buttons


def session_model(store, cur: dict, chat_id: str, runner: str = "") -> str:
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
        return model_catalog.codex_model_buttons()[0][0]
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


# 裸 /runner 的按钮：(显示名, runner)
_RUNNER_BUTTONS = (
    ("Codex", "codex"),
    ("Claude Code", "claude"),
    ("opencode", "opencode"),
    ("MiMo Code", "mimo"),
    ("Grok CLI", "grok"),
    ("Maka", "maka"),
    ("Antigravity", "agy"),
    ("Qoder", "qoder"),
    ("Kiro", "kiro"),
    ("pi", "pi"),
    ("OpenAI Dots", "dots"),
)

# `/runner` 认的别的叫法（下划线已换成连字符）
_RUNNER_ALIASES = {
    "claude-code": "claude",
    "claudecode": "claude",
    "mimo-code": "mimo",
    "mimocode": "mimo",
    "grok-cli": "grok",
    "grokcli": "grok",
    "xai": "grok",
    "maka-agent": "maka",
    "apache-maka": "maka",
    "antigravity": "agy",
    "antigravity-cli": "agy",
    "dot": "dots",
    "openai-dots": "dots",
    "openai-dot": "dots",
    "qodercli": "qoder",
    "qoder-cli": "qoder",
    "kiro-cli": "kiro",
    "kirocli": "kiro",
    "pi-agent": "pi",
    "pi-coding-agent": "pi",
    "pi-mono": "pi",
}


@command(
    "runner",
    help="`/runner [codex|claude|opencode|mimo|grok|maka|agy|qoder|kiro|pi]` — 切换当前 chat 使用 Codex / Claude Code / opencode / MiMo Code / Grok CLI / Apache Maka / Antigravity / Qoder CLI / Kiro CLI / pi",
    lock_free=LockFree.WHEN_BARE,
)
async def handle_runner(ctx: CommandContext) -> Reply:
    cur = await ctx.store.get_current(ctx.user_id, ctx.chat_id)
    if not ctx.args:
        runner = (cur.runner or "claude").lower()
        return {
            "text": f"当前 runner：**{runner}**\n当前模型：**{cur.model}**",
            "buttons": [
                card_buttons.run_cmd_button(text, f"/runner {name}", ctx.chat_id) for text, name in _RUNNER_BUTTONS
            ],
        }
    requested = ctx.args.strip().lower().replace("_", "-")
    requested = _RUNNER_ALIASES.get(requested, requested)
    from bot_config import RUNNERS

    if requested not in RUNNERS:
        return f"❌ 未知 runner：`{ctx.args}`\n可选：`codex`、`claude`（Claude Code）、`opencode`、`mimo`（MiMo Code）、`grok`（Grok CLI）、`maka`（Apache Maka）、`agy`（Antigravity CLI）、`qoder`（Qoder CLI）、`kiro`（Kiro CLI）、`pi`（earendil-works/pi）、`dots`（网页版 OpenAI Dots）"
    model = _runner_default_model(ctx.bot, requested)
    await ctx.store.set_runner(ctx.user_id, ctx.chat_id, requested, model=model)
    return f"✅ 已切换 runner 为 `{requested}`，模型 `{model}`。已开始新 session。"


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
            resolved = model_aliases.resolve_model_alias(arg, runner) if prefix.startswith("/model") else arg
        except Exception:
            resolved = arg
        if arg.lower() == cur or str(resolved or "").lower() == cur:
            return cmd
    return ""


# ── /model 面板：每个 runner 列哪些模型 ───────────────────────────────────

# 固定清单的 runner：(按钮字, `/model` 后面的参数)
_FIXED_MODEL_CHOICES: dict[str, tuple[tuple[str, str], ...]] = {
    "claude": (("📖 Fable", "fable"), ("🧠 Opus", "opus"), ("⚡ Sonnet", "sonnet"), ("🐇 Haiku", "haiku")),
    "opencode": (
        ("🚀 Gemini 3.8 Flash", "gemini38"),
        ("Gemini 3.7 Flash", "gemini37"),
        ("🛠 3.1 Pro CustomTools", "customtools"),
        ("💎 Gemini 3.1 Pro", "gemini-pro"),
        ("⚡ Gemini 2.5 Flash", "gemini-flash"),
    ),
    "mimo": (("🧠 Opus 4.8", "mimo-opus"), ("⚡ Sonnet 4.6", "mimo-sonnet")),
    "maka": (
        ("🐋 DeepSeek V4 Flash", "maka-deepseek"),
        ("🐋 DeepSeek V4 Pro", "maka-deepseek-pro"),
        ("🆓 Nemotron 3 Ultra", "maka-free"),
    ),
    "kiro": (
        ("🧭 Auto 1x", "kiro-auto"),
        ("🧠 Opus 5.5 2x", "kiro-opus"),
        ("⚡ Sonnet 5.5 1.3x", "kiro-sonnet"),
        ("🪶 Haiku 4.5 0.4x", "kiro-haiku"),
        ("🤖 GPT-5.6 Terra 2.2x", "kiro-gpt"),
        ("☀️ GPT-5.6 Sol 4.4x", "kiro-gpt-sol"),
        ("🌙 GPT-5.6 Luna 0.6x", "kiro-gpt-luna"),
        ("🐋 DeepSeek 3.2 0.25x", "kiro-deepseek"),
        ("🇨🇳 Qwen3 Coder 0.05x", "kiro-qwen"),
    ),
    "grok": (
        ("🤖 GPT-5.4", "wow-gpt"),
        ("🇨🇳 GLM-5.2", "wow-glm"),
        ("🐋 DeepSeek V4", "wow-deepseek"),
        ("🌙 Kimi K2.7", "wow-kimi"),
    ),
}

# agy 两条鉴权通道的模型表不重叠（agy 1.5.9 `agy models` 实测）：
#   API key：Gemini 4 四款 + 3.8/3.7/3.6 Flash + 3.1 Pro，没有 Claude/GPT；
#   OAuth 订阅：按号的档位不同（免费/赠送号只有 3.8 Flash + Claude 4.6 + GPT-OSS，
#   付费 Pro 有 Gemini 4），所以按这个 bot 的 `agy models` 实时出，拉不到才用兜底表。
# 点了另一边的模型 agy 会直接报 not recognized，所以只列本 bot 那条通道的。
_AGY_API_KEY_CHOICES = (
    ("✴️ Gemini 4 Neon", "neon"),
    ("💧 Gemini 4 Hydrogen", "hydrogen"),
    ("🪨 Gemini 4 Carbon", "carbon"),
    ("🔆 Gemini 4 Argon", "argon"),
    ("🚀 Gemini 3.8 Flash", "flash"),
    ("Gemini 3.7 Flash", "37"),
    ("Gemini 3.6 Flash", "36"),
    ("💎 Gemini 3.1 Pro", "pro"),
)

# 拉不到实时表时的兜底（免费/赠送号的那几款）。
# 第三方模型保留 agy- 前缀：裸 opus / sonnet 是 Claude 的通用别名
_AGY_OAUTH_FALLBACK_CHOICES = (
    ("🚀 Gemini 3.8 Flash", "flash"),
    ("🧠 Claude Opus 4.6", "agy-opus"),
    ("⚡ Claude Sonnet 4.6", "agy-sonnet"),
    ("GPT-OSS 120B", "agy-gpt"),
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


def _agy_model_cmd(model_id: str) -> str:
    """模型 id → `/model` 后面写什么：有别名用别名（neon / flash / agy-opus），否则用 id。

    Gemini 用短名（要能解析回同一个模型）；Claude / GPT-OSS 这些第三方模型照旧留 agy- 前缀，
    跟兜底菜单一致（裸 opus 是 Claude Code 的模型）。
    """
    for key, val in model_aliases.MODEL_ALIASES.items():
        if key.startswith("agy-") and val == model_id:
            short = key[len("agy-") :]
            if model_id.startswith("gemini-") and model_aliases.resolve_model_alias(short, "agy") == model_id:
                return short
            return key
    return model_id


async def _agy_model_choices(ctx: CommandContext) -> list[tuple[str, str]]:
    # 拿不到 profile 时按 bot_config 的默认（agy_model_provider="gemini"）算 API key。
    if ctx.profile is None or agy_quota.agy_api_key_provider(ctx.profile):
        return list(_AGY_API_KEY_CHOICES)
    # 订阅号的模型表因档而异（付费 Pro 有 Gemini 4），按 `agy models` 实时出
    live_models = await model_catalog.agy_live_models(ctx.bot)
    if live_models:
        return [(f"{_AGY_MODEL_EMOJI.get(mid, '')} {label}".strip(), _agy_model_cmd(mid)) for mid, label in live_models]
    return list(_AGY_OAUTH_FALLBACK_CHOICES)


async def _qoder_model_choices(ctx: CommandContext) -> list[tuple[str, str]]:
    # 按钮跟着 `qodercli --list-models` 的实时表走（上下架很勤），拉不到才用内置表
    from qoder_runner import QODER_FALLBACK_MODELS, qoder_model_label

    names = await model_catalog.qoder_live_models(ctx.bot) or QODER_FALLBACK_MODELS
    return [(qoder_model_label(name), name) for name in names]


def _pi_model_choices(ctx: CommandContext, model: str) -> list[tuple[str, str]]:
    """当前用的那款前面带 ●。"""
    from pi_runner import resolve_model as pi_resolve_model

    try:
        current = pi_resolve_model(model, getattr(ctx.profile, "name", None)).lower()
    except Exception:
        current = ""
    return [(("● " if alias.lower() == current else "") + label, alias) for alias, label in pi_model_buttons()]


async def _pi_balance_hint() -> str:
    """收费的本地 provider（Venice / Lebrel）在正文里报余额。"""
    from pi_runner import local_balance_lines

    try:
        lines = await asyncio.wait_for(asyncio.to_thread(local_balance_lines), timeout=8)
    except Exception:
        lines = []
    return "\n" + "\n".join(lines) if lines else ""


async def _model_choices(ctx: CommandContext, runner: str, model: str) -> tuple[list[tuple[str, str]], str]:
    """这个 runner 的 /model 面板：([(按钮字, `/model` 参数)], 正文末尾的补充说明)。"""
    if runner == "codex":
        return [(label, slug) for slug, label in model_catalog.codex_model_buttons()], ""
    if runner == "agy":
        return await _agy_model_choices(ctx), ""
    if runner == "qoder":
        return await _qoder_model_choices(ctx), "\n按钮上是每轮 credits 倍率；◑ 每天 22:00–8:00 打折"
    if runner == "pi":
        return _pi_model_choices(ctx, model), await _pi_balance_hint()
    return list(_FIXED_MODEL_CHOICES.get(runner, _FIXED_MODEL_CHOICES["claude"])), ""


async def _model_panel(ctx: CommandContext) -> Reply:
    """裸 `/model`：当前模型 + 可切的模型。"""
    store, chat_id = ctx.store, ctx.chat_id
    cur = await store.get_current(ctx.user_id, chat_id)
    raw = await store.get_current_raw(ctx.user_id, chat_id)
    overridden = bool(raw.get("model_override"))
    runner = ctx.runner_or_default(getattr(cur, "runner", ""))
    if runner == "dots":
        return "当前 runner：**dots**（网页版 OpenAI Dots）\n模型由 Dot 自己决定，这里没有可切换的模型。"
    choices, hint = await _model_choices(ctx, runner, cur.model)
    buttons = [card_buttons.run_cmd_button(text, f"/model {arg}", chat_id) for text, arg in choices]
    # 清除 override、回到 profile 默认（仅在已覆盖时给按钮）
    if overridden:
        buttons.append(card_buttons.run_cmd_button("↩️ 跟随默认", "/model default", chat_id))
    status = "（本 session 覆盖）" if overridden else "（跟随默认）"
    followed = session_model(store, {}, chat_id, runner)
    default_line = (
        f"profile 默认：**{store.default_model}**"
        if followed == store.default_model
        else f"本群默认：**{followed}**（profile 默认 {store.default_model}）"
    )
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


@command(
    "model",
    help="`/model [名称]` — 切换当前 bot 后端支持的模型（也可填完整 ID；会重开 session；后端专属名不用带前缀，如 agy 上 `/model carbon`）",
    lock_free=LockFree.WHEN_BARE,
)
async def handle_model(ctx: CommandContext) -> Reply:
    store, user_id, chat_id, args = ctx.store, ctx.user_id, ctx.chat_id, ctx.args
    if not args:
        return await _model_panel(ctx)
    # /model default|reset|clear|默认 → 清除 override，回落 profile 默认
    if args.strip().lower() in model_aliases.RESET_WORDS:
        await store.set_model(user_id, chat_id, "")
        raw = await store.get_current_raw(user_id, chat_id)
        followed = session_model(store, {}, chat_id, raw.get("runner") or "")
        scope = "profile 默认" if followed == store.default_model else "本群默认"
        return f"✅ 已清除模型覆盖，跟随{scope} `{followed}`。已开始新 session。"
    cur = await store.get_current(user_id, chat_id)
    model = model_aliases.resolve_model_alias(args, cur.runner)
    if (cur.runner or "").lower() == "qoder":
        # 下架的名字 qodercli 不报错、悄悄退回 auto，所以拿实时表先对一遍（顺便纠正大小写）
        from qoder_runner import canonical_qoder_model

        available = await model_catalog.qoder_live_models(ctx.bot)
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
