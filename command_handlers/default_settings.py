"""默认模型 / 推理强度：私聊里改全局、群里改本群，内存实时生效 + 写 .env（/all 卡片上的按钮）。"""

import os

import group_allowlist
import model_aliases
from bot_config import CLAUDE_EFFORT_LEVELS, load_claude_extra_env
from command_handlers import card_buttons, effort_levels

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
    resolved = model_aliases.MODEL_ALIASES.get(value.lower(), value)
    for alias in GLOBAL_MODEL_CHOICES:
        if model_aliases.MODEL_ALIASES[alias] == resolved:
            return alias
    return ""


def set_global_default_model(bot, alias: str) -> str:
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
    model = model_aliases.MODEL_ALIASES[alias]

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


def all_model_buttons(bot, chat_id: str) -> list[dict]:
    """「全局默认模型」那排按钮，当前的前面带 ●。`group` 让卡片把它们单独排一行、上面写标题。"""
    current = getattr(bot.profile, "default_model", "") or bot.store.default_model
    on = _global_model_alias(current)
    label = GLOBAL_MODEL_LABEL if on else f"{GLOBAL_MODEL_LABEL}：`{current}`"
    return [
        card_buttons.run_cmd_button(
            ("● " if alias == on else "") + alias.capitalize(), ALL_MODEL_PREFIX + alias, chat_id, group=label
        )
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


def effort_name(level: str) -> str:
    return _EFFORT_NAMES.get(level, level.capitalize())


def set_global_default_effort(bot, level: str) -> str:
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


def all_effort_buttons(chat_id: str) -> list[dict]:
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
        card_buttons.run_cmd_button(
            ("● " if level == on else "") + effort_name(level), ALL_EFFORT_PREFIX + level, chat_id, group=label
        )
        for level in GLOBAL_EFFORT_CHOICES
    ]


# ── 本群默认模型 / 推理强度（用户 2026-11-15 要的）─────────────────────────
# 同一张 /all 卡、同一组按钮，**在哪儿按决定改哪儿**：私聊里改的是全局（上面两个函数），
# 群里改的只是这个群（含它所有话题），落在 <PREFIX>_CHAT_MODEL_<chat_id> /
# <PREFIX>_CHAT_EFFORT_<chat_id>（bot_config 启动时扫、SessionStore 取用时实时查）。
# 「跟随全局」= 删掉本群那行，回到全局默认。优先级：话题里 /model、/effort 覆盖 > 本群 > 全局。
FOLLOW_GLOBAL = "global"
FOLLOW_GLOBAL_WORDS = {"global", "reset", "default", "全局", "跟随全局"}


def set_chat_default(bot, chat_id: str, kind: str, value: str) -> str:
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
    if value in FOLLOW_GLOBAL_WORDS:
        mapping.pop(raw_chat, None)
        os.environ.pop(key, None)
        _, info = group_allowlist.remove_env_line(key)
    elif value in choices:
        stored = model_aliases.MODEL_ALIASES[value] if kind == "model" else value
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


def chat_model_buttons(bot, chat_id: str) -> list[dict]:
    """群里的「本群默认模型」那排：跟随全局 + 四个模型，当前的前面带 ●。"""
    own = (getattr(bot.profile, "chat_default_model", {}) or {}).get(chat_id.split(":", 1)[0])
    on = _global_model_alias(own) if own else FOLLOW_GLOBAL
    label = f"**本群默认模型**（全局 {_global_model_name(bot)}）"
    if own and not on:
        label += f"：`{own}`"
    options = [(FOLLOW_GLOBAL, "跟随全局")] + [(a, a.capitalize()) for a in GLOBAL_MODEL_CHOICES]
    return [
        card_buttons.run_cmd_button(("● " if key == on else "") + text, ALL_MODEL_PREFIX + key, chat_id, group=label)
        for key, text in options
    ]


def chat_effort_buttons(bot, chat_id: str) -> list[dict]:
    """群里的「本群默认推理强度」那排：跟随全局 + low~max，当前的前面带 ●。"""
    own = (getattr(bot.profile, "chat_default_effort", {}) or {}).get(chat_id.split(":", 1)[0])
    own = (own or "").strip().lower()
    on = own if own in GLOBAL_EFFORT_CHOICES else ("" if own else FOLLOW_GLOBAL)
    glob = effort_levels.profile_default_effort(bot.store, bot, "claude")
    label = f"**本群默认推理强度**（全局 {effort_name(glob) if glob else 'CLI 默认'}）"
    if own and not on:
        label += f"：`{own}`"
    options = [(FOLLOW_GLOBAL, "跟随全局")] + [(lv, effort_name(lv)) for lv in GLOBAL_EFFORT_CHOICES]
    return [
        card_buttons.run_cmd_button(("● " if key == on else "") + text, ALL_EFFORT_PREFIX + key, chat_id, group=label)
        for key, text in options
    ]
