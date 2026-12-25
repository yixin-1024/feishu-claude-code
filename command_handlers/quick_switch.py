"""不开新会话的切换：`/opus` … `/max` 快捷指令，以及 agent 自己调档（MCP set_model_effort）。"""

import model_aliases
from command_handlers import effort_levels, model_panel
from command_handlers.registry import CommandContext, command
from session_store import SessionStore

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
CLAUDE_MODEL_SHORTCUTS = ("fable", "opus", "sonnet", "haiku")
AGY_MODEL_SHORTCUTS = ("flash", "neon", "hydrogen", "carbon", "argon")
MODEL_SHORTCUT_TARGETS: dict[str, dict[str, str]] = {
    **{k: {"claude": model_aliases.MODEL_ALIASES[k]} for k in CLAUDE_MODEL_SHORTCUTS},
    **{k: {"agy": model_aliases.MODEL_ALIASES[f"agy-{k}"]} for k in AGY_MODEL_SHORTCUTS},
}
MODEL_SHORTCUTS: tuple[str, ...] = tuple(MODEL_SHORTCUT_TARGETS)

# `/low` `/medium` `/high` `/xhigh` `/max` [指令]：同上，换的是推理强度（= `/effort X`），
# 本来就不动 session。带指令由 dispatcher 拦截后继续跑；裸命令走 handle_command 只切档。
# 档位是否可用按当前 runner/模型判断（和 `/effort` 同一份档位表），不支持就拒绝、不执行。
EFFORT_SHORTCUTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")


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
    levels, unsupported = effort_levels.effort_levels_for(runner, cur.model)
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
    effort_before = effort_levels.effective_effort_label(store, bot, runner, raw.get("effort_override"), chat_id)

    # ── 模型 ──
    new_model: str | None = None  # None=不动；""=清掉覆盖
    target_model = model_before
    if model_req:
        if model_req.lower() in model_aliases.RESET_WORDS:
            new_model = ""
            target_model = model_panel.session_model(store, {}, chat_id, runner)
        else:
            if runner not in _IN_SESSION_MODEL_RUNNERS:
                return {
                    "ok": False,
                    "error": (
                        f"runner `{runner}` 不支持在同一个会话里换模型；"
                        f"请让用户自己发 `/model {model_req}`（会开新会话）。"
                    ),
                }
            resolved = model_aliases.resolve_model_alias(model_req, runner)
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
        if effort_req in model_aliases.RESET_WORDS:
            new_effort = ""
        else:
            levels, unsupported = effort_levels.effort_levels_for(runner, target_model)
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
    effort_after = effort_levels.effective_effort_label(store, bot, runner, raw.get("effort_override"), chat_id)
    return {
        "ok": True,
        "changed": (model_after != model_before) or (effort_after != effort_before),
        "runner": runner,
        "model_before": model_before,
        "model_after": model_after,
        "effort_before": effort_before,
        "effort_after": effort_after,
    }


@command(
    *CLAUDE_MODEL_SHORTCUTS,
    help="`/fable` `/opus` `/sonnet` `/haiku` `[指令]` — 快捷切模型并**直接执行后面的指令**，沿用当前 session 不丢上下文（例：`/opus 帮我查一下数据库`；仅 claude runner 可用）",
)
@command(
    *AGY_MODEL_SHORTCUTS,
    help="`/flash` `/neon` `/hydrogen` `/carbon` `/argon` `[指令]` — 同上，快捷切到 Gemini 3.8 Flash / Gemini 4 Neon / Hydrogen / Carbon / Argon（仅 agy runner 可用；例：`/carbon 帮我查一下数据库`）",
)
async def handle_model_shortcut(ctx: CommandContext) -> str:
    # 带指令的形态（`/opus 帮我查一下`）在 dispatcher 里就被拦下：切完模型把
    # 指令当普通消息继续跑，不会走到这里。这里只处理裸 `/opus`：只切模型。
    try:
        model = await apply_model_shortcut(ctx.name, ctx.user_id, ctx.chat_id, ctx.store)
    except ModelShortcutUnavailable as e:
        return f"❌ {e}"
    return (
        f"✅ 已切换模型为 `{model}`（沿用当前 session，上下文不丢；/model default 可清除）。\n"
        f"直接发消息即可；也可以 `/{ctx.name} <指令>` 一步到位。"
    )


@command(
    *EFFORT_SHORTCUTS,
    help="`/low` `/medium` `/high` `/xhigh` `/max` `[指令]` — 快捷切推理强度并**直接执行后面的指令**，沿用当前 session（例：`/max 帮我查一下数据库`；单发只切档）",
)
async def handle_effort_shortcut(ctx: CommandContext) -> str:
    # 同上：带指令的 `/max 帮我查一下` 由 dispatcher 拦截，这里只处理裸 `/max`。
    try:
        level = await apply_effort_shortcut(ctx.name, ctx.user_id, ctx.chat_id, ctx.store)
    except EffortShortcutUnavailable as e:
        return f"❌ {e}"
    return (
        f"✅ 当前对话推理强度已设为 `{level}`（沿用当前 session；`/effort default` 可清除）。\n"
        f"直接发消息即可；也可以 `/{ctx.name} <指令>` 一步到位。"
    )
