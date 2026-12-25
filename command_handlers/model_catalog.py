"""各后端现在实际有哪些模型：codex 本地目录、qodercli / agy 的实时表。"""

import asyncio
import json
import os
import re

from bot_config import CODEX_EFFORT_LEVELS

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


def codex_model_buttons() -> list[tuple[str, str]]:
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


def codex_effort_levels(model: str) -> tuple[str, ...]:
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


async def qoder_live_models(bot) -> tuple[str, ...]:
    """这个 bot 的 qodercli 现在能用的模型（实时表，缓存半小时）；拉不到是空表。"""
    from qoder_runner import qoder_models

    profile = getattr(bot, "profile", None)
    return await asyncio.to_thread(
        qoder_models,
        getattr(profile, "qoder_bin", "") or None,
        getattr(profile, "qoder_config_dir", "") or None,
        getattr(profile, "qoder_api_key", "") or None,
    )


async def agy_live_models(bot) -> tuple[tuple[str, str], ...]:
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
