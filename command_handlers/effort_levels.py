"""/effort：每个 runner / 模型有哪些推理强度，默认是哪一档。"""

import os

import model_aliases
from agy_runner import AGY_EFFORT_LEVELS
from bot_config import CLAUDE_EFFORT_LEVELS, CODEX_EFFORT_LEVELS, load_claude_extra_env
from command_handlers import card_buttons, model_catalog
from command_handlers.registry import CommandContext, LockFree, Reply, command
from grok_runner import GROK_EFFORT_LEVELS
from kiro_runner import KIRO_EFFORT_LEVELS
from qoder_runner import QODER_EFFORT_LEVELS
from session_store import SessionStore


def profile_default_effort(store: SessionStore, bot, runner: str) -> str | None:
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


def default_effort_for(store: SessionStore, bot, runner: str, chat_id: str = "") -> tuple[str | None, bool]:
    """没有 /effort 覆盖时实际用的默认强度：群级默认（<PREFIX>_CHAT_EFFORT_<chat_id>）> profile/全局。
    返回 (档位或 None=CLI 默认, 是不是群级的)。"""
    resolver = getattr(store, "default_effort_for", None)
    if resolver is not None and chat_id:
        value = resolver(chat_id, runner)
        if value:
            return value, True
    return profile_default_effort(store, bot, runner), False


def effective_effort_label(store: SessionStore, bot, runner: str, override: str | None, chat_id: str = "") -> str:
    return override or default_effort_for(store, bot, runner, chat_id)[0] or "CLI 默认"


def effort_levels_for(runner: str, model: str) -> tuple[tuple[str, ...] | None, str]:
    """当前 runner/模型能用的推理强度档位。`/effort` 和 `/max` 等快捷指令共用这一份。

    返回 (levels, "")；不支持调档时返回 (None, 可直接回给用户的说明)。
    """
    runner = (runner or "claude").lower()
    if runner == "claude":
        return CLAUDE_EFFORT_LEVELS, ""
    if runner == "codex":
        return model_catalog.codex_effort_levels(model), ""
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


@command(
    "effort",
    help="`/effort [级别]` — 设置当前对话推理强度（default / low / medium / high / xhigh / max / ultra）",
    lock_free=LockFree.WHEN_BARE,
)
async def handle_effort(ctx: CommandContext) -> Reply:
    store, user_id, chat_id, args = ctx.store, ctx.user_id, ctx.chat_id, ctx.args
    cur = await store.get_current(user_id, chat_id)
    runner = (cur.runner or "claude").lower()
    levels, unsupported = effort_levels_for(runner, cur.model)
    if levels is None:
        return unsupported

    raw = await store.get_current_raw(user_id, chat_id)
    overridden = bool(raw.get("effort_override"))
    configured_default, from_chat = default_effort_for(store, ctx.bot, runner, chat_id)
    default_scope = "本群默认" if from_chat else "profile 默认"
    effective = raw.get("effort_override") or configured_default or "CLI 默认"

    if not args:
        buttons = [
            card_buttons.run_cmd_button(
                level.upper() if level in {"xhigh", "max", "ultra"} else level.title(), f"/effort {level}", chat_id
            )
            for level in levels
        ]
        if overridden:
            buttons.append(card_buttons.run_cmd_button("↩️ 跟随默认", "/effort default", chat_id))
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
    if requested in model_aliases.RESET_WORDS:
        await store.set_effort(user_id, chat_id, "")
        default_label = configured_default or "CLI 默认"
        return f"✅ 已清除推理强度覆盖，当前对话跟随 {default_scope} `{default_label}`；下一轮调用生效。"
    if requested not in levels:
        options = "、".join(f"`{level}`" for level in levels)
        return f"❌ `{runner}` 不支持推理强度 `{args}`。可选：{options}、`default`。"
    await store.set_effort(user_id, chat_id, requested)
    return f"✅ 当前对话推理强度已设为 `{requested}`，下一轮调用生效（session 保持不变）。"
