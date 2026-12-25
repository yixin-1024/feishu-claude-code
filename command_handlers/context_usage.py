"""上下文用量那一行：从会话记录里找最后一次 usage，换算成「已用 / 窗口（%）」。"""

import json
import os

from session_store import _find_session_file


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


def format_context_line(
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
